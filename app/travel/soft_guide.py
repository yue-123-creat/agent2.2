"""旅游柔性引导：偏好模糊（tags 短名单）与网红未收录点（风险+库内替代）。

千问主答 + 温和模板兜底；本轮禁止配图、禁止用 B 的票务/开放时间解释 A。
"""

from __future__ import annotations

import logging
import re
from typing import TYPE_CHECKING, Any

from app.travel.knowledge import KnowledgeSource, search_attractions
from app.travel.query_intent import TAG_VOCAB, parse_travel_intent

if TYPE_CHECKING:
    from app.llm.qwen import QwenClient

logger = logging.getLogger(__name__)

# ---------- 偏好模糊 ----------
_PREF_CUE = re.compile(
    r"(?:"
    r"有山有水|山水|有山|有水|原生态|没怎么开发|少开发|未开发|"
    r"野一点|人少|清静|不想看海|不要看海|别再看海|不想看海了|"
    r"换个环境|想去个|去个地方|找个地方"
    r")"
)

_STRONG_SPOT_HINT = re.compile(
    r"(?:"
    r"[\u4e00-\u9fff]{2,12}(?:山|湖|寺|庙|公园|古镇|景区|风景区|乐园|博物馆)|"
    r"恶魔之眼|魔鬼之眼|天坑蓝"
    r")"
)

# 口语 → 库内 TAG_VOCAB
_PREF_TO_TAGS: list[tuple[re.Pattern[str], list[str]]] = [
    (re.compile(r"山\s*有\s*水|山水|有山|登山|徒步|爬山|山里"), ["登山徒步", "自然风光"]),
    (re.compile(r"原生态|没怎么开发|少开发|未开发|野一点|人少|清静"), ["自然风光"]),
    (re.compile(r"拍照|出片|好看"), ["拍照", "自然风光"]),
    (re.compile(r"古镇"), ["古镇"]),
    (re.compile(r"避暑|凉快"), ["避暑", "自然风光"]),
    (re.compile(r"亲子|带娃"), ["亲子游"]),
    (re.compile(r"夜景"), ["夜景"]),
    (re.compile(r"博物馆"), ["博物馆"]),
]

_NEGATE_SEA = re.compile(r"不想看海|不要看海|别再看海|不想看海了|别推海")

# ---------- 网红 / 非正规未收录 ----------
_VIRAL_WILD = re.compile(
    r"(?:"
    r"恶魔之眼|魔鬼之眼|天坑蓝|"
    r"废弃矿坑|废弃矿山|矿坑|"
    r"野景点|非正规景区|没人管|私人矿|网红矿"
    r")"
)

PREF_SOFT_SYSTEM = """你是航途小程序出行助手「途途」。用户在说模糊出行偏好，还没点名具体城市/景点。

硬性要求：
1. 先接住情绪或偏好，再给方向。
2. 只能给 1～2 个区域方向（可参考资料里的候选地名），并标明是参考方向、非承诺行程。
3. 结尾轻问一句：想找哪个省的？打算玩几天？
4. 全文字数控制在 80 字以内。禁止排行程、禁止门票/开放时间/地址细则、禁止配图话术。
5. 禁止说「入库」「KB」「RAG」。

直接输出给用户的正文。"""

VIRAL_SOFT_SYSTEM = """你是航途小程序出行助手「途途」。用户提到的是小众网红/可能非正规的点，资料库未收录该点本身。

硬性要求：
1. 可先认可其「很野/很震撼」一类观感（若用户在夸照片）。
2. 必须轻提安全或路况风险（非正规、无官方管理等，一两句即可）。
3. 柔滑转折：若资料给了库内正规替代名称，邀请用户是否改看该替代；不要把替代点的门票、开放时间、地址安到用户问的那个点上。
4. 本轮不要说「给你看图/发照片」。全文字数约 80～120 字，口语自然。
5. 禁止说「入库」「KB」「RAG」。

直接输出给用户的正文。"""


def map_preference_to_tags(query: str) -> list[str]:
    """口语偏好 → 库内 tags；保持 TAG_VOCAB 内。"""
    q = query or ""
    tags: list[str] = []
    for pat, mapped in _PREF_TO_TAGS:
        if pat.search(q):
            for t in mapped:
                if t in TAG_VOCAB and t not in tags:
                    tags.append(t)
    # 字面 tag
    for t in TAG_VOCAB:
        if t in q and t not in tags:
            tags.append(t)
    if not tags and _PREF_CUE.search(q):
        tags.append("自然风光")
    return tags


def is_preference_fuzzy_query(query: str) -> bool:
    """偏好描述且非网红未收录点名；有明确城市+具体景点时不走本支路。"""
    q = (query or "").strip()
    if not q or not _PREF_CUE.search(q):
        return False
    if _VIRAL_WILD.search(q):
        return False
    intent = parse_travel_intent(q)
    # 「丹霞山怎么样」等：城市/景点已明 → 常规检索
    if intent.city_norm and intent.name_query and _STRONG_SPOT_HINT.search(q):
        if not re.search(r"有山有水|原生态|没怎么开发|不想看海", q):
            return False
    return True


def is_viral_unlisted_query(query: str) -> bool:
    """小众网红 / 废弃矿坑等非正规点名线索。"""
    q = (query or "").strip()
    return bool(q and _VIRAL_WILD.search(q))


def kb_covers_query_spot(query: str, attractions: list[dict[str, Any]] | None) -> bool:
    """库内命中是否覆盖用户点名的那个点（名称/别名相交）。"""
    q = (query or "").strip()
    if not q or not attractions:
        return False
    # 抽取可能的专名片段
    keys: list[str] = []
    m = _VIRAL_WILD.search(q)
    if m:
        keys.append(m.group(0))
    intent = parse_travel_intent(q)
    if intent.name_query:
        keys.append(intent.name_query)
    for mm in re.finditer(r"[\u4e00-\u9fff]{2,12}", q):
        tok = mm.group(0)
        if tok in {"广东", "广西", "听说", "网上", "照片", "地方", "眼泪", "特别"}:
            continue
        if len(tok) >= 3:
            keys.append(tok)
    keys = list(dict.fromkeys(keys))
    for item in attractions:
        name = str(item.get("name") or "")
        aliases = [str(a) for a in (item.get("aliases") or [])]
        blob = name + " " + " ".join(aliases)
        for k in keys:
            if k and (k in blob or name in k):
                # 恶魔之眼 vs 丹霞山：不要因为「山」误判
                if k in {"恶魔之眼", "魔鬼之眼", "天坑蓝", "废弃矿坑"} and k not in blob:
                    continue
                if k in blob:
                    return True
    return False


def attractions_for_tags(
    tags: list[str],
    *,
    limit: int = 6,
    source: KnowledgeSource = "enriched",
    avoid_sea: bool = False,
) -> list[dict[str, Any]]:
    if not tags:
        return []
    q = "推荐 " + " ".join(tags)
    hits = search_attractions(q, limit=max(limit * 2, 8), source=source)
    tag_set = set(tags)
    out: list[dict[str, Any]] = []
    for h in hits:
        ht = {str(t) for t in (h.get("tags") or []) if t}
        if tag_set and not (ht & tag_set):
            continue
        if avoid_sea:
            blob = " ".join(
                [
                    str(h.get("name") or ""),
                    str(h.get("city") or ""),
                    str(h.get("region") or ""),
                    str(h.get("summary") or ""),
                ]
            )
            if re.search(r"海岛|海边|海滩|滨海|海鲜", blob):
                continue
        out.append(h)
        if len(out) >= limit:
            break
    return out or hits[:limit]


def region_direction_hints(hits: list[dict[str, Any]], *, max_n: int = 2) -> list[str]:
    """从命中景点压成 1～2 个区域方向文案素材。"""
    hints: list[str] = []
    seen: set[str] = set()
    for h in hits:
        city = str(h.get("city_norm") or h.get("city") or "").strip()
        name = str(h.get("name") or "").strip()
        region = str(h.get("region") or "").strip()
        bit = ""
        if city and name:
            bit = f"{city}{name}"
        elif region and name:
            bit = f"{region}{name}"
        elif name:
            bit = name
        if not bit or bit in seen:
            continue
        seen.add(bit)
        hints.append(bit)
        if len(hints) >= max_n:
            break
    return hints


def preference_fallback_reply(query: str, hints: list[str] | None = None) -> str:
    tips = hints or []
    if tips:
        dir_s = "、".join(tips[:2])
        return (
            f"懂，你想要山清水秀、少一点商业气息的地方。"
            f"可以先往{dir_s}这类方向看看（仅供参考）。"
            f"想找哪个省的？打算玩几天？"
        )
    return (
        "懂，你想换换有山有水、更原生态一点的地方。"
        "可以先往内地山川、森林公园这类方向想想（仅供参考）。"
        "想找哪个省的？打算玩几天？"
    )


def viral_fallback_reply(query: str, alt_names: list[str] | None = None) -> str:
    alt = (alt_names or [""])[0]
    if alt:
        return (
            "这类网红矿坑看着确实震撼，但多半是非正规区域，路况和安全都没保障。"
            f"既然你喜欢原生态，要不要先看看更稳妥的正规景区，比如{alt}？"
        )
    return (
        "这类地方照片很出片，但往往是废弃矿坑或非正规点，没有官方管理，存在安全风险。"
        "你要是想玩原生态，可以告诉我省份或城市，我帮你找库里更稳妥的正规景区。"
    )


def _clip80(text: str, max_chars: int = 80) -> str:
    t = (text or "").strip()
    if max_chars > 0 and len(t) > max_chars:
        return t[: max_chars - 1].rstrip() + "…"
    return t


async def generate_preference_soft_reply(
    qwen: QwenClient | None,
    query: str,
    *,
    hints: list[str],
    tags: list[str],
) -> tuple[str, list[str]]:
    """偏好模糊短答。返回 (answer, flags)。"""
    flags = ["travel_pref_soft", "skip_travel_photos"]
    fallback = preference_fallback_reply(query, hints)
    if qwen is None or not getattr(qwen, "configured", False):
        flags.append("travel_pref_fallback")
        return fallback, flags

    from app.config import get_settings
    from app.llm.qwen import QwenError

    user = (
        f"用户原话：{(query or '').strip()}\n"
        f"映射标签：{'、'.join(tags) or '（无）'}\n"
        f"可参考的区域/景点方向（仅名称）：{'、'.join(hints) or '（无，用泛山川方向）'}\n"
        "请按系统要求写 ≤80 字口语回复。"
    )
    try:
        settings = get_settings()
        content, _pin, _pout = await qwen.chat(
            system=PREF_SOFT_SYSTEM,
            user=user,
            temperature=0.55,
            max_tokens=min(120, max(64, int(settings.qwen_chat_max_tokens))),
            json_mode=False,
            model=settings.qwen_chat_model or "qwen-plus",
        )
        text = (content or "").strip()
        if not text or any(b in text for b in ("入库", "KB", "RAG", "向量")):
            flags.append("travel_pref_fallback")
            return fallback, flags
        # 轻度截断，避免长篇
        text = _clip80(text, 100)
        flags.append("travel_pref_llm")
        return text, flags
    except QwenError as e:
        logger.warning("preference soft llm failed: %s", e)
        flags.append("travel_pref_fallback")
        return fallback, flags
    except Exception as e:
        logger.warning("preference soft llm unexpected: %s", e)
        flags.append("travel_pref_fallback")
        return fallback, flags


async def generate_viral_soft_reply(
    qwen: QwenClient | None,
    query: str,
    *,
    alt_names: list[str],
) -> tuple[str, list[str]]:
    """网红未收录：认可+风险+柔转库内名。本轮无图。"""
    flags = ["travel_viral_soft", "skip_travel_photos"]
    fallback = viral_fallback_reply(query, alt_names)
    if qwen is None or not getattr(qwen, "configured", False):
        flags.append("travel_viral_fallback")
        return fallback, flags

    from app.config import get_settings
    from app.llm.qwen import QwenError

    user = (
        f"用户原话：{(query or '').strip()}\n"
        f"库内可提的正规替代（仅名称，勿编造其票价开放时间）："
        f"{'、'.join(alt_names) or '（暂无，请邀请用户补省份/城市）'}\n"
        "请按系统要求写口语回复。"
    )
    try:
        settings = get_settings()
        content, _pin, _pout = await qwen.chat(
            system=VIRAL_SOFT_SYSTEM,
            user=user,
            temperature=0.55,
            max_tokens=min(160, max(64, int(settings.qwen_chat_max_tokens))),
            json_mode=False,
            model=settings.qwen_chat_model or "qwen-plus",
        )
        text = (content or "").strip()
        if not text or any(b in text for b in ("入库", "KB", "RAG", "向量")):
            flags.append("travel_viral_fallback")
            return fallback, flags
        # 禁把「开放/门票」细则写进未收录点解释（粗检）
        if re.search(r"(?:开放时间|00:00|门票\s*\d+)", text) and alt_names:
            if any(a and a in text for a in alt_names):
                # 允许提名字，但不允许明细；命中细则则回退
                flags.append("travel_viral_fallback")
                flags.append("travel_viral_unsafe")
                return fallback, flags
        flags.append("travel_viral_llm")
        return text, flags
    except QwenError as e:
        logger.warning("viral soft llm failed: %s", e)
        flags.append("travel_viral_fallback")
        return fallback, flags
    except Exception as e:
        logger.warning("viral soft llm unexpected: %s", e)
        flags.append("travel_viral_fallback")
        return fallback, flags
