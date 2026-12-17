"""Parse city / province / tags / price intent from a travel query."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Literal

from app.travel.kb_normalize import (
    CITY_BASES,
    OVERSEAS_CITY_BASES,
    PROVINCE_BASES,
    PROVINCE_SHORT_TO_NAME,
    expand_province_short_run,
    normalize_city,
    normalize_name,
    normalize_province,
    overseas_cities_in_text,
)

PriceSort = Literal["asc", "desc", "none"]
TripMode = Literal["same_city_day", "multi_day"]

TAG_VOCAB: tuple[str, ...] = tuple(
    sorted(
        {
            "拍照",
            "自然风光",
            "避暑",
            "历史人文",
            "登山徒步",
            "城市地标",
            "亲子游",
            "夜景",
            "宗教文化",
            "博物馆",
            "适合老人",
            "古镇",
            "动物观赏",
            "主题乐园",
        },
        key=len,
        reverse=True,
    )
)

_PRICE_LT = re.compile(
    r"(?:票价|门票|价格|价位)?\s*(?:低于|少于|不到|小于|<|＜)\s*(\d+(?:\.\d+)?)\s*(?:元|块)?"
)
_PRICE_LT2 = re.compile(r"(\d+(?:\.\d+)?)\s*(?:元|块)\s*(?:以下|以内)")
_CHEAP = re.compile(r"便宜|省钱|低价|性价比|实惠|穷游")
_EXPENSIVE = re.compile(r"高端|奢华|贵一点|贵一些|不差钱|豪华")

_QUERY_NOISE = re.compile(
    r"我想去|想去|帮我|请问|一下|有哪些|有什么|哪里好玩|怎么玩|好玩吗|好玩的|值得去吗|"
    r"在哪里|在哪|哪里|位置|地址|怎么去|如何到达|交通|开放时间|几点|"
    r"附近有什么美食|有什么美食|附近吃|好吃的|美食|餐饮|"
    r"介绍一下|介绍|是什么|景点|景区|旅游|旅行|攻略|推荐|路线|安排|规划|行程|怎么安排|怎么走|"
    r"便宜|省钱|门票|票价|低于|少于|不到|以下|以内|元|块|亲子|带娃|"
    r"给我一个|给我|一个|请|做个|帮我做|出游|游玩|玩法|生成|请生成|出一份|写一份|"
    r"看一下|看看|发几张|来几张|照片|图片|实景|风景照|"
    r"\d+\s*日游|[一二三四五六七八九十两多几]\s*日游|多日游|几日游|"
    r"自由行|跟团|深度游|环线"
)

# 排除/对比句式：「青海除了青海湖值得去」「成都除了宽窄巷子还有什么」。
# 「除了X」里的 X 是**排除项**，不是用户想找的景点名；整体剥掉，
# 别让「除了」被当成 name_query。
_EXCLUSION_RE = re.compile(
    r"(?:除了|去除|除去|除开|不算|不看|不要)\s*"
    r"[\u4e00-\u9fffA-Za-z0-9·\s]{1,12}?"
    r"(?=还有|以外|之外|外|$|值得|推荐|有哪|有什么|呢|啊|嘛|呀|\s)"
    r"|(?<![\u4e00-\u9fff])(?:还|另外|此外|别的|其他)[\u4e00-\u9fff]{0,4}?"
    r"(?=值得|推荐|去哪|哪里|有哪|有什么|好玩)"
)

# 粘在景点名后的口语后缀（噪声未剥净时再剥一层）
_NAME_TAIL = re.compile(
    r"(?:在哪里啊?|在哪啊?|哪里啊?|怎么去|如何到达|位置|地址|交通|"
    r"附近有?什么美食|有什么美食|附近吃什么|美食|好吃|"
    r"值得一去|值得去|值得吗|值得|怎么样|好不好玩|好玩吗|好玩|"
    r"门票|开放时间|介绍一下?|是什么|的?(?:图片|照片)|图片|照片|的|"
    r"啊|呢|呀|吗|吧)+$"
)

_DAY_NUM = {
    "一": 1,
    "二": 2,
    "两": 2,
    "三": 3,
    "四": 4,
    "五": 5,
    "六": 6,
    "七": 7,
    "八": 8,
    "九": 9,
    "十": 10,
}
_DAYS_RE = re.compile(
    r"(\d+)\s*天\s*(\d+)\s*晚"
    r"|(?<!月)(\d+)\s*(?:日|天)(?!\s*[后前内以号])"
    r"(?!\s*(?:出发|起飞|抵达|到达|飞|去))"
    r"(?:游|行程|攻略|怎么玩|安排)?"
    r"|(?:([一二三四五六七八九十两]))\s*(?:日|天)(?:游|行程|攻略|怎么玩|安排)?"
)
# 「第N天/第N日」是指代某一天，不是总天数；只认带「第」的写法。
_DAY_REF_RE = re.compile(r"第\s*([一二三四五六七八九十两\d]+)\s*[天日]")
# 裸「周末」= 两天（只在给了游玩动词/行程意图时才算天数）
_WEEKEND_DAYS_RE = re.compile(r"周末|跨周末")
_WEEKEND_PLAY_RE = re.compile(
    r"去|玩|逛|游|行程|攻略|安排|规划|路线|怎么玩|两天|2\s*天"
)
_MULTI_HINT = re.compile(
    r"多日游|几日游|环线|跨城|多地|多城|自由行|"
    r"(?:[2-9]|1\d|[二三四五六七八九十两])\s*日游|"
    r"三日|五日|七日|两日|三天|五天|七天|两天"
)
_SHORT_CHARS = "".join(PROVINCE_SHORT_TO_NAME.keys())
_SHORT_RUN_RE = re.compile(f"[{re.escape(_SHORT_CHARS)}]{{2,}}")

# 情绪向 + 模糊出行：low_rag 时走共情+方向，勿甩「换更具体城市」冷模板
_MOOD_CUE = re.compile(
    r"(?:"
    r"失恋|分手|心情(?:很|好)?差|难过|郁闷|压抑|压力大|心碎|情绪低落|"
    r"散散心|散心|透透气|放松一下|静一静|疗愈|治愈|"
    r"忘记(?:她|他|这段|这段感情)|忘了(?:她|他)|走出来"
    r")"
)
_PLACE_DESIRE = re.compile(
    r"(?:"
    r"想去|去个|去哪|找个地方|换个环境|旅行|度假|走走|出去走走|"
    r"海边|海岛|沙滩|山里|古镇|安静的地方|能让我"
    r")"
)


def is_mood_escape_travel_query(query: str) -> bool:
    """情绪向 + 模糊目的地/出行意愿（散心、海边等），非硬点名景点。"""
    q = (query or "").strip()
    if not q:
        return False
    return bool(_MOOD_CUE.search(q) and _PLACE_DESIRE.search(q))


# 地点清单推荐（非逐日攻略）
_SPOT_LIST_RE = re.compile(
    r"(?:"
    r"推荐几个|推荐一些|推荐一下|推荐景点|推荐地方|推荐玩|"
    r"有哪些|有什么好?(?:去|玩|的)?|"
    r"哪几个|哪些地方|哪些景点|几个地方|几个景点|绝佳地点|"
    r"哪里适合|哪里可以看|去哪看|哪里看|"
    r"赏樱(?:的)?(?:地点|地方|景点)|看樱花.{0,8}(?:地点|地方|景点|推荐)"
    r")"
)
# 明确行程/攻略（才允许第N天模板）
_EXPLICIT_GUIDE_RE = re.compile(
    r"(?:"
    r"攻略|行程|路线|怎么安排|排行程|重新规划|逐日|"
    r"一日游|两日游|三日游|五日游|多日游|几日游|\d+\s*日游|"
    r"[一二三四五六七八九十两]\s*日游|"
    r"自由行|怎么玩|"
    r"(?:两|三|四|五|几)天.{0,6}(?:游|玩|行程|攻略|计划)|"
    r"(?:安排|规划).{0,6}(?:行程|路线|几天|几日)"
    r")"
)


def is_spot_list_query(query: str) -> bool:
    """推荐几个地点/有哪些景点：走清单模板，不走第N天攻略。"""
    return bool(_SPOT_LIST_RE.search(query or ""))


def is_explicit_guide_query(query: str) -> bool:
    """用户明确要行程/攻略/N日游。"""
    return bool(_EXPLICIT_GUIDE_RE.search(query or ""))


def travel_reply_kind(query: str) -> Literal["spot_list", "guide", "default"]:
    """
    旅游回复版式互斥：spot_list 与 guide 冲突时，
    有明确天数/排行程 → guide，否则清单优先。
    """
    q = query or ""
    spot = is_spot_list_query(q)
    guide = is_explicit_guide_query(q)
    if spot and guide:
        if parse_trip_days(q) or re.search(r"安排|排行程|第\s*\d+\s*天", q):
            return "guide"
        return "spot_list"
    if spot:
        return "spot_list"
    if guide:
        return "guide"
    return "default"


@dataclass
class TravelIntent:
    city_norm: str = ""
    province_norm: str = ""
    province_norms: list[str] = field(default_factory=list)
    tags: list[str] = field(default_factory=list)
    max_price: float | None = None
    price_sort: PriceSort = "none"
    name_query: str = ""
    name_norm: str = ""
    trip_mode: TripMode = "same_city_day"
    trip_days: int = 1


def parse_day_reference(query: str) -> int | None:
    """「第三日/第3天」→ 3；总天数是行程天数，不是「第N天」。

    中文数字按逐位取值（「十二」= 12）。
    """
    m = _DAY_REF_RE.search(query or "")
    if not m:
        return None
    tok = m.group(1) or ""
    if tok.isdigit():
        n = int(tok)
    else:
        # 「十」=10，「十二」=12，「三」=3
        if tok.startswith("十"):
            n = 10 + _DAY_NUM.get(tok[1:], 0) if len(tok) > 1 else 10
        elif "十" in tok:
            head, _, tail = tok.partition("十")
            n = _DAY_NUM.get(head, 1) * 10 + (_DAY_NUM.get(tail, 0) if tail else 0)
        else:
            n = _DAY_NUM.get(tok, 0)
    return n if 1 <= n <= 30 else None


def parse_trip_days(query: str) -> int | None:
    q = query or ""
    # 先剥掉「第N天/第N日」：它是第几天，不是总共几天。
    q = _DAY_REF_RE.sub(" ", q)
    m = _DAYS_RE.search(q)
    if not m:
        if _WEEKEND_DAYS_RE.search(q) and _WEEKEND_PLAY_RE.search(q):
            return 2
        return None
    if m.group(1) and m.group(2):
        # 「2天1晚」→ 天数取大的那个（2 天）
        try:
            return max(1, min(max(int(m.group(1)), int(m.group(2)) + 1), 10))
        except ValueError:
            return None
    if m.group(3):
        try:
            n = int(m.group(3))
            return max(1, min(n, 10))
        except ValueError:
            return None
    return _DAY_NUM.get(m.group(4) or "", None)


def infer_trip_mode(
    query: str,
    *,
    city_norm: str,
    province_norms: list[str],
) -> tuple[TripMode, int]:
    q = query or ""
    # 「第三日」是指代某一天，不是三天行程：先剥掉再判多日。
    q = _DAY_REF_RE.sub(" ", q)
    days = parse_trip_days(q)
    if days == 1:
        return "same_city_day", 1
    if days is not None and days >= 2:
        return "multi_day", days
    explicit_multi = bool(_MULTI_HINT.search(q))
    multi_province = len(province_norms) >= 2
    # 勿用裸「游」：推荐赏樱等短问会被误抬成 multi_day
    province_tour = bool(province_norms) and not city_norm and bool(
        re.search(r"安排|规划|行程|路线|怎么玩|攻略|日游|自由行", q)
    )
    if multi_province or explicit_multi or province_tour:
        return "multi_day", days or (5 if multi_province else 3)
    return "same_city_day", 1


def _collect_provinces(query: str) -> list[str]:
    found: list[str] = []
    seen: set[str] = set()

    def add(name: str) -> None:
        n = normalize_province(name)
        if n and n not in seen:
            seen.add(n)
            found.append(n)

    for base in PROVINCE_BASES:
        if base in query:
            add(base)
    for short, full in PROVINCE_SHORT_TO_NAME.items():
        if f"{short}省" in query:
            add(full)
    for name in expand_province_short_run(query):
        add(name)
    return found


def parse_travel_intent(query: str) -> TravelIntent:
    q = (query or "").strip()
    # 城市名错别字（成嘟 → 成都）：封闭词典内同音唯一纠正后再解析。
    # 此处已是旅游分支，不再做语境门控；只用城市/省词表，不查机场库。
    if q:
        from app.text.entity_fix import analyze_entities, place_vocab

        _fixed = analyze_entities(q, vocab=place_vocab(), strict_context=False)
        if _fixed.changed:
            q = _fixed.text

    city = ""
    for base in CITY_BASES:
        if base in q:
            city = normalize_city(base)
            break

    overseas = overseas_cities_in_text(q)
    # 国内词表未命中时，用海外目的地作 city（多城取末个作游玩主城）
    if not city and overseas:
        city = overseas[-1]

    provinces = _collect_provinces(q)
    province = provinces[0] if provinces else ""

    if city and not province and city in PROVINCE_BASES:
        province = city
        provinces = [city]
    if province and not city and len(provinces) <= 1 and province in CITY_BASES:
        city = province

    tags: list[str] = []
    for tag in TAG_VOCAB:
        if tag in q and tag not in tags:
            tags.append(tag)
    if ("亲子" in q or "带娃" in q) and "亲子游" not in tags:
        tags.append("亲子游")

    max_price: float | None = None
    m = _PRICE_LT.search(q) or _PRICE_LT2.search(q)
    if m:
        try:
            max_price = float(m.group(1))
        except ValueError:
            max_price = None

    price_sort: PriceSort = "none"
    if _CHEAP.search(q) or max_price is not None:
        price_sort = "asc"
    elif _EXPENSIVE.search(q):
        price_sort = "desc"

    residual = q
    if city:
        residual = residual.replace(city, " ")
    for o in overseas:
        residual = residual.replace(o, " ")
    for p in provinces:
        residual = residual.replace(p, " ")
    residual = _SHORT_RUN_RE.sub(" ", residual)
    for tag in tags:
        residual = residual.replace(tag, " ")
    # 排除项先剥：「除了青海湖」「除了宽窄巷子还」整体去掉，避免残留成 name_query。
    residual = _EXCLUSION_RE.sub(" ", residual)
    residual = _QUERY_NOISE.sub(" ", residual)
    residual = re.sub(r"\s+", " ", residual).strip()
    tokens = re.findall(r"[\u4e00-\u9fa5A-Za-z0-9]{2,}", residual)
    name_query = tokens[0] if tokens else ""
    if name_query:
        name_query = _NAME_TAIL.sub("", name_query).strip()
        # 仍偏长：再整段剥一次尾（连续中文未切开时）
        if len(name_query) >= 6:
            name_query = _NAME_TAIL.sub("", name_query).strip()
    if len(name_query) < 2:
        name_query = ""

    place_names = {
        city,
        *provinces,
        *overseas,
        normalize_name(city),
        *(normalize_name(p) for p in provinces),
    }
    place_names.discard("")
    if name_query and (
        name_query in place_names
        or normalize_name(name_query) in place_names
        or name_query in PROVINCE_BASES
        or name_query in CITY_BASES
        or name_query in OVERSEAS_CITY_BASES
        or name_query in PROVINCE_SHORT_TO_NAME
    ):
        name_query = ""

    trip_mode, trip_days = infer_trip_mode(q, city_norm=city, province_norms=provinces)

    return TravelIntent(
        city_norm=city,
        province_norm=province,
        province_norms=provinces,
        tags=tags,
        max_price=max_price,
        price_sort=price_sort,
        name_query=name_query,
        name_norm=normalize_name(name_query) if name_query else "",
        trip_mode=trip_mode,
        trip_days=trip_days,
    )


@dataclass
class TripRoles:
    """Ingest 行程角色：游玩规划只用 destination/waypoints，不用 origin。"""

    origin: str = ""
    waypoints: list[str] = field(default_factory=list)
    destination: str = ""

    @property
    def play_cities(self) -> list[str]:
        out: list[str] = []
        seen: set[str] = set()
        for p in [*self.waypoints, self.destination]:
            s = (p or "").strip()
            if s and s not in seen:
                seen.add(s)
                out.append(s)
        return out

    @property
    def primary_play_city(self) -> str:
        return self.destination.strip() or (self.waypoints[-1] if self.waypoints else "")


def _slot_str(v: Any) -> str:
    return str(v or "").strip()


def extract_trip_roles(
    query: str,
    slots: dict[str, Any] | None = None,
) -> TripRoles:
    """合并 slots 与原话中的 origin/waypoints/destination（slots 优先）。"""
    s = slots if isinstance(slots, dict) else {}
    origin = _slot_str(s.get("origin"))
    dest = _slot_str(s.get("destination"))
    waypoints: list[str] = []
    raw_wp = s.get("waypoints")
    if isinstance(raw_wp, (list, tuple)):
        waypoints = [_slot_str(x) for x in raw_wp if _slot_str(x)]

    legs = s.get("trip_legs")
    if isinstance(legs, list) and legs:
        if not origin and isinstance(legs[0], dict):
            origin = _slot_str(legs[0].get("from"))
        # 中间 to 作为途径，最后 to 作为终点
        tos: list[str] = []
        for leg in legs:
            if isinstance(leg, dict):
                t = _slot_str(leg.get("to"))
                if t:
                    tos.append(t)
        if tos:
            if not dest:
                dest = tos[-1]
            if not waypoints and len(tos) >= 2:
                waypoints = tos[:-1]

    q = query or ""
    # 与 topic_gate 对齐：跳过「不是从X出发」，支持「A飞B再到C」
    _vague = {"国内", "国外", "本地", "外地", "中国", "境外", "内地"}
    if not origin:
        t_dep = re.sub(r"不是(?:从)?\s*[\u4e00-\u9fffA-Za-z]{2,12}\s*出发", " ", q)
        deps = list(
            re.finditer(
                r"从\s*(?:国内|国外|内地|境外)?\s*([\u4e00-\u9fffA-Za-z]{2,12})\s*出发",
                t_dep,
            )
        )
        if deps:
            cand = deps[-1].group(1)
            if cand not in _vague:
                origin = cand
        if not origin:
            m_fly = re.search(
                r"(?:是|从)?\s*([\u4e00-\u9fffA-Za-z]{2,12})\s*飞\s*"
                r"([\u4e00-\u9fffA-Za-z]{2,12})",
                t_dep,
            )
            if m_fly and m_fly.group(1) not in _vague:
                origin = m_fly.group(1)

    # 无 slots destination 时，从肯定「到X」/飞链补（去掉不是…前缀）
    if not dest:
        t = re.sub(
            r"^不是[\u4e00-\u9fffA-Za-z到至、，,\s]{2,40}?(?=(?:从|$|\s{2,}))",
            " ",
            q,
        )
        t = re.sub(r"不是在\s*[\u4e00-\u9fffA-Za-z]{2,12}\s*(?:玩|游览|观光|游玩)?", " ", t)
        t = re.sub(r"不是(?:从)?\s*[\u4e00-\u9fffA-Za-z]{2,12}\s*出发", " ", t)
        arrivals: list[str] = []
        seen: set[str] = set()

        def _add(name: str) -> None:
            name = (name or "").strip()
            if name and name not in seen:
                seen.add(name)
                arrivals.append(name)

        m_fly = re.search(
            r"(?:是|从)?\s*([\u4e00-\u9fffA-Za-z]{2,12})\s*飞\s*"
            r"([\u4e00-\u9fffA-Za-z]{2,12})"
            r"(?:\s*[，,、]?\s*再?(?:到|至)\s*([\u4e00-\u9fffA-Za-z]{2,12}))?",
            t,
        )
        if m_fly:
            _add(m_fly.group(2))
            if m_fly.group(3):
                _add(m_fly.group(3))
        for m in re.finditer(r"到\s*([\u4e00-\u9fffA-Za-z]{2,12})", t):
            _add(m.group(1))
        if arrivals:
            dest = arrivals[-1]
            if not waypoints and len(arrivals) >= 2:
                waypoints = arrivals[:-1]

    # city 兼容字段：仅当不等于 origin 时可作为 destination 回填
    city = _slot_str(s.get("city") or s.get("city_norm"))
    if not dest and city and city != origin:
        dest = city

    # 海外多城：问句「胡志明芽庄」→ waypoints+destination（slots 未给时）
    if not dest:
        overseas = overseas_cities_in_text(q)
        if origin:
            overseas = [c for c in overseas if c != origin]
        if overseas:
            dest = overseas[-1]
            if not waypoints and len(overseas) >= 2:
                waypoints = overseas[:-1]

    # 地点槽增量语义：不从否定句挖槽或过滤节点；以 slots/肯定句为准
    return TripRoles(origin=origin, waypoints=waypoints, destination=dest)


def bind_intent_to_trip_roles(
    intent: TravelIntent,
    roles: TripRoles,
    *,
    query: str = "",
) -> TravelIntent:
    """
    游玩主城绑定 destination/waypoints；禁止把仅出发地的 origin 当成 city_norm。
    多城链路时倾向 multi_day。不从否定句挖槽。
    """
    city = (intent.city_norm or "").strip()
    origin = (roles.origin or "").strip()
    play = roles.primary_play_city

    # 词表命中的城若就是出发地，且存在其它游玩地 → 改绑游玩地
    if city and origin and city == origin:
        if play and play != origin:
            city = play
        elif re.search(r"从.+出发", query or "") and play:
            city = play

    if play and (not city or (origin and city == origin)):
        city = play

    # 仍等于 origin 且无游玩地 → 清空，避免「出发地一日游」
    if city and origin and city == origin and not play:
        if re.search(r"从.+出发", query or ""):
            city = ""

    trip_mode = intent.trip_mode
    trip_days = intent.trip_days
    if len(roles.play_cities) >= 2 and trip_mode == "same_city_day":
        trip_mode = "multi_day"
        trip_days = max(trip_days, min(3 + len(roles.waypoints), 7))

    return TravelIntent(
        city_norm=city,
        province_norm=intent.province_norm,
        province_norms=list(intent.province_norms or []),
        tags=list(intent.tags or []),
        max_price=intent.max_price,
        price_sort=intent.price_sort,
        name_query=intent.name_query,
        name_norm=intent.name_norm,
        trip_mode=trip_mode,
        trip_days=trip_days,
    )
