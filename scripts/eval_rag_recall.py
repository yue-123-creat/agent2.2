"""召回质量评测：旧锚定（chunk_id MatchAny）vs 新锚定（airport_code + topic）。

指标：
  1. 正确机场命中率：top-k 里有多少条属于目标机场
  2. 正确分类命中率：top-k 里有多少条属于目标 topic
  3. 交叉污染：既不是目标机场、也不是目标 topic 的比例
  4. 候选池大小（进 rerank 的条数）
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
from app.rag.collections import get_qdrant_client
from app.rag.embed import embed_query
from app.rag.search import _anchored_filter, _topic_filter, _topics_from_chunk_ids

sys.stdout.reconfigure(encoding="utf-8")

s = get_settings()
client = get_qdrant_client(s)
URL = s.database_url

TOPIC_QUERY = {
    "transport": "机场巴士 公交 地铁 出租车 停车场",
    "navigation": "航站楼 登机口 值机柜台 楼层 怎么走",
    "checkin": "值机截止时间 行李托运 安检 行李转盘",
    "facility": "休息区 母婴室 洗手间 饮水机 充电 轮椅",
    "lounge": "贵宾休息室 头等舱 餐饮 免税店 商业",
    "emergency": "急救 应急 航班延误 投诉 医疗",
    "policy": "禁止携带 锂电池 净空 安检规定",
}

AIRPORTS = ["LJG", "WNZ", "LYA", "PVG", "JHG"]


def run_filter(flt, vector, top_k=20):
    res = client.query_points(
        collection_name="aviation_rag",
        query=vector,
        query_filter=flt,
        limit=top_k,
        with_payload=True,
    )
    return list(res.points or [])


def score(points, code, topic):
    n = len(points)
    if not n:
        return {"n": 0, "airport_hit": 0, "topic_hit": 0, "cross": 0}
    a = sum(1 for p in points if (p.payload or {}).get("airport_code") == code)
    t = sum(1 for p in points if (p.payload or {}).get("topic") == topic)
    cross = sum(
        1
        for p in points
        if (p.payload or {}).get("airport_code") != code
        and (p.payload or {}).get("topic") != topic
    )
    return {"n": n, "airport_hit": a, "topic_hit": t, "cross": cross}


print("=== Collection 状态 ===")
info = client.get_collection("aviation_rag")
print(
    f"  points={info.points_count} indexed={info.indexed_vectors_count} "
    f"payload_index={sorted((info.payload_schema or {}).keys())}"
)

print()
print("=== 逐 (机场,分类) 召回对比 ===")
hdr = (
    f"{'机场':<6}{'分类':<12}"
    f"{'旧:机场':>11}{'旧:分类':>11}{'旧:污染':>9}"
    f"{'新:机场':>11}{'新:分类':>11}{'新:污染':>9}"
)
print(hdr)

tot = {"old": [0, 0, 0, 0], "new": [0, 0, 0, 0]}
embed_cache = {}
for code in AIRPORTS:
    for topic, kw in TOPIC_QUERY.items():
        with psycopg.connect(URL, row_factory=dict_row) as conn:
            row = conn.execute(
                """
                SELECT rag_links->'guide_chunk_ids' AS ids
                FROM airport_services
                WHERE airport_code = %s AND service_category = %s
                LIMIT 1
                """,
                (code, topic),
            ).fetchone()
        if not row or not row["ids"]:
            continue
        ids = row["ids"]
        qtext = f"{code} 机场 {kw}"
        if qtext not in embed_cache:
            embed_cache[qtext] = embed_query(qtext, settings=s)
        vector = embed_cache[qtext]

        old_pts = run_filter(_anchored_filter(ids), vector)
        old = score(old_pts, code, topic)
        topics = _topics_from_chunk_ids(ids)
        new_pts = run_filter(_topic_filter(airport_code=code, topics=topics), vector)
        new = score(new_pts, code, topic)

        tot["old"][0] += old["airport_hit"]
        tot["old"][1] += old["topic_hit"]
        tot["old"][2] += old["cross"]
        tot["old"][3] += old["n"]
        tot["new"][0] += new["airport_hit"]
        tot["new"][1] += new["topic_hit"]
        tot["new"][2] += new["cross"]
        tot["new"][3] += new["n"]

        print(
            f"{code:<6}{topic:<12}"
            f"{old['airport_hit']:>6}/{old['n']:<4}"
            f"{old['topic_hit']:>6}/{old['n']:<4}"
            f"{old['cross']:>9}"
            f"{new['airport_hit']:>6}/{new['n']:<4}"
            f"{new['topic_hit']:>6}/{new['n']:<4}"
            f"{new['cross']:>9}"
        )

print()
o, n = tot["old"], tot["new"]
print("=== 汇总 ===")
print(f"  旧：命中机场 {o[0]}/{o[3]}  命中分类 {o[1]}/{o[3]}  污染 {o[2]}/{o[3]}")
print(f"  新：命中机场 {n[0]}/{n[3]}  命中分类 {n[1]}/{n[3]}  污染 {n[2]}/{n[3]}")
if o[3]:
    print(f"  机场命中率：旧 {o[0]/o[3]*100:.1f}% → 新 {n[0]/n[3]*100:.1f}%")
    print(f"  分类命中率：旧 {o[1]/o[3]*100:.1f}% → 新 {n[1]/n[3]*100:.1f}%")
    print(f"  交叉污染率：旧 {o[2]/o[3]*100:.1f}% → 新 {n[2]/n[3]*100:.1f}%")

print()
print("=== 过滤延迟对比（embed 已缓存）===")
code, topic = "LJG", "checkin"
with psycopg.connect(URL, row_factory=dict_row) as conn:
    row = conn.execute(
        """
        SELECT rag_links->'guide_chunk_ids' AS ids
        FROM airport_services
        WHERE airport_code = %s AND service_category = %s LIMIT 1
        """,
        (code, topic),
    ).fetchone()
ids = row["ids"]
topics = _topics_from_chunk_ids(ids)
vector = embed_cache[f"{code} 机场 {TOPIC_QUERY[topic]}"]
for label, mk in (
    ("旧 chunk_id MatchAny", lambda: _anchored_filter(ids)),
    ("新 airport+topic", lambda: _topic_filter(airport_code=code, topics=topics)),
):
    ts = []
    for _ in range(5):
        t0 = time.perf_counter()
        run_filter(mk(), vector)
        ts.append((time.perf_counter() - t0) * 1000)
    print(f"  {label:<24} avg={sum(ts)/len(ts):>6.1f}ms  min={min(ts):>6.1f}ms")
