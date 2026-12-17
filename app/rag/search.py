"""Qdrant secondary retrieval：粗召回候选池 + 默认 rerank 精排。"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from typing import Any, Literal

from app.config import Settings, get_settings
from app.rag.collections import AVIATION_COLLECTION, TRAVEL_COLLECTION, get_qdrant_client
from app.rag.embed import EmbedError, embed_query

logger = logging.getLogger(__name__)

DegradeMode = Literal["anchored", "metadata", "empty", "error", "general"]

# 允许回退到全国通用规则（airport_code=GEN）的分类。
#
# 只放 policy / emergency：这两类是全国统一的安检规定与异常处置流程。
# navigation / facility / lounge / transport / checkin 全是本场专属
# （楼层、门号、柜台、营业时间、截载时间），借用别的机场或通用说法
# 只会误导用户。
GENERAL_RULE_TOPICS: tuple[str, ...] = ("policy", "emergency")
GENERAL_AIRPORT_CODE = "GEN"


@dataclass
class RagHit:
    chunk_id: str
    score: float
    text: str = ""
    city: str = ""
    spot_name: str = ""
    airport_code: str = ""
    payload: dict[str, Any] = field(default_factory=dict)


@dataclass
class RagSearchResult:
    hits: list[RagHit]
    mode: DegradeMode
    collection: str
    message: str = ""
    # agent2.2：rerank 可观测字段
    candidate_n: int = 0
    rerank_backend: str = ""
    rerank_latency_ms: float = 0.0
    search_latency_ms: float = 0.0
    # GEN 通用规则回退：命中的是全国通用规定，不是本机场官方口径
    general_rule: bool = False
    general_topic: str = ""


def _payload_text(payload: dict[str, Any]) -> str:
    for key in ("text", "content", "body", "chunk_text"):
        v = payload.get(key)
        if isinstance(v, str) and v.strip():
            return v.strip()
    return ""


def _payload_note(payload: dict[str, Any]) -> str:
    for key in ("note", "annotation", "备注", "注释", "operator_note", "tips_note"):
        v = payload.get(key)
        if isinstance(v, str) and v.strip():
            return v.strip()
    return ""


def _hit_from_point(point: Any) -> RagHit:
    payload = dict(getattr(point, "payload", None) or {})
    # 保证 note 键统一，便于下游融合
    note = _payload_note(payload)
    if note and "note" not in payload:
        payload["note"] = note
    return RagHit(
        chunk_id=str(payload.get("chunk_id") or ""),
        score=float(getattr(point, "score", 0.0) or 0.0),
        text=_payload_text(payload),
        city=str(payload.get("city") or ""),
        spot_name=str(payload.get("spot_name") or ""),
        airport_code=str(payload.get("airport_code") or ""),
        payload=payload,
    )


def _anchored_filter(chunk_ids: list[str]):
    """旧的锚定方式：按 chunk_id 列表 MatchAny。

    保留用于**精确指定块**的场景（如答案已知指向某几块）。
    常规锚定请用 `_topic_filter`（见下）。
    """
    from qdrant_client.http import models as qm

    ids = [str(x).strip() for x in chunk_ids if str(x).strip()]
    if not ids:
        return None
    return qm.Filter(
        must=[
            qm.FieldCondition(
                key="chunk_id",
                match=qm.MatchAny(any=ids),
            )
        ]
    )


def _topics_from_chunk_ids(chunk_ids: list[str]) -> list[str]:
    """从块编号反推服务分类集合。

    新编号 `chunk_{CODE}_{topic}_{nn}` 可直接解析出 topic；
    旧编号 `chunk_{slug}_{nn}_{topic}` 从尾部取。
    """
    from app.rag.aviation_chunk_id import parse_aviation_chunk_id

    topics: list[str] = []
    for cid in chunk_ids or []:
        raw = str(cid or "").strip()
        if not raw:
            continue
        parsed = parse_aviation_chunk_id(raw)
        topic = str(parsed["topic"]) if parsed else ""
        if not topic:
            # 旧格式：chunk_{slug}_{nn}_{topic}
            parts = raw.split("_")
            if len(parts) >= 4:
                topic = parts[-1]
        if topic and topic not in topics:
            topics.append(topic)
    return topics


def _topic_filter(*, airport_code: str, topics: list[str]):
    """按 `airport_code` + `topic` 硬过滤（结构化锚定）。

    相比 chunk_id MatchAny 的优势：
      - 两个短值条件，命中的是 payload 索引（keyword）而非字符串列表
      - 候选集天然收窄到「该机场该分类的全部块」，语义排序更准
      - 请求体小，不随块数增长
    """
    from qdrant_client.http import models as qm

    must: list[Any] = []
    code = airport_code.strip().upper()
    if code:
        must.append(
            qm.FieldCondition(key="airport_code", match=qm.MatchValue(value=code))
        )
    tops = [t for t in (topics or []) if t]
    if len(tops) == 1:
        must.append(qm.FieldCondition(key="topic", match=qm.MatchValue(value=tops[0])))
    elif tops:
        must.append(qm.FieldCondition(key="topic", match=qm.MatchAny(any=tops)))
    if not must:
        return None
    return qm.Filter(must=must)


def _metadata_filter(*, city: str = "", spot_name: str = "", airport_code: str = ""):
    from qdrant_client.http import models as qm

    must: list[Any] = []
    if spot_name.strip():
        must.append(
            qm.FieldCondition(key="spot_name", match=qm.MatchValue(value=spot_name.strip()))
        )
    if city.strip():
        must.append(qm.FieldCondition(key="city", match=qm.MatchValue(value=city.strip())))
    if airport_code.strip():
        must.append(
            qm.FieldCondition(
                key="airport_code",
                match=qm.MatchValue(value=airport_code.strip().upper()),
            )
        )
    if not must:
        return None
    return qm.Filter(must=must)


def _candidate_pool_size(settings: Settings, *, final_k: int) -> int:
    """粗召回池：默认约 20；至少盖住 final_k。"""
    pool = max(
        int(settings.rag_vector_top_k or 20),
        int(settings.rag_bm25_top_k or 20),
        int(settings.rag_rerank_top_n or 15),
        int(final_k),
    )
    return max(final_k, pool)


def _final_keep(settings: Settings, *, mode: DegradeMode) -> int:
    if settings.rag_rerank_enabled:
        return max(1, int(settings.rag_rerank_keep or 5))
    if mode == "anchored":
        return max(1, int(settings.rag_top_k_anchored or 3))
    return max(1, int(settings.rag_top_k_degraded or 5))


def _search_collection(
    *,
    collection: str,
    query: str,
    query_filter: Any | None,
    top_k: int,
    settings: Settings,
) -> list[RagHit]:
    vector = embed_query(query, settings=settings)
    client = get_qdrant_client(settings)
    try:
        res = client.query_points(
            collection_name=collection,
            query=vector,
            query_filter=query_filter,
            limit=top_k,
            with_payload=True,
        )
        points = list(res.points or [])
    except Exception:
        points = client.search(
            collection_name=collection,
            query_vector=vector,
            query_filter=query_filter,
            limit=top_k,
            with_payload=True,
        )
    return [_hit_from_point(p) for p in points]


def _maybe_rerank(
    query: str,
    hits: list[RagHit],
    *,
    keep: int,
    settings: Settings,
) -> tuple[list[RagHit], str, float, int]:
    """返回 (hits, backend, latency_ms, candidate_n)。"""
    candidate_n = len(hits)
    if not hits:
        return [], "none", 0.0, 0
    if not settings.rag_rerank_enabled:
        return hits[:keep], "identity", 0.0, candidate_n
    from app.rag.rerank import rerank_hits

    rr = rerank_hits(query, hits, keep=keep, settings=settings)
    return (
        rr.hits,
        rr.stats.backend,
        float(rr.stats.latency_ms),
        candidate_n,
    )


def _finish(
    *,
    query: str,
    hits: list[RagHit],
    mode: DegradeMode,
    collection: str,
    message: str,
    settings: Settings,
    search_ms: float,
) -> RagSearchResult:
    keep = _final_keep(settings, mode=mode)
    # 未开 rerank 时仍按原 top_k 语义截断
    if not settings.rag_rerank_enabled:
        if mode == "anchored":
            keep = max(1, int(settings.rag_top_k_anchored or 3))
        else:
            keep = max(1, int(settings.rag_top_k_degraded or 5))
    ranked, backend, rr_ms, cand_n = _maybe_rerank(
        query, hits, keep=keep, settings=settings
    )
    msg = message
    if backend and backend not in {"none", "identity"}:
        tag = f"rerank:{backend}"
        msg = f"{message}|{tag}" if message else tag
    return RagSearchResult(
        hits=ranked,
        mode=mode,
        collection=collection,
        message=msg,
        candidate_n=cand_n,
        rerank_backend=backend,
        rerank_latency_ms=rr_ms,
        search_latency_ms=search_ms,
    )


def search_travel_rag(
    query: str,
    *,
    guide_chunk_ids: list[str] | None = None,
    city: str = "",
    spot_name: str = "",
    settings: Settings | None = None,
) -> RagSearchResult:
    """Travel secondary RAG。

    粗召回候选池（默认 ~20）→ 可选 rerank → 最终 top-k。
    """
    s = settings or get_settings()
    collection = (s.qdrant_travel_collection or TRAVEL_COLLECTION).strip() or TRAVEL_COLLECTION
    ids = [str(x).strip() for x in (guide_chunk_ids or []) if str(x).strip()]
    q = (query or "").strip()
    if not q:
        return RagSearchResult(hits=[], mode="empty", collection=collection, message="empty_query")

    t0 = time.perf_counter()
    try:
        if ids:
            pool = _candidate_pool_size(
                s, final_k=max(1, int(s.rag_top_k_anchored or 3))
            )
            hits = _search_collection(
                collection=collection,
                query=q,
                query_filter=_anchored_filter(ids),
                top_k=pool,
                settings=s,
            )
            search_ms = (time.perf_counter() - t0) * 1000.0
            if hits:
                return _finish(
                    query=q,
                    hits=hits,
                    mode="anchored",
                    collection=collection,
                    message="",
                    settings=s,
                    search_ms=search_ms,
                )
            meta_f = _metadata_filter(city=city, spot_name=spot_name)
            if meta_f is not None:
                pool = _candidate_pool_size(
                    s, final_k=max(1, int(s.rag_top_k_degraded or 5))
                )
                hits = _search_collection(
                    collection=collection,
                    query=q,
                    query_filter=meta_f,
                    top_k=pool,
                    settings=s,
                )
                search_ms = (time.perf_counter() - t0) * 1000.0
                if hits:
                    return _finish(
                        query=q,
                        hits=hits,
                        mode="metadata",
                        collection=collection,
                        message="anchored_empty_fallback_metadata",
                        settings=s,
                        search_ms=search_ms,
                    )
            return RagSearchResult(
                hits=[],
                mode="empty",
                collection=collection,
                message="暂无详细游记",
                search_latency_ms=(time.perf_counter() - t0) * 1000.0,
            )

        meta_f = _metadata_filter(city=city, spot_name=spot_name)
        if meta_f is None:
            return RagSearchResult(
                hits=[],
                mode="empty",
                collection=collection,
                message="暂无详细游记",
            )
        pool = _candidate_pool_size(s, final_k=max(1, int(s.rag_top_k_degraded or 5)))
        hits = _search_collection(
            collection=collection,
            query=q,
            query_filter=meta_f,
            top_k=pool,
            settings=s,
        )
        search_ms = (time.perf_counter() - t0) * 1000.0
        if hits:
            return _finish(
                query=q,
                hits=hits,
                mode="metadata",
                collection=collection,
                message="",
                settings=s,
                search_ms=search_ms,
            )
        return RagSearchResult(
            hits=[],
            mode="empty",
            collection=collection,
            message="暂无详细游记",
            search_latency_ms=search_ms,
        )
    except EmbedError as e:
        logger.warning("travel rag embed failed: %s", e)
        return RagSearchResult(
            hits=[], mode="error", collection=collection, message=f"embed_error:{e}"
        )
    except Exception as e:
        logger.warning("travel rag search failed: %s", e)
        return RagSearchResult(
            hits=[], mode="error", collection=collection, message=f"search_error:{e}"
        )


def _airport_has_points(
    airport_code: str,
    *,
    collection: str,
    settings: Settings,
) -> bool:
    """该机场在 aviation_rag 里是否已有任何点位（判断「是否已整理知识」）。

    ⚠️ 不用 Postgres 的 `airport_kb.has_services`：实测与本场数据不一致
    （KGT/XNN 有服务行却是 false）。

    计数失败时**保守返回 True**（认为已入库）：
    宁可让已入库机场走原有安抚路径，也不要把本场口径误答成全国通用口径。
    """
    from qdrant_client.http import models as qm

    code = str(airport_code or "").strip().upper()
    if not code:
        return False
    flt = qm.Filter(
        must=[qm.FieldCondition(key="airport_code", match=qm.MatchValue(value=code))]
    )
    try:
        res = get_qdrant_client(settings).count(
            collection_name=collection, count_filter=flt, exact=True
        )
        return int(getattr(res, "count", 0) or 0) > 0
    except Exception as e:  # pragma: no cover - 网络/服务异常
        logger.warning("aviation rag count failed, assume curated: %s", e)
        return True


def _general_rule_topics(
    explicit_topics: list[str], guide_chunk_ids: list[str] | None
) -> list[str]:
    """本次问句可回退 GEN 的分类（只保留 policy / emergency）。"""
    topics = list(explicit_topics) or _topics_from_chunk_ids(guide_chunk_ids or [])
    out: list[str] = []
    for t in topics:
        key = str(t or "").strip().lower()
        if key in GENERAL_RULE_TOPICS and key not in out:
            out.append(key)
    return out


def _search_general_rules(
    query: str,
    *,
    topic: str,
    collection: str,
    settings: Settings,
) -> RagSearchResult | None:
    """查 GEN 全国通用规则（未整理知识的机场 + policy/emergency）。"""
    flt = _topic_filter(airport_code=GENERAL_AIRPORT_CODE, topics=[topic])
    if flt is None:
        return None
    pool = _candidate_pool_size(settings, final_k=max(1, int(settings.rag_top_k_degraded or 5)))
    hits = _search_collection(
        collection=collection,
        query=query,
        query_filter=flt,
        top_k=pool,
        settings=settings,
    )
    if not hits:
        return None
    res = _finish(
        query=query,
        hits=hits,
        mode="general",
        collection=collection,
        message=f"general_rule:{topic}",
        settings=settings,
        search_ms=0.0,
    )
    res.general_rule = True
    res.general_topic = topic
    return res


def search_aviation_rag(
    query: str,
    *,
    guide_chunk_ids: list[str] | None = None,
    airport_code: str = "",
    topics: list[str] | None = None,
    settings: Settings | None = None,
) -> RagSearchResult:
    """Aviation secondary RAG + GEN 通用规则回退。

    先按本机场检索；**仅当**：
      - 本机场在 aviation_rag 中零点位（未整理知识），且
      - 本次分类 ∈ {policy, emergency}，且
      - 本机场检索无命中
    才回退到 `airport_code=GEN` 的全国通用规则。

    已入库机场**绝不**回退 GEN（本场该分类为空 → 保持原降级结果）。
    """
    res = _search_aviation_rag_specific(
        query,
        guide_chunk_ids=guide_chunk_ids,
        airport_code=airport_code,
        topics=topics,
        settings=settings,
    )
    # 16日测试问题：直接以 GEN 检索（未点名机场的安检/携带问句）时，
    # 命中的就是全国通用规则，必须打 general_rule 标记，
    # 否则下层会当成「本机场无资料」再走安抚路径。
    if str(airport_code or "").strip().upper() == GENERAL_AIRPORT_CODE and res.hits:
        res.general_rule = True
        if not res.general_topic and topics:
            res.general_topic = str(topics[0]).strip().lower()
        return res
    if res.hits:
        return res

    s = settings or get_settings()
    code = str(airport_code or "").strip().upper()
    if not code or code == GENERAL_AIRPORT_CODE:
        return res
    gen_topics = _general_rule_topics(
        [str(t).strip().lower() for t in (topics or []) if str(t).strip()],
        guide_chunk_ids,
    )
    if not gen_topics:
        return res
    collection = (
        (s.qdrant_aviation_collection or AVIATION_COLLECTION).strip() or AVIATION_COLLECTION
    )
    if _airport_has_points(code, collection=collection, settings=s):
        return res
    gen = _search_general_rules(
        str(query or "").strip(),
        topic=gen_topics[0],
        collection=collection,
        settings=s,
    )
    if gen is not None and gen.hits:
        gen.general_rule = True
        gen.general_topic = gen_topics[0]
        return gen
    return res


def _search_aviation_rag_specific(
    query: str,
    *,
    guide_chunk_ids: list[str] | None = None,
    airport_code: str = "",
    topics: list[str] | None = None,
    settings: Settings | None = None,
) -> RagSearchResult:
    """Aviation secondary RAG（与 travel 同规则，metadata 用 airport_code）。

    topics: 显式指定分类（transport/checkin/...）。
      - 无锚点时（该机场 PG 没有服务行，如 KGT/XNN），
        传入 topics 可让检索退化成「airport_code + topic」硬过滤，
        候选集更小、语义排序更准。
      - 有锚点时，锚点自带的 topic 优先；显式 topics 作为补充。
    """
    s = settings or get_settings()
    collection = (s.qdrant_aviation_collection or AVIATION_COLLECTION).strip() or AVIATION_COLLECTION
    ids = [str(x).strip() for x in (guide_chunk_ids or []) if str(x).strip()]
    explicit_topics = [str(t).strip().lower() for t in (topics or []) if str(t).strip()]
    q = (query or "").strip()
    if not q:
        return RagSearchResult(hits=[], mode="empty", collection=collection, message="empty_query")

    t0 = time.perf_counter()
    try:
        if ids:
            pool = _candidate_pool_size(
                s, final_k=max(1, int(s.rag_top_k_anchored or 3))
            )
            # 结构化锚定：优先用 airport_code + topic 硬过滤（短值、命中索引）。
            # 块编号无法解析出 topic 时回退到 chunk_id MatchAny。
            topics = _topics_from_chunk_ids(ids)
            topic_f = _topic_filter(airport_code=airport_code, topics=topics)
            filter_used = "topic" if topic_f is not None else "chunk_id"
            hits = _search_collection(
                collection=collection,
                query=q,
                query_filter=(topic_f if topic_f is not None else _anchored_filter(ids)),
                top_k=pool,
                settings=s,
            )
            search_ms = (time.perf_counter() - t0) * 1000.0
            if hits:
                return _finish(
                    query=q,
                    hits=hits,
                    mode="anchored",
                    collection=collection,
                    message=f"anchored:{filter_used}",
                    settings=s,
                    search_ms=search_ms,
                )
            meta_f = _metadata_filter(airport_code=airport_code)
            if meta_f is not None:
                pool = _candidate_pool_size(
                    s, final_k=max(1, int(s.rag_top_k_degraded or 5))
                )
                hits = _search_collection(
                    collection=collection,
                    query=q,
                    query_filter=meta_f,
                    top_k=pool,
                    settings=s,
                )
                search_ms = (time.perf_counter() - t0) * 1000.0
                if hits:
                    return _finish(
                        query=q,
                        hits=hits,
                        mode="metadata",
                        collection=collection,
                        message="anchored_empty_fallback_metadata",
                        settings=s,
                        search_ms=search_ms,
                    )
            return RagSearchResult(
                hits=[],
                mode="empty",
                collection=collection,
                message="暂无详细资料",
                search_latency_ms=(time.perf_counter() - t0) * 1000.0,
            )

        # 无锚点：按 airport_code + topic 硬过滤（若有显式 topics），
        # 否则退化为仅按 airport_code 过滤。
        topic_f = (
            _topic_filter(airport_code=airport_code, topics=explicit_topics)
            if explicit_topics
            else None
        )
        meta_f = topic_f if topic_f is not None else _metadata_filter(airport_code=airport_code)
        if meta_f is None:
            return RagSearchResult(
                hits=[],
                mode="empty",
                collection=collection,
                message="暂无详细资料",
            )
        pool = _candidate_pool_size(s, final_k=max(1, int(s.rag_top_k_degraded or 5)))
        hits = _search_collection(
            collection=collection,
            query=q,
            query_filter=meta_f,
            top_k=pool,
            settings=s,
        )
        search_ms = (time.perf_counter() - t0) * 1000.0
        if hits:
            return _finish(
                query=q,
                hits=hits,
                mode="metadata",
                collection=collection,
                message=("topic_hard_filter" if topic_f is not None else ""),
                settings=s,
                search_ms=search_ms,
            )
        # topic 硬过滤后为空（该机场该分类无块）→ 退化为仅按 airport_code 过滤
        if topic_f is not None:
            meta_only = _metadata_filter(airport_code=airport_code)
            if meta_only is not None:
                hits = _search_collection(
                    collection=collection,
                    query=q,
                    query_filter=meta_only,
                    top_k=pool,
                    settings=s,
                )
                search_ms = (time.perf_counter() - t0) * 1000.0
                if hits:
                    return _finish(
                        query=q,
                        hits=hits,
                        mode="metadata",
                        collection=collection,
                        message="topic_filter_empty_fallback",
                        settings=s,
                        search_ms=search_ms,
                    )
        return RagSearchResult(
            hits=[],
            mode="empty",
            collection=collection,
            message="暂无详细资料",
            search_latency_ms=search_ms,
        )
    except EmbedError as e:
        logger.warning("aviation rag embed failed: %s", e)
        return RagSearchResult(
            hits=[], mode="error", collection=collection, message=f"embed_error:{e}"
        )
    except Exception as e:
        logger.warning("aviation rag search failed: %s", e)
        return RagSearchResult(
            hits=[], mode="error", collection=collection, message=f"search_error:{e}"
        )
