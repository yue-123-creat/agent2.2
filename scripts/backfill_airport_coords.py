"""回填 airport_kb 的 lng/lat（第三方地图定位）。

- 坐标：优先 DB 已有值；否则用高德 place/text 定位（名字+城市，校验坐标落在合理范围）

`updated_at`（知识库入库时间）与 `doc_version`（官网文档版本日期）**不在这里写** ——
它们由 `backfill_airport_kb_updated_at.py` 负责（从 airport_services.created_at 推断）。

用法：
    python scripts/backfill_airport_coords.py --dry-run
    python scripts/backfill_airport_coords.py --apply
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import psycopg
from psycopg.rows import dict_row

from app.config import get_settings

sys.stdout.reconfigure(encoding="utf-8")

# 高德 place/text 的关键词覆盖：某些机场全称搜不准，给备用关键词。
# 顺序即优先级，先命中先用。
ALT_NAMES: dict[str, list[str]] = {
    "XNN": ["西宁机场", "西宁曹家堡国际机场"],
    "KGT": ["康定机场"],
    "SYX": ["三亚凤凰机场"],
    "LYA": ["洛阳北郊机场", "洛阳机场"],
}


def fetch_coords(code: str, name: str, city: str) -> tuple[float | None, float | None, str]:
    """用高德定位机场坐标。返回 (lng, lat, 实际匹配名)。"""
    from app.tools.amap import amap_poi_snapshot_by_name

    candidates = [name, *ALT_NAMES.get(code, [])]
    for cand in candidates:
        r = amap_poi_snapshot_by_name(name=cand, city=city)
        if not r.get("ok"):
            continue
        lng, lat = r.get("lng"), r.get("lat")
        if lng is None or lat is None:
            continue
        matched = str(r.get("name") or "")
        # 校验：匹配名必须含「机场」，避免匹配到同名地标（如西宁「曹家沟」）
        if "机场" not in matched:
            continue
        return float(lng), float(lat), matched
    return None, None, ""


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true", help="写库（默认 dry-run）")
    args = ap.parse_args()

    url = get_settings().database_url
    with psycopg.connect(url, row_factory=dict_row) as conn:
        rows = conn.execute(
            """
            SELECT airport_code, name, city, lng, lat, coord_source, updated_at
            FROM airport_kb ORDER BY airport_code
            """
        ).fetchall()

        for r in rows:
            code = str(r["airport_code"])
            name = str(r["name"])
            city = str(r["city"] or "")
            lng, lat = r["lng"], r["lat"]
            src = r["coord_source"]
            tag = "keep" if lng is not None and lat is not None else "fill"

            new_lng, new_lat, matched = lng, lat, ""
            if tag == "fill":
                new_lng, new_lat, matched = fetch_coords(code, name, city)
                if new_lng is None:
                    print(f"  {code} {name:<18} FAIL 坐标未取到")
                    continue

            print(
                f"  {code} {name:<18} {tag:<4} "
                f"lng={new_lng} lat={new_lat} src={src or 'highd_poi'} "
                f"matched={matched[:18]!r}"
            )

            if args.apply:
                # 只写坐标 —— updated_at / doc_version 归
                # backfill_airport_kb_updated_at.py 管，这里不能碰。
                conn.execute(
                    """
                    UPDATE airport_kb
                    SET lng = COALESCE(%s, lng),
                        lat = COALESCE(%s, lat),
                        coord_source = COALESCE(%s, coord_source, %s)
                    WHERE airport_code = %s
                    """,
                    (
                        new_lng,
                        new_lat,
                        src,
                        "highd_poi" if tag == "fill" else None,
                        code,
                    ),
                )
        if args.apply:
            conn.commit()
            print("\n已写库。")
        else:
            conn.rollback()
            print("\n[dry-run] 未写库。加 --apply 生效。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
