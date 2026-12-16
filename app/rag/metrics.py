"""检索评测指标：MRR / nDCG / 延迟分位（agent2.2）。"""

from __future__ import annotations

import math
from typing import Iterable, Sequence


def reciprocal_rank(ranked_ids: Sequence[str], relevant_ids: Sequence[str]) -> float:
    """单查询 RR；无命中返回 0。"""
    rel = {str(x).strip() for x in relevant_ids if str(x).strip()}
    if not rel:
        return 0.0
    for i, cid in enumerate(ranked_ids):
        if str(cid).strip() in rel:
            return 1.0 / float(i + 1)
    return 0.0


def mean_reciprocal_rank(
    runs: Sequence[tuple[Sequence[str], Sequence[str]]],
) -> float:
    """runs: [(ranked_ids, relevant_ids), ...]"""
    if not runs:
        return 0.0
    return sum(reciprocal_rank(r, rel) for r, rel in runs) / float(len(runs))


def dcg_at_k(relevances: Sequence[float], k: int) -> float:
    s = 0.0
    for i, rel in enumerate(relevances[: max(0, k)]):
        s += float(rel) / math.log2(i + 2.0)
    return s


def ndcg_at_k(
    ranked_ids: Sequence[str],
    relevant_ids: Sequence[str],
    *,
    k: int = 5,
) -> float:
    """二值相关：命中=1。"""
    rel_set = {str(x).strip() for x in relevant_ids if str(x).strip()}
    if not rel_set or k <= 0:
        return 0.0
    gains = [1.0 if str(cid).strip() in rel_set else 0.0 for cid in ranked_ids[:k]]
    ideal_hits = min(len(rel_set), k)
    ideal = [1.0] * ideal_hits + [0.0] * max(0, k - ideal_hits)
    idcg = dcg_at_k(ideal, k)
    if idcg <= 0:
        return 0.0
    return dcg_at_k(gains, k) / idcg


def mean_ndcg_at_k(
    runs: Sequence[tuple[Sequence[str], Sequence[str]]],
    *,
    k: int = 5,
) -> float:
    if not runs:
        return 0.0
    return sum(ndcg_at_k(r, rel, k=k) for r, rel in runs) / float(len(runs))


def percentile(values: Iterable[float], p: float) -> float:
    """线性插值分位数；p in [0,100]。"""
    xs = sorted(float(v) for v in values)
    if not xs:
        return 0.0
    if len(xs) == 1:
        return xs[0]
    p = max(0.0, min(100.0, float(p)))
    rank = (p / 100.0) * (len(xs) - 1)
    lo = int(math.floor(rank))
    hi = int(math.ceil(rank))
    if lo == hi:
        return xs[lo]
    w = rank - lo
    return xs[lo] * (1.0 - w) + xs[hi] * w


def p95_latency_ms(latencies_ms: Iterable[float]) -> float:
    return percentile(latencies_ms, 95.0)
