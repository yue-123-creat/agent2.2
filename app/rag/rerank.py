"""Retrieval-chain rerank: coarse recall candidate pool then fine ranking (rerank ON by default in agent2.2).

Prefers DashScope text-rerank (qwen3-rerank / gte-rerank-v2);
falls back to lightweight LLM reranking on failure. Notes/comments are fused with body text when scoring.
"""

from __future__ import annotations

import hashlib
import json
import logging
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Sequence

from app.config import Settings, get_settings
from app.rag.search import RagHit

logger = logging.getLogger(__name__)


class RerankError(RuntimeError):
    pass


# ---------------------------------------------------------------------------
# Rerank cache: same (query, candidate set) -> same ranking, skip a network round trip
# ---------------------------------------------------------------------------
_rerank_cache: dict[str, tuple[float, list[tuple[int, float]]]] = {}
_rerank_lock = threading.Lock()
_RERANK_CACHE_MAX = 256


def _rerank_cache_key(query: str, docs: Sequence[str]) -> str:
    raw = f"{query.strip()}\x00" + "\x01".join(d.strip() for d in docs)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _rerank_cache_get(key: str, ttl: float) -> list[tuple[int, float]] | None:
    with _rerank_lock:
        item = _rerank_cache.get(key)
        if not item:
            return None
        ts, order = item
        if ttl > 0 and time.time() - ts > ttl:
            _rerank_cache.pop(key, None)
            return None
        return list(order)


def _rerank_cache_set(key: str, order: list[tuple[int, float]]) -> None:
    with _rerank_lock:
        _rerank_cache[key] = (time.time(), list(order))
        while len(_rerank_cache) > _RERANK_CACHE_MAX:
            oldest = sorted(_rerank_cache.items(), key=lambda kv: kv[1][0])[
                : _RERANK_CACHE_MAX // 2
            ]
            for k, _ in oldest:
                _rerank_cache.pop(k, None)


@dataclass
class RerankStats:
    enabled: bool = False
    backend: str = "none"  # dashscope | llm | skipped | identity | cache
    candidate_n: int = 0
    keep_n: int = 0
    latency_ms: float = 0.0
    fused_note_n: int = 0
    message: str = ""


@dataclass
class RerankResult:
    hits: list[RagHit]
    stats: RerankStats = field(default_factory=RerankStats)


def hit_note(hit: RagHit) -> str:
    p = hit.payload or {}
    for key in ("note", "annotation", "备注", "注释", "operator_note", "tips_note"):
        v = p.get(key)
        if isinstance(v, str) and v.strip():
            return v.strip()
    return ""


def fuse_doc_for_rerank(hit: RagHit, *, max_chars: int = 1200) -> str:
    """正文 + 注释融合为 rerank 文档；注释承载领域知识时参与排序。"""
    body = (hit.text or "").strip()
    note = hit_note(hit)
    if note and note not in body:
        fused = f"{body}\n【注释】{note}".strip() if body else f"【注释】{note}"
    else:
        fused = body
    return fused[:max_chars]


def _dashscope_rerank_url(settings: Settings) -> str:
    explicit = (getattr(settings, "dashscope_rerank_url", None) or "").strip()
    if explicit:
        return explicit.rstrip("/")
    # 原生 text-rerank（非 compatible-mode）
    return "https://dashscope.aliyuncs.com/api/v1/services/rerank/text-rerank/text-rerank"


def dashscope_text_rerank(
    query: str,
    documents: Sequence[str],
    *,
    top_n: int,
    settings: Settings | None = None,
) -> list[tuple[int, float]]:
    """调用 DashScope text-rerank，返回 [(index, score)] 按相关性降序。"""
    s = settings or get_settings()
    key = (s.dashscope_api_key or "").strip()
    if not key:
        raise RerankError("DASHSCOPE_API_KEY missing")
    docs = [str(d or "").strip() or " " for d in documents]
    if not docs:
        return []
    model = (s.rag_rerank_model or "qwen3-rerank").strip() or "qwen3-rerank"
    url = _dashscope_rerank_url(s)
    payload: dict[str, Any] = {
        "model": model,
        "input": {"query": (query or "").strip()[:2000], "documents": docs},
        "parameters": {
            "top_n": max(1, min(int(top_n), len(docs))),
            "return_documents": False,
        },
    }
    import httpx

    with httpx.Client(timeout=20.0) as client:
        resp = client.post(
            url,
            headers={
                "Authorization": f"Bearer {key}",
                "Content-Type": "application/json",
            },
            json=payload,
        )
        data = resp.json() if resp.content else {}
    if resp.status_code >= 400:
        raise RerankError(f"rerank HTTP {resp.status_code}: {data}")
    if data.get("code") and str(data.get("code")).lower() not in {"", "success"}:
        raise RerankError(f"rerank api error: {data.get('code')} {data.get('message')}")

    results = (data.get("output") or {}).get("results")
    if results is None:
        results = data.get("results")
    if not isinstance(results, list):
        raise RerankError(f"rerank missing results: {data}")

    out: list[tuple[int, float]] = []
    for row in results:
        if not isinstance(row, dict):
            continue
        try:
            idx = int(row.get("index"))
            score = float(row.get("relevance_score") or row.get("score") or 0.0)
        except (TypeError, ValueError):
            continue
        if 0 <= idx < len(docs):
            out.append((idx, score))
    if not out:
        raise RerankError("rerank returned empty ranking")
    out.sort(key=lambda x: x[1], reverse=True)
    return out


def apply_rerank_order(
    hits: Sequence[RagHit],
    order: Sequence[tuple[int, float]],
    *,
    keep: int,
) -> list[RagHit]:
    """按 rerank 顺序重排并截断；未出现的索引追加在后。"""
    keep_n = max(1, min(int(keep), len(hits)))
    seen: set[int] = set()
    ranked: list[RagHit] = []
    for idx, score in order:
        if idx < 0 or idx >= len(hits) or idx in seen:
            continue
        seen.add(idx)
        h = hits[idx]
        h.score = float(score)
        # 标记注释融合过
        note = hit_note(h)
        if note:
            h.payload = dict(h.payload or {})
            h.payload["rerank_note_fused"] = True
        ranked.append(h)
        if len(ranked) >= keep_n:
            return ranked
    for i, h in enumerate(hits):
        if i not in seen:
            ranked.append(h)
        if len(ranked) >= keep_n:
            break
    return ranked[:keep_n]


def rerank_hits(
    query: str,
    hits: Sequence[RagHit],
    *,
    keep: int | None = None,
    settings: Settings | None = None,
) -> RerankResult:
    """
    对向量召回候选做精排。
    - 候选不足 min_candidates：跳过，原序截断
    - 优先 DashScope；失败则 LLM fallback（若开启）
    """
    s = settings or get_settings()
    keep_n = max(1, int(keep if keep is not None else s.rag_rerank_keep or 5))
    items = list(hits or [])
    stats = RerankStats(candidate_n=len(items), keep_n=keep_n)

    if not items:
        return RerankResult(hits=[], stats=stats)

    if not s.rag_rerank_enabled:
        stats.backend = "identity"
        stats.message = "rag_rerank_disabled"
        return RerankResult(hits=items[:keep_n], stats=stats)

    min_c = max(1, int(s.rag_rerank_min_candidates or 8))
    if len(items) < min_c:
        stats.backend = "skipped"
        stats.message = f"candidates<{min_c}"
        return RerankResult(hits=items[:keep_n], stats=stats)

    fused_docs = [fuse_doc_for_rerank(h) for h in items]
    stats.fused_note_n = sum(1 for h in items if hit_note(h))
    stats.enabled = True

    # Cache: identical (query, candidate set) skips a network round trip
    cache_ttl = float(getattr(s, "rag_rerank_cache_ttl_sec", 0) or 0)
    cache_key = ""
    if cache_ttl > 0:
        cache_key = _rerank_cache_key(query, fused_docs)
        cached = _rerank_cache_get(cache_key, cache_ttl)
        if cached is not None:
            ranked = apply_rerank_order(items, cached, keep=keep_n)
            stats.backend = "cache"
            stats.message = "rerank_cache_hit"
            return RerankResult(hits=ranked, stats=stats)

    t0 = time.perf_counter()

    try:
        order = dashscope_text_rerank(
            query, fused_docs, top_n=max(keep_n, len(items)), settings=s
        )
        ranked = apply_rerank_order(items, order, keep=keep_n)
        stats.backend = "dashscope"
        stats.latency_ms = (time.perf_counter() - t0) * 1000.0
        if cache_key:
            _rerank_cache_set(cache_key, order)
        return RerankResult(hits=ranked, stats=stats)
    except Exception as e:
        logger.info("dashscope rerank failed, try llm fallback: %s", e)
        stats.message = f"dashscope_fail:{e}"

    # LLM fallback（同步包装：调用方多为 sync search）
    if s.rag_llm_rerank_enabled:
        try:
            ranked = _llm_rerank_sync(query, items, keep=keep_n, settings=s)
            stats.backend = "llm"
            stats.latency_ms = (time.perf_counter() - t0) * 1000.0
            return RerankResult(hits=ranked, stats=stats)
        except Exception as e2:
            logger.info("llm rerank fallback failed: %s", e2)
            stats.message = f"{stats.message}|llm_fail:{e2}"

    stats.backend = "identity"
    stats.latency_ms = (time.perf_counter() - t0) * 1000.0
    return RerankResult(hits=items[:keep_n], stats=stats)


def _llm_rerank_sync(
    query: str,
    hits: list[RagHit],
    *,
    keep: int,
    settings: Settings,
) -> list[RagHit]:
    """用已有 llm_rerank_texts 同步跑一轮（新事件循环）。"""
    import asyncio

    from app.llm.qwen import QwenClient
    from app.rag.llm_rerank import llm_rerank_texts

    cands = [
        {
            "text": fuse_doc_for_rerank(h),
            "city": h.city,
            "spot_name": h.spot_name,
            "_hit": h,
            "_i": i,
        }
        for i, h in enumerate(hits)
    ]

    async def _run() -> list[dict[str, Any]]:
        qwen = QwenClient(settings)
        return await llm_rerank_texts(
            qwen=qwen,
            query=query,
            candidates=cands,
            keep=keep,
            settings=settings,
        )

    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = None
    if loop and loop.is_running():
        # 已在异步上下文：不可嵌套 run；抛出让上层 identity
        raise RerankError("llm_rerank_sync_inside_running_loop")

    ranked_cands = asyncio.run(_run())
    out: list[RagHit] = []
    for c in ranked_cands:
        h = c.get("_hit")
        if isinstance(h, RagHit):
            out.append(h)
    return out[:keep] if out else hits[:keep]
