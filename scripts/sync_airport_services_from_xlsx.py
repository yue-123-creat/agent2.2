"""从 airport_services Excel 生成对应机场的 SQL 入库脚本（通用版）。

与 `sync_ljg_airport_services_from_xlsx.py` 的区别：**不绑 LJG**，
可处理任意机场（KGT / XNN / ...），输出到 `scripts/{code}_airport_services.sql`。

用法：
    # 生成 SQL（不写库）
    python scripts/sync_airport_services_from_xlsx.py --airports KGT,XNN

    # 生成并灌入本地 Postgres
    python scripts/sync_airport_services_from_xlsx.py --airports KGT,XNN --apply

    # 只回填 rag_links.guide_chunk_ids（不重插数据）
    python scripts/sync_airport_services_from_xlsx.py --airports KGT,XNN --backfill-rag

约定（与已有 *_airport_services.sql 一致）：
    - details 包装为 {"text": "..."}；空/— → {}
    - location 保留 TEXT；空/— → NULL
    - rag_links 先写空 guide_chunk_ids；回填后按**机场+分类**整类下发
      （同一分类下所有服务行共享该分类的全部 chunk id，
        与 LJG/SYX 现状一致 —— 检索是按分类召回，不是按条目精确匹配）
    - 只动指定 airport_code 的行，不影响其他机场
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# 各机场的 xlsx 候选路径（按机场码索引）
XLSX_CANDIDATES: dict[str, list[str]] = {
    "KGT": [
        r"D:/Projects/康定机场airport_services.xlsx",
    ],
    "XNN": [
        r"D:/Projects/西宁机场airport_services.xlsx",
    ],
    "LJG": [
        r"D:/Projects/丽江机场airport_services(1).xlsx",
        r"D:/Projects/丽江机场airport_services.xlsx",
    ],
}

# 机场中文名（SQL 注释用）
AIRPORT_NAMES: dict[str, str] = {
    "KGT": "甘孜康定机场",
    "XNN": "西宁曹家堡国际机场",
    "LJG": "丽江机场",
}

CAT_ORDER: tuple[str, ...] = (
    "transport",
    "navigation",
    "checkin",
    "facility",
    "lounge",
    "emergency",
    "policy",
)

# 空值占位符（Excel 里表示「无内容」）
_EMPTY_TOKENS = {"—", "-", "无", "N/A", "n/a", "／", "/"}


def _sql_escape(s: str) -> str:
    return s.replace("'", "''")


def _cell_text(v) -> str | None:
    if v is None:
        return None
    t = str(v).strip()
    if not t or t in _EMPTY_TOKENS:
        return None
    return t


def _find_xlsx(code: str, explicit: str | None) -> Path:
    if explicit:
        p = Path(explicit)
        if not p.is_file():
            raise SystemExit(f"xlsx not found: {p}")
        return p
    for cand in XLSX_CANDIDATES.get(code, []):
        p = Path(cand)
        if p.is_file():
            return p
    # 兜底：扫 Projects 根目录，找首行数据为该机场码的 xlsx
    try:
        import openpyxl
    except ImportError as e:
        raise SystemExit("need openpyxl") from e
    cands = sorted(
        Path(r"D:/Projects").glob("*airport_services*.xlsx"),
        key=lambda x: -x.stat().st_mtime,
    )
    for p in cands:
        wb = openpyxl.load_workbook(p, read_only=True, data_only=True)
        ws = wb[wb.sheetnames[0]]
        rows = list(ws.iter_rows(min_row=2, max_row=2, values_only=True))
        wb.close()
        if rows and rows[0] and str(rows[0][0] or "").strip().upper() == code:
            return p
    raise SystemExit(f"no {code} airport_services xlsx found under D:/Projects")


def load_excel_rows(xlsx: Path, expect_code: str) -> list[dict]:
    import openpyxl

    wb = openpyxl.load_workbook(xlsx, read_only=True, data_only=True)
    if "airport_services" in wb.sheetnames:
        ws = wb["airport_services"]
    else:
        ws = wb[wb.sheetnames[0]]
    rows = list(ws.iter_rows(values_only=True))
    wb.close()
    if not rows:
        raise SystemExit("empty workbook")
    header = [str(c or "").strip().lower() for c in rows[0]]
    need = ["airport_code", "service_category", "service_name", "location", "details"]
    for col in need:
        if col not in header:
            raise SystemExit(f"missing column {col}; got {header}")
    idx = {c: header.index(c) for c in need}
    out: list[dict] = []
    for r in rows[1:]:
        if not r:
            continue
        code = str(r[idx["airport_code"]] or "").strip().upper()
        name = _cell_text(r[idx["service_name"]])
        cat = _cell_text(r[idx["service_category"]])
        if not code or not name or not cat:
            continue
        if code != expect_code:
            raise SystemExit(f"expected only {expect_code} rows, got {code} / {name}")
        if cat not in CAT_ORDER:
            raise SystemExit(f"unknown service_category {cat!r} ({code} / {name})")
        details_raw = _cell_text(r[idx["details"]])
        details = {"text": details_raw} if details_raw else {}
        out.append(
            {
                "airport_code": code,
                "service_category": cat,
                "service_name": name,
                "location": _cell_text(r[idx["location"]]),
                "details": details,
            }
        )
    if not out:
        raise SystemExit(f"no {expect_code} data rows")
    return out


def render_sql(rows: list[dict], xlsx: Path, code: str) -> str:
    counts = Counter(r["service_category"] for r in rows)
    cn = AIRPORT_NAMES.get(code, code)
    lines = [
        f"-- {cn}（{code}）airport_services 入库脚本",
        f"-- 来源：{xlsx.name}",
        '-- details：Excel 原文包装为 {"text": "..."}；空/— 则为 {}',
        "-- location：保留 TEXT；空/— 则为 NULL",
        "-- 分类：transport/navigation/checkin/facility/lounge/emergency",
        "-- rag_links.guide_chunk_ids 先空；切块入库后按大类回填",
        f"-- 本文件仅含 {code}；更新时只改本文件并 DELETE/INSERT {code}，勿动其他机场",
        "",
        f"DELETE FROM airport_services WHERE airport_code = '{code}';",
        "",
        "INSERT INTO airport_services (",
        "    airport_code, service_category, service_name, details, location, rag_links",
        ") VALUES",
    ]
    value_lines: list[str] = []
    for r in rows:
        details_json = json.dumps(r["details"], ensure_ascii=False)
        loc = "NULL" if not r["location"] else f"'{_sql_escape(r['location'])}'"
        value_lines.append(
            f"    ('{code}', "
            f"'{_sql_escape(r['service_category'])}', "
            f"'{_sql_escape(r['service_name'])}', "
            f"'{_sql_escape(details_json)}'::jsonb, "
            f"{loc}, "
            "'{\"guide_chunk_ids\": []}'::jsonb)"
        )
    lines.append(",\n".join(value_lines) + ";")
    lines.append("")
    lines.append(f"-- 合计 {len(rows)} 条")
    for cat in CAT_ORDER:
        if cat in counts:
            lines.append(f"--   {cat}: {counts[cat]}")
    lines.append("")
    lines.append("-- 筛选示例：")
    lines.append(
        "-- SELECT service_name, location, details FROM airport_services "
        f"WHERE airport_code='{code}' AND service_category='transport';"
    )
    lines.append(
        "-- SELECT service_name, details->>'text' AS text FROM airport_services "
        f"WHERE airport_code='{code}' AND service_name='母婴室';"
    )
    lines.append("")
    return "\n".join(lines)


def apply_sql(sql_path: Path) -> None:
    """灌入 Postgres。优先用 docker compose 里的 postgres 容器。"""
    cmd = [
        "docker", "compose", "exec", "-T", "postgres",
        "psql", "-U", "qa", "-d", "travel_qa", "-v", "ON_ERROR_STOP=1",
    ]
    data = sql_path.read_bytes()
    try:
        proc = subprocess.run(cmd, input=data, cwd=str(ROOT), capture_output=True)
    except FileNotFoundError:
        # 没有 docker → 直连本地 Postgres
        proc = _apply_sql_direct(sql_path)
        print(proc)
        return
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", errors="replace")
        if "no such container" in err or "not running" in err.lower():
            _apply_sql_direct(sql_path)
            return
        sys.stderr.write(err)
        raise SystemExit(f"psql apply failed: {proc.returncode}")
    print(proc.stdout.decode("utf-8", errors="replace").strip() or "apply ok")


def _apply_sql_direct(sql_path: Path) -> str:
    """直连本地 Postgres 执行 SQL（无 docker 时的兜底）。"""
    import psycopg

    from app.config import get_settings

    sql = sql_path.read_text(encoding="utf-8")
    with psycopg.connect(get_settings().database_url) as conn:
        conn.execute(sql)
        conn.commit()
    return f"applied directly: {sql_path.name}"


def backfill_rag_links(codes: list[str]) -> int:
    """按机场+分类，把 Qdrant 里实际存在的 chunk id 回填进 rag_links。

    与已有机场口径一致：**同一分类下所有服务行共享该分类的全部 chunk id**。
    检索侧按分类召回，不是按条目精确匹配。
    """
    import psycopg
    from qdrant_client import QdrantClient

    from app.config import get_settings

    q = QdrantClient(url=get_settings().qdrant_url)
    pts, _ = q.scroll("aviation_rag", limit=5000, with_payload=True, with_vectors=False)
    by: dict[tuple[str, str], list[str]] = {}
    for p in pts:
        pl = p.payload or {}
        code = str(pl.get("airport_code") or "")
        topic = str(pl.get("topic") or "")
        cid = str(pl.get("chunk_id") or "")
        if code and topic and cid:
            by.setdefault((code, topic), []).append(cid)
    for key in by:
        by[key].sort()

    n = 0
    with psycopg.connect(get_settings().database_url) as conn:
        for code in codes:
            cats = sorted({t for (c, t) in by if c == code})
            for cat in cats:
                ids = by[(code, cat)]
                rag = json.dumps({"guide_chunk_ids": ids}, ensure_ascii=False)
                cur = conn.execute(
                    "UPDATE airport_services SET rag_links = %s::jsonb "
                    "WHERE airport_code = %s AND service_category = %s",
                    (rag, code, cat),
                )
                n += cur.rowcount or 0
                print(f"  {code} {cat}: {len(ids)} ids -> {cur.rowcount} rows")
        conn.commit()
    return n


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--airports", default="KGT,XNN", help="逗号分隔的机场码")
    ap.add_argument("--xlsx", default=None, help="单个机场时显式指定 xlsx 路径")
    ap.add_argument("--apply", action="store_true", help="生成后灌入 Postgres")
    ap.add_argument(
        "--backfill-rag",
        action="store_true",
        help="只回填 rag_links.guide_chunk_ids（按机场+分类）",
    )
    args = ap.parse_args()

    codes = [x.strip().upper() for x in args.airports.split(",") if x.strip()]
    if not codes:
        raise SystemExit("no airports given")

    if args.backfill_rag:
        total = backfill_rag_links(codes)
        print(f"backfilled {total} rows")
        return 0

    explicit = args.xlsx if len(codes) == 1 else None
    for code in codes:
        xlsx = _find_xlsx(code, explicit)
        rows = load_excel_rows(xlsx, code)
        sql = render_sql(rows, xlsx, code)
        out_path = ROOT / "scripts" / f"{code.lower()}_airport_services.sql"
        out_path.write_text(sql, encoding="utf-8", newline="\n")
        print(f"wrote {out_path.name} ({len(rows)} rows) from {xlsx.name}")
        if args.apply:
            apply_sql(out_path)

    if args.apply:
        print("\nNext: python scripts/sync_airport_services_from_xlsx.py "
              f"--airports {','.join(codes)} --backfill-rag")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
