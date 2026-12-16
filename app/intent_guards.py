"""硬规则意图门控：同会话非追问（身份/能力）不进旅游检索。

Ingest 短路策略（刻意收窄）：
- 仅允许「明确且单点」短语跳过 Ingest LLM：纯招呼、明确查天气。
- 多轮省略主语（如机场场景「那怎么走？」）必须走 Ingest，禁止按景区名等宽泛短路。
"""

from __future__ import annotations

import re
from typing import Any

# 结构：短句 + 助手主语 + 身份/能力谓语；或纯招呼
_ASSISTANT_META_RE = re.compile(
    r"(?:你|您|途途)"
    r"(?:"
    r"是谁|叫什么|的名字|"
    r"(?:是)?(?:干嘛|做什么|干什么|干啥)的|"
    r"(?:都)?(?:能|可以|会)(?:做|干|帮)(?:什么|啥)|"
    r"自己|是(?:什么)?助手|是机器人吗"
    r")"
    r"|"
    r"(?:介绍一下)?(?:你|您)自己|自我介绍|"
    r"有什么功能|你会什么",
    re.IGNORECASE,
)

_GREETING_ONLY_RE = re.compile(
    r"^(?:你好|您好|嗨|哈喽|hello|hi|hey)(?:啊|呀|呢|么|嘛|！|!|～|~|\s)*$",
    re.IGNORECASE,
)

# 明确天气意图（单点查天气才可短路）
_WEATHER_ASK_RE = re.compile(
    r"(?:查(?:一?下)?天气|天气(?:怎么样|如何|好吗|咋样)?|气温|温度|"
    r"会不会下雨|下不下雨|下雨吗|下雪吗|带伞吗|要不要带伞|"
    r"穿什么|冷不冷|热不热|几度|天气预报|气象)",
    re.IGNORECASE,
)
# 陈述句（「今天天气不错，随便聊聊」）不是查天气；除非同时带问句信号。
_WEATHER_STATEMENT_RE = re.compile(r"天气(?:不错|很好|真好|挺好|好|晴朗|舒服|一般|还行)")
_WEATHER_QUESTION_RE = re.compile(
    r"(?:怎么样|如何|咋样|好吗|吗|呢|几度|多少度|冷不冷|热不热|会不会|下不下|[?？])"
)

# 一旦夹带这些，多半是省略主语的任务追问 / 混合问 → 必须保留 Ingest
_INGEST_REQUIRED_RE = re.compile(
    r"怎么走|怎么去|如何去|怎么坐|怎么到|地铁|公交|打车|导航|"
    r"门票|票价|开放时间|营业时间|电话|热线|贵宾|"
    r"值机|安检|登机|行李|航站楼|航班|"
    r"攻略|一日游|行程|怎么玩|"
    r"照片|图片|看看图"
)


def is_greeting_only(text: str) -> bool:
    """纯招呼（你好/hi…），可短路跳过 Ingest LLM。"""
    q = (text or "").strip()
    if not q or len(q) > 48:
        return False
    return bool(_GREETING_ONLY_RE.match(q))


def is_weather_statement(text: str) -> bool:
    """陈述句聊天气（「今天天气不错，随便聊聊」）→ True。

    与 `is_standalone_weather_query` 共用同一对判定：
    有天气词、但没有问句信号时，视为闲聊陈述而非查天气。
    """
    q = (text or "").strip()
    if not q:
        return False
    return bool(_WEATHER_STATEMENT_RE.search(q)) and not _WEATHER_QUESTION_RE.search(q)


def is_standalone_weather_query(text: str) -> bool:
    """明确且单点的查天气短语 → 可跳过 Ingest；夹带路程/票务等则否。"""
    q = (text or "").strip()
    if not q or len(q) > 40:
        return False
    if not _WEATHER_ASK_RE.search(q):
        return False
    if is_weather_statement(q):
        return False
    if _INGEST_REQUIRED_RE.search(q):
        return False
    return True


def is_identity_or_capability_query(text: str) -> bool:
    """身份 / 能力 / 纯招呼 → 强制 chat，禁止 travel enrich/检索。"""
    q = (text or "").strip()
    if not q or len(q) > 48:
        return False
    if is_greeting_only(q):
        return True
    return bool(_ASSISTANT_META_RE.search(q))


# mixed 需要「出发侧航空/交通」线索；纯游玩建议不得升 mixed
_MIXED_TRANSPORT_SIDE_RE = re.compile(
    r"(?:"
    r"从.{0,12}出发|"
    r"[\u4e00-\u9fffA-Za-z]{2,12}\s*飞\s*[\u4e00-\u9fffA-Za-z]{2,12}|"
    r"航班|值机|登机|安检|航站楼|乘机|出发层|到达层|T\s*[12]|"
    r"行李额|登机口|几号门|机场"
    r")"
)


_AVIATION_ONSITE_CTA = "建议您前去联系现场工作人员"


def should_demote_mixed_to_travel(
    raw_message: str,
    slots: dict[str, Any] | None = None,
) -> bool:
    """
    无出发侧航空/机场线索的纯游玩建议 → mixed 降为 travel。
    例：「我想去日本玩，你给点建议」不得进 mixed。
    """
    from app.aviation.coverage_gate import has_explicit_airport
    from app.graph.task_frame import has_airport_procedure_cue

    q = (raw_message or "").strip()
    if not q:
        return False
    if has_airport_procedure_cue(q) or has_explicit_airport(q):
        return False
    if _MIXED_TRANSPORT_SIDE_RE.search(q):
        return False
    # 中转衔接类问句（「MU2157 转 MU5136 时间够吗」）是**纯航空**业务，
    # 不含任何游玩侧诉求。它没有「航班/机场/值机」这类词，
    # `_MIXED_TRANSPORT_SIDE_RE` 命中不了，于是会被误降成 travel
    # → 走景点检索 → 答「暂时没找到相关景点或地区」。
    # 实测 Ingest 的 route 判定本身是 flaky 的（8 次里 1 次判 mixed），
    # 降级规则把这个偶发错误放大成了确定的错误答案。
    from app.aviation.task_orchestrator import detect_transfer_risk_intent

    if detect_transfer_risk_intent(q):
        return False
    s = slots if isinstance(slots, dict) else {}
    if s.get("airport_code") or s.get("airport_name"):
        return False
    # 已抽出联程出发+游玩，允许保持 mixed
    origin = str(s.get("origin") or "").strip()
    dest = str(s.get("destination") or s.get("city") or "").strip()
    wps = s.get("waypoints")
    has_via = isinstance(wps, (list, tuple)) and any(str(x).strip() for x in wps)
    if origin and (dest or has_via):
        return False
    return True


def aviation_answer_is_onsite_filler(
    answer: str, flags: list[str] | None = None
) -> bool:
    """航空支线几乎只有未入库安抚/现场 CTA，不宜拼进旅游答复。"""
    flag_list = list(flags or [])
    if "airport_not_in_kb_soothe" in flag_list:
        return True
    t = (answer or "").strip()
    if not t:
        return True
    if _AVIATION_ONSITE_CTA in t and len(t) <= 48:
        return True
    stripped = (
        t.replace(_AVIATION_ONSITE_CTA, "")
        .replace("现场工作人员", "")
        .replace("。", "")
        .replace("，", "")
        .strip()
    )
    return len(stripped) < 10


# mixed 拼接时去掉开场招呼 / 自我介绍 / 客服收尾，避免双段各喊一声「你好」
_GREETING_OPEN_RE = re.compile(
    r"^(?:"
    r"你好呀?[！!～~，,]?\s*"
    r"|您好[！!～~，,]?\s*"
    r"|嗨[！!～~，,]?\s*"
    r"|哈喽[！!～~，,]?\s*"
    r"|(?:hello|hi|hey)[！!～~.,，,]?\s*"
    r")+",
    re.IGNORECASE,
)
_SELF_INTRO_OPEN_RE = re.compile(
    r"^(?:"
    r"我是(?:航途小程序)?(?:出行)?助手[「『\"]?途途[」』\"]?"
    r"|我是途途"
    r"|你好[呀啊]?[！!～~，,]?\s*我是途途"
    r"|您好[，,]?\s*我是(?:航途小程序)?(?:出行)?助手[「『\"]?途途[」』\"]?"
    r")[^\n]{0,100}(?:[：:]\s*|\n+)",
    re.IGNORECASE,
)
_SOFT_CLOSING_RE = re.compile(
    r"(?:\n+)?(?:"
    r"希望这些建议对你有帮助[^\n]*|"
    r"祝你在.{0,12}有一个愉快的一天[^\n]*|"
    r"如果有其他问题[，,]?随时告诉我[^\n]*|"
    r"有其他问题随时[^\n]*|"
    r"需要.*可随时告诉我[^\n]*"
    r")\s*$",
)


def strip_reply_greeting(
    answer: str,
    *,
    strip_closing: bool = False,
) -> str:
    """去掉答复开头的招呼/自我介绍；可选去掉客服式收尾（供 mixed 拼接）。"""
    text = (answer or "").strip()
    if not text:
        return ""
    # 先剥开场：可连续多遍（「你好呀！我是途途…」）
    for _ in range(3):
        nxt = _GREETING_OPEN_RE.sub("", text, count=1).lstrip(" \n")
        nxt2 = _SELF_INTRO_OPEN_RE.sub("", nxt, count=1).lstrip(" \n")
        if nxt2 == text:
            break
        text = nxt2
    # 「你好，我是途途～…」整句在同一行时：切到第一个句号/换行后的正文
    m = re.match(
        r"^(?:你好|您好)[呀啊]?[！!～~，,]*\s*我是途途[^\n。.!？?]{0,60}[。.!？?\n]+\s*",
        text,
    )
    if m:
        text = text[m.end() :].lstrip()
    m2 = re.match(
        r"^您好[，,]?\s*我是航途小程序出行助手[「『\"]途途[」』\"][，,]?[^\n：:]{0,80}[：:]\s*",
        text,
    )
    if m2:
        text = text[m2.end() :].lstrip()
    # 「你好呀！明天早上…」——招呼后紧接正文，只剥招呼词
    text = _GREETING_OPEN_RE.sub("", text, count=1).lstrip(" \n")
    if strip_closing:
        text = _SOFT_CLOSING_RE.sub("", text).rstrip()
    return text.strip()


_REALTIME_DENIAL_RE = re.compile(
    r"(?=[^。！？\n]*(?:航班|准点|动态|状态|实时))"
    r"[^。！？\n]*(?:"
    r"(?:无法|不能|没法|暂不|暂时不能)[^。！？\n]{0,10}(?:提供|查询|获取|给出|查到)"
    r"|建议[^。！？\n]{0,6}(?:通过|前往|到)[^。！？\n]{0,10}(?:官方渠道|官网|航司|航空公司|机场)"
    r"|(?:请|可)[^。！？\n]{0,6}(?:以)?(?:官方渠道|航司 ?App|机场航显)"
    r")[^。！？\n]*"
)


def strip_realtime_denial_from_travel(travel_ans: str, aviation_ans: str) -> str:
    """航空支线已有真实动态时，删掉旅游支线里「无法提供实时航班信息」的否定句。

    mixed 双写时两个分支各答一半：旅游分支没有实时数据，却对航班侧的问题
    先下了一句否定结论，和航空分支给出的真实动态自相矛盾。此处按句剥除，
    只在航空侧确实给了航班内容时生效。
    """
    tr = (travel_ans or "").strip()
    av = (aviation_ans or "").strip()
    if not tr or not av or "航班" not in av:
        return tr
    kept: list[str] = []
    for para in re.split(r"(\n+)", tr):
        if not para.strip() or para.isspace():
            kept.append(para)
            continue
        sentences = re.split(r"(?<=[。！!？?])", para)
        good = [s for s in sentences if not (s.strip() and _REALTIME_DENIAL_RE.search(s))]
        kept.append("".join(good))
    out = "".join(kept)
    # 折叠删空后的多余空行
    out = re.sub(r"\n{3,}", "\n\n", out).strip()
    return out


def stitch_mixed_branch_answers(travel_ans: str, aviation_ans: str) -> str:
    """mixed 双写拼接：去两侧开场问候；前段去软收尾，避免两段客服腔叠罗汉。"""
    tr = strip_reply_greeting(travel_ans, strip_closing=True)
    tr = strip_realtime_denial_from_travel(tr, aviation_ans)
    av = strip_reply_greeting(aviation_ans, strip_closing=False)
    parts = [p for p in (tr, av) if p]
    return "\n\n".join(parts).strip()


def strip_aviation_onsite_cta_from_travel(answer: str, raw_message: str) -> str:
    """无机场侧意图时，去掉误拼的「建议您前去联系现场工作人员」。"""
    text = (answer or "").strip()
    if not text or _AVIATION_ONSITE_CTA not in text:
        return text
    if not should_demote_mixed_to_travel(raw_message):
        if text.endswith(f"{_AVIATION_ONSITE_CTA}。") or text.endswith(
            _AVIATION_ONSITE_CTA
        ):
            cut = text[: text.rfind(_AVIATION_ONSITE_CTA)].rstrip("，,；; \n")
            return cut or text
        return text
    parts = [p.strip() for p in re.split(r"\n\s*\n", text) if p.strip()]
    kept = [p for p in parts if _AVIATION_ONSITE_CTA not in p]
    if kept:
        return "\n\n".join(kept)
    return (
        text.replace(_AVIATION_ONSITE_CTA + "。", "")
        .replace(_AVIATION_ONSITE_CTA, "")
        .strip()
    )


def rule_ingest_shortcut(text: str) -> dict[str, Any] | None:
    """
    规则 Ingest 短路。命中则返回 route 结果字段；未命中返回 None（走 LLM Ingest）。

    仅：打招呼 → chat；明确单点查天气 → travel。
    不在此短路景区名 / 机场省略追问等多轮依赖上下文的句子。
    """
    q = (text or "").strip()
    if not q:
        return None
    if is_greeting_only(q):
        return {
            "route": "chat",
            "route_confidence": 0.95,
            "normalized_query": q,
            "slots_patch": {},
            "tag": "ingest_skipped_greeting",
        }
    if is_standalone_weather_query(q):
        return {
            "route": "travel",
            "route_confidence": 0.95,
            "normalized_query": q,
            "slots_patch": {},
            "tag": "ingest_skipped_weather",
        }
    return None
