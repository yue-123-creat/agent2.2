"""Ensure travel_rag / aviation_rag collections exist (isolated)."""

from __future__ import annotations

import logging
from typing import Any

from app.config import Settings, get_settings

logger = logging.getLogger(__name__)

TRAVEL_COLLECTION = "travel_rag"
AVIATION_COLLECTION = "aviation_rag"


_qdrant_client_cache: tuple[tuple[str, str], Any] | None = None


def get_qdrant_client(settings: Settings | None = None):
    """取 Qdrant 客户端（进程内复用）。

    构造一次实测 ~1.3s（远程集群握手），而检索路径每轮会调用多次；
    按 (url, api_key) 缓存，配置变了才重建。
    """
    global _qdrant_client_cache
    from qdrant_client import QdrantClient

    s = settings or get_settings()
    url = (s.qdrant_url or "http://127.0.0.1:6333").rstrip("/")
    key = (s.qdrant_api_key or "").strip()
    cache_key = (url, key)
    if _qdrant_client_cache is not None and _qdrant_client_cache[0] == cache_key:
        return _qdrant_client_cache[1]
    kwargs: dict[str, Any] = {"url": url}
    if key:
        kwargs["api_key"] = key
    # 本地 compose 镜像与 pip 次版本可能不一致；跳过严格兼容检查
    client = QdrantClient(**kwargs, timeout=30, check_compatibility=False)
    _qdrant_client_cache = (cache_key, client)
    return client


def ensure_collections(settings: Settings | None = None) -> dict[str, str]:
    """Create travel_rag + aviation_rag if missing. Idempotent."""
    from qdrant_client.http import models as qm

    s = settings or get_settings()
    client = get_qdrant_client(s)
    size = int(s.qdrant_vector_size or 1024)
    travel = (s.qdrant_travel_collection or TRAVEL_COLLECTION).strip() or TRAVEL_COLLECTION
    aviation = (s.qdrant_aviation_collection or AVIATION_COLLECTION).strip() or AVIATION_COLLECTION

    existing = {c.name for c in client.get_collections().collections}

    # payload index 定义（新建时全建；已存在的 collection 补建缺失的）
    payload_indexes = (
        ("chunk_id", qm.PayloadSchemaType.KEYWORD),
        ("city", qm.PayloadSchemaType.KEYWORD),
        ("spot_name", qm.PayloadSchemaType.KEYWORD),
        ("airport_code", qm.PayloadSchemaType.KEYWORD),
        ("domain", qm.PayloadSchemaType.KEYWORD),
        # topic：结构化锚定的主过滤键（airport_code + topic 双条件硬过滤）
        ("topic", qm.PayloadSchemaType.KEYWORD),
        # should 加分用（不作 must 强过滤）；KEYWORD 适合精确 tag
        ("tags", qm.PayloadSchemaType.KEYWORD),
    )

    def _ensure_indexes(name: str) -> None:
        """给已存在的 collection 补建缺失的 payload index。"""
        try:
            info = client.get_collection(name)
        except Exception as e:
            logger.debug("get_collection %s: %s", name, e)
            return
        have = set((info.payload_schema or {}).keys())
        for field, schema in payload_indexes:
            if field in have:
                continue
            try:
                client.create_payload_index(
                    collection_name=name,
                    field_name=field,
                    field_schema=schema,
                )
                logger.info("created payload index %s.%s", name, field)
            except Exception as e:
                logger.debug("payload index %s.%s: %s", name, field, e)

    def _create(name: str) -> str:
        if name in existing:
            _ensure_indexes(name)
            return "exists"
        client.create_collection(
            collection_name=name,
            vectors_config=qm.VectorParams(size=size, distance=qm.Distance.COSINE),
        )
        for field, schema in payload_indexes:
            try:
                client.create_payload_index(
                    collection_name=name,
                    field_name=field,
                    field_schema=schema,
                )
            except Exception as e:
                logger.debug("payload index %s.%s: %s", name, field, e)
        return "created"

    return {
        travel: _create(travel),
        aviation: _create(aviation),
    }
