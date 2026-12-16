"""实时航班能力边界门控（三级漏斗）。

1) 豁免：设施/位置静态问 → 不拦截
2) 正意图：航班号 / 航班+动态语义 / 登机口变更 → realtime_claim
3) 灰区：可选读取 Ingest is_realtime_dynamic（未接入时默认不拦）

说明：裸「查航班」/能力问暂不拦（查航班能力将接入）；勿在此对查航班走「查不到」拒答。
"""

from __future__ import annotations

import re

# ---------- 一级：豁免 ----------
_STATIC_FACILITY_EXEMPT_RE = re.compile(
    r"(?:"
    r"睡眠舱|胶囊|按摩椅|休息区|插座|饮水|洗澡|淋浴|贵宾室|"
    r"多少钱|什么价|坐标|在哪|哪里|"
    r"登机口附近|哪个登机口附近"
    r")"
)

# ---------- 二级：正意图拦截 ----------
# 国航/东航等常见二字码 + 数字；兼 9C/3U 等
_FLIGHT_NO_RE = re.compile(
    r"(?:(?<![A-Za-z0-9])|^)(?:[A-Z]{2}|[0-9][A-Z]|[A-Z][0-9])\s?\d{2,4}(?!\d)",
    re.IGNORECASE,
)

_FLIGHT_STATUS_RE = re.compile(
    r"(?:"
    r"航班\s*(?:动态|延误|取消|准点)|"
    r"实时航班|"
    r"航班动态|"
    r"(?:延误|取消).{0,8}航班|航班.{0,8}(?:延误|取消)|"
    r"延误多久|准点率|"
    r"(?:起飞|降落)\s*时间|"
    r"(?:几点|什么时候).{0,4}(?:起飞|降落)|"
    r"(?:起飞|降落).{0,4}(?:几点|了没|没有)"
    r")"
)

_GATE_CHANGE_RE = re.compile(
    r"(?:"
    r"登机口.{0,8}(?:变更|换了|改了|改到|变成|变没)|"
    r"(?:变更|更换|改了).{0,6}登机口"
    r")"
)

# ---------- 三级：灰区（供 Ingest 补判） ----------
_GRAY_HINT_RE = re.compile(
    r"(?:航班|登机口|延误|准点|起飞|降落)"
)


def _strong_realtime_positive(query: str) -> bool:
    q = query or ""
    if _FLIGHT_NO_RE.search(q):
        # 航班号 alone 偏动态查询；若纯设施句带航班号极少见，仍拦
        return True
    if _FLIGHT_STATUS_RE.search(q):
        return True
    if _GATE_CHANGE_RE.search(q):
        return True
    return False


def is_realtime_dynamic_claim(
    query: str,
    *,
    ingest_is_realtime: bool | None = None,
) -> bool:
    """
    是否应走 realtime_claim 能力边界阻断。

    ingest_is_realtime: Ingest 灰区补判（True/False）；None 表示未接入，灰区默认不拦。
    """
    q = (query or "").strip()
    if not q:
        return False

    strong = _strong_realtime_positive(q)

    # 一级：静态设施/位置豁免（无强正意图时）
    if _STATIC_FACILITY_EXEMPT_RE.search(q) and not strong:
        return False

    # 二级：正意图
    if strong:
        return True

    # 三级：灰区 + Ingest（未接入则不拦）
    if ingest_is_realtime is True and _GRAY_HINT_RE.search(q):
        return True

    return False
