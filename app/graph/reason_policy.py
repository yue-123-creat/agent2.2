"""模型分流策略（agent2.2）。

- 路由 / 摘要 / 意图（Ingest、STM summary、检索重排）：qwen-flash
- 主答与核心推理：qwen-plus
- 难例主答升档：qwen-max；答前自检用 flash（勿再叠 max）
"""

from __future__ import annotations

import re
from typing import Any

from app.config import Settings, get_settings

_HARD_TRAVEL_RE = re.compile(
    r"(?:"
    r"对比|哪个更好|还是|不如|纠结|"
    r"带小孩|亲子|老人|无障碍|"
    r"几天|两日|三日|五日|多日|怎么安排|行程|攻略|规划|"
    r"不是|改成|换成|别去|不要经停|"
    r"怎么衔接|转机后再|先飞|再玩"
    r")",
    re.IGNORECASE,
)

_HARD_AVIATION_RE = re.compile(
    r"(?:"
    r"对比|哪个|还是|"
    r"过安检后|出发层|到达层|中转|国际转国内|国内转国际|"
    r"行李额|超重|托运|登机口怎么走|几号门|"
    r"T\s*[12].{0,8}T\s*[12]"
    r")",
    re.IGNORECASE,
)

_FOLLOWUP_SHORT_RE = re.compile(
    r"^(?:那|然后|还有|再说|对了|另外|嗯|哦)?[\s,，]*.{0,24}$"
)


def flash_model_name(settings: Settings | None = None) -> str:
    """路由 / 摘要 / 意图 / 轻量重排。"""
    s = settings or get_settings()
    return (s.qwen_ingest_model or "").strip() or "qwen-flash"


def answer_model_name(settings: Settings | None = None) -> str:
    """主答默认：qwen-plus。"""
    s = settings or get_settings()
    return (s.qwen_chat_model or "").strip() or "qwen-plus"


def reason_model_name(settings: Settings | None = None) -> str:
    """核心推理节点：默认 plus，可与主答同档。"""
    s = settings or get_settings()
    return (
        (s.qwen_reason_model or "").strip()
        or answer_model_name(s)
        or "qwen-plus"
    )


def hard_model_name(settings: Settings | None = None) -> str:
    """困难样本二次处理 / 兜底：qwen-max。"""
    s = settings or get_settings()
    return (
        (s.qwen_hard_model or "").strip()
        or reason_model_name(s)
        or "qwen-max"
    )


# 兼容旧名
def chat_model_name(settings: Settings | None = None) -> str:
    return answer_model_name(settings)


def ingest_model_name(settings: Settings | None = None, *, hard: bool = False) -> str:
    """Ingest 一律 flash；hard 仅打标用，不再升到 plus/max（路由场景 flash 更合适）。"""
    _ = hard
    return flash_model_name(settings)


def reply_model_for_travel(
    query: str,
    *,
    slots: dict[str, Any] | None = None,
    guide_like: bool = False,
    has_itinerary_draft: bool = False,
    retrieval_hit: bool = True,
    settings: Settings | None = None,
) -> str:
    """旅游主答：有检索命中 → plus；无命中 → flash（速度快、少编解释）；难例升 max。

    retrieval_hit 由调用方按本轮 attraction 检索结果传入；默认 True 保持旧行为。
    无命中优先走 flash：此时正文多为泛化解释，max 只会更慢更啰嗦。
    """
    s = settings or get_settings()
    if not retrieval_hit:
        return flash_model_name(s)
    if s.reason_upgrade_travel_hard and is_hard_travel_query(
        query,
        slots=slots,
        guide_like=guide_like,
        has_itinerary_draft=has_itinerary_draft,
    ):
        return hard_model_name(s)
    return answer_model_name(s)


def reply_model_for_aviation(
    query: str,
    *,
    slots: dict[str, Any] | None = None,
    settings: Settings | None = None,
) -> str:
    """航空主答：默认 plus；难例升 max。"""
    s = settings or get_settings()
    if s.reason_upgrade_aviation_hard and is_hard_aviation_query(
        query, slots=slots
    ):
        return hard_model_name(s)
    return answer_model_name(s)


def is_hard_travel_query(
    query: str,
    *,
    slots: dict[str, Any] | None = None,
    guide_like: bool = False,
    has_itinerary_draft: bool = False,
) -> bool:
    q = (query or "").strip()
    if not q:
        return False
    # 仅「真·行程/攻略」才升档；有 itinerary 草稿才算 guide hard
    if has_itinerary_draft:
        return True
    if guide_like and _HARD_TRAVEL_RE.search(q):
        return True
    if _HARD_TRAVEL_RE.search(q):
        return True
    s = slots if isinstance(slots, dict) else {}
    if s.get("waypoints") or s.get("trip_legs"):
        return True
    # 仅有 origin≠destination 的普通景点问，不升 max（否则几乎每轮都 20s+）
    return False


def is_hard_aviation_query(query: str, *, slots: dict[str, Any] | None = None) -> bool:
    q = (query or "").strip()
    if not q:
        return False
    if _HARD_AVIATION_RE.search(q):
        return True
    s = slots if isinstance(slots, dict) else {}
    if s.get("waypoints") or (s.get("origin") and s.get("destination")):
        return True
    return False


def should_use_reason_for_travel_reply(
    query: str,
    *,
    slots: dict[str, Any] | None = None,
    guide_like: bool = False,
    has_itinerary_draft: bool = False,
    settings: Settings | None = None,
) -> bool:
    """兼容旧调用：难例是否升档（现为 max）。"""
    s = settings or get_settings()
    if not s.reason_upgrade_travel_hard:
        return False
    return is_hard_travel_query(
        query,
        slots=slots,
        guide_like=guide_like,
        has_itinerary_draft=has_itinerary_draft,
    )


def should_use_reason_for_aviation(
    query: str,
    *,
    slots: dict[str, Any] | None = None,
    settings: Settings | None = None,
) -> bool:
    s = settings or get_settings()
    if not s.reason_upgrade_aviation_hard:
        return False
    return is_hard_aviation_query(query, slots=slots)


def should_run_answer_verify(
    *,
    route: str,
    query: str,
    tags: list[str] | None = None,
    llm_calls: int,
    settings: Settings | None = None,
) -> bool:
    s = settings or get_settings()
    if not s.reason_answer_verify:
        return False
    if route not in {"travel", "aviation", "mixed"}:
        return False
    budget = max(1, int(s.llm_budget_per_turn))
    if int(llm_calls) >= budget:
        return False
    tag_list = list(tags or [])
    if any(
        t in tag_list
        for t in (
            "ingest_trip_slot_retry",
            "ingest_trip_slot_sanitize",
            "route_low_confidence",
            "trip_slot_clarify",
            "normalized_flipped_negation",
        )
    ):
        return True
    if route == "travel" and is_hard_travel_query(query):
        return True
    if route == "aviation" and is_hard_aviation_query(query):
        return True
    # mixed 已走 merge compose + check，不再默认强制 verify
    if route == "mixed":
        tag_list = list(tags or [])
        if any(str(t).startswith("reason_mode:") for t in tag_list):
            return False
        if "mixed_merge_compose" in tag_list:
            return False
        return True
    return False


def low_confidence_clarify(route: str, raw_message: str = "") -> str:
    """低置信路由时按倾向给更具体的澄清，避免三选一客服腔。"""
    r = (route or "chat").lower()
    q = (raw_message or "").strip()
    if r == "aviation":
        return (
            "想跟您确认一下：是在问机场里的值机/安检/行李或楼内设施指引吗？"
            "若是查实时航班动态，我这边暂时查不到；您可以补充机场名或航站楼，我按静态指引帮您。"
        )
    if r == "travel":
        return (
            "想确认一下：您是想要景点推荐、怎么玩，还是几天行程怎么排？"
            "补充下目的地城市（以及大概几天）就行，我按旅游咨询来答。"
        )
    if r == "mixed":
        return (
            "您这条里好像既有出行/机场，也有游玩。"
            "方便说下：这轮更想先弄清航班/机场怎么走，还是先看目的地怎么玩？"
        )
    if len(q) >= 4:
        return (
            "我还没太拿准您的意图。您是想问旅游景点/行程，还是机场办事指引？"
            "用一句话说下目的地或机场名，我就能对上。"
        )
    return (
        "我需要确认一下：您是想了解旅游行程/景点，还是机场办事指引，或者随便聊聊？"
        "补充一点信息就好。"
    )
