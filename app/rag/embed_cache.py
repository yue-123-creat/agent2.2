"""Embedding 缓存：降低 RAG 查询的网络往返成本。

**为什么**：DashScope embed 单次 400–700ms，是 RAG 检索链路里最大的一块固定开销
（实测：向量检索本身只要 7ms，rerank 270–670ms）。

**缓存什么**：query 的 embedding 向量。同一句 query 在短时间内反复出现
（多轮追问、同一意图重试、agent 编排里同一 query 调多次）非常常见。

**为什么不上 rerank 缓存**：rerank 的输入是 (query, 候选集)，候选集随向量检索
结果变化；embed 的输入只有 query，命中率高得多。

两级缓存：
  1. 进程内 LRU（默认开启，零依赖，命中最快）
  2. Redis（可选，跨副本共享）
"""

from __future__ import annotations

import hashlib
import json
import logging
import threading
import time
from collections import OrderedDict
from typing import Any

from app.config import Settings, get_settings

logger = logging.getLogger(__name__)

# 进程内缓存
_lru: "OrderedDict[str, tuple[float, list[float]]]" = OrderedDict()
_lru_lock = threading.Lock()
_LRU_MAX = 512

# 统计（可观测）
_stats: dict[str, int] = {"hit": 0, "miss": 0, "redis_hit": 0, "redis_err": 0}

_redis_client: Any | None = None
_redis_checked = False
_redis_lock = threading.Lock()


def _cache_key(text: str, model: str, dims: int) -> str:
    raw = f"{model}|{dims}|{text}".encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _get_redis(settings: Settings) -> Any | None:
    global _redis_client, _redis_checked
    if _redis_checked:
        return _redis_client
    with _redis_lock:
        if _redis_checked:
            return _redis_client
        _redis_checked = True
        url = (getattr(settings, "redis_url", "") or "").strip()
        if not url:
            return None
        try:
            import redis

            client = redis.Redis.from_url(url, decode_responses=False)
            client.ping()
            _redis_client = client
        except Exception as e:
            logger.info("embed cache redis unavailable: %s", e)
            _redis_client = None
    return _redis_client


def cache_stats() -> dict[str, int]:
    with _lru_lock:
        return dict(_stats) | {"lru_size": len(_lru)}


def clear_cache() -> None:
    with _lru_lock:
        _lru.clear()
        _stats.update({"hit": 0, "miss": 0, "redis_hit": 0, "redis_err": 0})


def _lru_get(key: str, ttl: float) -> list[float] | None:
    with _lru_lock:
        item = _lru.get(key)
        if not item:
            return None
        ts, vec = item
        if ttl > 0 and time.time() - ts > ttl:
            _lru.pop(key, None)
            return None
        _lru.move_to_end(key)
        return vec


def _lru_set(key: str, vec: list[float]) -> None:
    with _lru_lock:
        _lru[key] = (time.time(), vec)
        _lru.move_to_end(key)
        while len(_lru) > _LRU_MAX:
            _lru.popitem(last=False)


def _redis_get(client: Any, key: str) -> list[float] | None:
    try:
        raw = client.get(key)
        if not raw:
            return None
        if isinstance(raw, bytes):
            raw = raw.decode("utf-8")
        data = json.loads(raw)
        vec = data.get("v")
        if isinstance(vec, list) and vec:
            return [float(x) for x in vec]
        return None
    except Exception as e:
        with _lru_lock:
            _stats["redis_err"] += 1
        logger.debug("embed cache redis get failed: %s", e)
        return None


def _redis_set(client: Any, key: str, vec: list[float], ttl: int) -> None:
    try:
        client.setex(key, max(1, int(ttl)), json.dumps({"v": vec}))
    except Exception as e:
        with _lru_lock:
            _stats["redis_err"] += 1
        logger.debug("embed cache redis set failed: %s", e)


def cached_embed_query(
    text: str,
    *,
    settings: Settings | None = None,
) -> list[float] | None:
    """命中缓存则返回向量，未命中返回 None（由调用方去实际 embed）。"""
    s = settings or get_settings()
    q = (text or "").strip()
    if not q:
        return None
    if not s.rag_embed_cache_enabled:
        return None

    model = s.qwen_embed_model or "text-embedding-v3"
    dims = int(s.qdrant_vector_size or 1024)
    key = _cache_key(q, model, dims)
    ttl = float(s.rag_embed_cache_ttl_sec or 1800)

    vec = _lru_get(key, ttl)
    if vec is not None:
        with _lru_lock:
            _stats["hit"] += 1
        return vec

    client = _get_redis(s)
    if client is not None:
        vec = _redis_get(client, f"emb:{key}")
        if vec is not None:
            _lru_set(key, vec)
            with _lru_lock:
                _stats["hit"] += 1
                _stats["redis_hit"] += 1
            return vec

    with _lru_lock:
        _stats["miss"] += 1
    return None


def store_embed_query(
    text: str,
    vec: list[float],
    *,
    settings: Settings | None = None,
) -> None:
    """实际 embed 完成后写入缓存。"""
    s = settings or get_settings()
    if not s.rag_embed_cache_enabled or not vec:
        return
    q = (text or "").strip()
    if not q:
        return
    model = s.qwen_embed_model or "text-embedding-v3"
    dims = int(s.qdrant_vector_size or 1024)
    key = _cache_key(q, model, dims)
    ttl = float(s.rag_embed_cache_ttl_sec or 1800)
    _lru_set(key, vec)
    client = _get_redis(s)
    if client is not None:
        _redis_set(client, f"emb:{key}", vec, int(ttl))
