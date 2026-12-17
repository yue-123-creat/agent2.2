"""Amap tools for itinerary: route / POI snapshot / nearby.

Only keep fields Amap actually returns. Never invent price, open hours, or duration_hours.
Tool APIs use spot_id; coordinates stay internal and must not appear in user-facing text.
"""

from __future__ import annotations

import logging
import random
import re
import threading
import time
from typing import Any, Literal

import httpx

from app.config import get_settings
from app.render.https_url import ensure_https_url

logger = logging.getLogger(__name__)

DistanceMode = Literal["driving", "walking", "straight"]
RouteMode = Literal["driving", "walking", "transit", "riding"]

# 进程内内存缓存：poi_snapshot / place 文本检索（含坐标）结果复用
_CACHE_TTL_SEC = 6 * 3600
_CACHE_MAX = 512
_cache_lock = threading.Lock()
_amap_cache: dict[str, tuple[float, Any]] = {}
_http_lock = threading.Lock()
_http_client: httpx.Client | None = None


def _cache_get(key: str) -> Any | None:
    now = time.time()
    with _cache_lock:
        item = _amap_cache.get(key)
        if not item:
            return None
        ts, value = item
        if now - ts > _CACHE_TTL_SEC:
            _amap_cache.pop(key, None)
            return None
        return value


def _cache_set(key: str, value: Any) -> None:
    with _cache_lock:
        if len(_amap_cache) >= _CACHE_MAX:
            # 简单淘汰：删最早一半
            oldest = sorted(_amap_cache.items(), key=lambda kv: kv[1][0])[: _CACHE_MAX // 2]
            for k, _ in oldest:
                _amap_cache.pop(k, None)
        _amap_cache[key] = (time.time(), value)


def _shared_client() -> httpx.Client:
    global _http_client
    with _http_lock:
        if _http_client is None or _http_client.is_closed:
            _http_client = httpx.Client(timeout=12.0)
        return _http_client

def _key_and_base() -> tuple[str | None, str | None]:
    settings = get_settings()
    key = (settings.amap_api_key or "").strip()
    if not key:
        return None, None
    return key, (settings.amap_base_url or "https://restapi.amap.com").rstrip("/")


def _cacheable_geo_path(path: str) -> bool:
    """place/text（含坐标）与 place/around 可缓存；路径规划实时性要求更高，不缓存。"""
    p = path or ""
    return "/place/text" in p or "/place/around" in p


def _get_json(path: str, params: dict[str, Any]) -> dict[str, Any]:
    key, base = _key_and_base()
    if not key or not base:
        return {"status": "0", "info": "AMAP_API_KEY not configured"}
    # 稳定缓存键：去掉 key，按 path+排序参数
    cache_key = ""
    if _cacheable_geo_path(path):
        items = tuple(sorted((k, str(v)) for k, v in params.items() if k != "key"))
        cache_key = f"amap:{path}:{items}"
        cached = _cache_get(cache_key)
        if cached is not None:
            return cached
    try:
        client = _shared_client()
        resp = client.get(f"{base}{path}", params={**params, "key": key})
        data = resp.json()
        if cache_key and str(data.get("status")) == "1":
            _cache_set(cache_key, data)
        return data
    except Exception as e:
        logger.warning("amap request failed %s: %s", path, e)
        return {"status": "0", "info": str(e)[:200]}


def _blank(v: Any) -> str | None:
    if v is None:
        return None
    if isinstance(v, (list, dict)) and not v:
        return None
    s = str(v).strip()
    return s or None


def normalize_cache_name(text: str) -> str:
    return re.sub(r"\s+", "", (text or "").strip()).lower()


def _parse_cost(cost: str | None) -> tuple[float | None, bool | None, str | None]:
    if not cost or not str(cost).strip():
        return None, None, None
    text = str(cost).strip()
    if "免费" in text or text in {"0", "0.00", "0元"}:
        return 0.0, True, text
    m = re.search(r"(\d+(?:\.\d+)?)", text)
    if m:
        price = float(m.group(1))
        return price, price == 0.0, text
    return None, None, text


def _human_duration(seconds: float | None) -> str | None:
    if seconds is None or seconds <= 0:
        return None
    minutes = int(round(seconds / 60.0))
    if minutes < 60:
        return f"大约{minutes}分钟"
    h, m = divmod(minutes, 60)
    return f"大约{h}小时" if m == 0 else f"大约{h}小时{m}分钟"


def _human_distance(meters: float | None) -> str | None:
    if meters is None or meters <= 0:
        return None
    if meters < 1000:
        return f"大约{int(round(meters))}米"
    return f"大约{round(meters / 1000.0, 1)}公里"


def _parse_floats(value: Any) -> float | None:
    try:
        return float(value) if value not in (None, "") else None
    except (TypeError, ValueError):
        return None


def amap_route_by_coords(
    *,
    origin_lng: float,
    origin_lat: float,
    dest_lng: float,
    dest_lat: float,
    mode: RouteMode = "driving",
    origin_name: str = "",
    dest_name: str = "",
    city1: str = "",
    city2: str = "",
    prefer: str = "",
) -> dict[str, Any]:
    settings = get_settings()
    origin_s = f"{origin_lng},{origin_lat}"
    dest_s = f"{dest_lng},{dest_lat}"
    if mode == "transit":
        # v5 公交综合：必须给 city1/city2 adcode，否则 RESOURCE_UNAVAILABLE。
        if not city1 or not city2:
            return {
                "ok": False,
                "error": "transit_needs_city_adcode",
                "origin_name": origin_name or None,
                "dest_name": dest_name or None,
            }
        path = getattr(settings, "amap_direction_transit_path", None) or "/v5/direction/transit/integrated"
        data = _get_json(
            path,
            {
                "origin": origin_s,
                "destination": dest_s,
                "city1": city1,
                "city2": city2,
                "strategy": "0",
                "show_fields": "cost",
            },
        )
        if str(data.get("status")) != "1":
            return {
                "ok": False,
                "error": data.get("info") or "amap_transit_error",
                "origin_name": origin_name or None,
                "dest_name": dest_name or None,
            }
        transits = (data.get("route") or {}).get("transits") or []
        if not transits or not isinstance(transits[0], dict):
            return {"ok": False, "error": "empty_transits", "origin_name": origin_name or None, "dest_name": dest_name or None}

        def _transit_lines(t: dict[str, Any]) -> list[str]:
            out: list[str] = []
            for seg in (t.get("segments") or [])[:4]:
                if not isinstance(seg, dict):
                    continue
                for bl in ((seg.get("bus") or {}).get("buslines") or [])[:1]:
                    if isinstance(bl, dict) and bl.get("name"):
                        out.append(str(bl["name"]))
                if isinstance(seg.get("railway"), dict) and seg["railway"].get("name"):
                    out.append(str(seg["railway"]["name"]))
            return out

        def _transit_duration(t: dict[str, Any]) -> float:
            cost = t.get("cost") if isinstance(t.get("cost"), dict) else {}
            return _parse_floats(cost.get("duration")) or float("inf")

        rows = [t for t in transits if isinstance(t, dict)]
        # 用户点名地铁 → 优先含地铁的方案（全地铁优先，再看耗时）；
        # 否则按耗时从短到长。高德的 transits[0] 不一定是最好方案：
        # 双流→天府首位是 3 小时公交专线，地铁方案排在后面（1 小时 46 分）。
        want_metro = "地铁" in str(prefer or "")
        if want_metro:
            metro_rows = [t for t in rows if any("地铁" in ln for ln in _transit_lines(t))]
            pure_metro = [
                t
                for t in metro_rows
                if _transit_lines(t)
                and all(("地铁" in ln or "号线" in ln) for ln in _transit_lines(t))
            ]
            pool = pure_metro or metro_rows or rows
        else:
            pool = rows
        best = min(pool, key=_transit_duration) if pool else transits[0]
        cost = best.get("cost") if isinstance(best.get("cost"), dict) else {}
        meters = _parse_floats(best.get("distance")) or 0.0
        seconds = _parse_floats(cost.get("duration")) or 0.0
        fee = _parse_floats(cost.get("transit_fee"))
        lines: list[str] = _transit_lines(best)
        return {
            "ok": True,
            "mode": "transit",
            "origin_name": origin_name or None,
            "dest_name": dest_name or None,
            "approx_distance": _human_distance(meters),
            "approx_time": _human_duration(seconds),
            "transit_fee": fee,
            "transit_lines": lines[:4],
            "step_summary": lines[:4],
        }
    if mode == "riding":
        path = getattr(settings, "amap_direction_bicycling_path", None) or "/v4/direction/bicycling"
        data = _get_json(path, {"origin": origin_s, "destination": dest_s})
        # v4 bicycling：status 字段可能缺失，data.paths 才是结果
        paths = (data.get("data") or {}).get("paths") or []
        if not paths or not isinstance(paths[0], dict):
            return {"ok": False, "error": data.get("info") or "empty_paths", "origin_name": origin_name or None, "dest_name": dest_name or None}
        best = paths[0]
        meters = _parse_floats(best.get("distance")) or 0.0
        seconds = _parse_floats(best.get("duration")) or 0.0
        steps: list[str] = []
        for step in (best.get("steps") or [])[:5]:
            if isinstance(step, dict):
                instr = _blank(step.get("instruction")) or _blank(step.get("road"))
                if instr:
                    steps.append(instr)
        return {
            "ok": True,
            "mode": "riding",
            "origin_name": origin_name or None,
            "dest_name": dest_name or None,
            "approx_distance": _human_distance(meters),
            "approx_time": _human_duration(seconds),
            "step_summary": steps,
        }
    if mode == "walking":
        path = getattr(settings, "amap_direction_walking_path", None) or "/v3/direction/walking"
        params = {"origin": origin_s, "destination": dest_s}
    else:
        path = getattr(settings, "amap_direction_driving_path", None) or "/v3/direction/driving"
        params = {
            "origin": origin_s,
            "destination": dest_s,
            "extensions": "base",
            "strategy": "0",
        }
    data = _get_json(path, params)
    if str(data.get("status")) != "1":
        return {
            "ok": False,
            "error": data.get("info") or "amap_route_error",
            "origin_name": origin_name or None,
            "dest_name": dest_name or None,
        }
    paths = (data.get("route") or {}).get("paths") or []
    if not paths or not isinstance(paths[0], dict):
        return {"ok": False, "error": "empty_paths", "origin_name": origin_name or None, "dest_name": dest_name or None}
    best = paths[0]
    try:
        meters = float(best.get("distance") or 0)
    except (TypeError, ValueError):
        meters = 0.0
    try:
        seconds = float(best.get("duration") or 0)
    except (TypeError, ValueError):
        seconds = 0.0
    steps: list[str] = []
    for step in (best.get("steps") or [])[:5]:
        if isinstance(step, dict):
            instr = _blank(step.get("instruction")) or _blank(step.get("road"))
            if instr:
                steps.append(instr)
    return {
        "ok": True,
        "mode": mode,
        "origin_name": origin_name or None,
        "dest_name": dest_name or None,
        "approx_distance": _human_distance(meters),
        "approx_time": _human_duration(seconds),
        "step_summary": steps,
    }


def amap_distance_by_coords(
    *,
    origin_lng: float,
    origin_lat: float,
    dest_lng: float,
    dest_lat: float,
    mode: DistanceMode = "driving",
    origin_name: str = "",
    dest_name: str = "",
) -> dict[str, Any]:
    settings = get_settings()
    type_map = {"driving": "1", "walking": "3", "straight": "0"}
    path = settings.amap_distance_path or "/v3/distance"
    data = _get_json(
        path,
        {
            "origins": f"{origin_lng},{origin_lat}",
            "destination": f"{dest_lng},{dest_lat}",
            "type": type_map.get(mode, "1"),
        },
    )
    if str(data.get("status")) != "1":
        return {
            "ok": False,
            "error": data.get("info") or "amap_error",
            "origin_name": origin_name or None,
            "dest_name": dest_name or None,
        }
    results = data.get("results") or []
    if not results or not isinstance(results[0], dict):
        return {"ok": False, "error": "empty_results"}
    first = results[0]
    try:
        meters = float(first.get("distance") or 0)
    except (TypeError, ValueError):
        meters = 0.0
    try:
        seconds = float(first.get("duration") or 0)
    except (TypeError, ValueError):
        seconds = 0.0
    return {
        "ok": True,
        "mode": mode,
        "origin_name": origin_name or None,
        "dest_name": dest_name or None,
        "approx_distance": _human_distance(meters),
        "approx_time": _human_duration(seconds),
    }


def _poi_city_matches(poi_city: str, want_city: str) -> bool:
    """POI 返回城市与期望城市是否同城（「北京市」≈「北京」；空值视为未知、放行）。"""
    want = (want_city or "").strip().rstrip("市")
    got = (poi_city or "").strip().rstrip("市")
    if not want or not got:
        return True
    return want in got or got in want


def _normalize_snapshot_city(city: str) -> str:
    """Drop unusable city hints (slash multi-city, bare 县/地区等) that break place/text."""
    c = (city or "").strip()
    if not c:
        return ""
    if "/" in c or "\\" in c or "、" in c:
        return ""
    # 高德 city 更吃「市/区」名；纯「xx县」偶发 USER_ABROAD_* 限额，交给无 city 回退
    if c.endswith("县") and len(c) <= 4:
        return ""
    return c


# 兼容旧调用名
_https_photo_url = ensure_https_url


def extract_photo_urls(photos: Any, *, limit: int = 3) -> list[str]:
    """高德 photos 数组（或 url 列表）→ 去重 URL（统一 https）。

    候选多于 limit 时用 random.sample 无放回抽取（方案 A：写入快照缓存时抽一次，
    缓存有效期内同一景点图固定）。
    """
    out: list[str] = []
    seen: set[str] = set()
    if not isinstance(photos, list):
        return out
    for ph in photos:
        url = ""
        if isinstance(ph, dict):
            # 高德偶发 url / image_url / pic_url
            url = str(
                ph.get("url") or ph.get("image_url") or ph.get("pic_url") or ""
            ).strip()
        elif isinstance(ph, str):
            url = ph.strip()
        url = ensure_https_url(url)
        if not url or url in seen:
            continue
        seen.add(url)
        out.append(url)
    k = max(1, int(limit))
    if len(out) <= k:
        return out
    return random.sample(out, k)


def photos_to_markdown(spot_name: str, photos: Any, *, limit: int = 3) -> str:
    """把高德 photos 转成 ![](URL) 多行 Markdown（无 alt，直接出图）。"""
    _ = spot_name  # 保留入参兼容调用方；alt 故意留空
    urls = extract_photo_urls(photos, limit=limit)
    if not urls and isinstance(photos, list):
        # 已是纯 URL 列表时 extract 已覆盖；再兜底一次
        urls = [
            ensure_https_url(str(u))
            for u in photos
            if isinstance(u, str) and str(u).strip()
        ][:limit]
    return "\n".join(f"![]({url})" for url in urls)


def amap_poi_snapshot_by_name(*, name: str, city: str = "") -> dict[str, Any]:
    city_use = _normalize_snapshot_city(city)
    snap_key = f"poi_snapshot_v3:{normalize_cache_name(name)}|{normalize_cache_name(city_use)}"
    cached = _cache_get(snap_key)
    if isinstance(cached, dict):
        # 旧缓存可能仍是 http；读出时统一升 https，避免小程序混合内容拦截
        photos = cached.get("photos")
        if isinstance(photos, list) and photos:
            fixed = [ensure_https_url(str(u)) for u in photos]
            if fixed != list(photos):
                cached = dict(cached)
                cached["photos"] = fixed
                cached["photos_md"] = photos_to_markdown(
                    str(cached.get("name") or name), fixed, limit=len(fixed)
                )
        return cached

    settings = get_settings()
    path = getattr(settings, "amap_place_text_path", None) or "/v3/place/text"

    def _search(city_arg: str) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        params: dict[str, Any] = {"keywords": name, "offset": 10, "page": 1, "extensions": "all"}
        if city_arg:
            # city 只作「相关城市」的软提示，不 citylimit：硬限制会把
            # 「青海湖」锁进成都市，命中「青海湖工具四川总代理」这类同名杂店。
            params["city"] = city_arg
        data = _get_json(path, params)
        if str(data.get("status")) != "1":
            return data, []
        return data, [p for p in (data.get("pois") or []) if isinstance(p, dict)]

    data, pois = _search(city_use)
    # 带 city 失败或空结果时，无 city 再试一次（异常 city_norm 常触发限额/空集）
    if city_use and (str(data.get("status")) != "1" or not pois):
        data2, pois2 = _search("")
        if str(data2.get("status")) == "1" and pois2:
            data, pois = data2, pois2
        elif str(data.get("status")) != "1" and str(data2.get("status")) != "1":
            return {"ok": False, "error": data2.get("info") or data.get("info") or "poi_search_failed", "name": name}

    if str(data.get("status")) != "1":
        return {"ok": False, "error": data.get("info") or "poi_search_failed", "name": name}
    if not pois:
        empty = {
            "ok": True,
            "name": name,
            "opening_hours": None,
            "adult_price": None,
            "is_free": None,
            "ticket_remark": None,
            "photos": [],
            "photos_md": "",
            "note": "高德未返回匹配，开放时间/票价未知",
        }
        _cache_set(snap_key, empty)
        return empty

    # 地理校验：名称等级 + 类型 + adcode 归属。有 city 时只接受同城，
    # 没有就返回候选城市让上层追问，绝不拿异地同名点凑数。
    from app.geo.resolver import (
        ambiguous_place_cities,
        is_natural_landmark,
        pick_candidate,
        rank_candidates,
        resolve_district,
        resolve_entrance,
    )

    city_parts = [
        x.strip()
        for x in re.split(r"[+＋、/／,，\s]+", city_use or "")
        if x.strip()
    ]
    # 用户没给城市、且同名地点跨省散落（人民公园 → 成都/上海/天津…）：
    # 不猜坐标，直接返回候选城市让上层追问；用户补了城市再继续调工具。
    if not city_parts:
        from app.geo.resolver import _preferred_region

        amb = ambiguous_place_cities(name, preferred_region=_preferred_region(name))
        if amb:
            ambiguous = {
                "ok": True,
                "name": name,
                "ambiguous": True,
                "candidate_cities": amb,
                "opening_hours": None,
                "adult_price": None,
                "is_free": None,
                "ticket_remark": None,
                "photos": [],
                "photos_md": "",
                "note": "同名地点分布在多个城市，需要用户指定城市",
            }
            _cache_set(snap_key, ambiguous)
            return ambiguous
    district = resolve_district(city_parts[0]) if city_parts else None
    candidates = rank_candidates(pois, query=name, city=city_use, district=district)
    picked, geo_flags = pick_candidate(candidates, city=city_use)
    # 同名 POI 可能散落多城：把候选城市带出去，供调用方在无法确定城市时追问。
    candidate_cities: list[str] = []
    for p in pois:
        c = _blank(p.get("cityname"))
        if c and c not in candidate_cities:
            candidate_cities.append(c)
    candidate_cities = candidate_cities[:5]
    poi = picked.poi if picked is not None else {}
    if not poi:
        no_match = {
            "ok": True,
            "name": name,
            "opening_hours": None,
            "adult_price": None,
            "is_free": None,
            "ticket_remark": None,
            "photos": [],
            "photos_md": "",
            "candidate_cities": candidate_cities,
            "note": "高德未返回同城匹配，开放时间/票价未知",
            "geo_flags": geo_flags,
        }
        _cache_set(snap_key, no_match)
        return no_match
    biz = poi.get("biz_ext") if isinstance(poi.get("biz_ext"), dict) else {}
    opening = (
        _blank(biz.get("opentime2"))
        or _blank(biz.get("open_time"))
        or _blank(biz.get("opentime"))
        or _blank(poi.get("opentime2"))
        or _blank(poi.get("opentime"))
    )
    cost = _blank(biz.get("cost")) or _blank(poi.get("cost"))
    price, is_free, remark = _parse_cost(cost)
    lat = lng = None
    loc = (_blank(poi.get("location")) or "").split(",")
    if len(loc) == 2:
        try:
            lng, lat = float(loc[0]), float(loc[1])
        except ValueError:
            lat = lng = None
    poi_name = _blank(poi.get("name")) or name
    # 大湖/大山：几何中心（湖面/山体）不可达，坐标改到游客中心/景区入口。
    # 仅保留展示名（「青海湖」），坐标/地址/行政区来自入口点。
    entrance = None
    if is_natural_landmark(name):
        entrance = resolve_entrance(name, city=city_use, pois=pois, ref_lng=lng, ref_lat=lat)
        if entrance is not None:
            lng, lat = entrance.lng, entrance.lat
    photo_urls = extract_photo_urls(poi.get("photos"), limit=3)
    photos_md = photos_to_markdown(poi_name, photo_urls, limit=3)
    cityname = _blank(poi.get("cityname")) or (entrance.cityname if entrance else "")
    pname = _blank(poi.get("pname")) or (entrance.pname if entrance else "")
    adcode = _blank(poi.get("adcode")) or (entrance.adcode if entrance else "")
    if entrance is not None:
        # 坐标已换成入口点：行政区/城市随入口点走（青海湖湖面在海北州，
        # 二郎剑入口在海南州），否则路线 adcode 与坐标对不上。
        cityname = entrance.cityname or cityname
        pname = entrance.pname or pname
        adcode = entrance.adcode or adcode
    result = {
        "ok": True,
        "name": poi_name,
        "address": _blank(poi.get("address")) if entrance is None else entrance.name,
        "opening_hours": opening,
        "adult_price": price,
        "is_free": is_free,
        "ticket_remark": remark,
        "duration_hours": None,
        "lat": lat,
        "lng": lng,
        "adcode": adcode,
        "pname": pname,
        "cityname": cityname,
        "candidate_cities": candidate_cities,
        "entrance_name": entrance.name if entrance else None,
        "photos": photo_urls,
        "photos_md": photos_md,
    }
    if entrance is not None:
        result["geo_flags"] = list(geo_flags) + [f"geo_entrance:{entrance.name}"]
    _cache_set(snap_key, result)
    return result


def amap_nearby_by_coords(
    *,
    lng: float,
    lat: float,
    self_name: str = "",
    radius_m: int = 3000,
    keywords: str = "风景名胜",
) -> dict[str, Any]:
    settings = get_settings()
    path = getattr(settings, "amap_place_around_path", None) or "/v3/place/around"
    radius_m = max(500, min(int(radius_m or 3000), 5000))
    kw = (keywords or "风景名胜").strip() or "风景名胜"
    # typecode 110000 = 旅游景点。只在明确查景点时限制；
    # 住宿/停车场/购物/餐饮等类别不能被这个过滤条件挡掉，否则查不到结果。
    types = "110000" if kw == "风景名胜" else ""
    params: dict[str, Any] = {
        "location": f"{lng},{lat}",
        "keywords": kw,
        "radius": radius_m,
        "offset": 10,
        "page": 1,
        "extensions": "all",
    }
    if types:
        params["types"] = types
    data = _get_json(path, params)
    if str(data.get("status")) != "1":
        return {"ok": False, "error": data.get("info") or "nearby_failed", "items": []}
    self_n = re.sub(r"\s+", "", self_name or "")
    items: list[dict[str, Any]] = []
    seen: set[str] = set()
    for poi in data.get("pois") or []:
        if not isinstance(poi, dict):
            continue
        name = _blank(poi.get("name"))
        if not name:
            continue
        key = re.sub(r"\s+", "", name)
        if self_n and (key == self_n or self_n in key or key in self_n):
            continue
        if key in seen:
            continue
        try:
            dist_m = float(poi.get("distance")) if poi.get("distance") not in (None, "") else None
        except (TypeError, ValueError):
            dist_m = None
        if dist_m is not None and dist_m < 200:
            continue
        biz = poi.get("biz_ext") if isinstance(poi.get("biz_ext"), dict) else {}
        opening = _blank(biz.get("opentime2")) or _blank(biz.get("opentime"))
        price, is_free, remark = _parse_cost(_blank(biz.get("cost")))
        seen.add(key)
        items.append(
            {
                "name": name,
                "approx_distance": _human_distance(dist_m),
                "opening_hours": opening,
                "adult_price": price,
                "is_free": is_free,
                "ticket_remark": remark,
            }
        )
        if len(items) >= 5:
            break
    return {"ok": True, "center": self_name or None, "items": items}


def amap_distance(**kwargs: Any) -> dict[str, Any]:
    return amap_distance_by_coords(**kwargs)


def _resolve_spot(ctx: Any, spot_id: str):
    from app.tools.registry import ToolContext

    spots = ctx.spots if isinstance(ctx, ToolContext) else None
    if spots is None:
        return None, {"ok": False, "error": "missing_spot_index"}
    spot = spots.get(spot_id)
    if not spot:
        return None, {"ok": False, "error": f"unknown_spot_id:{spot_id}"}
    if spot.get("lat") is None or spot.get("lng") is None:
        return spot, {"ok": False, "error": f"spot_missing_location:{spot.get('name')}"}
    return spot, None


def _handle_amap_route(args: dict[str, Any], ctx: Any) -> dict[str, Any]:
    o, err = _resolve_spot(ctx, str(args.get("origin_id") or ""))
    if err:
        return err
    d, err = _resolve_spot(ctx, str(args.get("dest_id") or ""))
    if err:
        return err
    assert o and d
    return amap_route_by_coords(
        origin_lng=float(o["lng"]),
        origin_lat=float(o["lat"]),
        dest_lng=float(d["lng"]),
        dest_lat=float(d["lat"]),
        mode=str(args.get("mode") or "driving"),  # type: ignore[arg-type]
        origin_name=str(o.get("name") or ""),
        dest_name=str(d.get("name") or ""),
    )


def _handle_amap_distance(args: dict[str, Any], ctx: Any) -> dict[str, Any]:
    o, err = _resolve_spot(ctx, str(args.get("origin_id") or ""))
    if err:
        return err
    d, err = _resolve_spot(ctx, str(args.get("dest_id") or ""))
    if err:
        return err
    assert o and d
    return amap_distance_by_coords(
        origin_lng=float(o["lng"]),
        origin_lat=float(o["lat"]),
        dest_lng=float(d["lng"]),
        dest_lat=float(d["lat"]),
        mode=str(args.get("mode") or "driving"),  # type: ignore[arg-type]
        origin_name=str(o.get("name") or ""),
        dest_name=str(d.get("name") or ""),
    )


def _handle_amap_poi_snapshot(args: dict[str, Any], ctx: Any) -> dict[str, Any]:
    from app.tools.registry import ToolContext

    spots = ctx.spots if isinstance(ctx, ToolContext) else None
    if spots is None:
        return {"ok": False, "error": "missing_spot_index"}
    spot = spots.get(str(args.get("spot_id") or ""))
    if not spot:
        return {"ok": False, "error": "unknown_spot_id"}
    visit = spot.get("visit_info") if isinstance(spot.get("visit_info"), dict) else {}
    opening = _blank(visit.get("opening_hours"))
    if not opening:
        content = spot.get("content") if isinstance(spot.get("content"), dict) else {}
        opening = _blank(content.get("opening_hours"))
    ticket = visit.get("ticket") if isinstance(visit.get("ticket"), dict) else {}
    if opening:
        price = spot.get("adult_price")
        if price is None:
            price = ticket.get("adult_price")
        return {
            "ok": True,
            "name": spot.get("name"),
            "opening_hours": opening,
            "adult_price": price,
            "is_free": spot.get("is_free") if spot.get("is_free") is not None else ticket.get("is_free"),
            "ticket_remark": ticket.get("remark"),
            "source": "kb_card",
            "note": "名片已有开放时间，未重复请求高德",
        }
    return amap_poi_snapshot_by_name(
        name=str(spot.get("name") or ""),
        city=str(spot.get("city") or spot.get("city_norm") or ""),
    )


def _handle_amap_nearby_pois(args: dict[str, Any], ctx: Any) -> dict[str, Any]:
    """周边检索。

    两种锚点：
    - **景点锚**（默认）：`spot_id` 必填，走 ToolContext.spots。
    - **城市锚**（降级备用）：传 `city` 时按城市名反查坐标。

    城市锚必须通过 `city_coord_is_plausible()` 校验 —— 城市没有内置坐标，
    按名反查可能命中市中心某个 POI 也可能命中别处同名地点，偏差几百米到
    几公里，对 3km 半径的周边检索是致命的。校验不过 → 直接报错，
    **不硬凑**（调用方据此降级到「无锚点」）。

    两种锚点**不并列**：给了 city 就不再看 spot_id，
    保证一轮最多出一份 POI 列表。
    """
    city = str(args.get("city") or "").strip()
    if city:
        from app.graph.anchor import resolve_city_anchor

        anchor = resolve_city_anchor(city)
        if anchor.type != "city" or not anchor.has_coords:
            return {"ok": False, "error": "city_anchor_unavailable", "items": []}
        return amap_nearby_by_coords(
            lng=float(anchor.lng or 0.0),
            lat=float(anchor.lat or 0.0),
            self_name=str(anchor.name or ""),
            radius_m=int(args.get("radius_m") or 3000),
            keywords=str(args.get("keywords") or "风景名胜"),
        )
    spot, err = _resolve_spot(ctx, str(args.get("spot_id") or ""))
    if err:
        return err
    assert spot
    return amap_nearby_by_coords(
        lng=float(spot["lng"]),
        lat=float(spot["lat"]),
        self_name=str(spot.get("name") or ""),
        radius_m=int(args.get("radius_m") or 3000),
        keywords=str(args.get("keywords") or "风景名胜"),
    )


def _handle_amap_route_coords(args: dict[str, Any], _ctx: Any) -> dict[str, Any]:
    """按坐标直接算路线（预取用；无 spot id 上下文）。

    对外不暴露给 LLM（expose=False），仅供 Pipeline 内部预取调用。
    """
    return amap_route_by_coords(
        origin_lng=float(args.get("origin_lng") or 0.0),
        origin_lat=float(args.get("origin_lat") or 0.0),
        dest_lng=float(args.get("dest_lng") or 0.0),
        dest_lat=float(args.get("dest_lat") or 0.0),
        mode=str(args.get("mode") or "driving"),  # type: ignore[arg-type]
        origin_name=str(args.get("origin_name") or ""),
        dest_name=str(args.get("dest_name") or ""),
        city1=str(args.get("city1") or ""),
        city2=str(args.get("city2") or ""),
        prefer=str(args.get("prefer") or ""),
    )


def _handle_amap_snapshot_by_name(args: dict[str, Any], _ctx: Any) -> dict[str, Any]:
    """按名称+城市查景点实况（名片补全 / 图片取证用）。"""
    return amap_poi_snapshot_by_name(
        name=str(args.get("name") or ""),
        city=str(args.get("city") or ""),
    )


def _handle_amap_verify_poi(args: dict[str, Any], _ctx: Any) -> dict[str, Any]:
    """按名称+城市验证 POI 真实存在（世界知识推荐的事实核验用，内部工具）。

    只做存在性校验，不取开放时间/票价：带 city 搜不到时**不带 city 再试一次**，
    但要求返回的 cityname 与期望城市同城，防止「同名异地」误判为存在。
    """
    name = str(args.get("name") or "").strip()
    city = str(args.get("city") or "").strip()
    if not name:
        return {"ok": False, "error": "missing_name", "name": name}
    settings = get_settings()
    path = getattr(settings, "amap_place_text_path", None) or "/v3/place/text"

    def _search(city_arg: str) -> list[dict[str, Any]]:
        params: dict[str, Any] = {
            "keywords": name,
            "offset": 5,
            "page": 1,
            "extensions": "base",
        }
        if city_arg:
            params["city"] = city_arg
            params["citylimit"] = "true"
        data = _get_json(path, params)
        if str(data.get("status")) != "1":
            return []
        return [p for p in (data.get("pois") or []) if isinstance(p, dict)]

    city_use = _normalize_snapshot_city(city)
    pois = _search(city_use) if city_use else _search("")
    if city_use and not pois:
        # 城市名写法差异（区县 vs 市）时无 city 再试，但下方仍校验同城
        pois = _search("")

    def _score(p: dict[str, Any]) -> int:
        title = str(p.get("name") or "").strip()
        s = 100 if title == name else (40 if name in title or title in name else 0)
        if str(p.get("type") or "").startswith("旅游景点"):
            s += 20
        return s

    best: dict[str, Any] | None = None
    for p in sorted(pois, key=_score, reverse=True):
        if _score(p) < 40:
            continue
        poi_city = str(p.get("cityname") or "").strip()
        if city_use and poi_city:
            want = city_use.rstrip("市")
            got = poi_city.rstrip("市")
            if want not in got and got not in want:
                continue
        best = p
        break
    if best is None:
        return {"ok": False, "error": "not_found", "name": name, "city": city or None}
    loc = (_blank(best.get("location")) or "").split(",")
    lng = lat = None
    if len(loc) == 2:
        try:
            lng, lat = float(loc[0]), float(loc[1])
        except ValueError:
            lng = lat = None
    if lng is None or lat is None:
        return {"ok": False, "error": "no_location", "name": name}
    return {
        "ok": True,
        "name": _blank(best.get("name")) or name,
        "cityname": _blank(best.get("cityname")),
        "pname": _blank(best.get("pname")),
        "address": _blank(best.get("address")),
        "typecode": _blank(best.get("typecode")),
        "lng": lng,
        "lat": lat,
    }


def _amap_fallback(
    _result: dict[str, Any] | None, _exc: BaseException | None
) -> dict[str, Any]:
    """高德失败：不编造数据，返回空结果 + 明确错误码。"""
    return {"ok": False, "error": "amap_unavailable", "items": [], "approx_time": ""}


def _register() -> None:
    from app.tools.registry import ToolSpec, register

    register(
        ToolSpec(
            name="amap_route",
            description=(
                "高德路径规划：按景点 id 算驾车/步行路线，返回大约公里数与大约分钟数。"
                "串联景点时必须调用；不要自己估时间。"
            ),
            parameters={
                "type": "object",
                "properties": {
                    "origin_id": {"type": "string", "description": "起点景点 id"},
                    "dest_id": {"type": "string", "description": "终点景点 id"},
                    "mode": {"type": "string", "enum": ["driving", "walking"]},
                },
                "required": ["origin_id", "dest_id"],
            },
            handler=_handle_amap_route,
            source_kind="external",
            commit_level="estimated",
            source_name="高德地图",
            tags=frozenset({"external", "amap", "itinerary"}),
            cost_units=1,
            cacheable=True,
            cache_ttl_sec=21600,
            timeout_sec=12.0,
            fallback=_amap_fallback,
        )
    )
    register(
        ToolSpec(
            name="amap_poi_snapshot",
            description=(
                "高德景点实况：开放时间、门票原文（有数字才解析价格）。"
                "没有就返回空/未知，禁止编造。"
            ),
            parameters={
                "type": "object",
                "properties": {"spot_id": {"type": "string"}},
                "required": ["spot_id"],
            },
            handler=_handle_amap_poi_snapshot,
            source_kind="external",
            commit_level="estimated",
            source_name="高德地图",
            tags=frozenset({"external", "amap", "itinerary"}),
            cost_units=1,
            cacheable=True,
            cache_ttl_sec=21600,
            timeout_sec=12.0,
            fallback=_amap_fallback,
        )
    )
    register(
        ToolSpec(
            name="amap_nearby_pois",
            description=(
                "高德周边检索。keywords 可传「风景名胜」或「美食」「餐饮」查附近设施/美食。"
                "默认按景点锚（spot_id）；也可用 city 指定城市锚（降级备用）。"
                "只返回实际结果；没有则为空列表。多日行程请每天只对 1 个核心点调用 1 次。"
            ),
            parameters={
                "type": "object",
                "properties": {
                    "spot_id": {"type": "string"},
                    "city": {
                        "type": "string",
                        "description": "城市锚（降级备用）：传城市名，如「西宁」；不要与 spot_id 同用",
                    },
                    "radius_m": {"type": "integer", "description": "默认3000，最大5000"},
                    "keywords": {
                        "type": "string",
                        "description": "默认风景名胜；美食/餐饮用于核心点附近设施",
                    },
                },
                # 严格限制：**必须有一个锚点**（景点锚 spot_id 或城市锚 city）。
                # 原来只有 required:[spot_id]；加城市锚后不能取消这个约束，
                # 否则模型可能不传锚点就调「周边」——那正是要防的漂移。
                # 两者并列也要禁止：给出 city 时代码只看 city，不看 spot_id，
                # 保证一轮最多出一份 POI 列表。
                "anyOf": [{"required": ["spot_id"]}, {"required": ["city"]}],
            },
            handler=_handle_amap_nearby_pois,
            source_kind="external",
            commit_level="estimated",
            source_name="高德地图",
            tags=frozenset({"external", "amap", "itinerary"}),
            cost_units=1,
            cacheable=True,
            cache_ttl_sec=21600,
            timeout_sec=12.0,
            fallback=_amap_fallback,
        )
    )
    register(
        ToolSpec(
            name="amap_distance",
            description="轻量距离备用；优先用 amap_route。",
            parameters={
                "type": "object",
                "properties": {
                    "origin_id": {"type": "string"},
                    "dest_id": {"type": "string"},
                    "mode": {"type": "string", "enum": ["driving", "walking", "straight"]},
                },
                "required": ["origin_id", "dest_id"],
            },
            handler=_handle_amap_distance,
            source_kind="external",
            commit_level="estimated",
            source_name="高德地图",
            tags=frozenset({"external", "amap", "itinerary"}),
            cost_units=1,
            cacheable=True,
            cache_ttl_sec=21600,
            timeout_sec=12.0,
            fallback=_amap_fallback,
        )
    )
    # 内部工具：不进 LLM 投影，仅 Pipeline 直调（经 Broker 享受缓存/熔断/计费）
    register(
        ToolSpec(
            name="amap_route_coords",
            description="按坐标算路线（驾车/步行/公交/骑行；内部预取工具，不对模型开放）。",
            parameters={
                "type": "object",
                "properties": {
                    "origin_lng": {"type": "number"},
                    "origin_lat": {"type": "number"},
                    "dest_lng": {"type": "number"},
                    "dest_lat": {"type": "number"},
                    "mode": {"type": "string", "enum": ["driving", "walking", "transit", "riding"]},
                    "origin_name": {"type": "string"},
                    "dest_name": {"type": "string"},
                    "city1": {"type": "string", "description": "公交模式：起点城市 adcode"},
                    "city2": {"type": "string", "description": "公交模式：终点城市 adcode"},
                    "prefer": {"type": "string", "description": "公交模式偏好（如 地铁）：用于在多个方案里挑选"},
                },
                "required": [
                    "origin_lng",
                    "origin_lat",
                    "dest_lng",
                    "dest_lat",
                ],
            },
            handler=_handle_amap_route_coords,
            source_kind="external",
            commit_level="estimated",
            source_name="高德地图",
            tags=frozenset({"internal", "amap", "travel"}),
            cost_units=1,
            cacheable=True,
            cache_ttl_sec=21600,
            timeout_sec=12.0,
            fallback=_amap_fallback,
            expose=False,
        )
    )
    register(
        ToolSpec(
            name="amap_snapshot_by_name",
            description="按名称+城市查景点实况（内部补全工具，不对模型开放）。",
            parameters={
                "type": "object",
                "properties": {
                    "name": {"type": "string"},
                    "city": {"type": "string"},
                },
                "required": ["name"],
            },
            handler=_handle_amap_snapshot_by_name,
            source_kind="external",
            commit_level="estimated",
            source_name="高德地图",
            tags=frozenset({"internal", "amap", "travel"}),
            cost_units=1,
            cacheable=True,
            cache_ttl_sec=21600,
            timeout_sec=12.0,
            fallback=_amap_fallback,
            expose=False,
        )
    )
    register(
        ToolSpec(
            name="amap_nearby_coords",
            description="按坐标查周边 POI（内部工具：城区某地附近找店，不对模型开放）。",
            parameters={
                "type": "object",
                "properties": {
                    "lng": {"type": "number"},
                    "lat": {"type": "number"},
                    "self_name": {"type": "string"},
                    "radius_m": {"type": "integer"},
                    "keywords": {"type": "string"},
                },
                "required": ["lng", "lat"],
            },
            handler=lambda args, _ctx: amap_nearby_by_coords(
                lng=float(args.get("lng") or 0.0),
                lat=float(args.get("lat") or 0.0),
                self_name=str(args.get("self_name") or ""),
                radius_m=int(args.get("radius_m") or 3000),
                keywords=str(args.get("keywords") or "风景名胜"),
            ),
            source_kind="external",
            commit_level="estimated",
            source_name="高德地图",
            tags=frozenset({"internal", "amap", "travel"}),
            cost_units=1,
            cacheable=True,
            cache_ttl_sec=21600,
            timeout_sec=12.0,
            fallback=_amap_fallback,
            expose=False,
        )
    )
    register(
        ToolSpec(
            name="amap_verify_poi",
            description="按名称+城市验证景点存在并取坐标（内部核验工具，不对模型开放）。",
            parameters={
                "type": "object",
                "properties": {
                    "name": {"type": "string"},
                    "city": {"type": "string"},
                },
                "required": ["name"],
            },
            handler=_handle_amap_verify_poi,
            source_kind="external",
            commit_level="estimated",
            source_name="高德地图",
            tags=frozenset({"internal", "amap", "travel"}),
            cost_units=1,
            cacheable=True,
            cache_ttl_sec=21600,
            timeout_sec=12.0,
            fallback=_amap_fallback,
            expose=False,
        )
    )


_register()
