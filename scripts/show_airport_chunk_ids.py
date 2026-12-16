"""查 aviation_rag 的 chunk_id 形态与 guide_chunk_ids 分布。"""

import json
import sys
from pathlib import Path

import psycopg
from psycopg.rows import dict_row

sys.stdout.reconfigure(encoding="utf-8")

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from app.config import get_settings

URL = get_settings().database_url

with psycopg.connect(URL, row_factory=dict_row) as conn:
    print("=== 各机场 guide_chunk_ids 样例 ===")
    for r in conn.execute(
        """
        SELECT airport_code, service_category, service_name, rag_links
        FROM airport_services
        WHERE rag_links IS NOT NULL
          AND jsonb_array_length(COALESCE(rag_links->'guide_chunk_ids','[]'::jsonb)) > 0
        ORDER BY airport_code, service_category, id
        LIMIT 12
        """
    ):
        d = dict(r)
        ids = (d["rag_links"] or {}).get("guide_chunk_ids") or []
        print(f"{d['airport_code']:<5} {d['service_category']:<11} {d['service_name'][:16]:<18} n={len(ids)}")
        for i in ids[:4]:
            print(f"       {i}")

    print()
    print("=== 总量统计 ===")
    r = conn.execute(
        """
        SELECT count(*) AS rows_total,
               count(*) FILTER (
                   WHERE jsonb_array_length(COALESCE(rag_links->'guide_chunk_ids','[]'::jsonb)) > 0
               ) AS rows_with_ids,
               sum(jsonb_array_length(COALESCE(rag_links->'guide_chunk_ids','[]'::jsonb))) AS ids_total
        FROM airport_services
        """
    ).fetchone()
    print(dict(r))
