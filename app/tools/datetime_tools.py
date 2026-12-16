"""本地时间工具 —— 旅行/航空域的「现在」与「日期解析」入口。

为什么需要
----------
改造前，全站唯一的时间工具是 `variflight_get_today_date`，它是**飞常准远端
MCP 工具**：要网络 + API Key，key 没配就返回 `variflight_not_configured`
—— 「今天几号」直接失败。而且它语义上属于航空域，旅行域要用得跨域调远端。

本模块提供**纯本地、零网络、零计费**的时间能力：
- `get_current_datetime`  当前时刻（日期 + 星期 + 周末 + 节假日）
- `resolve_travel_date`   把「明天 / 下周末 / 3天后 / 国庆」解析成绝对日期 + 星期

节假日判断走内置表（`app/holidays.py`，数据源为国务院办公厅通知原文）。

时区
----
统一走 `app/clock.py`（默认 `Asia/Shanghai`）。容器 TZ 通常是 UTC，若直接用
`datetime.now()`，北京时间 00:00–08:00 之间「今天」会算成昨天。

与 `variflight_get_today_date` 的关系
------------------------------------
本模块注册的工具**取代**远端实现：保留同名注册项 `variflight_get_today_date`
（远端 MCP 工具集是固定的，schema parity 测试要求名称/参数一致），
但 handler 改走本地时钟 —— 省一次网络往返，key 未配也能用。
"""

from __future__ import annotations

import re
from datetime import date, timedelta
from typing import Any

from app.clock import describe_now, is_weekend, parse_date, weekday_cn
from app.holidays import (
    describe_day,
    next_holiday,
    normalize_holiday_name,
    resolve_holiday_date,
    table_known,
)

# --- 相对日期表达 ----------------------------------------------------------

# 「今天/今日/当天」「明天/明日」「后天」「大后天」「昨天/昨日」
_REL_DAYS: tuple[tuple[str, int], ...] = (
    ("大后天", 3),
    ("后天", 2),
    ("明天", 1),
    ("明日", 1),
    ("今天", 0),
    ("今日", 0),
    ("当天", 0),
    ("昨天", -1),
    ("昨日", -1),
)

# 「N天后 / N天以后」「N天前」
_AFTER_RE = re.compile(r"(\d{1,3})\s*天(?:以)?后")
_BEFORE_RE = re.compile(r"(\d{1,3})\s*天(?:以)?前")

# 「本周X / 下周X / 这周X / 周X / 星期X」
_WEEKDAY_TOKEN: dict[str, int] = {
    "一": 0,
    "二": 1,
    "三": 2,
    "四": 3,
    "五": 4,
    "六": 5,
    "日": 6,
    "天": 6,
}
_WEEK_CN_RE = re.compile(
    r"(下{0,1}个?周|这周|本周|上{0,1}个?周|星期|礼拜)\s*([一二三四五六日天])"
)
_BARE_WEEKDAY_RE = re.compile(r"(?:周|星期|礼拜)\s*([一二三四五六日天])")

# 「下周末」「本周末」「周末」
_WEEKEND_RE = re.compile(r"(下{0,1}|本|这)?\s*周末")

# 「N号」「N日」（本月）
_DAY_OF_MONTH_RE = re.compile(r"(\d{1,2})\s*[号日](?!\d)")

# 「下个月」「下月」
_NEXT_MONTH_RE = re.compile(r"下(?:个)?月")


def _shift_weekday(base: date, target_wd: int, *, week_offset: int) -> date:
    """把 base 移到目标星期几；week_offset: 0=本周, 1=下周, -1=上周。

    语义约定（对齐中文习惯）：
      - 「本周X」= 本周内该 X（含已过去的日子）
      - 「下周X」= 下一个自然周的该 X
      - 「周X」/「星期X」= 最近的、尚未到来的该 X
    """
    if week_offset == 1:
        # 下周：下一个自然周（周一为界）
        monday = base - timedelta(days=base.weekday()) + timedelta(days=7)
        return monday + timedelta(days=target_wd)
    if week_offset == -1:
        monday = base - timedelta(days=base.weekday()) - timedelta(days=7)
        return monday + timedelta(days=target_wd)
    if week_offset == 0:
        # 本周：该周内的该 X
        monday = base - timedelta(days=base.weekday())
        return monday + timedelta(days=target_wd)
    # 未指定周：最近的未到来的该 X
    delta = (target_wd - base.weekday()) % 7
    return base + timedelta(days=delta)


def _week_offset_from_token(token: str) -> int | None:
    """从「下周/本周/这周/上周/周」推出周偏移。"""
    if token.startswith("下"):
        return 1
    if token.startswith("上"):
        return -1
    if token.startswith("这") or token.startswith("本"):
        return 0
    return None


def _resolve_expr(
    expr: str,
    base: date,
) -> dict[str, Any]:
    """把日期表达解析成绝对日期。返回 `{ok, date, matched, ...}`。"""
    q = str(expr or "").strip()
    if not q:
        return {"ok": False, "error": "empty_expression"}

    # 1) 节日名（春节 / 国庆 / 五一 …）
    for token in ("元旦", "春节", "过年", "新年", "除夕", "清明", "劳动节", "五一", "端午", "中秋", "国庆", "十一"):
        if token in q:
            canon = normalize_holiday_name(token)
            if canon:
                res = resolve_holiday_date(canon, base.year, base=base)
                if res.get("ok"):
                    return {
                        "ok": True,
                        "date": res["date"],
                        "matched": token,
                        "kind": "holiday",
                        "holiday_name": canon,
                        "exact": bool(res.get("exact")),
                    }
                return {
                    "ok": False,
                    "error": res.get("error") or "holiday_resolve_failed",
                    "matched": token,
                    "kind": "holiday",
                    "holiday_name": canon,
                }

    # 2) 绝对日期 YYYY-MM-DD
    m = re.search(r"(\d{4})[-/年](\d{1,2})[-/月](\d{1,2})", q)
    if m:
        try:
            d = date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        except ValueError:
            return {"ok": False, "error": "invalid_absolute_date", "matched": m.group(0)}
        return {"ok": True, "date": d.strftime("%Y-%m-%d"), "matched": m.group(0), "kind": "absolute"}

    # 3) 月日（缺年份 → 取 base 年；过去则顺延到明年）
    m = re.search(r"(\d{1,2})\s*月\s*(\d{1,2})\s*[日号]?", q)
    if m:
        try:
            cand = date(base.year, int(m.group(1)), int(m.group(2)))
        except ValueError:
            return {"ok": False, "error": "invalid_month_day", "matched": m.group(0)}
        if cand < base:
            cand = date(base.year + 1, int(m.group(1)), int(m.group(2)))
        return {
            "ok": True,
            "date": cand.strftime("%Y-%m-%d"),
            "matched": m.group(0),
            "kind": "month_day",
        }

    # 4) N 天后 / N 天前
    m = _AFTER_RE.search(q)
    if m:
        d = base + timedelta(days=int(m.group(1)))
        return {"ok": True, "date": d.strftime("%Y-%m-%d"), "matched": m.group(0), "kind": "after_days"}
    m = _BEFORE_RE.search(q)
    if m:
        d = base - timedelta(days=int(m.group(1)))
        return {"ok": True, "date": d.strftime("%Y-%m-%d"), "matched": m.group(0), "kind": "before_days"}

    # 5) 周末
    m = _WEEKEND_RE.search(q)
    if m:
        token = m.group(1) or ""
        # 「下周末」= 下个自然周的周六；「本周末」= 本周剩下的最近一个周末
        monday = base - timedelta(days=base.weekday())
        if token.startswith("下"):
            target = monday + timedelta(days=7 + 5)  # 下周周六
        else:
            # 本周末：本周六；若已过周六则下周
            target = monday + timedelta(days=5)
            if target < base:
                target = target + timedelta(days=7)
        return {
            "ok": True,
            "date": target.strftime("%Y-%m-%d"),
            "matched": m.group(0),
            "kind": "weekend",
        }

    # 6) 周X / 下周X / 本周X / 星期X
    m = _WEEK_CN_RE.search(q)
    if m:
        token = m.group(1)
        target_wd = _WEEKDAY_TOKEN[m.group(2)]
        offset = _week_offset_from_token(token)
        if offset is None:
            offset = 0 if token in ("本周", "这周", "本", "这") else None
        d = _shift_weekday(base, target_wd, week_offset=offset if offset is not None else -2)
        return {
            "ok": True,
            "date": d.strftime("%Y-%m-%d"),
            "matched": m.group(0),
            "kind": "weekday",
        }

    # 7) 裸「周X / 星期X」（最近的未到来的）
    m = _BARE_WEEKDAY_RE.search(q)
    if m:
        target_wd = _WEEKDAY_TOKEN[m.group(1)]
        d = _shift_weekday(base, target_wd, week_offset=-2)
        return {
            "ok": True,
            "date": d.strftime("%Y-%m-%d"),
            "matched": m.group(0),
            "kind": "weekday",
        }

    # 8) 相对天（今天/明天/后天…）
    for token, delta in _REL_DAYS:
        if token in q:
            d = base + timedelta(days=delta)
            return {
                "ok": True,
                "date": d.strftime("%Y-%m-%d"),
                "matched": token,
                "kind": "relative_day",
            }

    # 9) 本月 N 号
    m = _DAY_OF_MONTH_RE.search(q)
    if m:
        day_num = int(m.group(1))
        try:
            cand = date(base.year, base.month, day_num)
        except ValueError:
            return {"ok": False, "error": "invalid_day_of_month", "matched": m.group(0)}
        if cand < base:
            # 跨月：下个月同一天（用下个月天数兜底）
            nxt = (base.replace(day=1) + timedelta(days=32)).replace(day=1)
            try:
                cand = nxt.replace(day=day_num)
            except ValueError:
                return {"ok": False, "error": "invalid_day_of_month", "matched": m.group(0)}
        return {
            "ok": True,
            "date": cand.strftime("%Y-%m-%d"),
            "matched": m.group(0),
            "kind": "day_of_month",
        }

    # 10) 下个月（取下月 1 号）
    if _NEXT_MONTH_RE.search(q):
        nxt = (base.replace(day=1) + timedelta(days=32)).replace(day=1)
        return {
            "ok": True,
            "date": nxt.strftime("%Y-%m-%d"),
            "matched": "下月",
            "kind": "next_month",
        }

    return {"ok": False, "error": "unrecognized_date_expression"}


def resolve_travel_date(
    expr: str,
    base: date | None = None,
) -> dict[str, Any]:
    """把日期表达解析成绝对日期 + 星期/节假日信息。

    参数
    ----
    expr : 日期表达，如「明天」「下周末」「3天后」「12月20日」「国庆」
    base : 基准日（默认应用时区的今天）

    返回
    ----
    dict，含 `date`（YYYY-MM-DD）、`weekday`、`is_weekend`、`day_type`、
    `holiday_name`、`is_workday`、`day_offset`（相对 base 的天数差）。
    """
    from app.clock import today as clock_today

    base_d = base or clock_today()
    res = _resolve_expr(expr, base_d)
    if not res.get("ok"):
        return {
            "ok": False,
            "error": res.get("error") or "date_resolve_failed",
            "expression": str(expr or ""),
            "base_date": base_d.strftime("%Y-%m-%d"),
        }

    d = parse_date(res["date"]) or base_d
    day = describe_day(d)
    return {
        "ok": True,
        "expression": str(expr or ""),
        "base_date": base_d.strftime("%Y-%m-%d"),
        "date": d.strftime("%Y-%m-%d"),
        "weekday": weekday_cn(d),
        "is_weekend": is_weekend(d),
        "day_type": day["day_type"],
        "holiday_name": day["holiday_name"],
        "is_statutory_holiday": day["is_statutory_holiday"],
        "is_workday": day["is_workday"],
        "holiday_known": day["holiday_known"],
        "day_offset": (d - base_d).days,
        "matched": res.get("matched"),
        "kind": res.get("kind"),
        "exact": res.get("exact", True),
    }


# --- 工具 handler -----------------------------------------------------------


def _handle_get_current_datetime(args: dict[str, Any], _ctx: Any) -> dict[str, Any]:
    """当前时刻（日期 + 星期 + 周末 + 节假日）。"""
    info = describe_now()
    return {"ok": True, **info}


def _handle_resolve_travel_date(args: dict[str, Any], _ctx: Any) -> dict[str, Any]:
    """把日期表达解析成绝对日期。"""
    expr = str(args.get("expression") or args.get("expr") or "").strip()
    if not expr:
        return {"ok": False, "error": "missing_expression"}
    base = parse_date(str(args.get("base_date") or ""))
    return resolve_travel_date(expr, base)


def _handle_get_holiday_info(args: dict[str, Any], _ctx: Any) -> dict[str, Any]:
    """某一天的节假日/工作日属性；不带参数则返回最近的节假日。"""
    from app.clock import today as clock_today

    raw = str(args.get("date") or "").strip()
    d = parse_date(raw) if raw else None
    if raw and d is None:
        return {"ok": False, "error": f"invalid_date:{raw}"}

    if d is None:
        base = today = clock_today()
        nxt = next_holiday(base)
        return {
            "ok": True,
            "today": describe_day(base),
            "next_holiday": nxt,
            "known_years": sorted(_known_years()),
        }

    return {
        "ok": True,
        "day": describe_day(d),
        "holiday_known": table_known(d.year),
        "known_years": sorted(_known_years()),
    }


def _known_years() -> list[int]:
    from app.holidays import known_years

    return known_years()


# --- 注册 -------------------------------------------------------------------

_TZ_PARAM = {
    "type": "string",
    "description": (
        "可选时区名，如 Asia/Shanghai。不传则用应用时区（默认 Asia/Shanghai）。"
    ),
}


def _register() -> None:
    from app.tools.registry import ToolSpec, register

    register(
        ToolSpec(
            name="get_current_datetime",
            description=(
                "获取当前日期时间：日期、时间、星期几、是否周末、是否法定节假日/调休上班日。"
                "需要判断「今天/明天/本周几/是不是节假日」时调用本工具，"
                "禁止硬编码日期，也禁止凭记忆猜今天几号。"
            ),
            parameters={
                "type": "object",
                "properties": {"timezone": _TZ_PARAM},
                "required": [],
            },
            handler=_handle_get_current_datetime,
            source_kind="official",
            commit_level="realtime",
            source_name="本地时钟",
            tags=frozenset({"system", "date", "time"}),
            cost_units=0,
            cacheable=False,
            timeout_sec=2.0,
        )
    )

    register(
        ToolSpec(
            name="resolve_travel_date",
            description=(
                "把日期表达解析成绝对日期，返回日期 + 星期几 + 是否周末 + 是否节假日。"
                "支持：今天/明天/后天/昨天、N天后/N天前、本周X/下周X/周X/星期X、"
                "周末/下周末、X月X日、Y年M月D日，以及节日名（春节/国庆/五一/端午/中秋/清明）。"
                "用户只说月日或节日名时必须调用本工具确定年份与具体日期，禁止自行假设。"
            ),
            parameters={
                "type": "object",
                "properties": {
                    "expression": {
                        "type": "string",
                        "description": "日期表达，如「明天」「下周六」「12月20日」「国庆」。",
                    },
                    "base_date": {
                        "type": "string",
                        "description": (
                            "可选基准日 YYYY-MM-DD。默认今天。"
                            "多轮对话里要沿用上一轮日期时传这个。"
                        ),
                    },
                },
                "required": ["expression"],
            },
            handler=_handle_resolve_travel_date,
            source_kind="official",
            commit_level="realtime",
            source_name="本地时钟+内置节假日表",
            tags=frozenset({"system", "date", "time", "travel"}),
            cost_units=0,
            cacheable=False,
            timeout_sec=2.0,
        )
    )

    register(
        ToolSpec(
            name="get_holiday_info",
            description=(
                "查询某天是不是法定节假日/调休上班日/普通周末（内置国务院办公厅节假日表）。"
                "判断景区当天是否闭馆、是否适合出行时调用。"
                "不带 date 参数则返回今天的属性与最近的节假日。"
            ),
            parameters={
                "type": "object",
                "properties": {
                    "date": {
                        "type": "string",
                        "description": "日期 YYYY-MM-DD。省略则查今天。",
                    }
                },
                "required": [],
            },
            handler=_handle_get_holiday_info,
            source_kind="official",
            commit_level="committed",
            source_name="国务院办公厅节假日安排",
            tags=frozenset({"system", "date", "holiday"}),
            cost_units=0,
            cacheable=True,
            cache_ttl_sec=3600,
            timeout_sec=2.0,
        )
    )


_register()
