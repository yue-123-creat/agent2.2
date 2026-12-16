"""本地确定性能力：日期/时间（cap_datetime）。

不调 LLM，不调外部服务；基于 datetime.now() 计算。
支持：今天/明天/后天/大后天、几号、星期几、周几、日期+星期。
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta
from typing import Any

_CN_WEEKDAY = ["星期一", "星期二", "星期三", "星期四", "星期五", "星期六", "星期日"]
_CN_WEEKDAY_SHORT = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"]

# 强日期词：本身就是「问日期」的意图（几号/星期几/哪天…）。
_DATE_STRONG_RE = re.compile(r"(?:几号|多少号|星期几|周几|礼拜几|哪天|日期|几月几[日号])")
# 弱日期词：只是时间修饰（今天/明天…），单独出现不构成日期意图
# （「今天心情不太好」「今天好累」不是问日期）。
_DATE_WEAK_RE = re.compile(r"(?:今天|今日|明天|明日|后天|大后天)")
_RELATIVE_DAYS = {
    "今天": 0,
    "今日": 0,
    "明天": 1,
    "明日": 1,
    "后天": 2,
    "大后天": 3,
}


def _resolve_date(q: str, *, now: datetime | None = None) -> tuple[datetime, str]:
    """解析问句里的日期描述，返回 (datetime, 描述)。"""
    now = now or datetime.now()
    q = str(q or "")

    # 显式 YYYY-MM-DD
    m = re.search(r"(\d{4})-(\d{1,2})-(\d{1,2})", q)
    if m:
        try:
            dt = datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)))
            return dt, dt.strftime("%Y年%m月%d日")
        except ValueError:
            pass

    # 显式 MM月DD日 / M月D日
    m = re.search(r"(\d{1,2})\s*月\s*(\d{1,2})\s*日", q)
    if m:
        try:
            dt = now.replace(month=int(m.group(1)), day=int(m.group(2)))
            if dt < now.replace(hour=0, minute=0, second=0, microsecond=0):
                dt = dt.replace(year=now.year + 1)
            return dt, dt.strftime("%Y年%m月%d日")
        except ValueError:
            pass

    for kw, delta in _RELATIVE_DAYS.items():
        if kw in q:
            dt = now + timedelta(days=delta)
            return dt, kw

    return now, "今天"


def answer_datetime(query: str, *, now: datetime | None = None) -> str:
    """cap_datetime 的确定性答复。"""
    now = now or datetime.now()
    dt, desc = _resolve_date(query, now=now)
    wd = _CN_WEEKDAY[dt.weekday()]
    wd_short = _CN_WEEKDAY_SHORT[dt.weekday()]
    date_str = dt.strftime("%Y年%m月%d日")

    # 问「星期几/周几」
    if re.search(r"(?:星期几|周几|礼拜几|哪天)", query or ""):
        return f"{desc}是{date_str}，{wd}（{wd_short}）。"

    # 问「几号」
    if re.search(r"几号", query or ""):
        if desc in ("今天", "今日"):
            return f"今天是{date_str}（{wd}）。"
        return f"{desc}是{date_str}（{wd}）。"

    # 问「日期/时间」或默认
    if re.search(r"(?:日期|时间|几月|几日)", query or ""):
        return f"{desc}是{date_str}，{wd}。"

    # 默认：同时给日期和星期
    if desc in ("今天", "今日"):
        return f"今天是{date_str}（{wd}）。"
    return f"{desc}是{date_str}（{wd}）。"


def has_date_word(query: str) -> bool:
    """问句里是否出现任何日期词（强或弱）。

    仅用于**事实注入**（把已核对的日期作为上下文交给后续回答），
    不用于能力判定 —— 判定看 `is_datetime_query`。
    """
    q = str(query or "")
    return bool(_DATE_STRONG_RE.search(q) or _DATE_WEAK_RE.search(q))


def is_datetime_query(query: str) -> bool:
    """是否 cap_datetime 问句。

    强日期词（几号/星期几/哪天…）直接算；
    弱日期词（今天/明天…）只在去掉日期词与客套词后几乎没有别的内容时才算
    ——「今天几号」算，「今天心情不太好」不算。
    """
    q = str(query or "")
    if _DATE_STRONG_RE.search(q):
        return True
    if _DATE_WEAK_RE.search(q):
        return len(datetime_residual(q)) <= 1
    return False


# 纯日期判定用的词表：日期词 / 客套语气词
_DATE_WORDS_RE = re.compile(
    r"(?:今天|今日|明天|明日|后天|大后天|昨天|前天|今晚|明晚|今早|明早|"
    r"几号|多少号|星期几|礼拜几|周几|哪天|日期|时间|几月|几日|"
    r"\d{4}\s*-\s*\d{1,2}\s*-\s*\d{1,2}|"
    r"\d{1,2}\s*月\s*\d{1,2}\s*[日号])"
)
_COURTESY_WORDS_RE = re.compile(
    r"(?:请问|问一下|问下|帮我|帮忙|看看|看一下|告诉我|是|现在|目前|"
    r"啊|呀|呢|吗|吧|了|的|哦|嘛|哈)"
)


def datetime_residual(query: str) -> str:
    """去掉日期词与客套词后的剩余内容；空/极短表示问句只是在问日期。

    用于区分「纯日期问句」（本地确定性短答）与「夹带其他意图」（闲聊/旅行/航班）。
    """
    q = str(query or "")
    q = re.sub(r"[\s\W_]+", "", q)
    q = _DATE_WORDS_RE.sub("", q)
    q = _COURTESY_WORDS_RE.sub("", q)
    return q.strip()


def is_pure_datetime_query(query: str, *, other_caps: list[str] | None = None) -> bool:
    """纯日期问句：residual 为空/1 字，且没有命中其他能力。"""
    if not is_datetime_query(query):
        return False
    if len(datetime_residual(query)) > 1:
        return False
    for cid in other_caps or []:
        if cid and cid not in ("cap_datetime", "cap_clarify"):
            return False
    return True


# 答后校验用：正文里的日期 / 星期
_DATE_IN_TEXT_RE = re.compile(r"(?:(\d{4})\s*年\s*)?(\d{1,2})\s*月\s*(\d{1,2})\s*[日号]")
_WEEKDAY_IN_TEXT_RE = re.compile(r"(星期[一二三四五六日天]|周[一二三四五六日天])")
_RELATIVE_DAY_IN_TEXT_RE = re.compile(r"(?:明天|明日|今天|今日|后天|大后天)")
_CN_WEEKDAY_DIGITS = {
    "一": 1,
    "二": 2,
    "三": 3,
    "四": 4,
    "五": 5,
    "六": 6,
    "日": 7,
    "天": 7,
}


def _weekday_digit(text: str) -> int:
    m = _WEEKDAY_IN_TEXT_RE.search(text or "")
    if not m:
        return 0
    return _CN_WEEKDAY_DIGITS.get(m.group(1)[-1], 0)


def check_date_fact(answer: str, date_line: str) -> tuple[str, str]:
    """答后校验系统日期事实：只观察、只追加更正，绝不替换模型原文。

    返回 (answer, tag)；tag 为空表示无需处理，可能为：
    - datetime_fact_omitted：正文完全没提日期/星期；
    - datetime_fact_corrected_appended：正文里「明天/今天…」邻近的日期或星期
      与系统事实冲突，已在末尾追加一行更正。
    """
    a = str(answer or "")
    fact = str(date_line or "")
    if not a.strip() or not fact.strip():
        return a, ""
    fact_date = _DATE_IN_TEXT_RE.search(fact)
    fact_md = (int(fact_date.group(2)), int(fact_date.group(3))) if fact_date else (0, 0)
    fact_wd = _weekday_digit(fact)

    has_date = bool(_DATE_IN_TEXT_RE.search(a))
    has_wd = bool(_WEEKDAY_IN_TEXT_RE.search(a))
    if not has_date and not has_wd:
        return a, "datetime_fact_omitted"

    mismatch = False
    for rm in _RELATIVE_DAY_IN_TEXT_RE.finditer(a):
        window = a[rm.end(): rm.end() + 14]
        dm = _DATE_IN_TEXT_RE.search(window)
        if dm and fact_md != (0, 0) and (int(dm.group(2)), int(dm.group(3))) != fact_md:
            mismatch = True
            break
        wd = _weekday_digit(window)
        if wd and fact_wd and wd != fact_wd:
            mismatch = True
            break
    if not mismatch:
        return a, ""
    corrected = a.rstrip() + f"\n\n（日期以系统为准：{fact.strip()}）"
    return corrected, "datetime_fact_corrected_appended"
