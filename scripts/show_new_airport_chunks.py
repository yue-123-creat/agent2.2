"""SYX / KGT / XNN 指引入库：查看实际入库的块与分布。

用法:
    python scripts/show_new_airport_chunks.py
"""

from __future__ import annotations

import sys

sys.stdout.reconfigure(encoding="utf-8")
sys.path.insert(0, ".")

from app.config import get_settings
from app.rag.collections import AVIATION_COLLECTION, get_qdrant_client

CODES = ("SYX", "KGT", "XNN")


def main() -> None:
    s = get_settings()
    client = get_qdrant_client(s)
    coll = (s.qdrant_aviation_collection or AVIATION_COLLECTION).strip() or AVIATION_COLLECTION

    from qdrant_client.http import models as qm

    for code in CODES:
        flt = qm.Filter(
            must=[qm.FieldCondition(key="airport_code", match=qm.MatchValue(value=code))]
        )
        res = client.scroll(
            collection_name=coll,
            scroll_filter=flt,
            limit=1000,
            with_payload=True,
            with_vectors=False,
        )
        points = res[0] if isinstance(res, tuple) else res
        by_topic: dict[str, list[str]] = {}
        for p in points:
            pl = p.payload or {}
            by_topic.setdefault(str(pl.get("topic") or "?"), []).append(
                str(pl.get("chunk_id") or p.id)
            )
        print("=" * 70)
        print(f"{code}: {len(points)} chunks")
        for topic in sorted(by_topic):
            ids = sorted(by_topic[topic])
            print(f"  {topic:<11} {len(ids):>3}  {ids[0]} .. {ids[-1]}")


if __name__ == "__main__":
    main()
