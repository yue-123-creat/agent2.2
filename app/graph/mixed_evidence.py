"""Mixed 双路证据采集（无两侧 LLM 作文；交给 merge compose）。"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from app.aviation.realtime_gate import is_realtime_dynamic_claim
from app.aviation.service import (
    _airport_code_in_kb,
    _airport_label,
    _resolve_airport_code,
    coerce_airport_slots,
)
from app.config import get_settings
from app.tools.airport_service import infer_category
from app.tools.broker import default_broker
from app.travel.parallel_retriever import parallel_retrieve_travel
from app.travel.retrieval_filter import build_retrieval_filter, constraint_annotation

logger = logging.getLogger(__name__)


def _travel_spot_card(item: dict[str, Any]) -> dict[str, Any]:
    visit = item.get("visit") if isinstance(item.get("visit"), dict) else {}
    return {
        "name": str(item.get("name") or "").strip(),
        "city": str(item.get("city_norm") or item.get("city") or "").strip(),
        "intro": str(
            item.get("opening")
            or item.get("one_liner")
            or (visit.get("tip") if isinstance(visit, dict) else "")
            or ""
        ).strip()[:160],
        "ticket": str(item.get("ticket") or visit.get("ticket") or "").strip()[:80],
        "should_hit": list(item.get("_should_hit") or []),
        "should_miss": list(item.get("_should_miss") or []),
        "rag_snip": str(item.get("_rag_snippet") or "").strip()[:120],
    }


async def collect_travel_bucket(
    query: str,
    *,
    slots: dict[str, Any] | None = None,
    limit: int = 5,
) -> tuple[list[dict[str, Any]], list[str], dict[str, Any]]:
    flags: list[str] = []
    retr_filter, filter_flags = build_retrieval_filter(
        query,
        slots=slots,
        intent_city=str((slots or {}).get("destination") or (slots or {}).get("city") or ""),
        intent_spot=str((slots or {}).get("spot") or ""),
    )
    flags.extend(filter_flags)
    src = str(get_settings().travel_knowledge_source or "enriched")
    if src not in {"legacy", "enriched"}:
        src = "enriched"
    pret = await parallel_retrieve_travel(
        query,
        retr_filter,
        limit=limit,
        source=src,  # type: ignore[arg-type]
    )
    flags.extend(list(pret.flags or []))
    spots = [_travel_spot_card(a) for a in (pret.attractions or [])[:limit] if a]
    constraints = [
        constraint_annotation(a, retr_filter) for a in (pret.attractions or [])[:3]
    ]
    meta = {
        "must": {
            "city": retr_filter.city,
            "spot": retr_filter.spot,
        },
        "should": list(retr_filter.should_tags or []),
        "constraints": constraints,
    }
    if spots:
        flags.append("mixed_travel_evidence_ok")
    else:
        flags.append("mixed_travel_evidence_empty")
    return spots, flags, meta


def collect_aviation_bucket_sync(
    query: str,
    *,
    slots: dict[str, Any] | None = None,
    history: list[dict[str, str]] | None = None,
) -> tuple[list[dict[str, Any]], list[str], dict[str, Any]]:
    """同步采集航空硬事实；realtime 只打标不作文。"""
    flags: list[str] = []
    facts: list[dict[str, Any]] = []
    meta: dict[str, Any] = {}
    slots_c = coerce_airport_slots(slots)

    if is_realtime_dynamic_claim(query):
        flags.append("mixed_aviation_realtime_claim")
        meta["mode"] = "deny_realtime"
        return facts, flags, meta

    code, src = _resolve_airport_code(query, slots_c, history)
    meta["airport_resolve"] = {"code": code, "source": src}
    if not code:
        flags.append("mixed_aviation_airport_unresolved")
        meta["mode"] = "unresolved"
        return facts, flags, meta

    if not _airport_code_in_kb(code):
        flags.append("mixed_aviation_kb_miss")
        meta["mode"] = "kb_miss"
        meta["airport_code"] = code
        meta["airport_label"] = _airport_label(code, slots_c)
        return facts, flags, meta

    category = infer_category(query) or "navigation"
    try:
        hit = default_broker().call(
            "search_airport_service",
            {"airport_code": code, "category": category, "query": query},
        )
    except Exception as e:
        logger.info("mixed aviation search failed: %s", e)
        flags.append("mixed_aviation_search_fail")
        meta["mode"] = "search_fail"
        return facts, flags, meta

    meta["mode"] = "facts"
    meta["airport_code"] = code
    meta["airport_label"] = _airport_label(code, slots_c)
    meta["category"] = category
    if hit.get("ok"):
        flags.append("mixed_aviation_evidence_ok")
        if hit.get("db_precise_hit") or hit.get("short_circuit"):
            flags.append("mixed_aviation_db_hit")
        md = str(hit.get("markdown") or "").strip()
        names = [
            str(x).strip()
            for x in (hit.get("matched_service_names") or [])[:6]
            if str(x).strip()
        ]
        facts.append(
            {
                "airport_code": code,
                "category": category,
                "markdown": md[:1200],
                "service_names": names,
            }
        )
    else:
        flags.append("mixed_aviation_evidence_empty")
        meta["error"] = str(hit.get("error") or "")
    return facts, flags, meta


async def collect_mixed_evidence_pool(
    query: str,
    *,
    slots: dict[str, Any] | None = None,
    history: list[dict[str, str]] | None = None,
) -> tuple[dict[str, Any], list[str]]:
    """并行采集 travel∥aviation 证据桶。"""
    flags: list[str] = ["mixed_evidence_parallel"]

    travel_task = asyncio.create_task(
        collect_travel_bucket(query, slots=slots, limit=5)
    )
    av_task = asyncio.to_thread(
        collect_aviation_bucket_sync, query, slots=slots, history=history
    )
    (spots, tflags, tmeta), (facts, aflags, ameta) = await asyncio.gather(
        travel_task, av_task
    )
    flags.extend(tflags)
    flags.extend(aflags)

    coverage = {
        "travel_ok": bool(spots),
        "aviation_ok": bool(facts)
        or str(ameta.get("mode") or "") in {"deny_realtime", "kb_miss"},
        "aviation_mode": str(ameta.get("mode") or ""),
    }
    pool: dict[str, Any] = {
        "travel_spots": spots,
        "aviation_facts": facts,
        "notes": [],
        "must": {
            **(tmeta.get("must") or {}),
            "airport_code": ameta.get("airport_code") or "",
        },
        "should": list(tmeta.get("should") or []),
        "travel_meta": tmeta,
        "aviation_meta": ameta,
        "coverage": coverage,
    }
    if str(ameta.get("mode") or "") == "deny_realtime":
        pool["notes"].append(
            "用户问的是实时航班/动态；航空侧只能说明无法提供实时动态，引导航显/官方渠道，勿编造时刻。"
        )
    if str(ameta.get("mode") or "") == "kb_miss":
        pool["notes"].append(
            f"机场 {ameta.get('airport_label') or ameta.get('airport_code')} 细则未入库："
            "航空侧给稳妥一般建议+可执行下一步，勿编造门号柜台；游玩侧仍可答。"
        )
    if tmeta.get("constraints"):
        pool["notes"].append("旅游约束见 travel_meta.constraints；should_miss 不得说成已满足。")
    return pool, flags
