"""把《中国民用运输机场_城市机场IATA汇总表.xlsx》导入 airport_kb / city_kb。

数据源（**只读这两张 sheet**）：
  - `现有机场(286)`：286 行 = 城市 + 机场名称 + 机场 IATA 三字码
  - `城市清单`    ：274 行 = 城市 + 该城市机场名（顿号分隔）+ IATA 码（顿号分隔）

**完全忽略 `新建机场(80)`**（用户明确要求：该表 78/80 行 IATA 未公布，不入库）。

city_code 取值域口径
------------------
`city_kb.city_code` 是**飞常准城市码**的取值域：单机场城市 = 该机场 IATA；
多机场城市 = 首个机场 IATA（北京特例保留 BJS）。
→ 查航班时**单机场城市走 dep/arr（机场码）**，多机场城市才用 depcity/arrcity。

has_services 口径
-----------------
**按事实**：airport_services 里真有行的 6 个（JHG/LJG/LYA/PVG/SYX/WNZ）为 true；
其余（KGT/XNN + 全部新增）为 false。

用法
----
    python scripts/import_airport_city_kb.py            # dry-run，只打印计划
    python scripts/import_airport_city_kb.py --apply    # 真写入

设计要点
--------
- 纯函数 `plan_import()` 做全部规划（读 Excel → 目标行），**无 IO**，可单测。
- 幂等：按 airport_code / city_code upsert，可反复执行。
- 零远端调用：本脚本只碰 Postgres，绝不调用飞常准。
"""

from __future__ import annotations

import argparse
import sys
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

SHEET_AIRPORTS = "现有机场(286)"
SHEET_CITIES = "城市清单"
# 明确不导入的 sheet
SHEETS_IGNORED = ("新建机场(80)",)

DEFAULT_XLSX = Path(r"D:\Projects\中国民用运输机场_城市机场IATA汇总表.xlsx")

# 北京是特例：飞常准城市码 = BJS（≠ 机场码 PEK/PKX）
BEIJING_CITY_CODE = "BJS"


@dataclass
class CityPlan:
    """city_kb 目标行。"""

    city_code: str
    name: str
    aliases: list[str] = field(default_factory=list)
    country_code: str = "CN"
    is_active: bool = True


@dataclass
class AirportPlan:
    """airport_kb 目标行。"""

    airport_code: str
    name: str
    city: str
    city_code: str
    has_services: bool = False
    aliases_airport: list[str] = field(default_factory=list)
    open_rule: str = ""
    lng: float | None = None
    lat: float | None = None
    coord_source: str = ""
    # 知识库入库时间（由 backfill_airport_kb_updated_at.py 回填）
    updated_at: str = ""
    # 官网文档自身的版本日期（如「2026年4月」）
    doc_version: str = ""


@dataclass
class ImportPlan:
    cities: list[CityPlan] = field(default_factory=list)
    airports: list[AirportPlan] = field(default_factory=list)
    # 已存在于 DB、且本次**要更新**的行（用于打印 diff）
    updated_cities: list[str] = field(default_factory=list)
    updated_airports: list[str] = field(default_factory=list)
    # 保留的 DB 字段（导入时不动）
    keep_has_services: dict[str, bool] = field(default_factory=dict)
    keep_aliases_airport: dict[str, list[str]] = field(default_factory=dict)
    keep_aliases_city: dict[str, list[str]] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)


# ---------------------------------------------------------------------------
# Excel 读取
# ---------------------------------------------------------------------------


def read_sheets(xlsx: Path) -> dict[str, list[tuple[Any, ...]]]:
    """读两张目标 sheet，返回 {sheet_name: [row tuples]}（不含表头）。"""
    import openpyxl

    wb = openpyxl.load_workbook(xlsx, data_only=True)
    out: dict[str, list[tuple[Any, ...]]] = {}
    for name in (SHEET_AIRPORTS, SHEET_CITIES):
        if name not in wb.sheetnames:
            raise SystemExit(f"缺少 sheet: {name}（现有: {wb.sheetnames}）")
        ws = wb[name]
        rows = list(ws.iter_rows(values_only=True))
        if not rows:
            raise SystemExit(f"sheet 为空: {name}")
        out[name] = rows[1:]
    return out


# ---------------------------------------------------------------------------
# 规划（纯函数，无 IO）
# ---------------------------------------------------------------------------


def _split_multi(value: Any) -> list[str]:
    """'PEK、PKX' → ['PEK', 'PKX']；单个码原样返回。"""
    text = str(value or "").strip()
    if not text:
        return []
    parts = [p.strip() for p in text.replace("，", "、").split("、")]
    return [p for p in parts if p]


def _is_city_plus_code(alias: str, city: str) -> bool:
    """判断别名是否为「城市名 + IATA 码」拼接（如 "北京PKX"）。这类不是真实叫法。"""
    text = str(alias or "").strip()
    if not text.startswith(city):
        return False
    tail = text[len(city):]
    return len(tail) == 3 and tail.isalpha() and tail.isupper()


def build_aliases_airport(name: str, city: str) -> list[str]:
    """机场别名：常见叫法。

    例：成都天府国际机场 → 成都天府机场 / 成都天府 / 天府国际机场 / 天府
        上海虹桥国际机场 → 上海虹桥机场 / 虹桥机场 / 虹桥
    """
    out: list[str] = []
    core = name.replace("国际机场", "").replace("国际", "")
    core_no_airport = core.replace("机场", "")
    cands = [
        f"{city}机场",
        name.replace("国际机场", "机场"),
        name.replace("国际机场", ""),
        core,
        core_no_airport,
    ]
    # 「成都天府国际机场」→ 去掉城市前缀后的简称「天府」
    if city and core_no_airport.startswith(city):
        short = core_no_airport[len(city):]
        if short:
            cands.append(short)
    # 「上海虹桥国际机场」→ 「虹桥国际机场」→ 简称「虹桥」
    if city and core.startswith(city):
        short = core[len(city):]
        if short:
            cands.append(short)
    for cand in cands:
        cand = str(cand or "").strip()
        if cand and cand not in out and cand != name and len(cand) >= 2:
            out.append(cand)
    return out


def plan_import(
    sheets: dict[str, list[tuple[Any, ...]]],
    *,
    existing_airports: dict[str, dict[str, Any]] | None = None,
    existing_cities: dict[str, dict[str, Any]] | None = None,
    service_airports: set[str] | None = None,
) -> ImportPlan:
    """从 Excel 行规划出目标 city_kb / airport_kb 行。**纯函数，无 IO。**

    Args:
        sheets: read_sheets() 的返回值。
        existing_airports: DB 现存 airport_kb，键为 airport_code。
        existing_cities: DB 现存 city_kb，键为 city_code。
        service_airports: airport_services 里**真有行**的 airport_code 集合。

    Returns:
        ImportPlan
    """
    existing_airports = existing_airports or {}
    existing_cities = existing_cities or {}
    service_airports = service_airports or set()

    plan = ImportPlan()

    # --- 1) 城市清单 → city_kb ---
    # 城市顺序按 sheet 原序（稳定，便于 diff）
    city_rows: list[tuple[str, list[str], list[str]]] = []  # (城市, 机场码列表, 机场名列表)
    for row in sheets.get(SHEET_CITIES, []):
        city = str(row[0] or "").strip()
        if not city:
            continue
        codes = _split_multi(row[2])
        names = [n.strip() for n in str(row[1] or "").split("、") if n.strip()]
        city_rows.append((city, codes, names))

    # 城市 → city_code：单机场城市用机场码；多机场城市用首个机场码；北京用 BJS
    city_code_of: dict[str, str] = {}
    for city, codes, _names in city_rows:
        if city == "北京":
            city_code_of[city] = BEIJING_CITY_CODE
            continue
        if not codes:
            plan.warnings.append(f"城市 {city} 无 IATA 码，跳过")
            continue
        city_code_of[city] = codes[0]

    # 北京的 BJS 已存在于 DB → 保留原 aliases
    for city, codes, _names in city_rows:
        code = city_code_of.get(city)
        if not code:
            continue
        prev = existing_cities.get(code) or {}
        # 确定性重建 aliases：保留 DB 里的旧别名，但剔除「城市名+IATA 码」这种拼接垃圾
        # （如 "北京PKX"、"甘孜GZG"），它不是任何真实叫法。
        aliases = [
            a
            for a in (prev.get("aliases") or [])
            if a and not _is_city_plus_code(a, city)
        ]
        if city == "北京" and "京" not in aliases:
            aliases.append("京")
        # 多机场城市：把其它机场名也作为城市别名（如「北京大兴国际机场」）
        for extra_name in _names[1:]:
            if extra_name and extra_name not in aliases:
                aliases.append(extra_name)
        plan.cities.append(
            CityPlan(
                city_code=code,
                name=city,
                aliases=aliases,
                country_code="CN",
                is_active=True,
            )
        )
        if code in existing_cities:
            plan.updated_cities.append(code)
            plan.keep_aliases_city[code] = list(prev.get("aliases") or [])

    # --- 2) 现有机场(286) → airport_kb ---
    for row in sheets.get(SHEET_AIRPORTS, []):
        city = str(row[0] or "").strip()
        name = str(row[1] or "").strip()
        code = str(row[2] or "").strip().upper()
        if not code:
            plan.warnings.append(f"机场 {name}（{city}）无 IATA 码，跳过")
            continue
        ccode = city_code_of.get(city)
        if not ccode:
            # 城市不在城市清单里 → 机场无法挂城市（FK），跳过并告警
            plan.warnings.append(f"机场 {code}（{city}）所属城市不在城市清单，跳过")
            continue
        prev = existing_airports.get(code) or {}
        has_services = bool(prev.get("has_services")) or (code in service_airports)
        # 别名 = 库里的旧别名 ∪ 按 Excel 机场名生成的简称，剔除「城市名+IATA 码」拼接垃圾
        aliases: list[str] = []
        for cand in list(prev.get("aliases_airport") or []) + build_aliases_airport(name, city):
            cand = str(cand or "").strip()
            if not cand or cand in aliases or _is_city_plus_code(cand, city):
                continue
            aliases.append(cand)
        plan.airports.append(
            AirportPlan(
                airport_code=code,
                name=name,
                city=city,
                city_code=ccode,
                has_services=has_services,
                aliases_airport=aliases,
                open_rule=str(prev.get("open_rule") or ""),
                lng=prev.get("lng"),
                lat=prev.get("lat"),
                coord_source=str(prev.get("coord_source") or ""),
                updated_at=str(prev.get("updated_at") or ""),
                doc_version=str(prev.get("doc_version") or ""),
            )
        )
        if code in existing_airports:
            plan.updated_airports.append(code)
            plan.keep_has_services[code] = bool(prev.get("has_services"))
            plan.keep_aliases_airport[code] = list(prev.get("aliases_airport") or [])

    # --- 3) 一致性自检 ---
    # city_kb.city_code 必须唯一
    seen: dict[str, str] = {}
    for c in plan.cities:
        if c.city_code in seen:
            plan.warnings.append(f"city_code 冲突: {c.city_code} 同时用于 {seen[c.city_code]} 和 {c.name}")
        seen[c.city_code] = c.name
    # 甘孜/康定 特例：城市名统一为「甘孜」
    for c in plan.cities:
        if c.city_code == "KGT":
            c.name = "甘孜"
            if "康定" not in c.aliases:
                c.aliases.append("康定")
    for a in plan.airports:
        if a.airport_code == "KGT":
            a.city = "甘孜"
            if "康定机场" not in a.aliases_airport:
                a.aliases_airport.append("康定机场")
    # 西宁机场名按表更新
    for a in plan.airports:
        if a.airport_code == "XNN":
            a.name = "西宁曹家堡国际机场"

    return plan


# ---------------------------------------------------------------------------
# 应用到 DB
# ---------------------------------------------------------------------------


def _dsn() -> str:
    try:
        from app.config import get_settings

        return str(get_settings().database_url)
    except Exception:  # pragma: no cover
        import os

        return os.environ.get(
            "DATABASE_URL", "postgresql://qa:qa123@127.0.0.1:5432/travel_qa"
        )  # 本地兜底；生产必须由 DATABASE_URL 提供


def apply_plan(plan: ImportPlan, *, dsn: str | None = None) -> dict[str, int]:
    """把计划写入 Postgres（幂等 upsert）。返回各表影响行数。"""
    import psycopg

    conn = psycopg.connect(dsn or _dsn(), autocommit=False)
    try:
        with conn.cursor() as cur:
            # --- city_kb ---
            for c in plan.cities:
                cur.execute(
                    """
                    INSERT INTO city_kb (city_code, name, aliases, country_code, is_active)
                    VALUES (%s, %s, %s, %s, %s)
                    ON CONFLICT (city_code) DO UPDATE SET
                        name = EXCLUDED.name,
                        aliases = EXCLUDED.aliases,
                        country_code = EXCLUDED.country_code,
                        is_active = EXCLUDED.is_active
                    """,
                    (c.city_code, c.name, c.aliases, c.country_code, c.is_active),
                )
            cur.execute("SELECT count(*) FROM city_kb")
            city_total = int(cur.fetchone()[0])

            # --- airport_kb ---
            for a in plan.airports:
                cur.execute(
                    """
                    INSERT INTO airport_kb (
                        airport_code, name, city, city_code, has_services,
                        aliases_airport, open_rule, lng, lat, updated_at,
                        doc_version, coord_source
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (airport_code) DO UPDATE SET
                        name = EXCLUDED.name,
                        city = EXCLUDED.city,
                        city_code = EXCLUDED.city_code,
                        has_services = EXCLUDED.has_services,
                        aliases_airport = EXCLUDED.aliases_airport,
                        open_rule = EXCLUDED.open_rule,
                        lng = EXCLUDED.lng,
                        lat = EXCLUDED.lat,
                        coord_source = EXCLUDED.coord_source
                    """,
                    (
                        a.airport_code, a.name, a.city, a.city_code, a.has_services,
                        a.aliases_airport, a.open_rule, a.lng, a.lat, a.updated_at,
                        a.doc_version, a.coord_source,
                    ),
                )
            cur.execute("SELECT count(*) FROM airport_kb")
            airport_total = int(cur.fetchone()[0])

        conn.commit()
    finally:
        conn.close()
    return {"city_kb": city_total, "airport_kb": airport_total}


def _load_existing(dsn: str | None = None) -> tuple[dict, dict, set[str]]:
    """读 DB 现存 airport_kb / city_kb / 有设施的机场集合。"""
    import psycopg
    from psycopg.rows import dict_row

    conn = psycopg.connect(dsn or _dsn(), autocommit=True)
    try:
        with conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                "SELECT airport_code, name, city, city_code, has_services, "
                "aliases_airport, open_rule, lng, lat, updated_at, doc_version, "
                "coord_source "
                "FROM airport_kb"
            )
            airports = {r["airport_code"]: dict(r) for r in cur.fetchall()}
            cur.execute("SELECT city_code, name, aliases, country_code, is_active FROM city_kb")
            cities = {r["city_code"]: dict(r) for r in cur.fetchall()}
            cur.execute("SELECT DISTINCT airport_code FROM airport_services")
            svc = {r["airport_code"] for r in cur.fetchall()}
    finally:
        conn.close()
    return airports, cities, svc


def main() -> None:
    ap = argparse.ArgumentParser(description="导入机场/城市 IATA 汇总表到 airport_kb / city_kb")
    ap.add_argument("--xlsx", default=str(DEFAULT_XLSX), help="Excel 路径")
    ap.add_argument("--apply", action="store_true", help="真写入 DB（默认 dry-run）")
    args = ap.parse_args()

    xlsx = Path(args.xlsx)
    if not xlsx.is_file():
        raise SystemExit(f"找不到文件: {xlsx}")

    sheets = read_sheets(xlsx)
    airports, cities, svc = _load_existing()
    plan = plan_import(
        sheets,
        existing_airports=airports,
        existing_cities=cities,
        service_airports=svc,
    )

    print(f"源文件: {xlsx}")
    print(f"忽略的 sheet: {', '.join(SHEETS_IGNORED)}")
    print(f"城市计划: {len(plan.cities)} 行（其中更新 {len(plan.updated_cities)}）")
    print(f"机场计划: {len(plan.airports)} 行（其中更新 {len(plan.updated_airports)}）")
    if plan.warnings:
        print(f"告警 {len(plan.warnings)} 条:")
        for w in plan.warnings[:20]:
            print(f"   ! {w}")
    print(f"has_services=true 的机场: {sorted(a.airport_code for a in plan.airports if a.has_services)}")
    print(f"多机场城市 city_code: " + ", ".join(
        f"{c.name}={c.city_code}" for c in plan.cities
        if len([a for a in plan.airports if a.city == c.name]) > 1
    ))

    if not args.apply:
        print("\n[dry-run] 未写库。加 --apply 执行写入。")
        return

    stats = apply_plan(plan)
    print(f"\n[apply] city_kb={stats['city_kb']} 行, airport_kb={stats['airport_kb']} 行")


if __name__ == "__main__":
    main()
