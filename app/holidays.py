"""中国法定节假日与调休（内置表）。

数据来源（国务院办公厅通知原文）
--------------------------------
- 2026：国办发明电〔2025〕7号（2025-11-04 发布）
  https://www.gov.cn/zhengce/zhengceku/202511/content_7047091.htm
- 2027：国办发明电〔2026〕10号（2026-11-05 发布）
  https://www.gov.cn/zhengce/content/202611/content_7085101.htm

三种日期要分清
--------------
- **holiday**（放假区间）：整个区间内都不上班。
- **statutory**（法定节假日核心日）：区间内真正属于法定节假日的那些天
  （景区在法定节假日往往调整开放/闭馆，判断「景区那天开不开」看这个）。
- **makeup_workday**（调休上班日）：周末但要上班（如 2026-02-14 周六上班）——
  这天**不是**休息日，行程排景点要按工作日对待。

⚠️ 表外年份
-----------
`holiday_known=False` —— 调用方**不得**把「表里没有」当成「没有节假日」。
返回的 `day_type` 只会是 `normal` / `weekend`，不会谎称 `holiday`。
"""

from __future__ import annotations

from datetime import date, timedelta
from typing import Any

# --- 内置数据 --------------------------------------------------------------

# year -> (holiday_ranges, statutory_ranges, makeup_workdays)
#   holiday_ranges   : [(name, start, end)]，end 含当天
#   statutory_ranges : [(name, start, end)]，法定节假日本体
#   makeup_workdays  : ["YYYY-MM-DD", ...] 调休上班日
_HOLIDAY_TABLE: dict[int, dict[str, Any]] = {
    2026: {
        "ranges": [
            ("元旦", "2026-01-01", "2026-01-03"),
            ("春节", "2026-02-15", "2026-02-23"),
            ("清明节", "2026-04-04", "2026-04-06"),
            ("劳动节", "2026-05-01", "2026-05-05"),
            ("端午节", "2026-06-19", "2026-06-21"),
            ("中秋节", "2026-09-25", "2026-09-27"),
            ("国庆节", "2026-10-01", "2026-10-07"),
        ],
        "statutory": [
            ("元旦", "2026-01-01", "2026-01-01"),
            ("春节", "2026-02-16", "2026-02-19"),
            ("清明节", "2026-04-05", "2026-04-05"),
            ("劳动节", "2026-05-01", "2026-05-02"),
            ("端午节", "2026-06-19", "2026-06-19"),
            ("中秋节", "2026-09-25", "2026-09-25"),
            ("国庆节", "2026-10-01", "2026-10-03"),
        ],
        "makeup_workdays": [
            "2026-01-04",
            "2026-02-14",
            "2026-02-28",
            "2026-05-09",
            "2026-09-20",
            "2026-10-10",
        ],
    },
    2027: {
        "ranges": [
            ("元旦", "2027-01-01", "2027-01-03"),
            ("春节", "2027-02-05", "2027-02-13"),
            ("清明节", "2027-04-03", "2027-04-05"),
            ("劳动节", "2027-05-01", "2027-05-05"),
            ("端午节", "2027-06-09", "2027-06-09"),
            ("中秋节", "2027-09-15", "2027-09-15"),
            ("国庆节", "2027-10-01", "2027-10-07"),
        ],
        "statutory": [
            ("元旦", "2027-01-01", "2027-01-01"),
            ("春节", "2027-02-05", "2027-02-08"),
            ("清明节", "2027-04-05", "2027-04-05"),
            ("劳动节", "2027-05-01", "2027-05-02"),
            ("端午节", "2027-06-09", "2027-06-09"),
            ("中秋节", "2027-09-15", "2027-09-15"),
            ("国庆节", "2027-10-01", "2027-10-03"),
        ],
        "makeup_workdays": [
            "2027-01-31",
            "2027-02-14",
            "2027-05-08",
            "2027-09-26",
            "2027-10-09",
        ],
    },
}

# 名称别名 → 规范名（用户口语 / 工具入参用）
_HOLIDAY_ALIASES: dict[str, str] = {
    "元旦": "元旦",
    "春节": "春节",
    "过年": "春节",
    "新年": "春节",
    "除夕": "春节",
    "清明": "清明节",
    "清明节": "清明节",
    "劳动节": "劳动节",
    "五一": "劳动节",
    "五一": "劳动节",
    "端午": "端午节",
    "端午节": "端午节",
    "中秋": "中秋节",
    "中秋节": "中秋节",
    "国庆": "国庆节",
    "国庆节": "国庆节",
    "十一": "国庆节",
}

# 常见口语节日 → 近似公历日期（只用于「用户只说节日名」时的年份内定位）
# 值：该节日在「表内年份」里的典型公历月日（仅作兜底，且会标注 uncertain）
_HOLIDAY_APPROX: dict[str, tuple[int, int]] = {
    "元旦": (1, 1),
    "春节": (2, 17),
    "清明节": (4, 5),
    "劳动节": (5, 1),
    "端午节": (6, 19),
    "中秋节": (9, 25),
    "国庆节": (10, 1),
}


def _parse(text: str) -> date:
    from datetime import datetime

    return datetime.strptime(text, "%Y-%m-%d").date()


def known_years() -> list[int]:
    return sorted(_HOLIDAY_TABLE)


def table_known(year: int) -> bool:
    return int(year) in _HOLIDAY_TABLE


def normalize_holiday_name(name: str) -> str:
    """把口语节日名规范化；无法识别返回空串。"""
    key = str(name or "").strip()
    if not key:
        return ""
    if key in _HOLIDAY_ALIASES:
        return _HOLIDAY_ALIASES[key]
    for alias, canon in _HOLIDAY_ALIASES.items():
        if alias and alias in key:
            return canon
    return ""


def holiday_ranges(year: int) -> list[tuple[str, date, date]]:
    """该年放假区间列表 `[(name, start, end)]`。表外年份返回空。"""
    entry = _HOLIDAY_TABLE.get(int(year))
    if not entry:
        return []
    return [(name, _parse(s), _parse(e)) for name, s, e in entry["ranges"]]


def statutory_ranges(year: int) -> list[tuple[str, date, date]]:
    """该年法定节假日核心日区间。表外年份返回空。"""
    entry = _HOLIDAY_TABLE.get(int(year))
    if not entry:
        return []
    return [(name, _parse(s), _parse(e)) for name, s, e in entry["statutory"]]


def makeup_workdays(year: int) -> list[date]:
    """该年调休上班日（周末但上班）。表外年份返回空。"""
    entry = _HOLIDAY_TABLE.get(int(year))
    if not entry:
        return []
    return [_parse(d) for d in entry["makeup_workdays"]]


def find_holiday(d: date) -> tuple[str, str]:
    """返回 `(holiday_name, day_type)`。

    day_type 取值：
      - `holiday`        放假区间内
      - `makeup_workday` 调休上班日（周末但上班）
      - `weekend`        普通周末
      - `workday`        普通工作日
    """
    y = int(d.year)
    entry = _HOLIDAY_TABLE.get(y)
    if entry is None:
        # 表外年份：只能给 normal / weekend，绝不谎称 holiday
        return ("", "weekend" if d.weekday() >= 5 else "workday")

    for name, start, end in holiday_ranges(y):
        if start <= d <= end:
            return (name, "holiday")
    if d in makeup_workdays(y):
        return ("", "makeup_workday")
    return ("", "weekend" if d.weekday() >= 5 else "workday")


def in_statutory(d: date) -> tuple[bool, str]:
    """是否法定节假日本体；返回 `(是否, 节日名)`。"""
    for name, start, end in statutory_ranges(int(d.year)):
        if start <= d <= end:
            return (True, name)
    return (False, "")


def is_workday(d: date) -> bool:
    """这天是否上班（调休上班日也算上班）。"""
    return find_holiday(d)[1] in ("workday", "makeup_workday")


def is_rest_day(d: date) -> bool:
    """这天是否休息（含放假区间与普通周末）。"""
    return not is_workday(d)


def describe_day(d: date) -> dict[str, Any]:
    """一天的完整描述（供工具返回与提示词注入）。"""
    from app.clock import is_weekend as _is_weekend
    from app.clock import weekday_cn as _weekday_cn

    name, day_type = find_holiday(d)
    statutory, statutory_name = in_statutory(d)
    known = table_known(int(d.year))
    return {
        "date": d.strftime("%Y-%m-%d"),
        "weekday": _weekday_cn(d),
        "is_weekend": _is_weekend(d),
        "day_type": day_type,
        "holiday_name": name or None,
        "is_statutory_holiday": statutory,
        "statutory_holiday_name": statutory_name or None,
        "is_workday": is_workday(d),
        "holiday_known": known,
    }


def resolve_holiday_date(
    name: str,
    year: int,
    *,
    base: date | None = None,
) -> dict[str, Any]:
    """把节日名解析成具体日期。

    优先落在**法定节假日核心日**（景区最可能调整的那个日），
    找不到再退到近似公历日。

    ⚠️ `base` 缺省用「今天所在年」。若该年该节日已过，
    自动顺延到**下一年**的同一天 —— 用户说「国庆」时想要的是
    「下一个国庆」，不是刚过去的那个。
    """
    canon = normalize_holiday_name(name)
    if not canon:
        return {"ok": False, "error": f"unknown_holiday:{name}"}

    start_year = int(year)
    if not table_known(start_year):
        return {
            "ok": False,
            "error": f"holiday_table_missing_year:{start_year}",
            "holiday_name": canon,
        }

    # 从 start_year 起逐年找，取第一个「法定核心日 ≥ base」的
    search_from = base if base is not None else None
    for y in range(start_year, start_year + 3):
        if not table_known(y):
            break
        candidates: list[tuple[date, str, str]] = []
        for hname, s, _e in statutory_ranges(y):
            if hname == canon:
                candidates.append((s, "statutory", "exact"))
        for hname, s, _e in holiday_ranges(y):
            if hname == canon and not any(c[0] == s for c in candidates):
                candidates.append((s, "holiday_range_start", "exact"))

        if candidates:
            candidates.sort(key=lambda c: c[0])
            if search_from is not None:
                future = [c for c in candidates if c[0] >= search_from]
                if future:
                    picked = future[0]
                    return {
                        "ok": True,
                        "holiday_name": canon,
                        "date": picked[0].strftime("%Y-%m-%d"),
                        "exact": True,
                        "source": picked[1],
                    }
                # 该年已过 → 继续找下一年
                continue
            picked = candidates[0]
            return {
                "ok": True,
                "holiday_name": canon,
                "date": picked[0].strftime("%Y-%m-%d"),
                "exact": True,
                "source": picked[1],
            }

    # 退化：近似公历日（仅在没有精确表时）
    approx = _HOLIDAY_APPROX.get(canon)
    if approx:
        month, day = approx
        for y in range(start_year, start_year + 3):
            if not table_known(y):
                continue
            try:
                cand = date(y, month, day)
            except ValueError:
                return {"ok": False, "error": f"holiday_date_invalid:{canon}"}
            if search_from is not None and cand < search_from:
                continue
            return {
                "ok": True,
                "holiday_name": canon,
                "date": cand.strftime("%Y-%m-%d"),
                "exact": False,
                "source": "approximate",
            }

    return {"ok": False, "error": f"unknown_holiday:{name}"}


def next_holiday(
    base: date,
    *,
    within_days: int = 400,
) -> dict[str, Any] | None:
    """从 base 起最近的一个法定节假日（不含 base 当天）。"""
    for offset in range(1, int(within_days) + 1):
        cand = base + timedelta(days=offset)
        for name, start, _end in statutory_ranges(cand.year):
            if start == cand:
                return {
                    "holiday_name": name,
                    "date": cand.strftime("%Y-%m-%d"),
                    "days_until": offset,
                }
    return None
