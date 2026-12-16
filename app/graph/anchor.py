"""锚点层：锚点定圆心，意图定方向。

背景
----
原先「这句该由 travel 还是 aviation 答」完全交给 Ingest LLM 判 `route`。
实测同一语义的不同措辞会判出不同 route：

    "三亚机场附近有什么好吃的"      → travel
    "康定机场附近有什么好吃的"      → travel
    "机场附近的餐厅营业到几点"      → aviation
    "浦东机场附近有便利店吗"        → aviation

判据其实是**句式**（"营业到几点" vs "有什么好吃的"），不是语义 ——
所以靠 prompt 收敛不稳。根因是 route 这个粗标签被迫表达
「这是个以机场为圆心的周边问题」，而它表达不了。

本模块引入两个正交维度：

    锚点（anchor）—— 物理圆心，由**代码**判定：airport / spot / city
    方向（direction）—— 意图方向，由 LLM 判 + 规则兜底：
                      attribute（查属性）/ recommend（求推荐）/ itinerary（行程）

    锚点定圆心，意图定方向，两者结合决定「谁执行、取什么数」。

设计约束
--------
1. 锚点解析**纯代码**，不经过 LLM：机场锚复用 aviation 侧已有的
   `_resolve_airport_code()`（query → slots → history 顺序 + 相容性检查）；
   景点锚复用 travel 侧已有的 `SpotIndex`（检索命中即锚）。
2. 锚点按**降级链**取一个：airport → spot → city → 无锚点。
   绝不并列出多份 POI 列表。
3. 城市锚**默认关**，仅作降级备用，且坐标必须通过合理性校验
   （反查 POI 名 == 城市名，或落点在城市 bbox 内）——
   城市没有内置坐标，只能按名反查，偏差几百米到几公里，
   对 3km 半径的周边检索是致命的。
4. 「附近 / 周边 / 旁边」是 **attribute 信号**：近 → 要即时性数据
   （距离、营业时间），只有 POI 检索能给。明确的推荐词优先于它。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Literal

AnchorType = Literal["airport", "spot", "city", "none"]
Direction = Literal["attribute", "recommend", "itinerary"]


@dataclass(frozen=True)
class Anchor:
    """物理圆心。``type == "none"`` 表示无锚点（由 LLM 的 route 兜底）。"""

    type: AnchorType = "none"
    id: str = ""
    name: str = ""
    lng: float | None = None
    lat: float | None = None
    city: str = ""
    source: str = ""
    # 锚点是否被问句**明确点名**。
    # 区别很重要：「西宁机场附近…」明确点了机场 → 机场锚；
    # 「西宁附近…」只给了城市名，靠城市名匹配到的机场（往往在郊外，
    # 比如西宁曹家堡机场离市区 25 公里）**不是**用户说的那个圆心。
    # 只有 explicit 的锚点才允许改写路由归属。
    explicit: bool = False

    @property
    def has_coords(self) -> bool:
        return self.lng is not None and self.lat is not None

    def to_dict(self) -> dict[str, Any]:
        return {
            "type": self.type,
            "id": self.id,
            "name": self.name,
            "lng": self.lng,
            "lat": self.lat,
            "city": self.city,
            "source": self.source,
            "explicit": self.explicit,
        }


NO_ANCHOR = Anchor()


# --- 方向判定 ------------------------------------------------------------
#
# 规则与 LLM 交叉校验：**规则优先**。理由是「附近」这类物理约束
# 可以判死，而「有什么 / 哪里」在属性与推荐之间天然歧义，
# 交给 LLM 更稳（实测：正则把「营业到几点」判成了推荐）。

# 「近」= 即时性诉求 → attribute
_NEAR_CUE_RE = re.compile(
    r"(?:附近|周边|旁边|周围|近处|就近|这一带|附近儿|"
    r"市区|城中|中心城区|城里|城里边)"
)
# 明确的推荐诉求 → recommend（优先于「近」）
_RECOMMEND_CUE_RE = re.compile(
    r"(?:推荐|值得|必去|好玩|好逛|好玩儿|有趣|值得一去|"
    r"最好玩|最好逛|榜单|排行|口碑|经典|打卡|网红|"
    r"去哪儿玩|去哪玩|有什么好玩的|有什么好玩|有什么好去处)"
)
# 行程规划 → itinerary
_ITINERARY_CUE_RE = re.compile(
    r"(?:攻略|行程|路线|怎么安排|排行程|逐日|一日游|两日游|三日游|"
    r"多日游|几日游|\d+\s*日游|自由行|怎么玩|几天.*(?:游|玩|行程|计划))"
)
# 属性诉求（营业时间 / 位置 / 距离 / 有没有）→ attribute
_ATTRIBUTE_CUE_RE = re.compile(
    r"(?:营业中|还营业|是否营业|营业时间|几点关门|几点开门|打烊|开到几点|"
    r"停止营业|现在营业|开着吗|"
    r"在哪|位置|几号门|几号口|哪层|怎么走|怎么找|多远|远吗|近吗|"
    r"有没有|有吗|方便吗|能否|可以吗|"
    r"多少钱|价格|免费吗|收费吗|费吗|"
    r"停哪|停车|怎么坐|怎么去|接驳|班车|地铁|公交|打车)"
)


def rule_direction(query: str) -> Direction | None:
    """规则判方向；判不出返回 None（交给 LLM）。

    优先级：**行程 > 推荐 > 属性 > 近**。

    - 行程信号最明确（「安排2天」不可能是查营业时间）。
    - 推荐词压过「近」：用户说「机场附近有什么好玩的」，
      要的是值得去的地方，不是最近的便利店。
    - 「近」在无其它信号时是 attribute：近 → 要距离和营业时间。
    """
    q = str(query or "")
    if not q.strip():
        return None
    if _ITINERARY_CUE_RE.search(q):
        return "itinerary"
    if _RECOMMEND_CUE_RE.search(q):
        return "recommend"
    if _ATTRIBUTE_CUE_RE.search(q):
        return "attribute"
    if _NEAR_CUE_RE.search(q):
        return "attribute"
    return None


def resolve_direction(query: str, llm_direction: str = "") -> tuple[Direction, list[str]]:
    """合并规则与 LLM 的方向判定。

    返回 ``(direction, flags)``。规则优先于 LLM —— 规则判不出时才用 LLM。
    LLM 与规则冲突时以规则为准，并打 ``direction_conflict`` 供观测。
    """
    flags: list[str] = []
    rule = rule_direction(query)
    llm = str(llm_direction or "").strip().lower()
    if llm not in {"attribute", "recommend", "itinerary"}:
        llm = ""

    if rule and llm and rule != llm:
        flags.append("direction_conflict")
        flags.append(f"direction_rule:{rule}")
        flags.append(f"direction_llm:{llm}")
        return rule, flags
    if rule:
        flags.append(f"direction_rule:{rule}")
        return rule, flags
    if llm:
        flags.append(f"direction_llm:{llm}")
        return llm, flags  # type: ignore[return-value]
    # 两边都判不出 → 默认 attribute（「近」类问句的多数形态）
    flags.append("direction_default:attribute")
    return "attribute", flags


# --- 城市锚坐标校验 ------------------------------------------------------

# 城市名常见后缀：反查 POI 名带这些后缀才算命中城市本体
_CITY_NAME_SUFFIX = (
    "市",
    "区",
    "县",
    "州",
    "自治州",
    "地区",
)


def city_coord_is_plausible(
    *,
    city: str,
    poi_name: str,
    poi_city: str = "",
) -> bool:
    """城市锚坐标合理性校验。

    按名反查城市坐标可能命中市中心某个 POI，也可能命中别处的同名地点。
    判据两条，满足其一即可：

    1. 反查到的 POI 名就是该城市本身（带行政区后缀）
    2. 反查到的 POI 所在城市 == 目标城市

    两条都不满足 → 坐标不可信 → 城市锚降级为「无锚点」。
    """
    c = str(city or "").strip()
    name = str(poi_name or "").strip()
    pcity = str(poi_city or "").strip()
    if not c or not name:
        return False
    if pcity and (pcity == c or c.startswith(pcity) or pcity.startswith(c)):
        return True
    if name == c or name == f"{c}市":
        return True
    for suf in _CITY_NAME_SUFFIX:
        if name.endswith(suf) and name[: -len(suf)] == c:
            return True
    return False


# --- 锚点解析 ------------------------------------------------------------


def resolve_airport_anchor(
    query: str,
    *,
    slots: dict[str, Any] | None = None,
    history: list[dict[str, str]] | None = None,
) -> Anchor:
    """机场锚：复用 aviation 侧已有的解析（query → slots → history）。"""
    from app.aviation.service import _airport_label, _resolve_airport_code

    code, src = _resolve_airport_code(query, slots, history)
    if not code:
        return NO_ANCHOR
    name = _airport_label(code, slots)
    lng: float | None = None
    lat: float | None = None
    coord_src = ""
    try:
        from app.aviation.airport_service_agent import resolve_airport_coords

        lng, lat, coord_src = resolve_airport_coords(code)
    except Exception:  # pragma: no cover - 坐标是可选增强
        lng, lat, coord_src = None, None, ""
    city = ""
    try:
        from app.aviation.service import _load_airport_kb_rows

        for row in _load_airport_kb_rows():
            if str(row.get("airport_code") or "").upper() == code.upper():
                city = str(row.get("city") or "")
                break
    except Exception:  # pragma: no cover
        city = ""
    return Anchor(
        type="airport",
        id=code,
        name=name or code,
        lng=lng,
        lat=lat,
        city=city,
        source=f"airport:{src}:{coord_src or 'no_coords'}",
        explicit=_airport_named_explicitly(query, code),
    )


def _airport_named_explicitly(query: str, code: str) -> bool:
    """问句是否**明确点了这个机场**（而不是只给了城市名）。

    「西宁机场附近…」「三亚机场附近…」→ 明确（机场名/别名字面出现）。
    「西宁附近…」→ 不明确（只是城市名，靠城市名匹配到的机场
    往往在郊外 —— 西宁曹家堡机场离市区 25 公里，不是用户说的圆心）。

    判定：机场名 / 机场别名 / IATA 码是否字面出现在问句里；
    只命中城市名不算。
    """
    q = str(query or "")
    if not q or not code:
        return False
    from app.aviation.service import _IATA_RE, _load_airport_kb_rows

    for m in _IATA_RE.finditer(q):
        if m.group(1).upper() == code.upper():
            return True
    for row in _load_airport_kb_rows():
        if str(row.get("airport_code") or "").upper() != code.upper():
            continue
        needles = [str(row.get("name") or "")]
        aliases = row.get("aliases_airport") or []
        if isinstance(aliases, (list, tuple)):
            needles.extend(str(a) for a in aliases)
        for n in needles:
            n = str(n or "").strip()
            if not n:
                continue
            # 泛化别名（就是「机场」）不算明确指名
            if "机场" in n:
                core = n
                for suf in ("国际机场", "机场"):
                    if core.endswith(suf):
                        core = core[: -len(suf)]
                        break
                if not core.strip():
                    continue
            if n in q:
                return True
        return False
    return False


def resolve_city_anchor(
    city: str,
    *,
    place_hint: str = "",
) -> Anchor:
    """城市锚（**默认关**，仅作降级备用）。

    城市没有内置坐标，只能按名反查 —— 偏差几百米到几公里，
    对 3km 半径的周边检索是致命的。因此：

    - 反查结果必须通过 `city_coord_is_plausible()` 校验；
    - 不过则返回无锚点（由 LLM route 兜底），**不硬凑**。
    """
    c = str(city or "").strip()
    if not c:
        return NO_ANCHOR
    try:
        from app.tools.amap import amap_poi_snapshot_by_name

        payload = amap_poi_snapshot_by_name(name=c, city="")
    except Exception:  # pragma: no cover
        return NO_ANCHOR
    if not payload.get("ok"):
        return NO_ANCHOR
    lng = payload.get("lng")
    lat = payload.get("lat")
    if lng is None or lat is None:
        return NO_ANCHOR
    poi_name = str(payload.get("name") or "")
    poi_city = str(payload.get("cityname") or "")
    if not city_coord_is_plausible(city=c, poi_name=poi_name, poi_city=poi_city):
        return NO_ANCHOR
    return Anchor(
        type="city",
        id=c,
        name=poi_name or c,
        lng=float(lng),
        lat=float(lat),
        city=c,
        source="city:amap_snapshot",
    )


def resolve_spot_anchor(
    spots: list[dict[str, Any]] | None,
    *,
    query: str = "",
) -> Anchor:
    """景点锚：从 travel 侧检索结果里取一个带坐标的景点。

    优先取问句点名的那一个；否则取第一个有坐标的。
    """
    rows = [s for s in (spots or []) if isinstance(s, dict)]
    if not rows:
        return NO_ANCHOR
    q = str(query or "").strip()
    picked: dict[str, Any] | None = None
    if q:
        for s in rows:
            name = str(s.get("name") or "").strip()
            if name and name in q:
                picked = s
                break
    if picked is None:
        picked = next(
            (
                s
                for s in rows
                if s.get("lat") is not None and s.get("lng") is not None
            ),
            None,
        )
    if picked is None:
        return NO_ANCHOR
    lng = picked.get("lng")
    lat = picked.get("lat")
    return Anchor(
        type="spot",
        id=str(picked.get("id") or picked.get("name") or ""),
        name=str(picked.get("name") or ""),
        lng=float(lng) if lng is not None else None,
        lat=float(lat) if lat is not None else None,
        city=str(picked.get("city_norm") or picked.get("city") or ""),
        source="spot:retrieval",
    )
