"""回填 airport_kb 的 updated_at（**知识库入库时间**）与 doc_version（官网文档版本日期）。

语义（重要，别搞混）
--------------------
`updated_at`  = 这条机场知识**进我们知识库**的时间（如「2026-11-18」）。
                不代表官网在那时更新过 —— 官网可能早就更新过，只是我们最近才入库。
                正文措辞必须是「本条知识入库于 X」，**不能**说「官网信息更新于 X」
                （那是假陈述）。

`doc_version` = 官网文档**自己**的版本日期（如「2026年4月」，印在文档标题页上）。
                只有源文档明确印了版本日期的机场才有值；没有就留 NULL。
                这两个值都存在时，正文两个都说：「官网文档版本 Y，本条知识入库于 X。」

入库时间取自哪里
----------------
`airport_services.created_at` 的该机场最早值 —— 那就是这批服务行入库的时间，
也正是「这条知识进库」的时间。没有服务行的机场取 0（不填）。

用法：
    python scripts/backfill_airport_kb_updated_at.py --dry-run
    python scripts/backfill_airport_kb_updated_at.py --apply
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

# 官网文档自身的版本日期：来自各机场指引文档标题页印的版本行。
# 只有明确印了版本日期的机场才有值；其余留 NULL（不猜）。
DOC_VERSIONS: dict[str, str | None] = {
    "LJG": "2026年4月",  # 《丽江机场旅客出行全流程保障工作指引》标题页
    "PVG": None,
    "JHG": None,
    "WNZ": None,
    "LYA": None,
    "SYX": None,
    "KGT": None,  # 源文档无版本日期
    "XNN": None,  # 源文档无版本日期
}


def _fmt_date(dt) -> str:
    """timestamp → 「2026-11-18」（只用日期部分，够用且不啰嗦）。"""
    if dt is None:
        return ""
    return dt.strftime("%Y-%m-%d")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--apply", action="store_true", help="写库（默认 dry-run）")
    args = ap.parse_args()

    url = get_settings().database_url
    with psycopg.connect(url, row_factory=dict_row) as conn:
        # 确保 doc_version 列存在（老库可能没跑过 init_aviation_kb.sql）
        conn.execute(
            "ALTER TABLE airport_kb ADD COLUMN IF NOT EXISTS doc_version TEXT"
        )

        rows = conn.execute(
            """
            SELECT k.airport_code, k.name, k.updated_at, k.doc_version,
                   (SELECT MIN(s.created_at) FROM airport_services s
                     WHERE s.airport_code = k.airport_code) AS svc_at
            FROM airport_kb k
            WHERE EXISTS (SELECT 1 FROM airport_services s
                           WHERE s.airport_code = k.airport_code)
               OR k.updated_at IS NOT NULL AND k.updated_at <> ''
               OR k.doc_version IS NOT NULL AND k.doc_version <> ''
            ORDER BY k.airport_code
            """
        ).fetchall()

        for r in rows:
            code = str(r["airport_code"])
            stamp = _fmt_date(r["svc_at"])
            ver = DOC_VERSIONS.get(code)
            if not stamp:
                print(f"  {code} {r['name']:<18} SKIP 无服务行，无法推断入库时间")
                continue
            cur_ver = str(r["doc_version"] or "").strip()
            ver_action = "keep" if cur_ver else ("set" if ver else "skip")
            print(
                f"  {code} {r['name']:<18} updated_at={stamp!r} "
                f"doc_version={ver_action}:{ver!r}"
            )
            if args.apply:
                conn.execute(
                    """
                    UPDATE airport_kb
                    SET updated_at = %s,
                        doc_version = COALESCE(NULLIF(doc_version, ''), %s)
                    WHERE airport_code = %s
                    """,
                    (stamp, ver, code),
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
