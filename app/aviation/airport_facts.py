"""机场基础事实（名片级）确定性作答：三字码 / 城市机场数量 / 多机场对比。

16日测试问题：这些问句没有航站业务词，规则零命中后被闲聊接走，
实测把双流说成 TFU、或干脆「没太接住」。这里只用 airport_kb 的硬事实
（名称/三字码/城市/别名）作答，不查票、不编航班；对比题里的交通与
选择建议是稳定的通用常识，明确标注「以官网为准」。
"""

from __future__ import annotations

import re
from typing import Any

_AIRPORT_SUFFIX_RE = re.compile(r"(?:国际)?机场$")
# 泛称别名（「机场」「航站楼」）不算点名，否则每个机场都会命中。
_GENERIC_ALIASES = frozenset({"机场", "国际机场", "航站楼", "候机楼", "飞机场"})


def _short_names(row: dict[str, Any]) -> list[str]:
    """一行机场可用于问句匹配的候选名：全名、去后缀短名、别名。"""
    name = str(row.get("name") or "").strip()
    out: list[str] = []
    for tok in [name, _AIRPORT_SUFFIX_RE.sub("", name), *list(row.get("aliases_airport") or [])]:
        s = str(tok or "").strip()
        if s in _GENERIC_ALIASES:
            continue
        if len(s) >= 2 and s not in out:
            out.append(s)
    return out


def mentioned_airports(
    q: str, rows: list[dict[str, Any]]
) -> list[tuple[int, dict[str, Any]]]:
    """问句里点名的机场（按最长匹配名去重，保持最长名优先）。"""
    found: list[tuple[int, dict[str, Any]]] = []
    seen: set[str] = set()
    for row in rows:
        code = str(row.get("airport_code") or "").upper()
        if not code or code in seen:
            continue
        best = 0
        for tok in _short_names(row):
            if tok in q:
                best = max(best, len(tok))
        if best:
            seen.add(code)
            found.append((best, row))
    found.sort(key=lambda x: -x[0])
    return found


def _city_airports(city: str, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    c = str(city or "").strip()
    if not c:
        return []
    return [
        r
        for r in rows
        if str(r.get("city") or "").strip() == c and str(r.get("airport_code") or "").strip()
    ]


def _fmt(row: dict[str, Any]) -> str:
    return f"{row.get('name') or ''}（{str(row.get('airport_code') or '').upper()}）"


def answer_airport_fact(q: str, rows: list[dict[str, Any]]) -> str | None:
    """能确定性回答就返回正文，否则 None（交回原流程）。"""
    text = str(q or "").strip()
    if not text or not rows:
        return None

    hits = mentioned_airports(text, rows)

    # ---- 对比/怎么选：点到 ≥2 个机场 ----
    if re.search(r"(?:区别|差别|不同|对比|哪个好|怎么选|该选|选哪)", text) and len(hits) >= 2:
        a = hits[0][1]
        b = hits[1][1]
        same_city = str(a.get("city") or "") == str(b.get("city") or "")
        lines = [
            f"## {a.get('name')}（{str(a.get('airport_code')).upper()}） vs "
            f"{b.get('name')}（{str(b.get('airport_code')).upper()}）",
            f"- 位置与交通：{a.get('name')}在{str(a.get('city') or '')}，"
            f"{b.get('name')}也在{str(b.get('city') or '')}；两场都有地铁/机场快轨与机场大巴，"
            "打车也可，出发前按导航选路线。"
            if same_city
            else f"- 位置与交通：{a.get('name')}在{str(a.get('city') or '')}，"
            f"{b.get('name')}在{str(b.get('city') or '')}；跨城请先确认到达城市。",
            "- 航线分布：两家都是大型枢纽，同一目的地可能两边都有航班，"
            "具体航线与班次以航司/机场官网为准，我这里不查票。",
            "- 航站楼与值机：值机柜台和航站楼以承运航司的出行通知为准，建议起飞前按航司短信核对。",
            f"- 怎么选：看你航班实际落在哪个机场、离住处哪边近；"
            f"住在{str(a.get('city') or '')}北边优先{a.get('name')}，南边优先{b.get('name')}，"
            "最终以航司放出的航班为准。",
        ]
        return "\n".join(lines)

    # ---- 数量/有哪些机场 ----
    if re.search(r"(?:几个|几座|哪些|都有哪|有几家?)\s*(?:机场|航站楼)", text):
        city = ""
        if hits:
            city = str(hits[0][1].get("city") or "")
        if not city:
            from app.graph.capabilities import match_known_place

            city = match_known_place(text)
        airports = _city_airports(city, rows)
        if airports:
            listing = "、".join(_fmt(r) for r in airports)
            return f"{city}共有 {len(airports)} 座民用机场：{listing}。"
        return None

    # ---- 三字码 ----
    if re.search(r"(?:代码|三字码|iata|IATA|机场码)", text) and hits:
        row = hits[0][1]
        return f"{row.get('name')}的三字码是 {str(row.get('airport_code')).upper()}。"

    return None
