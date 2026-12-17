"""Guide itinerary: same-city day OR multi-day cross-city; no coordinates for users."""

from __future__ import annotations

import json
import logging
import re
import time
from collections import Counter, defaultdict
from typing import Any

from app.config import get_settings
from app.llm.qwen import QwenClient, QwenError, with_soft_deadline
from app.tools.broker import ToolBroker, build_broker
from app.tools.city_info import get_city_info
from app.tools.registry import SpotIndex, ToolContext, openai_tools
from app.tools.weather import WEATHER_UNAVAILABLE_REPLY

logger = logging.getLogger(__name__)


def _soft_deadline_sec() -> float:
    try:
        return float(get_settings().travel_soft_deadline_sec or 0)
    except Exception:  # pragma: no cover - 配置读取失败不设截止
        return 0.0


def itinerary_tool_names(
    *,
    multi_day: bool = False,
    skip_weather: bool = False,
) -> list[str]:
    """
    行程调度 allowlist（从全局 Registry 投影）。
    Python 已预取天气时去掉 weather_query，避免重复调度；
    多日默认不挂 nearby / get_city_info（美食已 region_foods 预注入）。
    """
    names: list[str] = [
        "amap_route",
        "amap_poi_snapshot",
        "amap_distance",
    ]
    if not multi_day:
        names.extend(["amap_nearby_pois", "get_city_info"])
    if not skip_weather:
        names.append("weather_query")
    # 日期工具：用户只说月日/节日名时，模型需要确定具体日期与星期
    # （景区「周一闭馆」这类信息只有落到具体日期才有意义）。
    names.append("resolve_travel_date")
    return names


def select_itinerary_tools(
    *,
    multi_day: bool = False,
    skip_weather: bool = False,
) -> list[dict[str, Any]]:
    return openai_tools(itinerary_tool_names(multi_day=multi_day, skip_weather=skip_weather))


def _prefetched_bits(prefetched: dict[str, Any] | None) -> tuple[list[str], list[str], bool]:
    raw = prefetched if isinstance(prefetched, dict) else {}
    weather = [str(x) for x in (raw.get("weather_tags") or []) if str(x).strip()]
    routes = [str(x) for x in (raw.get("route_tags") or []) if str(x).strip()]
    return weather, routes, bool(weather)

_ITINERARY_BASE = """【角色】
你是航途小程序出行助手「途途」，覆盖景点推荐、行程规划、交通衔接与玩法咨询，满足用户旅行出行相关需求。本轮负责行程草案。

【规则·共用】
1. 只用【候选景点】里的景点，禁止编造；标注来源为知识库核验的点可正常推荐，但不得再自行添加名单外景点。
2. 缺票价/开放时间就不写该项（不要留「以现场为准」占位句）；禁坐标；距离时间用「大约」。

【天气工具 weather_query】
1. 按需调用：只有当用户明确问天气，或询问爬山/户外是否合适、穿搭建议、带伞等受天气影响的问题，或需要按天气排户外/室内时，才调用 weather_query。
2. 强事实不查：问票价、开放时间、怎么走、历史介绍，绝对不准调天气工具。
3. 无城市不查：用户与资料都未给出城市时，工具参数禁止瞎填「北京」；必须先反问「您想查哪个城市的天气？」。有 city/spots 城市时用真实城市名。
4. 超时降级：天气 API 失败时，统一回复「""" + WEATHER_UNAVAILABLE_REPLY + """」；禁止编造预报。

【日期工具 resolve_travel_date】
1. 用户只说了月日 / 节日名 / 「下周六」「3天后」等相对表达时，必须调用 resolve_travel_date 拿到**绝对日期与星期几**再写正文，禁止自行假设年份或日期。
2. 景点的开放信息带星期限定（如「周二-周日 08:30-17:00」「周一不开放」）时，只有落到具体日期的星期才能判断那天开不开 —— 不知道星期就不写开放判断，禁止编造开闭馆。
3. 工具返回 day_type=holiday 时，当天是法定节假日（景区可能调整开放，客流大）；day_type=makeup_workday 时当天虽是周末但要上班，按工作日安排。
4. 用户明确问「今天几号 / 明天周几 / 是不是节假日」时，调用 get_current_datetime 或 resolve_travel_date，禁止凭记忆硬编码日期。
"""

_ITINERARY_DAY = """【任务】
依据 spots 与工具结果，写同城一日游攻略。

【规则·一日】
1. 只安排同一城市；跨城勿塞进同一天。
2. 工具合计≤5：route 仅相邻边（N 点最多 N-1）；snapshot≤2；nearby≤1；get_city_info≤1；weather_query≤1（仅按上方天气规则）。
3. 邻近点只能来自 amap_nearby_pois；串联用 amap_route（或 amap_distance）。

【输出】
严格四段（缺内容写「暂无」），勿加其它大标题；段内多行，段与段之间空一行：
【上午】景点名 + 一句亮点
【下午】景点名 + 一句亮点
【交通】A→B：大约多久、大约多远（无坐标时只写定性表述）
【注意】…（天气、票价/开放未知、美食等）

【写作模板】
- 每段 ≤120 字（上限，不是目标）；简介固定「一句定位 + 一处亮点 + 一处实用提示」，不要堆标签。
- 禁止出现「约X公里」「X分钟」占位符，禁止提 ID、工具预算、字段名等内部信息。
"""

_ITINERARY_MULTI = """【任务】
依据【候选景点】、【当地美食参考】与用户问题，写多日行程草案。

【规则·多日】
1. 目的地以用户问题 / 指定地点为准：点名单城则锁定；仅多城/环线可跨城，同日近程。
2. 天数按出行天数。
3. 工具合计≤5：勿调 nearby / 重复 get_city_info；snapshot≤2；同城才 route；跨城写高铁/汽车以当天为准；weather_query 按天气规则按需调用（每城最多 1 次）。

【输出】
严格按结构（N=trip_days），勿加其它大标题；每天一段，段内多行，天与天之间空一行：
【第1天】城市
上午：景点名 + 一句亮点
下午：景点名 + 一句亮点
晚上：活动或美食一句

【第2天】城市
上午：…
下午：…
晚上：…

（直到第N天，每天都要写，禁止合并或省略）

【交通概览】…
【注意】…（天气、季节、预约、未纳入点等）

【写作模板】
- 每天 ≤200 字（上限，不是目标；内容少就写短）；景点名直接写，不要重复罗列景点清单。
- 简介格式固定为「一句定位 + 一处亮点 + 一处实用提示」，不要堆标签。
- 开放时间/票价未知时不写该项；跨城交通只写「高铁/飞机，约需半天」这类定性表述。
- 无坐标/无ID时，城际与市内交通只写定性表述（如「地铁换乘约 30 分钟内」），
  禁止写「约X公里」「X分钟」占位符，也禁止提 ID、工具预算、字段名等内部信息。
- 海外目的地一律不编造精确距离、票价、开放时间。
"""

ITINERARY_SYSTEM = _ITINERARY_BASE + _ITINERARY_DAY
MULTI_DAY_SYSTEM = _ITINERARY_BASE + _ITINERARY_MULTI

_COORD_LEAK = re.compile(
    r"(?:经度|纬度|坐标|lng|lat|longitude|latitude)\s*[:=：]?\s*-?\d+(?:\.\d+)?|"
    r"-?\d{2,3}\.\d{2,}\s*[,，]\s*-?\d{2,3}\.\d{2,}",
    re.I,
)


def _coords(item: dict[str, Any]) -> tuple[float | None, float | None]:
    lat, lng = item.get("lat"), item.get("lng")
    location = item.get("location") if isinstance(item.get("location"), dict) else {}
    if lat is None:
        lat = location.get("lat")
    if lng is None:
        lng = location.get("lng")
    try:
        lat_f = float(lat) if lat is not None else None
    except (TypeError, ValueError):
        lat_f = None
    try:
        lng_f = float(lng) if lng is not None else None
    except (TypeError, ValueError):
        lng_f = None
    return lat_f, lng_f


def _city_of(item: dict[str, Any]) -> str:
    return str(item.get("city_norm") or item.get("city") or "").strip()


def _rank_by_preferred_tags(
    items: list[dict[str, Any]],
    preferred_tags: list[str] | None,
) -> list[dict[str, Any]]:
    """按偏好标签稳定排序（只加分不淘汰）：命中多的靠前。"""
    tags = [str(t) for t in (preferred_tags or []) if str(t).strip()]
    if not tags or not items:
        return items
    tag_set = set(tags)

    def hits(row: dict[str, Any]) -> int:
        have = {str(t) for t in (row.get("tags") or []) if str(t).strip()}
        return len(have & tag_set)

    return sorted(items, key=lambda r: -hits(r))


def select_same_city_spots(
    attractions: list[dict[str, Any]],
    *,
    preferred_city: str = "",
    limit: int = 5,
    preferred_tags: list[str] | None = None,
) -> tuple[str, list[dict[str, Any]], list[str]]:
    notes: list[str] = []
    ready: list[dict[str, Any]] = []
    for item in attractions:
        city = _city_of(item)
        lat, lng = _coords(item)
        name = item.get("name") or "未命名"
        if not city:
            notes.append(f"{name}：缺城市，未纳入行程")
            continue
        if lat is None or lng is None:
            notes.append(f"{name}：缺定位，未纳入行程")
            continue
        row = dict(item)
        row["lat"], row["lng"], row["city_norm"] = lat, lng, city
        ready.append(row)

    if not ready:
        return "", [], notes

    city = preferred_city or Counter(_city_of(x) for x in ready).most_common(1)[0][0]
    same = [x for x in ready if _city_of(x) == city]
    for x in ready:
        if _city_of(x) != city:
            notes.append(f"{x.get('name')}：不在{city}，未纳入同一天行程")
    same = _rank_by_preferred_tags(same, preferred_tags)
    return city, same[:limit], notes


def select_multi_place_spots(
    attractions: list[dict[str, Any]],
    *,
    limit: int = 10,
    per_city: int = 3,
    preferred_tags: list[str] | None = None,
) -> tuple[str, list[dict[str, Any]], list[str]]:
    """Cross-city candidate pool: diversify by city; prefer rows with coords."""
    notes: list[str] = []
    by_city: dict[str, list[dict[str, Any]]] = defaultdict(list)
    no_city: list[dict[str, Any]] = []

    for item in attractions:
        name = item.get("name") or "未命名"
        city = _city_of(item) or str(item.get("region") or "").strip()
        lat, lng = _coords(item)
        row = dict(item)
        row["lat"], row["lng"] = lat, lng
        row["city_norm"] = city or _city_of(item)
        if not city:
            notes.append(f"{name}：缺城市，仍作候选参考")
            no_city.append(row)
            continue
        if lat is None or lng is None:
            notes.append(f"{name}：缺定位，城际路程可能无法测算")
        by_city[city].append(row)

    picked: list[dict[str, Any]] = []
    city_order = sorted(by_city.keys(), key=lambda c: (-len(by_city[c]), c))
    # 城内先按偏好标签排序（只加分不淘汰），再做跨城轮转。
    for c in city_order:
        by_city[c] = _rank_by_preferred_tags(by_city[c], preferred_tags)
    counts = {c: 0 for c in city_order}
    while len(picked) < limit and city_order:
        progressed = False
        for c in list(city_order):
            if counts[c] >= per_city:
                continue
            bucket = by_city[c]
            if counts[c] >= len(bucket):
                continue
            picked.append(bucket[counts[c]])
            counts[c] += 1
            progressed = True
            if len(picked) >= limit:
                break
        if not progressed:
            break

    for row in no_city:
        if len(picked) >= limit:
            break
        picked.append(row)

    label = "、".join(city_order[:4]) if city_order else "多地"
    if len(city_order) > 4:
        label += "等"
    return label, picked[:limit], notes


def public_cards(spots: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """LLM 可见名片：不含坐标。"""
    out: list[dict[str, Any]] = []
    for s in spots:
        visit = s.get("visit_info") if isinstance(s.get("visit_info"), dict) else {}
        ticket = visit.get("ticket") if isinstance(visit.get("ticket"), dict) else {}
        content = s.get("content") if isinstance(s.get("content"), dict) else {}
        loc = s.get("location") if isinstance(s.get("location"), dict) else {}
        price = s.get("adult_price")
        if price is None:
            price = ticket.get("adult_price")
        out.append(
            {
                "id": s.get("id"),
                "name": s.get("name"),
                "city": _city_of(s),
                "category": s.get("category"),
                "tags": (s.get("tags") or [])[:5],
                "address": loc.get("address"),
                "opening_hours": visit.get("opening_hours") or None,
                "adult_price": price,
                "ticket_remark": ticket.get("remark"),
                "intro": content.get("intro") or s.get("intro") or s.get("summary"),
                "tips": content.get("tips") or s.get("tips"),
                "duration_hours": visit.get("duration_hours"),
            }
        )
    return out


def strip_coordinates(text: str) -> str:
    if not text:
        return text
    return _COORD_LEAK.sub("（位置已按地名说明，不展示坐标）", text)


def format_tool_trace_human(trace: list[dict[str, Any]]) -> list[str]:
    lines: list[str] = []
    for t in trace:
        name = t.get("name")
        res = t.get("result") or {}
        if not res.get("ok"):
            lines.append(f"- {name} 暂不可用：{res.get('error')}")
            continue
        if name in {"amap_route", "amap_distance"}:
            o, d = res.get("origin_name") or "?", res.get("dest_name") or "?"
            approx = "，".join(x for x in [res.get("approx_distance"), res.get("approx_time")] if x) or "见工具结果"
            lines.append(f"- {o} → {d}：{approx}")
        elif name == "amap_poi_snapshot":
            open_h = res.get("opening_hours") or "开放时间未知"
            if res.get("adult_price") is not None:
                price_s = f"门票大约{res.get('adult_price')}元"
            elif res.get("ticket_remark"):
                price_s = str(res.get("ticket_remark"))
            else:
                price_s = "票价未知"
            lines.append(f"- {res.get('name')}：{open_h}；{price_s}")
        elif name == "amap_nearby_pois":
            items = res.get("items") or []
            if not items:
                lines.append("- 附近：高德暂无结果")
            else:
                names = "、".join(
                    f"{i.get('name')}（{i.get('approx_distance') or '距离未知'}）" for i in items[:3]
                )
                lines.append(f"- 附近：{names}")
        elif name == "get_city_info":
            foods = "、".join((res.get("foods") or [])[:4])
            lines.append(
                f"- 地区卡片 {res.get('region')}：{res.get('season') or ''}"
                + (f"；美食 {foods}" if foods else "")
            )
        elif name in {"qweather_daily", "weather_query"}:
            place = res.get("place") or (t.get("args") or {}).get("city") or "?"
            if not res.get("ok"):
                hint = res.get("reply") or "暂不可用"
                lines.append(f"- 天气 {place}：{hint}")
            else:
                bits = []
                for d in (res.get("days") or [])[:5]:
                    bits.append(
                        f"{d.get('date') or d.get('day_index')} "
                        f"{d.get('text_day')}/{d.get('text_night')}"
                    )
                lines.append(f"- 天气 {place}：{'；'.join(bits) or '已查询'}")
        else:
            lines.append(f"- {name}：完成")
    return lines


def _spot_index_from_spots(spots: list[dict[str, Any]]) -> SpotIndex:
    rows: list[dict[str, Any]] = []
    for s in spots:
        if not s.get("id"):
            continue
        rows.append(
            {
                "id": s.get("id"),
                "name": s.get("name"),
                "city": _city_of(s),
                "city_norm": _city_of(s),
                "lat": s.get("lat"),
                "lng": s.get("lng"),
                "adult_price": s.get("adult_price"),
                "is_free": s.get("is_free"),
                "visit_info": s.get("visit_info") if isinstance(s.get("visit_info"), dict) else {},
                "content": s.get("content") if isinstance(s.get("content"), dict) else {},
            }
        )
    return SpotIndex.from_spots(rows)


async def plan_structured_itinerary(
    query: str,
    attractions: list[dict[str, Any]],
    qwen: QwenClient,
    *,
    preferred_city: str = "",
    preferred_tags: list[str] | None = None,
    prefetched: dict[str, Any] | None = None,
) -> tuple[str, list[dict[str, Any]], list[str], str]:
    city, spots, notes = select_same_city_spots(
        attractions,
        preferred_city=preferred_city,
        limit=5,
        preferred_tags=preferred_tags,
    )
    if len(spots) < 1:
        return "", [], notes or ["没有同城且能定位的景点，无法生成行程"], city

    weather_tags, route_tags, skip_weather = _prefetched_bits(prefetched)
    tool_ctx = ToolContext(spots=_spot_index_from_spots(spots))
    # 预取已给天气+路线：不再开工具轮，一次成文（最坏的「工具轮 + 成文」两次 LLM 省掉）。
    prefetch_ready = bool(skip_weather and route_tags)
    tools = (
        []
        if prefetch_ready
        else select_itinerary_tools(multi_day=False, skip_weather=skip_weather)
    )
    broker = build_broker(
        ctx=tool_ctx,
        names=itinerary_tool_names(multi_day=False, skip_weather=skip_weather),
        timeout_cap_sec=6.0,
    )
    # 天气已由 Python 预取：少一轮工具往返；否则仍允许 2 轮按需查天气
    max_rounds = 1 if skip_weather else 2
    if prefetch_ready:
        max_rounds = 0
    max_calls = 3 if skip_weather else 5
    reminder = (
        "只用【上午】【下午】【交通】【注意】；不要写坐标；"
        f"工具合计≤{max_calls}。"
    )
    if skip_weather:
        reminder += (
            "已核实天气已给出，禁止再调 weather_query；"
            "已核实交通路线优先采用，仅缺边再 amap_route。"
        )
    else:
        reminder += "按需 weather_query 后再排室内/户外。"

    payload: dict[str, Any] = {
        "query": query,
        "city": city,
        # 16日测试问题：交付给模型的键名用中文业务名，避免内部字段名被模型照抄进回答。
        "候选景点": public_cards(spots),
        "补充说明": notes,
        "输出要求": reminder,
        "工具预算": {
            "max_calls": max_calls,
            "snapshot_max": 2,
            "nearby_max": 1,
            "route": "adjacent_only",
            "weather_query": "disabled_prefetched" if skip_weather else "on_demand",
        },
    }
    if weather_tags or route_tags:
        payload["已核实结论"] = {
            k: v
            for k, v in {"weather": weather_tags[:2], "routes": route_tags[:3]}.items()
            if v
        }
    user = json.dumps(payload, ensure_ascii=False)
    try:
        content, _pin, _pout, trace = await with_soft_deadline(
            qwen.chat_with_tools(
                system=ITINERARY_SYSTEM,
                user=user,
                tools=tools,
                tool_dispatcher=broker.dispatcher(),
                temperature=0.3,
                max_tokens=900,
                max_rounds=max_rounds,
                final_nudge=(
                    "工具结果已齐。请不要再调用工具，直接按【上午】【下午】【交通】【注意】输出一日游正文。"
                ),
            ),
            _soft_deadline_sec(),
            label="itinerary_structured",
        )
    except QwenError:
        return "", [], notes + ["行程服务暂不可用"], city

    text = strip_coordinates((content or "").strip())
    if text and "【上午】" not in text:
        text = f"【上午】\n暂无\n【下午】\n暂无\n【交通】\n暂无\n【注意】\n{text}"
    return append_disclaimer(text), trace, notes, city


def multi_city_note(play_cities: list[str], planned_city: str) -> str:
    """多城游玩地只排了主城时说一句，而不是静默只排一个城市。"""
    extra = [c for c in (play_cities or []) if c and c.strip() != (planned_city or "").strip()]
    if not extra or not planned_city:
        return ""
    named = "、".join(dict.fromkeys(extra))
    return (
        f"你提到{named}和{planned_city}，两地相距较远，这份行程先聚焦{planned_city}；"
        f"想去{named}可以再单独安排 2~3 天。"
    )


def _preinject_region_foods(spots: list[dict[str, Any]], place_hint: str) -> list[dict[str, Any]]:
    """本地字典预注入省市美食/季节，避免多日行程再调 get_city_info / nearby。"""
    places: list[str] = []
    seen: set[str] = set()
    for p in re.split(r"[、,，/\s]+", place_hint or ""):
        p = p.strip()
        if p and p not in seen:
            seen.add(p)
            places.append(p)
    for s in spots:
        for key in (s.get("region"), _city_of(s)):
            k = str(key or "").strip()
            if k and k not in seen:
                seen.add(k)
                places.append(k)
    cards: list[dict[str, Any]] = []
    for place in places[:6]:
        info = get_city_info(place)
        if not info.get("ok"):
            continue
        region = str(info.get("region") or place)
        if any(c.get("region") == region for c in cards):
            continue
        cards.append(
            {
                "region": region,
                "season": info.get("season") or "",
                "foods": list(info.get("foods") or [])[:5],
            }
        )
    return cards


async def plan_multi_day_itinerary(
    query: str,
    attractions: list[dict[str, Any]],
    qwen: QwenClient,
    *,
    trip_days: int = 3,
    place_hint: str = "",
    preferred_tags: list[str] | None = None,
    prefetched: dict[str, Any] | None = None,
) -> tuple[str, list[dict[str, Any]], list[str], str]:
    days = max(2, min(int(trip_days or 3), 10))
    label, spots, notes = select_multi_place_spots(
        attractions,
        limit=min(4 + days * 2, 12),
        preferred_tags=preferred_tags,
    )
    if place_hint:
        label = place_hint
    if len(spots) < 1:
        return "", [], notes or ["没有可用候选景点，无法生成多日行程"], label

    region_foods = _preinject_region_foods(spots, label)
    weather_tags, route_tags, skip_weather = _prefetched_bits(prefetched)

    tool_ctx = ToolContext(spots=_spot_index_from_spots(spots))
    # 预取已给天气+路线：不再开工具轮，一次成文。
    prefetch_ready = bool(skip_weather and route_tags)
    tools = (
        []
        if prefetch_ready
        else select_itinerary_tools(multi_day=True, skip_weather=skip_weather)
    )
    broker = build_broker(
        ctx=tool_ctx,
        names=itinerary_tool_names(multi_day=True, skip_weather=skip_weather),
        timeout_cap_sec=6.0,
    )
    max_rounds = 1 if skip_weather else 2
    if prefetch_ready:
        max_rounds = 0
    max_calls = 3 if skip_weather else 5
    reminder = (
        f"必须输出【第1天】…【第{days}天】+【交通概览】+【注意】；每天一段、段内分上午/下午/晚上多行，"
        f"天与天之间空一行；可跨城；工具合计≤{max_calls}；禁止 nearby；"
        "美食只用【当地美食参考】里给出的；没有就不写具体店名。"
    )
    if skip_weather:
        reminder += (
            "已核实天气已给出，禁止再调 weather_query；"
            "已核实交通路线优先采用，仅同城缺边再 amap_route。"
        )
    else:
        reminder += "按需 weather_query 后再排户外/室内。"

    payload: dict[str, Any] = {
        "query": query,
        "place": label,
        "出行天数": days,
        # 16日测试问题：交付给模型的键名用中文业务名，避免内部字段名被模型照抄进回答。
        "候选景点": public_cards(spots),
        "当地美食参考": region_foods,
        "补充说明": notes,
        "输出要求": reminder,
        "工具预算": {
            "max_calls": max_calls,
            "core_spots_per_day": "1-2",
            "nearby_per_day_max": 0,
            "snapshot_max": 2,
            "route": "adjacent_same_city_only",
            "cross_city_route": False,
            "skip_nearby": True,
            "skip_get_city_info": True,
            "weather_query": "disabled_prefetched" if skip_weather else "on_demand",
        },
    }
    if weather_tags or route_tags:
        payload["已核实结论"] = {
            k: v
            for k, v in {"weather": weather_tags[:2], "routes": route_tags[:3]}.items()
            if v
        }
    user = json.dumps(payload, ensure_ascii=False)
    _t0 = time.perf_counter()
    try:
        content, _pin, _pout, trace = await with_soft_deadline(
            qwen.chat_with_tools(
                system=MULTI_DAY_SYSTEM,
                user=user,
                tools=tools,
                tool_dispatcher=broker.dispatcher(),
                temperature=0.35,
                max_tokens=1400,
                max_rounds=max_rounds,
                final_nudge=(
                    "工具结果已齐。请不要再调用工具，直接按【第N天】（每天多行、天间空行）"
                    "【交通概览】【注意】输出多日行程正文。"
                ),
            ),
            _soft_deadline_sec(),
            label="itinerary_multi_day",
        )
        logger.info(
            "itinerary multi_day gen: %.0fms days=%d rounds=%d tools=%d trace=%d text=%d",
            (time.perf_counter() - _t0) * 1000,
            days,
            max_rounds,
            len(tools),
            len(trace or []),
            len(content or ""),
        )
    except QwenError:
        logger.info(
            "itinerary multi_day gen failed after %.0fms",
            (time.perf_counter() - _t0) * 1000,
        )
        return "", [], notes + ["多日行程服务暂不可用"], label

    text = strip_coordinates((content or "").strip())
    if text and "【第1天】" not in text and "【第 1 天】" not in text:
        day_blocks = "\n".join(f"【第{i}天】\n暂无" for i in range(1, days + 1))
        text = f"{day_blocks}\n【交通概览】\n暂无\n【注意】\n{text}"
    return append_disclaimer(text), trace, notes, label


DISCLAIMER = "以上行程为建议参考，具体请以您实际游览速度为准。"


def append_disclaimer(text: str) -> str:
    """Python 侧固定追加免责声明，不依赖模型自觉。"""
    body = (text or "").strip()
    if not body:
        return body
    if DISCLAIMER in body:
        return body
    return f"{body}\n\n{DISCLAIMER}"
