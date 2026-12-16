"""路径规划 agent（agent_travel_route）：A → B 耗时/距离、城区附近找店。

原则：
- 一切距离/时长以高德为准；高德查不到就直说查不到，**绝不**让 LLM 猜数字或编店名。
- 坐标只在内部流转，不进模型上下文、不进正文。
- 本模块只做「路径/周边」，不排日程、不写攻略骨架。
"""

from __future__ import annotations

import asyncio
import logging
import re
from typing import Any

from app.models import SubgraphResult
from app.tools.broker import default_broker
from app.travel.common import (
    CATEGORY_KEYWORD_MAP,
    NEARBY_CATEGORY_WORDS,
    place_coords,
)

logger = logging.getLogger(__name__)

_NEARBY_CUE_RE = re.compile(r"(?:附近|周边|周围|旁边|一带|街区|步行街)")


def _nearby_keywords(query: str, slots: dict[str, Any] | None) -> str:
    """周边找店的品类关键词：slots.category 优先，否则从问句里认。"""
    cat = str((slots or {}).get("category") or "").strip()
    if cat:
        return cat
    q = query or ""
    for pattern, kw in CATEGORY_KEYWORD_MAP:
        if re.search(pattern, q):
            return kw
    return "美食"


async def _answer_nearby(
    *,
    q: str,
    slots: dict[str, Any],
    flags: list[str],
    qwen: Any,
    on_token: Any,
    history: list[dict[str, str]] | None,
    stm_summary: str,
) -> SubgraphResult:
    from app.graph.capabilities import extract_nearby_anchor

    anchor = str(slots.get("nearby_anchor") or "").strip() or extract_nearby_anchor(q)
    city = str(slots.get("city") or "").strip()
    if not anchor:
        return SubgraphResult(
            answer="想帮你找附近的店，但没听出是以哪个地点为圆心。方便说一下具体地点吗？比如「春熙路附近有什么好吃的」。",
            confidence=0.5,
            domain_flags=flags + ["route_missing_anchor"],
        )
    snap = await asyncio.to_thread(place_coords, anchor, city=city)
    if city and (not snap.get("ok") or snap.get("lng") is None or snap.get("lat") is None):
        retry = await asyncio.to_thread(place_coords, anchor, city="")
        if retry.get("lng") is not None and retry.get("lat") is not None:
            snap = retry
    lng, lat = snap.get("lng"), snap.get("lat")
    if not snap.get("ok"):
        flags.append("route_anchor_unresolved")
        return SubgraphResult(
            answer=f"没在高德定位到「{anchor}」，所以附近的店我没法给准。可以说得更具体一点（比如加城市名）。",
            confidence=0.5,
            domain_flags=flags,
        )
    if lng is None or lat is None:
        flags.append("route_anchor_no_coords")
        return SubgraphResult(
            answer=f"高德找到了「{anchor}」，但没给坐标，附近的店就算不了。换个更正式的地名再试？",
            confidence=0.5,
            domain_flags=flags,
        )

    kw = _nearby_keywords(q, slots)
    try:
        near = await asyncio.to_thread(
            default_broker().call,
            "amap_nearby_coords",
            {
                "lng": float(lng),
                "lat": float(lat),
                "self_name": str(snap.get("name") or anchor),
                "keywords": kw,
                "radius_m": 3000,
            },
        )
    except Exception as e:  # pragma: no cover - broker 熔断等
        logger.info("amap_nearby_coords failed: %s", e)
        near = {"ok": False}
    items = [
        it
        for it in (near.get("items") or [])
        if isinstance(it, dict) and str(it.get("name") or "").strip()
    ][:5]
    if not items:
        flags.append("route_nearby_empty")
        return SubgraphResult(
            answer=f"高德在「{anchor}」附近没有返回{kw}结果。可以换个品类或扩大范围再试，我不瞎编店名。",
            confidence=0.55,
            domain_flags=flags,
        )

    flags.append("route_nearby_amap")
    summary_lines = [
        f"{anchor}附近（约3公里内）的{kw}：",
        *[
            "、".join(
                x
                for x in (
                    str(it.get("name") or ""),
                    str(it.get("approx_distance") or ""),
                    f"营业 {it.get('opening_hours')}" if it.get("opening_hours") else "",
                )
                if x
            )
            for it in items
        ],
        "距离为道路/直线估算，营业情况以现场为准。",
    ]
    # 高德结果本身就是结论：不再交给 LLM 改写，避免丢掉店名/距离或编造。
    return SubgraphResult(
        answer="\n".join(summary_lines),
        confidence=0.8,
        domain_flags=flags,
    )


async def answer_travel_route(
    query: str,
    *,
    qwen: Any = None,
    on_token: Any = None,
    slots: dict[str, Any] | None = None,
    history: list[dict[str, str]] | None = None,
    stm_summary: str = "",
) -> SubgraphResult:
    """路径规划 agent：A→B 耗时/距离、城区附近找店。高德为准，查不到就说查不到。"""
    slots = dict(slots or {})
    cap = str(slots.get("cap_id") or "")
    q = query or ""
    flags: list[str] = ["travel_route_agent"]

    if cap == "cap_poi_nearby" or (
        not cap and _NEARBY_CUE_RE.search(q) and re.search(NEARBY_CATEGORY_WORDS, q)
    ):
        return await _answer_nearby(
            q=q,
            slots=slots,
            flags=flags,
            qwen=qwen,
            on_token=on_token,
            history=history,
            stm_summary=stm_summary,
        )

    # --- A → B 路径 ---
    origin = str(slots.get("origin_poi") or "").strip()
    dest = str(slots.get("destination_poi") or "").strip()
    if not (origin and dest):
        # 分诊已解析过就不再覆盖；只有直接调用（无 cap）时才从句子里补。
        from app.graph.capabilities import extract_poi_pair

        po, pd = extract_poi_pair(q)
        origin = origin or po
        dest = dest or pd
    # 续问补槽（「成都的那个」）：沿用 STM 里上一轮记住的行程起终点。
    origin = origin or str(slots.get("origin") or "").strip()
    dest = dest or str(slots.get("destination") or "").strip()
    if not (origin and dest):
        return SubgraphResult(
            answer="想给你算路程，但起点/终点还差一个。可以说成「从A到B要多久」。",
            confidence=0.5,
            domain_flags=flags + ["route_missing_pair"],
        )

    city = str(slots.get("city") or "").strip()
    # city 只是高德检索提示：POI 被误写进 city 槽（「迪士尼要多久啊」）时不可用。
    if city and (
        city in (origin, dest)
        or origin in city
        or dest in city
    ):
        city = ""

    async def _snap(name: str, city_hint: str) -> dict[str, Any]:
        snap = await asyncio.to_thread(place_coords, name, city=city_hint)
        # 带 city 直接失败 → 去掉 city 再试一次（宁缺毋滥，坐标仍由高德给）。
        # ok=True 但无坐标 = 「没有同城匹配」，不能去掉 city 重试，否则会接受异地同名点。
        if city_hint and not snap.get("ok"):
            retry = await asyncio.to_thread(place_coords, name, city="")
            if retry.get("lng") is not None and retry.get("lat") is not None:
                return retry
        return snap

    # 起点先解析：它的 cityname（成都太古里 → 成都市）就是同城提示，
    # 否则「人民公园」这类重名 POI 会被高德匹配到别的城市。
    o_snap = await _snap(origin, city)
    origin_city = str(o_snap.get("cityname") or "").strip() or city
    d_snap = await _snap(dest, origin_city)

    # 重名景点：终点在同城提示下解析不到坐标，且高德给了多个候选城市 →
    # 历史与本轮都推不出城市，宁可追问，也不拿异地同名点算路。
    if d_snap.get("lng") is None or d_snap.get("lat") is None:
        cands = [str(c) for c in (d_snap.get("candidate_cities") or []) if str(c).strip()]
        if len(cands) > 1 and not city:
            flags.append("route_ambiguous_dest_city")
            return SubgraphResult(
                answer=(
                    f"「{dest}」在多个城市都有同名地点（{'、'.join(cands[:4])}）。"
                    f"你想找的是哪一个城市的？说一句「{cands[0]}{dest}」这样的就行。"
                ),
                confidence=0.5,
                domain_flags=flags,
            )

    missing = ""
    if not o_snap.get("ok"):
        missing = origin
    elif not d_snap.get("ok"):
        missing = dest
    if missing:
        flags.append("route_coords_unresolved")
        return SubgraphResult(
            answer=f"没在高德定位到「{missing}」，路程和时间我没法凭空估。换个更正式的地名（比如加城市）再问我一次。",
            confidence=0.5,
            domain_flags=flags,
        )
    if (
        o_snap.get("lng") is None
        or o_snap.get("lat") is None
        or d_snap.get("lng") is None
        or d_snap.get("lat") is None
    ):
        flags.append("route_coords_incomplete")
        return SubgraphResult(
            answer=f"高德找到了「{origin}」和「{dest}」，但坐标不全，路线算不出来。换个更正式的地名再试？",
            confidence=0.5,
            domain_flags=flags,
        )

    mode = str(slots.get("mode") or "").strip()
    if not mode:
        mode = "walking" if re.search(r"步行|走路|走过去", q) else "driving"
    try:
        route = await asyncio.to_thread(
            default_broker().call,
            "amap_route_coords",
            {
                "origin_lng": float(o_snap["lng"]),
                "origin_lat": float(o_snap["lat"]),
                "dest_lng": float(d_snap["lng"]),
                "dest_lat": float(d_snap["lat"]),
                "mode": mode,
                "origin_name": origin,
                "dest_name": dest,
            },
        )
    except Exception as e:  # pragma: no cover
        logger.info("amap_route failed: %s", e)
        route = {"ok": False}
    if not route.get("ok"):
        flags.append("route_amap_failed")
        return SubgraphResult(
            answer=f"高德没能算出「{origin}」到「{dest}」的路线。可以确认下地名是否准确，我再试。",
            confidence=0.5,
            domain_flags=flags,
        )

    t = str(route.get("approx_time") or "").strip().replace("大约", "约")
    d = str(route.get("approx_distance") or "").strip().replace("大约", "约")
    mode_cn = "步行" if mode == "walking" else "驾车"
    summary = f"从{origin}到{dest}，{mode_cn}{t}" + (f"，路程{d}" if d else "") + "。"
    steps = [str(s) for s in (route.get("step_summary") or []) if str(s).strip()][:4]
    if steps:
        summary += "\n主要路段：" + "；".join(steps)
    summary += "\n路况实时变化，出发前以导航为准。"
    flags.append("route_pair_amap")
    # 高德路线本身就是结论：不再交给 LLM 改写，避免丢掉时长/距离。
    return SubgraphResult(answer=summary, confidence=0.82, domain_flags=flags)
