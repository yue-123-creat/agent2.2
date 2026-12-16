"""P2 RAG: Qdrant travel_rag / aviation_rag with chunk_id anchors + rerank."""

# 避免 import app.rag 时强依赖 pydantic/httpx（单测可直接 import 子模块）
__all__ = [
    "RagHit",
    "RagSearchResult",
    "TextChunk",
    "build_chunks_for_spot",
    "search_travel_rag",
    "search_aviation_rag",
    "upsert_travel_chunks",
    "mean_reciprocal_rank",
    "mean_ndcg_at_k",
    "p95_latency_ms",
]


def __getattr__(name: str):
    if name in {"RagHit", "RagSearchResult", "search_travel_rag", "search_aviation_rag"}:
        from app.rag import search as m

        return getattr(m, name)
    if name in {"TextChunk", "build_chunks_for_spot"}:
        from app.rag import chunking as m

        return getattr(m, name)
    if name == "upsert_travel_chunks":
        from app.rag.upsert import upsert_travel_chunks

        return upsert_travel_chunks
    if name in {"mean_reciprocal_rank", "mean_ndcg_at_k", "p95_latency_ms"}:
        from app.rag import metrics as m

        return getattr(m, name)
    raise AttributeError(name)
