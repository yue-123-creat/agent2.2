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
_TRANSIT_CUE_RE = re.compile(
    r"(?:地铁|公交|公共交通|大巴|机场大巴|坐车怎么|怎么坐|换乘|高铁|动车|火车|城际)"
)
_RIDING_CUE_RE = re.compile(r"(?:骑行|骑车|自行车|单车|共享单车)")
_WALKING_CUE_RE = re.compile(r"(?:步行|走路|走过去|徒步)")
_AIRPORT_RAIL_CUE_RE = re.compile(r"(?:机场|航站楼|火车站|高铁站|动车站)")

# 现实里的交通常识：直线距离太远时，驾车不再是主答案。
_WALK_MAX_KM = 1.5
_RIDE_MAX_KM = 8.0
_SAME_CITY_MAX_KM = 60.0
# 超过这个直线距离，城市公交/驾车都不再是主答案（成都→青海湖约 795 km）。
_LONG_TRIP_KM = 300.0
# 用户明确问了某种方式时，即使很远也按他说的算。
_EXPLICIT_MODE_CUE_RE = re.compile(
    r"(?:步行|走路|徒步|骑行|骑车|自行车|单车|地铁|公交|公共交通|大巴|"
    r"开车|驾车|自驾|打车|出租车|高铁|动车|火车|飞机|航班)"
)


def _correct_place_alias(name: str) -> str:
    """机场/城市别名同音纠错（天赋机场 → 天府机场）。

    只在封闭词典（airport_kb 别名 + 城市/省）内、同音候选唯一时才改；
    词典不可用或没有候选时原样返回，绝不猜。
    """
    s = str(name or "").strip()
    if not s:
        return s
    try:
        from app.text.entity_fix import analyze_entities, default_vocab

        res = analyze_entities(s, vocab=default_vocab(), strict_context=False)
        return res.text or s
    except Exception as exc:  # pragma: no cover - 纠错是可选增强
        logger.info("place alias correction skipped for %s: %s", s, exc)
        return s


def _airport_coord_snap(name: str) -> dict[str, Any] | None:
    """机场名 → 坐标快照：airport_kb 优先，与 aviation 侧共用 resolve_airport_coords。

    只在名字带机场线索时生效（含「机场/航站楼」或是纯 IATA 三字码），
    避免把普通 POI（春熙路、人民公园）误判成机场。
    取不到机场码或坐标时返回 None，交回高德常规检索。
    """
    nm = str(name or "").strip()
    if not nm:
        return None
    if not (re.search(r"(?:机场|航站楼|航站)", nm) or re.fullmatch(r"[A-Za-z]{3}", nm)):
        return None
    try:
        from app.aviation.airport_service_agent import resolve_airport_coords
        from app.aviation.service import (
            _airport_label,
            _load_airport_kb_rows,
            _resolve_airport_code,
        )

        code, code_src = _resolve_airport_code(nm, {}, None)
        if not code:
            return None
        lng, lat, coord_src = resolve_airport_coords(code)
        if lng is None or lat is None:
            return None
        city = ""
        for row in _load_airport_kb_rows():
            if str(row.get("airport_code") or "").upper() == code.upper():
                city = str(row.get("city") or "")
                break
        return {
            "ok": True,
            "name": _airport_label(code, None),
            "cityname": city,
            "lng": lng,
            "lat": lat,
            "candidate_cities": [city] if city else [],
            "source": f"airport_kb:{code_src}:{coord_src}",
        }
    except Exception as exc:  # pragma: no cover - 机场坐标是可选增强
        logger.info("airport coord snap skipped for %s: %s", nm, exc)
        return None


def _haversine_km(lng1: float, lat1: float, lng2: float, lat2: float) -> float:
    from math import asin, cos, radians, sin, sqrt

    lng1r, lat1r, lng2r, lat2r = map(radians, (lng1, lat1, lng2, lat2))
    h = sin((lat2r - lat1r) / 2) ** 2 + cos(lat1r) * cos(lat2r) * sin((lng2r - lng1r) / 2) ** 2
    return 2 * 6371.0 * asin(sqrt(h))


def _choose_modes(
    *,
    query: str,
    slot_mode: str,
    straight_km: float,
    same_city: bool,
) -> list[str]:
    """按问句措辞 + 距离 + 是否同城选交通方式（有序，主方式在前）。

    - 明确说了步行/骑行/地铁 → 尊重用户措辞。
    - 跨城（不同 adcode 且距离远）→ 公共交通（高铁/飞机）+ 驾车对照。
    - 同城：<1.5km 步行；1.5-8km 骑行；>8km 公交；>60km 一定有跨城成分。
    """
    q = query or ""
    if _WALKING_CUE_RE.search(q):
        return ["walking"]
    if _RIDING_CUE_RE.search(q):
        return ["riding", "walking"]
    if re.search(r"(?:自驾|开车|驾车|打车|出租车|网约车|滴滴)", q):
        return ["driving"]
    if _TRANSIT_CUE_RE.search(q):
        return ["transit", "driving"]
    if slot_mode in {"walking", "riding", "transit", "driving"}:
        return [slot_mode]
    if not same_city or straight_km > _SAME_CITY_MAX_KM:
        # 跨城/超远：公共交通现实可行，驾车只作对照。
        return ["transit", "driving"]
    if _AIRPORT_RAIL_CUE_RE.search(q) and straight_km > 5:
        return ["transit", "driving"]
    if straight_km <= _WALK_MAX_KM:
        return ["walking"]
    if straight_km <= _RIDE_MAX_KM:
        return ["riding", "walking"]
    return ["transit", "driving"]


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
    anchor = _correct_place_alias(anchor)
    city = str(slots.get("city") or "").strip()
    if not anchor:
        return SubgraphResult(
            answer="想帮你找附近的店，但没听出是以哪个地点为圆心。方便说一下具体地点吗？比如「春熙路附近有什么好吃的」。",
            confidence=0.5,
            domain_flags=flags + ["route_missing_anchor"],
        )
    snap = await asyncio.to_thread(place_coords, anchor, city=city)
    if snap.get("ambiguous"):
        cands = [str(c) for c in (snap.get("candidate_cities") or []) if str(c).strip()]
        flags.append("route_ambiguous_anchor_city")
        return SubgraphResult(
            answer=(
                f"「{anchor}」在多个城市都有同名地点（{'、'.join(cands[:5])}）。"
                f"你想找的是哪一个城市的？说一句「{cands[0]}{anchor}附近有什么好吃的」这样的就行。"
            ),
            confidence=0.5,
            domain_flags=flags,
        )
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
        "距离为道路/直线估算。"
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
    # 别名纠错：高德对错别字（天赋机场）只返回无坐标的同名 POI，
    # 先用机场库别名纠正成规范名（天府机场）再定位。
    origin = _correct_place_alias(origin)
    dest = _correct_place_alias(dest)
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

    # 16日测试问题：「市区 / 市中心」不是 POI，高德按名字查不到坐标。
    # 有城市线索时换成「<城市>市中心」再查（不猜具体区县）。
    _CITY_CENTER_RE = re.compile(r"^(?:市区|市中心|城区|城里|市里)$")
    if _CITY_CENTER_RE.match(origin) or _CITY_CENTER_RE.match(dest):
        hint_city = city
        if not hint_city:
            from app.travel.common import place_coords as _pc

            probe = await asyncio.to_thread(_pc, origin if not _CITY_CENTER_RE.match(origin) else dest)
            hint_city = str(probe.get("cityname") or "").strip()
        if hint_city:
            if _CITY_CENTER_RE.match(origin):
                origin = f"{hint_city}中心"
            if _CITY_CENTER_RE.match(dest):
                dest = f"{hint_city}中心"

    async def _snap(name: str, city_hint: str) -> dict[str, Any]:
        # 机场名先走 airport_kb（与 aviation 侧同一坐标源）；
        # 取不到坐标再回到高德常规检索。
        airport_snap = await asyncio.to_thread(_airport_coord_snap, name)
        if airport_snap:
            return airport_snap
        snap = await asyncio.to_thread(place_coords, name, city=city_hint)
        # 同名跨省歧义且用户没点名城市：不猜坐标，先把候选城市抛给上层追问。
        if snap.get("ambiguous"):
            return snap
        # 带 city 直接失败 → 去掉 city 再试一次（宁缺毋滥，坐标仍由高德给）。
        # ok=True 但无坐标 = 「没有同城匹配」，不能去掉 city 重试，否则会接受异地同名点。
        if city_hint and not snap.get("ok"):
            retry = await asyncio.to_thread(place_coords, name, city="")
            if retry.get("lng") is not None and retry.get("lat") is not None:
                return retry
        if snap.get("lng") is None or snap.get("lat") is None:
            cands = [str(c) for c in (snap.get("candidate_cities") or []) if str(c).strip()]
            # 高德只给唯一候选城市时（「浦东机场」→ 上海市），用该城市再试一次。
            if len(cands) == 1 and cands[0] != city_hint:
                retry = await asyncio.to_thread(place_coords, name, city=cands[0])
                if retry.get("lng") is not None and retry.get("lat") is not None:
                    return retry
            # 多候选：自然特征（青海湖跨海北/海南州）不是城市歧义。
            # 无提示重查一次，若所有候选城市与结果同属一个省，接受并标记。
            elif len(cands) > 1:
                retry = await asyncio.to_thread(place_coords, name, city="")
                if retry.get("lng") is not None and retry.get("lat") is not None:
                    from app.geo.resolver import resolve_district

                    dists = await asyncio.gather(
                        *(asyncio.to_thread(resolve_district, c) for c in cands)
                    )
                    provinces = {d.adcode[:2] for d in dists if d is not None and d.adcode}
                    if len(provinces) == 1:
                        retry = dict(retry)
                        retry["geo_multi_city_same_province"] = True
                        return retry
        return snap

    # 起点先解析：它的 cityname（成都太古里 → 成都市）就是同城提示，
    # 否则「人民公园」这类重名 POI 会被高德匹配到别的城市。
    # 注意：city 只是**软提示**（amap 侧不再 citylimit），跨城 A→B 时
    # 起点城市不会把终点锁死在同一城市。
    o_snap = await _snap(origin, city)
    if o_snap.get("ambiguous"):
        cands = [str(c) for c in (o_snap.get("candidate_cities") or []) if str(c).strip()]
        flags.append("route_ambiguous_origin_city")
        return SubgraphResult(
            answer=(
                f"「{origin}」在多个城市都有同名地点（{'、'.join(cands[:4])}）。"
                f"你想找的是哪一个城市的？说一句「{cands[0]}{origin}」这样的就行。"
            ),
            confidence=0.5,
            domain_flags=flags,
        )
    origin_city = str(o_snap.get("cityname") or "").strip() or city
    # 大湖/大山不是某个城市独有的：起点城市不能当终点的城市提示，
    # 否则「成都到泰山」会命中成都的「泰山路」。
    from app.geo.resolver import is_natural_landmark

    dest_city_hint = "" if is_natural_landmark(dest) else origin_city
    d_snap = await _snap(dest, dest_city_hint)
    if d_snap.get("ambiguous"):
        cands = [str(c) for c in (d_snap.get("candidate_cities") or []) if str(c).strip()]
        flags.append("route_ambiguous_dest_city")
        return SubgraphResult(
            answer=(
                f"「{dest}」在多个城市都有同名地点（{'、'.join(cands[:4])}）。"
                f"你想找的是哪一个城市的？说一句「{cands[0]}{dest}」这样的就行。"
            ),
            confidence=0.5,
            domain_flags=flags,
        )

    # 重名景点：终点在同城提示下解析不到坐标，且高德给了多个候选城市 →
    # 历史与本轮都推不出城市，宁可追问，也不拿异地同名点算路。
    # 自然特征跨行政区（青海湖跨海北/海南州）已在 _snap 里标记为
    # geo_multi_city_same_province：坐标不歧义，不追问。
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
    if d_snap.get("geo_multi_city_same_province"):
        flags.append("route_multi_city_same_province")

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
    straight_km = _haversine_km(
        float(o_snap["lng"]),
        float(o_snap["lat"]),
        float(d_snap["lng"]),
        float(d_snap["lat"]),
    )
    o_city = str(o_snap.get("cityname") or "").strip()
    d_city = str(d_snap.get("cityname") or "").strip()
    same_city = bool(o_city and d_city and o_city == d_city)

    # 长途且用户没指定交通方式：高德的公交会拼出不现实的十几个小时换乘组合，
    # 与其给假精确，不如给定性建议（高铁/飞机），不调路线工具。
    if (
        straight_km > _LONG_TRIP_KM
        and not _EXPLICIT_MODE_CUE_RE.search(q)
        and not mode
    ):
        flags.append("route_long_trip_advisory")
        return SubgraphResult(
            answer=(
                f"从{origin}到{dest}直线距离约{straight_km:.0f}公里，属于跨城长途，"
                "城市公交或驾车都不是现实选择。建议高铁或飞机：以 12306 / 航司官网为准查询班次。\n"
                f"如果你要自驾或查市内路线，可以问「{origin}到{dest}自驾多久」或先说到哪个城市/景点。"
            ),
            confidence=0.7,
            domain_flags=flags,
        )

    modes = _choose_modes(
        query=q,
        slot_mode=mode,
        straight_km=straight_km,
        same_city=same_city,
    )

    # 公交模式需要起点/终点城市 adcode（高德 v5 硬要求）。
    from app.geo.resolver import resolve_district

    def _adcode_for(snap: dict[str, Any], name: str) -> str:
        ad = str(snap.get("adcode") or "").strip()
        if ad:
            return ad
        city = str(snap.get("cityname") or "").strip()
        if city:
            d = resolve_district(city)
            if d is not None and d.adcode:
                return d.adcode
        return ""

    city1 = _adcode_for(o_snap, origin)
    city2 = _adcode_for(d_snap, dest)

    async def _call_route(route_mode: str) -> dict[str, Any]:
        try:
            return await asyncio.to_thread(
                default_broker().call,
                "amap_route_coords",
                {
                    "origin_lng": float(o_snap["lng"]),
                    "origin_lat": float(o_snap["lat"]),
                    "dest_lng": float(d_snap["lng"]),
                    "dest_lat": float(d_snap["lat"]),
                    "mode": route_mode,
                    "origin_name": origin,
                    "dest_name": dest,
                    "city1": city1,
                    "city2": city2,
                    "prefer": q,
                },
            )
        except Exception as e:  # pragma: no cover
            logger.info("amap_route failed (%s): %s", route_mode, e)
            return {"ok": False}

    primary_mode = modes[0]
    route = await _call_route(primary_mode)
    used_modes: list[str] = [primary_mode] if route.get("ok") else []
    # 主方式失败时按顺序降级（公交算不出 → 驾车兜底）。
    for fallback_mode in modes[1:]:
        if route.get("ok"):
            break
        route = await _call_route(fallback_mode)
        if route.get("ok"):
            used_modes = [fallback_mode]
    if not route.get("ok"):
        flags.append("route_amap_failed")
        return SubgraphResult(
            answer=f"高德没能算出「{origin}」到「{dest}」的路线。可以确认下地名是否准确，我再试。",
            confidence=0.5,
            domain_flags=flags,
        )

    mode = used_modes[-1]
    t = str(route.get("approx_time") or "").strip().replace("大约", "约")
    d = str(route.get("approx_distance") or "").strip().replace("大约", "约")
    mode_cn = {"walking": "步行", "riding": "骑行", "transit": "公共交通", "driving": "驾车"}.get(mode, "驾车")
    summary = f"从{origin}到{dest}，{mode_cn}{t}" + (f"，路程{d}" if d else "") + ""
    fee = route.get("transit_fee")
    if mode == "transit" and fee is not None:
        summary += f"，票价约{fee:g}元"
    summary += "。"
    lines = route.get("transit_lines") if mode == "transit" else None
    if lines:
        summary += "可乘：" + " → ".join(str(x) for x in lines) + "（具体班次以站内信息为准）。"

    # 跨城/超远：补一句现实的交通建议，不臆造车次与票价。
    if straight_km > _SAME_CITY_MAX_KM and mode != "transit":
        summary += (
            f"\n这段直线距离约{straight_km:.0f}公里，跨城出行建议优先高铁/飞机，"
            "落地后再市内接驳；驾车仅适合自驾。"
        )
    elif _AIRPORT_RAIL_CUE_RE.search(origin + dest) and mode == "driving":
        summary += (
            "地铁/机场大巴通常比打车更省，地铁线路以站内图或地图 App 为准；"
            "打车按实时路况计费。"
        )
    steps = [str(s) for s in (route.get("step_summary") or []) if str(s).strip()][:4]
    if steps and mode in {"driving", "walking", "riding"}:
        summary += "\n主要路段：" + "；".join(steps)
    summary += "\n路况实时变化，出发前以导航为准。"
    flags.append(f"route_pair_amap:{mode}")
    # 高德路线本身就是结论：不再交给 LLM 改写，避免丢掉时长/距离。
    # 起终点写回 STM：下一轮「可以坐地铁吗」「打车要多久」这类方式追问
    # 沿用同一对 A→B 重新算路，而不是交给 chat 让模型编线路。
    return SubgraphResult(
        answer=summary,
        confidence=0.82,
        domain_flags=flags,
        slots_patch={"origin_poi": origin, "destination_poi": dest},
    )
