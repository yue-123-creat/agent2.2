"""统一时钟 —— 全应用唯一的「现在」来源。

为什么需要这个模块
------------------
改造前，代码库里取当前时间有 **5 种写法**：

| 位置 | 写法 | 日界 |
|---|---|---|
| `aviation/flight_search.py` | `datetime.now()`（naive） | 随服务器 TZ |
| `aviation/task_orchestrator.py` | `datetime.now()`（naive） | 随服务器 TZ |
| `tools/variflight_quota.py` | `datetime.now(timezone.utc)` | UTC 日界 = 北京 08:00 |
| `aviation/comfort_quota.py` | `datetime.now(timezone.utc)` | UTC 日界 = 北京 08:00 |
| `telemetry.py` / `quota/service.py` | `datetime.now(timezone.utc)` | UTC 日界 = 北京 08:00 |

容器里 TZ 通常是 UTC，于是「今天」在北京时间 **00:00–08:00** 之间是**昨天**。
用户问「今天几号」会拿到昨天的日期 —— 这不是理论问题，是每天 8 小时的窗口。

铁律
----
**所有面向用户 / 面向配额日界的「现在」都必须走 `app.clock`。**
业务代码里不允许再出现裸的 `datetime.now()`。

时区
----
默认 `Asia/Shanghai`（可在 `Settings.app_timezone` 覆盖）。若运行环境缺
tzdata（Windows + 无 tzdata 包），退化为固定 UTC+8 —— 中国无夏令时，
结果与 Asia/Shanghai 一致。
"""

from __future__ import annotations

import re
from datetime import date, datetime, timedelta, timezone, tzinfo
from typing import Any

# 中国无夏令时：缺 tzdata 时的等价兜底
_FALLBACK_TZ = timezone(timedelta(hours=8), name="CST")
_DEFAULT_TZ_NAME = "Asia/Shanghai"

_TZ_CACHE: dict[str, tzinfo] = {}


def _configured_tz_name() -> str:
    """读取配置时区；配置不可用时用默认。"""
    try:
        from app.config import get_settings

        name = str(getattr(get_settings(), "app_timezone", "") or "").strip()
        return name or _DEFAULT_TZ_NAME
    except Exception:  # pragma: no cover - 配置加载失败不能拖垮时间
        return _DEFAULT_TZ_NAME


def app_tz() -> tzinfo:
    """应用时区（带缓存）。"""
    name = _configured_tz_name()
    cached = _TZ_CACHE.get(name)
    if cached is not None:
        return cached
    tz: tzinfo
    try:
        from zoneinfo import ZoneInfo

        tz = ZoneInfo(name)
    except Exception:  # pragma: no cover - 缺 tzdata / 非法时区名
        tz = _FALLBACK_TZ
    _TZ_CACHE[name] = tz
    return tz


def now() -> datetime:
    """当前时间（tz-aware，应用时区）。"""
    return datetime.now(app_tz())


def today() -> date:
    """当前日期（应用时区）。"""
    return now().date()


def today_str() -> str:
    """当前日期 `YYYY-MM-DD`。"""
    return today().strftime("%Y-%m-%d")


def now_str() -> str:
    """当前时间 `YYYY-MM-DD HH:MM:SS`。"""
    return now().strftime("%Y-%m-%d %H:%M:%S")


def day_key(fmt: str = "%Y%m%d") -> str:
    """配额日界 key（应用时区）。"""
    return now().strftime(fmt)


def month_key(fmt: str = "%Y%m") -> str:
    """配额月界 key（应用时区）。"""
    return now().strftime(fmt)


def quota_reset_at(kind: str = "quota_daily") -> str:
    """额度恢复时刻（ISO8601，应用时区）。

    - 日额度 / 航班额度 → 次日 00:00
    - 月额度           → 下月 1 日 00:00
    - 会话轮次         → 空串（不会自动恢复，需开新会话）
    """
    n = now()
    if kind == "quota_monthly":
        year, month = (n.year + 1, 1) if n.month == 12 else (n.year, n.month + 1)
        reset = n.replace(
            year=year, month=month, day=1, hour=0, minute=0, second=0, microsecond=0
        )
    elif kind == "quota_session_turns":
        return ""
    else:
        reset = (n + timedelta(days=1)).replace(
            hour=0, minute=0, second=0, microsecond=0
        )
    return reset.isoformat()


def to_app_tz(dt: datetime) -> datetime:
    """把任意 datetime 转到应用时区（naive 视为已是本地时间）。"""
    if dt.tzinfo is None:
        return dt.replace(tzinfo=app_tz())
    return dt.astimezone(app_tz())


def parse_date(value: str) -> date | None:
    """解析 `YYYY-MM-DD` / `YYYY/M/D` / `YYYYMMDD`；失败返回 None。"""
    text = str(value or "").strip()
    if not text:
        return None
    for fmt in ("%Y-%m-%d", "%Y/%m/%d", "%Y%m%d"):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    return None


_BARE_DAY_RE = re.compile(
    r"(?<![\d月/])(\d{1,2})\s*[日号](?![\d])(?!\s*(?:航站楼|登机口|柜台|门|口|线|楼|轨道))"
)


def resolve_month_day(
    text: str,
    base: date,
    *,
    month_hint: str = "",
) -> date | None:
    """把「25号」「下个月15号」「12月20日」解析成绝对日期；认不出返回 None。

    - 显式 `X月Y日/号`：直接用该月。
    - 「下个月 / 本月」+ 「N号」：按提示月份。
    - 裸「N号」：取 base 的月份；该日已过则顺延一个月
      （「大概 25 号左右」在 26 号之后问，指的是下个月 25 号）。
    - `month_hint`：上一轮说过的「下个月」等，用于解释本轮裸「N号」。
    """
    t = str(text or "")
    if not t:
        return None
    from calendar import monthrange

    m = re.search(r"(\d{1,2})\s*月\s*(\d{1,2})\s*[日号]?", t)
    if m:
        try:
            cand = date(base.year, int(m.group(1)), int(m.group(2)))
        except ValueError:
            return None
        if cand < base:
            try:
                cand = date(base.year + 1, int(m.group(1)), int(m.group(2)))
            except ValueError:
                return None
        return cand
    m = re.search(r"(下个?月|这个?月|本月)[^，。,.!?！？]{0,14}?(\d{1,2})\s*[日号]", t)
    if m:
        day = int(m.group(2))
        offset = 1 if m.group(1).startswith("下") else 0
        y, mo = base.year, base.month + offset
        while mo > 12:
            y, mo = y + 1, mo - 12
        if 1 <= day <= monthrange(y, mo)[1]:
            return date(y, mo, day)
        return None
    m = _BARE_DAY_RE.search(t)
    if m:
        day = int(m.group(1))
        y, mo = base.year, base.month
        hint = str(month_hint or "")
        if re.search(r"下个?月", hint):
            mo += 1
            if mo > 12:
                y, mo = y + 1, 1
        if 1 <= day <= monthrange(y, mo)[1]:
            cand = date(y, mo, day)
            if cand < base and not hint:
                mo += 1
                if mo > 12:
                    y, mo = y + 1, 1
                if 1 <= day <= monthrange(y, mo)[1]:
                    cand = date(y, mo, day)
            return cand
    return None



def weekday_cn(d: date) -> str:
    """星期几中文（周一…周日）。"""
    return ("周一", "周二", "周三", "周四", "周五", "周六", "周日")[d.weekday()]


def is_weekend(d: date) -> bool:
    return d.weekday() >= 5


def iso_week(d: date) -> tuple[int, int]:
    return d.isocalendar()[:2]


def describe_now() -> dict[str, Any]:
    """当前时刻的结构化描述（供工具与提示词使用）。"""
    from app.holidays import describe_day

    n = now()
    d = n.date()
    week, week_no = iso_week(d)
    day = describe_day(d)
    return {
        "date": d.strftime("%Y-%m-%d"),
        "time": n.strftime("%H:%M:%S"),
        "datetime": n.strftime("%Y-%m-%d %H:%M:%S"),
        "timezone": str(_configured_tz_name()),
        "weekday": weekday_cn(d),
        "iso_week": week,
        "iso_week_number": week_no,
        "is_weekend": is_weekend(d),
        "day_type": day["day_type"],
        "holiday_name": day["holiday_name"],
        "is_workday": day["is_workday"],
        "holiday_known": day["holiday_known"],
    }
