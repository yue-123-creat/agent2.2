"""新锚定方案的核心价值验证：PG 的 guide_chunk_ids 缺失/过期时能否兜住。

场景：
  A. guide_chunk_ids 为空（PG 没维护好）
  B. guide_chunk_ids 含已删除的旧块（灌库重建后残留）
  C. guide_chunk_ids 指向别的机场的块（维护错位）

新方案（airport_code + topic）从 chunk_id 解析 topic，
即使列表有误也能纠正到正确分类；完全为空时回落到 airport_code 过滤。
"""

import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from app.config import get_settings
from app.rag.collections import get_qdrant_client
from app.rag.embed import embed_query
from app.rag.search import _anchored_filter, _topic_filter, _topics_from_chunk_ids

sys.stdout.reconfigure(encoding="utf-8")

s = get_settings()
client = get_qdrant_client(s)

CODE = "PVG"
TOPIC = "transport"
KW = "浦东机场 机场巴士 地铁 出租车"

ids_real = [f"chunk_{CODE}_{TOPIC}_{i:02d}" for i in range(1, 6)]
ids_stale = [f"chunk_{CODE}_transport_{i:02d}" for i in range(90, 95)]
ids_wrong = [f"chunk_LJG_{TOPIC}_{i:02d}" for i in range(1, 6)]

vector = embed_query(KW, settings=s)


def show(label, flt, expect_code=CODE, expect_topic=TOPIC):
    if flt is None:
        print(f"  {label:<36} -> filter=None (full scan)")
        return
    res = client.query_points(
        collection_name="aviation_rag",
        query=vector,
        query_filter=flt,
        limit=10,
        with_payload=True,
    )
    pts = list(res.points or [])
    if not pts:
        print(f"  {label:<36} -> 0 hits (NOT FOUND)")
        return
    a = sum(1 for p in pts if (p.payload or {}).get("airport_code") == expect_code)
    t = sum(1 for p in pts if (p.payload or {}).get("topic") == expect_topic)
    codes = sorted({(p.payload or {}).get("airport_code") for p in pts})
    print(
        f"  {label:<36} -> {len(pts):>2} hits  "
        f"airport_ok {a}/{len(pts)}  topic_ok {t}/{len(pts)}  codes={codes}"
    )


print("=== A: guide_chunk_ids empty ===")
show("OLD chunk_id MatchAny(empty)", _anchored_filter([]))
show("NEW airport_code only", _topic_filter(airport_code=CODE, topics=[]))

print()
print("=== B: guide_chunk_ids stale (deleted chunks) ===")
show("OLD chunk_id MatchAny(stale)", _anchored_filter(ids_stale))
show(
    "NEW airport+topic(from stale ids)",
    _topic_filter(airport_code=CODE, topics=_topics_from_chunk_ids(ids_stale)),
)

print()
print("=== C: guide_chunk_ids points to other airport ===")
show("OLD chunk_id MatchAny(misplaced)", _anchored_filter(ids_wrong))
show(
    "NEW airport+topic(target airport)",
    _topic_filter(airport_code=CODE, topics=_topics_from_chunk_ids(ids_wrong)),
)

print()
print("=== D: normal case (baseline) ===")
show("OLD chunk_id MatchAny(ok)", _anchored_filter(ids_real))
show(
    "NEW airport+topic(ok)",
    _topic_filter(airport_code=CODE, topics=_topics_from_chunk_ids(ids_real)),
)
