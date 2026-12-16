"""旅游并行检索：SQL ∥ Qdrant（city must），should 仅排序加分。"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from typing import Any

from app.config import Settings, get_settings
from app.travel.knowledge import KnowledgeSource, search_attractions
from app.travel.retrieval_filter import (
    RetrievalFilter,
    apply_should_rescore,
    should_rerank_instruction,
)

logger = logging.getLogger(__name__)


@dataclass
class ParallelRetrResult:
    attractions: list[dict[str, Any]] = field(default_factory=list)
    rag_hits: list[dict[str, Any]] = field(default_factory=list)
    flags: list[str] = field(default_factory=list)
    filter: RetrievalFilter | None = None


def _miss_factors(settings: Settings) -> dict[int, float]:
    return {
        0: 1.0,
        1: float(settings.travel_should_miss_factor_1),
        2: float(settings.travel_should_miss_factor_2),
        3: float(settings.travel_should_miss_factor_3),
    }


def _sql_search(
    query: str,
    *,
    limit: int,
    source: KnowledgeSource,
) -> list[dict[str, Any]]:
    return list(search_attractions(query, limit=limit, source=source) or [])


def _rag_search(
    query: str,
    rf: RetrievalFilter,
    *,
    settings: Settings,
    guide_chunk_ids: list[str] | None = None,
) -> tuple[list[dict[str, Any]], list[str]]:
    from app.rag.search import search_travel_rag

    flags: list[str] = []
    city = rf.city_norm or rf.city
    spot = rf.spot_norm or rf.spot or ""
    if city:
        flags.append("travel_retr_rag_city_filter")
    if spot:
        flags.append("travel_retr_rag_spot_filter")

    if not (city or spot or (guide_chunk_ids or [])):
        flags.append("travel_retr_rag_empty")
        return [], flags

    ids = [str(x) for x in (guide_chunk_ids or []) if str(x).strip()]
    res = search_travel_rag(
        query,
        guide_chunk_ids=ids or None,
        city=city,
        spot_name=str(spot or ""),
        settings=settings,
    )
    hits = list(res.hits or [])
    if not hits:
        flags.append("travel_retr_rag_empty")
        return [], flags

    flags.append("travel_retr_rag_ok")
    if res.rerank_backend and res.rerank_backend not in {"none", "identity", "skipped"}:
        flags.append("travel_should_prompt_rerank")

    cards: list[dict[str, Any]] = []
    for h in hits:
        payload = dict(h.payload or {})
        tags = payload.get("tags") if isinstance(payload.get("tags"), list) else []
        cards.append(
            {
                "name": h.spot_name or payload.get("spot_name") or "",
                "city": h.city or payload.get("city") or city,
                "city_norm": h.city or city,
                "summary": (h.text or "")[:240],
                "intro": (h.text or "")[:240],
                "tags": list(tags),
                "is_free": bool(payload.get("is_free")),
                "guide_chunk_ids": [h.chunk_id] if h.chunk_id else [],
                "score": float(h.score or 0) * 100.0 + 1.0,
                "_rag_score": float(h.score or 0),
                "_from_rag": True,
                "_chunk_id": h.chunk_id,
                "_chunk_text": h.text,
            }
        )
    return cards, flags


def _merge_attractions(
    sql_hits: list[dict[str, Any]],
    rag_cards: list[dict[str, Any]],
    *,
    limit: int,
) -> list[dict[str, Any]]:
    by_name: dict[str, dict[str, Any]] = {}
    order: list[str] = []

    def _key(name: str) -> str:
        return str(name or "").strip()

    for a in sql_hits:
        k = _key(str(a.get("name") or ""))
        if not k:
            continue
        if k not in by_name:
            by_name[k] = dict(a)
            order.append(k)
        ids = list(by_name[k].get("guide_chunk_ids") or [])
        for cid in a.get("guide_chunk_ids") or []:
            if cid and cid not in ids:
                ids.append(cid)
        by_name[k]["guide_chunk_ids"] = ids

    for r in rag_cards:
        k = _key(str(r.get("name") or ""))
        if not k:
            k = f"__rag_{r.get('_chunk_id') or len(order)}"
        if k in by_name:
            cur = by_name[k]
            ids = list(cur.get("guide_chunk_ids") or [])
            cid = r.get("_chunk_id")
            if cid and cid not in ids:
                ids.append(cid)
            cur["guide_chunk_ids"] = ids
            if float(r.get("score") or 0) > float(cur.get("score") or 0):
                cur["score"] = r.get("score")
            snip = str(r.get("_chunk_text") or r.get("summary") or "")[:200]
            prev = str(cur.get("_rag_snippet") or "")
            cur["_rag_snippet"] = (prev + "\n" + snip).strip()[:600]
            if r.get("tags"):
                merged_tags = list(cur.get("tags") or [])
                for t in r["tags"]:
                    if t not in merged_tags:
                        merged_tags.append(t)
                cur["tags"] = merged_tags
            if r.get("is_free"):
                cur["is_free"] = True
        else:
            by_name[k] = dict(r)
            order.append(k)

    return [by_name[k] for k in order if k in by_name][: max(1, limit)]


async def parallel_retrieve_travel(
    query: str,
    rf: RetrievalFilter,
    *,
    limit: int = 8,
    source: KnowledgeSource = "enriched",
    settings: Settings | None = None,
    guide_chunk_ids: list[str] | None = None,
) -> ParallelRetrResult:
    s = settings or get_settings()
    flags: list[str] = []
    out = ParallelRetrResult(filter=rf, flags=flags)

    if not s.travel_retr_parallel_enabled:
        hits = await asyncio.to_thread(_sql_search, query, limit=limit, source=source)
        scored, sflags = apply_should_rescore(
            hits,
            rf,
            miss_factors=_miss_factors(s),
            hit_bonus_per_tag=float(s.travel_should_hit_bonus_per_tag),
            hit_bonus_cap=float(s.travel_should_hit_bonus_cap),
        )
        out.attractions = scored
        out.flags.extend(sflags)
        return out

    flags.append("travel_retr_parallel")
    total_ms = max(100, int(s.travel_retr_total_timeout_ms))
    sql_ms = max(50, int(s.travel_retr_sql_timeout_ms))
    rag_ms = max(50, int(s.travel_retr_rag_timeout_ms))

    async def _sql_task() -> tuple[str, list[dict[str, Any]], list[str]]:
        try:
            hits = await asyncio.wait_for(
                asyncio.to_thread(
                    _sql_search, query, limit=max(limit, 12), source=source
                ),
                timeout=sql_ms / 1000.0,
            )
            fl = ["travel_retr_sql_ok"] if hits else ["travel_retr_sql_empty"]
            return "sql", hits, fl
        except asyncio.TimeoutError:
            return "sql", [], ["travel_retr_sql_timeout"]
        except Exception as e:
            logger.info("travel sql parallel failed: %s", e)
            return "sql", [], ["travel_retr_sql_empty"]

    async def _rag_task() -> tuple[str, list[dict[str, Any]], list[str]]:
        if not rf.must_ok and not (guide_chunk_ids or []):
            return "rag", [], ["travel_retr_rag_empty"]
        try:
            cards, fl = await asyncio.wait_for(
                asyncio.to_thread(
                    _rag_search,
                    query,
                    rf,
                    settings=s,
                    guide_chunk_ids=guide_chunk_ids,
                ),
                timeout=rag_ms / 1000.0,
            )
            return "rag", cards, fl
        except asyncio.TimeoutError:
            return "rag", [], ["travel_retr_rag_timeout"]
        except Exception as e:
            logger.info("travel rag parallel failed: %s", e)
            return "rag", [], ["travel_retr_rag_empty"]

    sql_t = asyncio.create_task(_sql_task())
    rag_t = asyncio.create_task(_rag_task())
    done, pending = await asyncio.wait(
        {sql_t, rag_t},
        timeout=total_ms / 1000.0,
        return_when=asyncio.ALL_COMPLETED,
    )
    if pending:
        flags.append("travel_retr_budget_hit")
        for t in pending:
            t.cancel()
            try:
                await t
            except asyncio.CancelledError:
                pass
            except Exception:
                pass

    sql_hits: list[dict[str, Any]] = []
    rag_cards: list[dict[str, Any]] = []
    sql_ok = False
    rag_ok = False
    for t in done:
        try:
            kind, payload, fl = t.result()
        except Exception as e:
            logger.info("travel parallel task error: %s", e)
            continue
        flags.extend(fl)
        if kind == "sql":
            sql_hits = payload
            sql_ok = "travel_retr_sql_ok" in fl
        else:
            rag_cards = payload
            rag_ok = "travel_retr_rag_ok" in fl

    if sql_t in pending:
        flags.append("travel_retr_sql_timeout")
    if rag_t in pending:
        flags.append("travel_retr_rag_timeout")

    if (sql_hits and not rag_cards) or (rag_cards and not sql_hits):
        flags.append("travel_retr_partial")
    elif sql_ok and rag_ok:
        pass

    if not guide_chunk_ids and sql_hits:
        collected: list[str] = []
        for a in sql_hits:
            for cid in a.get("guide_chunk_ids") or []:
                if cid and cid not in collected:
                    collected.append(str(cid))
        if collected:
            flags.append("travel_retr_sql_has_guide_ids")

    merged = _merge_attractions(sql_hits, rag_cards, limit=max(limit, 8))
    scored, sflags = apply_should_rescore(
        merged,
        rf,
        miss_factors=_miss_factors(s),
        hit_bonus_per_tag=float(s.travel_should_hit_bonus_per_tag),
        hit_bonus_cap=float(s.travel_should_hit_bonus_cap),
    )
    if sflags:
        flags.extend(sflags)
        flags.append("travel_should_score_rerank")

    instr = should_rerank_instruction(rf)
    if instr and scored:
        scored[0] = dict(scored[0])
        scored[0]["_should_instruction"] = instr
        if "travel_should_prompt_rerank" not in flags:
            flags.append("travel_should_prompt_rerank")

    out.attractions = scored[:limit]
    out.rag_hits = rag_cards
    out.flags = list(dict.fromkeys(flags))
    return out
