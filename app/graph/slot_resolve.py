"""语义槽落地：LLM 只摘原样短语，代码做计算/查词典/消歧/校验。

Ingest 输出的是**用户原话里的短语**（`date_phrase` / `trip_days_phrase` /
`spot_phrase` / `geo_feature`），本模块负责：

- 校验短语确实出现在本轮原话里（防止模型把历史或臆造值抄进本轮）；
- 日期：`date_phrase` → `resolve_travel_date` 算绝对日期 + 节假日；
- 天数：`trip_days_phrase` → 整数并 clamp；
- 景点：`spot_phrase` 去评价噪音，再用已知地名表做最长匹配（消歧）；
- 抽象地理特征：`geo_feature` 归一成场景修饰词（海边/山上/草原…），
  **只留在业务域**（travel/mixed/机场周边），永远不当城市、不当非旅行对象。

解析完的短语键不落槽：只留下规范值（`date` / `trip_days` / `spot` / `geo_feature`），
避免下一轮把「下周末」这类相对说法当历史槽复用。
"""

from __future__ import annotations

import re
from typing import Any

from app.travel.query_intent import parse_trip_days

_WEEKEND_DAYS_RE = re.compile(r"周末|跨周末")
_WEEKEND_PLAY_RE = re.compile(
    r"去|玩|逛|游|行程|攻略|安排|规划|路线|怎么玩|两天|2\s*天"
)

# 短语槽：LLM 原样输出，代码解析后丢弃
PHRASE_SLOT_KEYS = ("date_phrase", "trip_days_phrase", "spot_phrase")

# 景点名后的评价/问询噪音：只剥语气与评价，不剥地名本身。
_SPOT_EVAL_NOISE_RE = re.compile(
    r"(?:值得一去吗?|值得去吗?|值得吗?|好不好玩|好玩吗?|怎么样|适合去吗|"
    r"门票多少钱|开放时间|在哪里|在哪|怎么去|有图片吗?|图片|照片|"
    r"啊|呢|呀|吗|吧)+$"
)
_SPACE_RE = re.compile(r"\s+")

# 抽象地理特征：口语说法 → 规范场景词。
# 它们是**场景修饰词**，不是城市/景点实体；用于检索加权与提示词，
# 归属仍由业务域（travel/mixed/机场周边）决定。
GEO_FEATURE_ALIASES: dict[str, str] = {
    "海边": "海边",
    "海滩": "海边",
    "海滨": "海边",
    "看海": "海边",
    "海岛": "海岛",
    "岛屿": "海岛",
    "小岛": "海岛",
    "山上": "山上",
    "山里": "山上",
    "山区": "山上",
    "爬山": "山上",
    "登山": "山上",
    "徒步": "山上",
    "草原": "草原",
    "大草原": "草原",
    "牧场": "草原",
    "古镇": "古镇",
    "古城": "古镇",
    "湖边": "湖边",
    "湖畔": "湖边",
    "雪山": "雪山",
    "冰川": "雪山",
    "沙漠": "沙漠",
    "戈壁": "沙漠",
    "森林": "森林",
    "湿地": "森林",
    "温泉": "温泉",
    "乡村": "乡村",
    "村庄": "乡村",
    "村子": "乡村",
}


def _norm(text: str) -> str:
    return _SPACE_RE.sub("", str(text or ""))


def phrase_in_raw(phrase: str, raw_message: str) -> bool:
    """短语是否真的出现在本轮原话里（去空白后包含）。"""
    p = _norm(phrase)
    return bool(p) and p in _norm(raw_message)


def canonical_geo_feature(phrase: str) -> str:
    """抽象地理特征归一；不是地理特征返回空串。长词优先（大草原 > 草原）。"""
    p = _norm(phrase)
    if not p:
        return ""
    for alias in sorted(GEO_FEATURE_ALIASES, key=len, reverse=True):
        if alias in p:
            return GEO_FEATURE_ALIASES[alias]
    return ""


def clean_spot_phrase(phrase: str) -> str:
    """去掉评价噪音与尾语气词；过短/过长返回空串。"""
    s = _norm(phrase)
    s = _SPOT_EVAL_NOISE_RE.sub("", s).strip()
    return s if 2 <= len(s) <= 20 else ""


def _canonical_spot(spot: str) -> str:
    """已知地名表最长匹配（消歧）；匹配不上保留清洗后的口语名。"""
    try:
        from app.graph.topic_gate import _known_place_names
    except Exception:  # pragma: no cover - 词表不可用时不做硬拦
        return spot
    names = [n for n in _known_place_names() if len(n) >= 2]
    hits = [n for n in names if n in spot]
    if not hits:
        return spot
    hits.sort(key=len, reverse=True)
    return hits[0]


def resolve_semantic_slots(
    slots_patch: dict[str, Any] | None,
    raw_message: str,
    *,
    base_slots: dict[str, Any] | None = None,
    today: Any = None,
) -> tuple[dict[str, Any], list[str]]:
    """把 LLM 的短语槽落地成规范槽。

    返回 ``(patch, tags)``：patch 可直接 ``apply_slots_patch`` 合并；
    不可信的短语会被丢弃并打标签（``slot_phrase_unverified`` 等）。
    """
    patch = dict(slots_patch or {})
    tags: list[str] = []

    # ---- 天数：LLM 短语优先，代码解析 + clamp ----
    days_phrase = str(patch.pop("trip_days_phrase", "") or "").strip()
    if days_phrase:
        if not phrase_in_raw(days_phrase, raw_message):
            tags.append("slot_phrase_unverified:trip_days")
        else:
            days = parse_trip_days(days_phrase)
            if days:
                patch["trip_days"] = max(1, min(int(days), 15))
                tags.append("trip_days_from_llm_phrase")

    # 「周末」排了两天行程却没写天数：按周末两天补齐
    if not patch.get("trip_days") and _WEEKEND_DAYS_RE.search(raw_message or "") and _WEEKEND_PLAY_RE.search(
        raw_message or ""
    ):
        patch["trip_days"] = 2
        tags.append("trip_days_from_weekend")

    # ---- 日期：短语 → 绝对日期（相对今天 / 节假日表） ----
    date_phrase = str(patch.pop("date_phrase", "") or "").strip()
    if date_phrase:
        if not phrase_in_raw(date_phrase, raw_message):
            tags.append("slot_phrase_unverified:date")
        else:
            try:
                from app.tools.datetime_tools import resolve_travel_date

                res = resolve_travel_date(date_phrase)
            except Exception:  # pragma: no cover - 解析器异常不阻断主流程
                res = {"ok": False}
            if res.get("ok") and res.get("date"):
                patch["date"] = str(res["date"])
                tags.append("date_from_llm_phrase")
                if res.get("holiday_name"):
                    patch["date_holiday"] = str(res["holiday_name"])
            else:
                tags.append("date_phrase_unresolved")

    # ---- 景点：去评价噪音 + 词典消歧 ----
    spot_phrase = str(patch.pop("spot_phrase", "") or "").strip()
    if spot_phrase:
        if not phrase_in_raw(spot_phrase, raw_message):
            tags.append("slot_phrase_unverified:spot")
        else:
            cleaned = clean_spot_phrase(spot_phrase)
            if cleaned and not canonical_geo_feature(cleaned):
                patch["spot"] = _canonical_spot(cleaned)
                tags.append("spot_from_llm_phrase")

    # ---- 抽象地理特征：归一并保留为场景修饰词 ----
    geo_raw = str(patch.get("geo_feature") or "").strip()
    if geo_raw:
        geo = canonical_geo_feature(geo_raw)
        if geo and phrase_in_raw(geo_raw, raw_message):
            patch["geo_feature"] = geo
            tags.append(f"geo_feature:{geo}")
        else:
            patch.pop("geo_feature", None)
            tags.append("geo_feature_unverified")

    return patch, tags
