"""实时航班等能力边界：规则门控 + LLM 温情拒答（模板仅兜底）。"""

from __future__ import annotations

import logging
import re
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from app.llm.qwen import QwenClient

logger = logging.getLogger(__name__)

# 可继续服务的话头（拒实时后柔性引导）——只产出标签，不拼文案
_HOOK_DINING = re.compile(r"吃|饭|餐|餐厅|美食|喝|咖啡")
_HOOK_TERMINAL = re.compile(r"T\s*[12]|航站楼|出发层|到达层")
_HOOK_REST = re.compile(
    r"休息|插座|饮水|座椅|候机|充电|母婴|洗手间|手推车|淋浴|洗澡|按摩椅|睡眠舱|胶囊"
)
_HOOK_TRANSPORT = re.compile(r"地铁|巴士|大巴|停车|打车|怎么去|接驳|交通")
_HOOK_CHECKIN = re.compile(r"值机|安检|登机手续|行李额|贵宾|休息室")

_HOOK_PROMPT_LABELS: dict[str, str] = {
    "dining": "航站楼餐饮",
    "terminal": "航站楼区域/层",
    "rest": "休息区、插座、饮水、充电、母婴室、洗手间等静态设施",
    "transport": "进出机场交通接驳",
    "checkin": "值机、安检、贵宾室等静态办理指引",
}

# 用户明确取消餐饮/消费推荐
_DINING_CANCEL_RE = re.compile(
    r"不想(?:再)?吃|不吃了|不要吃|吃不下|"
    r"别(?:给我)?(?:推|推荐).{0,8}(?:餐|饭|吃|店)|"
    r"不要推荐.{0,8}(?:餐|饭|吃|免税)|"
    r"不是来消费"
)
_DINING_AFFIRM_NORM_RE = re.compile(
    r"(?:T\s*[12].{0,8})?(?:吃饭|餐饮|美食|餐厅|找吃的|吃个饭)|"
    r"(?:餐饮指引|静态餐饮)"
)
# 消费/免税店取消被翻成推荐
_RETAIL_CANCEL_RE = re.compile(
    r"别(?:给我)?(?:推|推荐).{0,10}(?:免税|商店|购物)|"
    r"不要推荐.{0,10}(?:免税|商店|购物)|"
    r"不是来消费|不想买"
)
_RETAIL_AFFIRM_NORM_RE = re.compile(
    r"(?:免税店|购物|商店).{0,6}(?:推荐|指引)|(?:推荐|指引).{0,6}(?:免税|购物)"
)

# 纯情绪/抱怨（无明确实时查询动词时，供 Ingest 倾向 chat；本模块仅辅助文案）
_COMPLAINT_RE = re.compile(
    r"(?:反正|行吧|算了|郁闷|无语|心情|理解一下).{0,12}(?:查不到|没办法|算了)|"
    r"(?:查不到|查不了).{0,8}(?:航班|动态)|"
    r"不想(?:查|问).{0,6}(?:了|啦|咯)"
)

# 轻校验：拦截模型编造的实时事实
_FABRICATED_DELAY_RE = re.compile(
    r"(?:延误|晚点)\s*\d+\s*(?:分钟|小时|分)|"
    r"(?:预计|大概|大约).{0,6}(?:延误|晚点)"
)
_FABRICATED_GATE_RE = re.compile(
    r"登机口\s*[A-Za-z]?\d{1,3}|"
    r"(?:改(?:到|至|为)|变为|换成)\s*[A-Za-z]?\d{1,3}\s*(?:号)?(?:登机口)?|"
    r"登机口(?:已经|已)?(?:变更|改了|换成|改到)"
)
_FLIGHT_NO_RE = re.compile(
    r"(?:(?<![A-Za-z0-9])|^)(?:[A-Z]{2}|[0-9][A-Z]|[A-Z][0-9])\s?\d{2,4}(?!\d)",
    re.IGNORECASE,
)
_FLIGHT_STATUS_CLAIM_RE = re.compile(
    r"(?:准点|延误|取消|已起飞|已降落|正在起飞|正在降落|登机中)"
)
_TECH_BAN = ("入库", "丽江", "KB", "RAG", "向量", "强业务", "未录入")

REALTIME_DENY_SYSTEM = """你是一个情商极高、善解人意的资深机场问询员（航途小程序助手「途途」）。用户刚刚询问了实时航班，但我们的系统没有这个能力。

请遵循以下原则生成回复：
1. 先共情用户（比如用户抱怨/说累，必须体贴安抚）。
2. 坦诚告知目前查不到实时航班动态，建议以航司官方或现场大屏为准。
3. 提取用户话中的其他需求，用自然的话术引导到你能解答的静态服务（如餐饮、休息区、值机柜台、交通）；上下文 hooks 仅作参考，没有就不要硬推；用户已明确取消的需求禁止再邀约。
4. 语气自然、平稳；共情用一句陈述即可。禁止堆「哎呀、哎哟、嗯嗯、呀」等语气词；字数控制在 80 字以内。

禁止编造或猜测延误多久、几点起降、登机口编号/是否变更、航班是否准点取消等任何实时事实。
禁止说「入库」「丽江」「KB」「RAG」等内部词。不要列表、不要标题。

直接输出给用户的正文，不要前言或 JSON。"""


def dining_intent_cancelled(query: str) -> bool:
    """原话是否明确取消用餐/餐饮推荐。"""
    return bool(_DINING_CANCEL_RE.search(query or ""))


def normalized_flips_dining_negation(raw_message: str, normalized_query: str) -> bool:
    """normalized 是否把「不想吃」等否定翻成了肯定餐饮检索。"""
    raw = raw_message or ""
    norm = (normalized_query or "").strip()
    if not raw or not norm:
        return False
    if not dining_intent_cancelled(raw):
        return False
    if dining_intent_cancelled(norm):
        return False
    return bool(_DINING_AFFIRM_NORM_RE.search(norm))


def normalized_flips_retail_negation(raw_message: str, normalized_query: str) -> bool:
    """normalized 是否把「别推免税店/不是来消费」翻成购物推荐。"""
    raw = raw_message or ""
    norm = (normalized_query or "").strip()
    if not raw or not norm:
        return False
    if not _RETAIL_CANCEL_RE.search(raw):
        return False
    if _RETAIL_CANCEL_RE.search(norm):
        return False
    return bool(_RETAIL_AFFIRM_NORM_RE.search(norm))


def normalized_flips_cancelled_intent(
    raw_message: str, normalized_query: str
) -> bool:
    """
    需求取消类否定被改写成肯定检索 → True。
    dispatch / ingest 后处理：一旦翻转则回退原话。
    """
    return normalized_flips_dining_negation(
        raw_message, normalized_query
    ) or normalized_flips_retail_negation(raw_message, normalized_query)


def extract_service_hooks(query: str) -> list[str]:
    """从原话抽出可引导的静态服务话头标签；已取消的需求不计入。"""
    q = query or ""
    hooks: list[str] = []
    if _HOOK_DINING.search(q) and not dining_intent_cancelled(q):
        hooks.append("dining")
    if _HOOK_TERMINAL.search(q):
        hooks.append("terminal")
    if _HOOK_REST.search(q):
        hooks.append("rest")
    if _HOOK_TRANSPORT.search(q):
        hooks.append("transport")
    if _HOOK_CHECKIN.search(q):
        hooks.append("checkin")
    return hooks


def looks_like_pure_complaint(query: str) -> bool:
    """抱怨续问且几乎只有情绪/放弃，无强实时查询句式。"""
    q = (query or "").strip()
    if not q:
        return False
    if not _COMPLAINT_RE.search(q):
        return False
    # 仍在明确「帮我查航班动态」→ 不算纯抱怨
    if re.search(r"(?:帮我|请|想)?(?:查|看).{0,6}(?:航班动态|实时航班|延误)", q):
        return False
    return True


def _hook_guide_sentence(query: str, hooks: list[str]) -> str:
    """模板兜底专用：LLM 路径不走这里。"""
    q = query or ""
    if dining_intent_cancelled(q):
        # 已明确不想吃：不要再邀约餐饮
        if "rest" in hooks:
            return "如果您想找休息区、插座或饮水处，也可以告诉我，我按机场静态指引帮您查。"
        return "如果您在航站楼里还需要交通、值机或休息设施等静态指引，也可以直接说，我帮您看。"
    # 浦东 + T2 + 吃饭 → 贴近用户期望句
    if "dining" in hooks and ("T2" in q.upper().replace(" ", "") or "T 2" in q.upper()):
        place = "浦东T2" if ("浦东" in q or "PVG" in q.upper()) else "T2"
        return f"如果您还在{place}需要找餐饮，可以告诉我，我帮您看看怎么指引。"
    if "dining" in hooks:
        return "如果您在航站楼里想找餐饮，也可以直接说，我按机场静态指引帮您看看。"
    if "rest" in hooks:
        return "如果您想找休息区、插座或饮水处，也可以告诉我，我按机场静态指引帮您查。"
    if "transport" in hooks:
        return "如果您想了解进出机场的交通接驳，也可以说，我可以按静态指引帮您。"
    if "checkin" in hooks:
        return "如果您想了解值机、安检或休息室等静态指引，随时可以问我。"
    if "terminal" in hooks:
        return "如果您在航站楼里需要静态设施指引，也可以继续告诉我具体想找什么。"
    return ""


def build_realtime_deny_reply(query: str) -> str:
    """
    模板兜底：先致歉/理解 → 说明边界 → 引导静态能力。
    LLM 主答失败时使用；禁止「入库」「丽江」等技术词。
    """
    hooks = extract_service_hooks(query)
    base = (
        "非常抱歉，我暂时没有接入实时航班动态（建议您关注航司官方 App 或机场航显屏）。"
        "不过，关于机场的交通接驳、值机安检、休息室等静态指引，我随时可以帮您查询。"
    )
    # 抱怨语气：前面加一句理解
    if looks_like_pure_complaint(query) or re.search(
        r"反正|不想吃了|行吧|算了", query or ""
    ):
        base = "理解您的心情。" + base
    guide = _hook_guide_sentence(query, hooks)
    if guide:
        return f"{base}{guide}"
    return base


def build_realtime_deny_user_prompt(query: str) -> str:
    """hooks / 约束仅作 Prompt 素材，不在代码侧拼回复。"""
    hooks = extract_service_hooks(query)
    hook_bits = [
        _HOOK_PROMPT_LABELS[h] for h in hooks if h in _HOOK_PROMPT_LABELS
    ]
    hooks_line = "、".join(hook_bits) if hook_bits else "（无，勿硬推具体服务）"
    cancelled = []
    if dining_intent_cancelled(query):
        cancelled.append("用户已明确不想用餐/不要餐饮推荐")
    if _RETAIL_CANCEL_RE.search(query or ""):
        cancelled.append("用户已明确不要免税店/购物推荐")
    cancel_line = "；".join(cancelled) if cancelled else "无"
    tone = "偏抱怨/放弃" if looks_like_pure_complaint(query) else "正常求助"
    return (
        f"用户原话：{(query or '').strip()}\n"
        f"语气：{tone}\n"
        f"可服务话头 hooks：{hooks_line}\n"
        f"已取消需求：{cancel_line}\n"
        "请直接写出给用户的简短回复（勿用语气词堆砌）。"
    )


def realtime_deny_reply_is_safe(text: str) -> bool:
    """
    轻校验：非空、无禁词、无明确实时事实编造。
    通过则原样返回给用户；失败则回退模板。
    """
    t = (text or "").strip()
    if not t:
        return False
    if any(b in t for b in _TECH_BAN):
        return False
    if _FABRICATED_DELAY_RE.search(t):
        return False
    if _FABRICATED_GATE_RE.search(t):
        return False
    # 答案里同时出现航班号 + 动态状态 → 视为编造实时事实
    if _FLIGHT_NO_RE.search(t) and _FLIGHT_STATUS_CLAIM_RE.search(t):
        return False
    return True


async def generate_realtime_deny_reply(
    qwen: QwenClient | None,
    query: str,
) -> tuple[str, list[str]]:
    """
    模型主答 + 轻校验 + 失败回退。
    返回 (answer, domain_flags)；始终含 realtime_claim + skip_stm_messages。
    """
    flags = ["realtime_claim", "skip_stm_messages"]
    fallback = build_realtime_deny_reply(query)
    if qwen is None or not qwen.configured:
        flags.append("realtime_deny_fallback")
        return fallback, flags

    from app.config import get_settings
    from app.llm.qwen import QwenError

    try:
        settings = get_settings()
        content, _pin, _pout = await qwen.chat(
            system=REALTIME_DENY_SYSTEM,
            user=build_realtime_deny_user_prompt(query),
            temperature=0.6,
            max_tokens=min(160, max(64, int(settings.qwen_chat_max_tokens))),
            json_mode=False,
            model=settings.qwen_chat_model or "qwen-plus",
        )
        text = (content or "").strip()
        if not realtime_deny_reply_is_safe(text):
            flags.append("realtime_deny_fallback")
            flags.append("realtime_deny_unsafe")
            return fallback, flags
        flags.append("realtime_deny_llm")
        return text, flags
    except QwenError as e:
        logger.warning("realtime deny llm failed: %s", e)
        flags.append("realtime_deny_fallback")
        return fallback, flags
    except Exception as e:
        logger.warning("realtime deny llm unexpected: %s", e)
        flags.append("realtime_deny_fallback")
        return fallback, flags
