"""旅游 RetrievalFilter：city must + tags should（软 AND）。"""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field
from typing import Any

from app.travel.kb_normalize import normalize_city, normalize_name
from app.travel.query_intent import TAG_VOCAB

# 口语 / 原词 → should_tags（对齐词表或专用键）
_RAW_TO_TAG: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"免费|免票|不收门票|免门票"), "免费"),
    (re.compile(r"夜游|夜景|晚上好看|夜生活"), "夜景"),
    (re.compile(r"亲子|带娃|带小孩"), "亲子游"),
    (re.compile(r"适合老人|老人友好|带老人"), "适合老人"),
    (re.compile(r"拍照|出片"), "拍照"),
    (re.compile(r"避暑|凉快"), "避暑"),
    (re.compile(r"古镇"), "古镇"),
    (re.compile(r"博物馆"), "博物馆"),
    (re.compile(r"登山|徒步|爬山"), "登山徒步"),
    (re.compile(r"自然风光|山水|有山有水"), "自然风光"),
]

_TYPE_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"美食|小吃|餐厅|吃的"), "美食"),
    (re.compile(r"酒店|住宿|住哪"), "住宿"),
    (re.compile(r"景点|景区|好玩|游玩|一日游|攻略"), "景点"),
]

_FREE_BODY_RE = re.compile(r"免费|免票|不收门票|免门票|免费开放")

# 抽象地理特征（slot_resolve 已归一）→ 库内 should 标签。
# 它只是场景修饰词：命不中标签也不淘汰候选，只做加分/降权。
_GEO_FEATURE_TO_TAG: dict[str, list[str]] = {
    "海边": ["自然风光"],
    "海岛": ["自然风光"],
    "山上": ["登山徒步", "自然风光"],
    "草原": ["自然风光"],
    "古镇": ["古镇"],
    "湖边": ["自然风光"],
    "雪山": ["自然风光"],
    "沙漠": ["自然风光"],
    "森林": ["自然风光"],
    "温泉": ["自然风光"],
    "乡村": ["自然风光"],
}


def geo_feature_tags(geo: str) -> list[str]:
    """抽象地理特征 → should 标签（保持 TAG_VOCAB 内，去重保序）。"""
    g = str(geo or "").strip()
    if not g:
        return []
    out: list[str] = []
    for t in _GEO_FEATURE_TO_TAG.get(g, []):
        if t in TAG_VOCAB and t not in out:
            out.append(t)
    return out


@dataclass
class RetrievalFilter:
    version: int = 1
    city: str = ""
    city_norm: str = ""
    spot: str | None = None
    spot_norm: str | None = None
    type: str | None = None
    should_tags: list[str] = field(default_factory=list)
    should_raw: list[str] = field(default_factory=list)
    must_ok: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _uniq(xs: list[str]) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for x in xs:
        t = str(x or "").strip()
        if not t or t in seen:
            continue
        seen.add(t)
        out.append(t)
    return out


def extract_should_from_query(query: str) -> tuple[list[str], list[str], bool]:
    """返回 (should_tags, should_raw, mapped_free)。"""
    q = query or ""
    tags: list[str] = []
    raws: list[str] = []
    mapped_free = False
    for pat, tag in _RAW_TO_TAG:
        m = pat.search(q)
        if not m:
            continue
        raws.append(m.group(0))
        if tag not in tags:
            tags.append(tag)
        if tag == "免费":
            mapped_free = True
    # 直接命中词表
    for t in TAG_VOCAB:
        if t and t in q and t not in tags:
            tags.append(t)
            raws.append(t)
    return _uniq(tags), _uniq(raws), mapped_free


def extract_type_from_query(query: str) -> str | None:
    q = query or ""
    for pat, typ in _TYPE_PATTERNS:
        if pat.search(q):
            return typ
    return None


def build_retrieval_filter(
    query: str,
    *,
    slots: dict[str, Any] | None = None,
    intent_city: str = "",
    intent_spot: str = "",
) -> tuple[RetrievalFilter, list[str]]:
    """从 slots / intent / 问句构建 Filter，并返回 travel_filter_* flags。"""
    s = dict(slots or {})
    flags: list[str] = ["travel_filter_built"]

    city = (
        str(s.get("city") or "").strip()
        or str(s.get("destination") or "").strip()
        or str(intent_city or "").strip()
    )
    city_norm = normalize_city(city) or city
    spot = (
        str(s.get("spot") or "").strip()
        or str(s.get("attraction") or "").strip()
        or str(intent_spot or "").strip()
        or None
    )
    if spot == "":
        spot = None
    spot_norm = normalize_name(spot) if spot else None

    should_tags, should_raw, mapped_free = extract_should_from_query(query)
    # 抽象地理特征（海边/山上/草原…）：当检索修饰词，只加分不淘汰。
    geo = str(s.get("geo_feature") or "").strip()
    if geo:
        for t in geo_feature_tags(geo):
            if t not in should_tags:
                should_tags.append(t)
        if geo not in should_raw:
            should_raw.append(geo)
    # slots 里若已有 tags
    prior_tags = s.get("should_tags") or s.get("tags")
    if isinstance(prior_tags, (list, tuple)):
        for t in prior_tags:
            ts = str(t or "").strip()
            if ts and ts not in should_tags:
                should_tags.append(ts)

    typ = extract_type_from_query(query)
    task = str(s.get("task_type") or "").strip()
    if not typ and task in {"travel_spot", "travel_guide"}:
        typ = "景点"

    must_ok = bool(city_norm or spot_norm)
    rf = RetrievalFilter(
        city=city,
        city_norm=city_norm or "",
        spot=spot,
        spot_norm=spot_norm,
        type=typ,
        should_tags=should_tags,
        should_raw=should_raw,
        must_ok=must_ok,
    )

    if rf.city_norm:
        flags.append("travel_filter_must_city")
    if rf.spot_norm:
        flags.append("travel_filter_must_spot")
    if not rf.must_ok:
        flags.append("travel_filter_must_missing")
    if rf.should_tags:
        flags.append("travel_filter_should_tags")
    if geo:
        flags.append(f"travel_filter_geo_feature:{geo}")
    if mapped_free:
        flags.append("travel_filter_should_mapped_free")
    if rf.type:
        flags.append("travel_filter_type_should")
    return rf, flags


def candidate_tag_set(item: dict[str, Any]) -> set[str]:
    tags = {str(t).strip() for t in (item.get("tags") or []) if str(t).strip()}
    if item.get("is_free") is True:
        tags.add("免费")
    return tags


def tag_hits_for_item(
    item: dict[str, Any],
    should_tags: list[str],
    *,
    body_text: str = "",
) -> tuple[list[str], list[str]]:
    """返回 (should_hit, should_miss)。免费可用正文弱命中。"""
    if not should_tags:
        return [], []
    have = candidate_tag_set(item)
    body = body_text or str(item.get("summary") or item.get("intro") or "") or ""
    content = item.get("content") if isinstance(item.get("content"), dict) else {}
    if isinstance(content, dict):
        body = body + " " + str(content.get("intro") or "") + " " + str(content.get("tips") or "")
    hit: list[str] = []
    miss: list[str] = []
    for t in should_tags:
        ok = t in have
        if not ok and t == "免费" and _FREE_BODY_RE.search(body):
            ok = True
        if not ok and t and t in body:
            ok = True
        (hit if ok else miss).append(t)
    return hit, miss


def miss_factor(miss_n: int, *, factors: dict[int, float] | None = None) -> float:
    f = factors or {0: 1.0, 1: 0.85, 2: 0.70, 3: 0.60}
    if miss_n <= 0:
        return float(f.get(0, 1.0))
    if miss_n == 1:
        return float(f.get(1, 0.85))
    if miss_n == 2:
        return float(f.get(2, 0.70))
    return float(f.get(3, 0.60))


def apply_should_rescore(
    items: list[dict[str, Any]],
    rf: RetrievalFilter,
    *,
    miss_factors: dict[int, float] | None = None,
    hit_bonus_per_tag: float = 0.10,
    hit_bonus_cap: float = 0.30,
    score_key: str = "score",
) -> tuple[list[dict[str, Any]], list[str]]:
    """
    渐进降权 + 每命中加分；排序：score_final desc, hit_n desc。
    就地写入 _should_hit / _should_miss / _hit_n / score_final。
    """
    flags: list[str] = []
    should = list(rf.should_tags or [])
    should_n = len(should)
    if not items:
        return items, flags

    rescored: list[dict[str, Any]] = []
    any_full = False
    all_miss = True
    for it in items:
        row = dict(it)
        base = float(row.get(score_key) or row.get("_rag_score") or 1.0)
        if base <= 0:
            base = 1.0
        if should_n == 0:
            row["_should_hit"] = []
            row["_should_miss"] = []
            row["_hit_n"] = 0
            row["score_final"] = base
            rescored.append(row)
            continue
        hit, miss = tag_hits_for_item(row, should)
        hit_n = len(hit)
        miss_n = len(miss)
        factor = miss_factor(miss_n, factors=miss_factors)
        bonus = min(hit_bonus_cap, hit_bonus_per_tag * hit_n)
        final = base * factor * (1.0 + bonus)
        row["_should_hit"] = hit
        row["_should_miss"] = miss
        row["_hit_n"] = hit_n
        row["score_final"] = final
        if hit_n == should_n:
            any_full = True
        if hit_n > 0:
            all_miss = False
        rescored.append(row)

    if should_n > 0:
        flags.append("travel_should_rescore")
        if any_full:
            flags.append("travel_should_all_hit")
        if all_miss:
            flags.append("travel_should_all_miss")

    rescored.sort(
        key=lambda x: (float(x.get("score_final") or 0), int(x.get("_hit_n") or 0)),
        reverse=True,
    )
    return rescored, flags


def constraint_annotation(item: dict[str, Any], rf: RetrievalFilter) -> dict[str, Any]:
    hit = list(item.get("_should_hit") or [])
    miss = list(item.get("_should_miss") or [])
    if not hit and not miss and rf.should_tags:
        hit, miss = tag_hits_for_item(item, rf.should_tags)
    city_ok = True
    if rf.city_norm:
        c = str(item.get("city_norm") or item.get("city") or "")
        city_ok = rf.city_norm in c or c in rf.city_norm or c == rf.city
    return {
        "name": str(item.get("name") or item.get("spot_name") or "")[:40],
        "must": {"city": rf.city or rf.city_norm, "ok": city_ok},
        "should_hit": hit,
        "should_miss": miss,
    }


def should_rerank_instruction(rf: RetrievalFilter) -> str:
    """写入 LLM rerank / 主答的偏好说明。"""
    parts: list[str] = []
    if rf.city_norm:
        parts.append(
            f"硬约束：结果必须与城市「{rf.city or rf.city_norm}」一致；不符则靠后或忽略。"
        )
    if rf.spot_norm:
        parts.append(f"若候选与景点「{rf.spot}」无关则靠后。")
    if rf.should_tags:
        tags = "、".join(rf.should_tags)
        parts.append(
            f"软偏好标签（加分项，非淘汰）：尽量满足「{tags}」；"
            "命中越多越好；未全部命中不要直接丢弃；"
            "缺个别标签但语义很贴题可保留并排稍后。"
        )
    geo = next(
        (r for r in rf.should_raw if r in _GEO_FEATURE_TO_TAG),
        "",
    )
    if geo:
        parts.append(f"场景修饰：「{geo}」是地理场景词，用于筛选同类氛围的目的地，不是城市或景点名。")
    return "".join(parts)
