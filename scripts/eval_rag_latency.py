"""RAG 检索链路端到端延迟实测（含缓存）。

对比：
  冷启动（首次，embed 走网络）
  热缓存（embed 命中缓存 + rerank 命中缓存）
  冷 embed + 跳过 rerank（候选 < 8）
"""

import sys
import time
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

import psycopg
from psycopg.rows import dict_row

from app.config import get_settings
from app.rag.embed_cache import cache_stats, clear_cache
from app.rag.search import search_aviation_rag

sys.stdout.reconfigure(encoding="utf-8")

s = get_settings()
URL = s.database_url

CASES = [
    ("LJG", "transport", "丽江机场 机场巴士 公交 出租车"),
    ("PVG", "checkin", "浦东机场 值机截止时间 行李托运"),
    ("WNZ", "navigation", "温州龙湾机场 航站楼 登机口 怎么走"),
    ("LYA", "facility", "洛阳机场 休息室 母婴室 洗手间"),
    ("JHG", "lounge", "长水机场 贵宾休息室 餐饮 免税"),
]


def load_ids(code, topic):
    with psycopg.connect(URL, row_factory=dict_row) as conn:
        row = conn.execute(
            """
            SELECT rag_links->'guide_chunk_ids' AS ids
            FROM airport_services
            WHERE airport_code = %s AND service_category = %s LIMIT 1
            """,
            (code, topic),
        ).fetchone()
    return (row or {}).get("ids") or []


print("=== 冷启动（清空所有缓存）===")
clear_cache()
for code, topic, q in CASES:
    ids = load_ids(code, topic)
    t0 = time.perf_counter()
    res = search_aviation_rag(q, guide_chunk_ids=ids, airport_code=code)
    ms = (time.perf_counter() - t0) * 1000
    print(
        f"  {code:<5}{topic:<12} total={ms:>7.1f}ms  "
        f"search={res.search_latency_ms:>6.1f}ms  "
        f"rerank={res.rerank_backend:<10}({res.rerank_latency_ms:.0f}ms)  "
        f"cand={res.candidate_n}  hits={len(res.hits)}  msg={res.message}"
    )

print()
print("=== 热缓存（同一 query 再查一次）===")
for code, topic, q in CASES:
    ids = load_ids(code, topic)
    t0 = time.perf_counter()
    res = search_aviation_rag(q, guide_chunk_ids=ids, airport_code=code)
    ms = (time.perf_counter() - t0) * 1000
    print(
        f"  {code:<5}{topic:<12} total={ms:>7.1f}ms  "
        f"search={res.search_latency_ms:>6.1f}ms  "
        f"rerank={res.rerank_backend:<10}({res.rerank_latency_ms:.0f}ms)  "
        f"cand={res.candidate_n}  hits={len(res.hits)}"
    )

print()
print(f"缓存统计: {cache_stats()}")

print()
print("=== 换 query 但同机场同分类（embed 冷、rerank 候选同）===")
for code, topic, q in CASES[:3]:
    ids = load_ids(code, topic)
    q2 = q + " 多少钱 营业时间"
    t0 = time.perf_counter()
    res = search_aviation_rag(q2, guide_chunk_ids=ids, airport_code=code)
    ms = (time.perf_counter() - t0) * 1000
    print(
        f"  {code:<5}{topic:<12} total={ms:>7.1f}ms  "
        f"search={res.search_latency_ms:>6.1f}ms  "
        f"rerank={res.rerank_backend:<10}({res.rerank_latency_ms:.0f}ms)  "
        f"cand={res.candidate_n}  hits={len(res.hits)}"
    )
