"""地名 → 地理位置解析（GeoResolver）。

背景
----
此前「地名 → 坐标」只有一条链路：高德 place/text 关键词检索 + 名称包含打分 +
citylimit。它把三件事混在一起，导致：

    「从成都出发怎么去青海湖」→ 用起点城市成都 citylimit 搜「青海湖」
    → 命中「青海湖工具四川总代理」（成都市，购物服务）
    → 名称包含即接受 → 驾车 48 分钟 / 27 公里（真实直线约 795 公里）

本模块把解析拆成可校验的几步：

    1. 行政区（district）：城市/省 → adcode / 中心点（长缓存）
    2. 候选 POI：place/text 的结果带 adcode、type、cityname
    3. 评分：名称等级 + 类型加权（商业实体、购物服务降权）
    4. 校验：城市提示已知时，adcode 必须归属该行政区（省按前 2 位、
       市按前 4 位），不匹配宁可无结果也不配错

坐标系统一 GCJ-02（高德原生）。
"""

from __future__ import annotations

import logging
import re
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Literal

logger = logging.getLogger(__name__)

CoordSys = Literal["gcj02"]

_DISTRICT_TTL_SEC = 24 * 3600
_DISTRICT_MAX = 256
_district_lock = threading.Lock()
_district_cache: dict[str, tuple[float, "District | None"]] = {}

# 名称相关度门槛：低于它视为「不相关」，宁可无结果也不配错。
_MIN_ACCEPT_QUALITY = 40

_NAME_SUFFIX = re.compile(
    r"(壮族自治区|回族自治区|维吾尔自治区|自治区|特别行政区|省|市|地区|盟|自治州)$"
)
# 商业实体后缀：查询词被这些词包住时大幅降权（「青海湖工具四川总代理」）。
_BIZ_WRAP_RE = re.compile(
    r"(?:总代理|代理商|代理|专卖|专营|经销|分公司|公司|集团|酒店|宾馆|"
    r"旅社|超市|便利店|市场|门市|门店|专卖店|服务部|营业部|办事处)$"
)
_SCENIC_TYPE_PREFIXES = (
    "风景名胜",
    "公园广场",
    "自然地名",
    "科教文化服务",
    "体育休闲服务",
)
_LOW_VALUE_TYPE_PREFIXES = (
    "购物服务",
    "公司企业",
    "商务住宅",
    "生活服务",
    "汽车服务",
    "金融保险服务",
)
# 附属设施：主语是本体时，停车场/公交站/入口这类不能排到本体前面。
_FACILITY_EXTRA_RE = re.compile(
    r"(?:停车场|停车楼|公交站|地铁站|车站|入口|出口|门|售票|游客中心|服务台|"
    r"地下|地面|天桥|通道|电梯|洗手间|厕所)"
)


@dataclass(frozen=True)
class District:
    name: str
    adcode: str
    level: str  # province / city / district
    lng: float | None = None
    lat: float | None = None


@dataclass(frozen=True)
class Entrance:
    """大湖/大山的可达入口点（游客中心/景区入口），不是水陆几何中心。"""

    name: str
    lng: float
    lat: float
    adcode: str = ""
    typecode: str = ""
    cityname: str = ""
    pname: str = ""


@dataclass
class Candidate:
    name: str
    cityname: str
    pname: str
    adcode: str
    typecode: str
    type_text: str
    lng: float | None
    lat: float | None
    quality: int
    city_ok: bool | None  # None = 没给城市提示或无从判断
    poi: dict[str, Any] = field(default_factory=dict, repr=False)


def _norm_district(name: str) -> str:
    s = (name or "").strip()
    if not s:
        return ""
    s = _NAME_SUFFIX.sub("", s).strip()
    return s or (name or "").strip()


def _parse_center(center: Any) -> tuple[float | None, float | None]:
    parts = str(center or "").split(",")
    if len(parts) != 2:
        return None, None
    try:
        return float(parts[0]), float(parts[1])
    except ValueError:
        return None, None


def resolve_district(name: str) -> District | None:
    """行政区名 → District（adcode/level/中心点）。失败返回 None，绝不猜 adcode。"""
    key = _norm_district(name)
    if not key:
        return None
    now = time.time()
    with _district_lock:
        hit = _district_cache.get(key)
        if hit and now - hit[0] <= _DISTRICT_TTL_SEC:
            return hit[1]

    from app.tools.amap import _get_json

    data = _get_json(
        "/v3/config/district",
        {"keywords": key, "subdistrict": 0, "extensions": "base"},
    )
    found: District | None = None
    if str(data.get("status")) == "1":
        rows = [d for d in (data.get("districts") or []) if isinstance(d, dict)]
        # 精确名优先；否则取层级最高（province > city > district）的第一个。
        def _rank(d: dict[str, Any]) -> tuple[int, int]:
            dn = str(d.get("name") or "")
            lvl = str(d.get("level") or "")
            exact = 1 if _norm_district(dn) == key else 0
            lvl_score = {"province": 3, "city": 2, "district": 1}.get(lvl, 0)
            return exact, lvl_score

        rows.sort(key=_rank, reverse=True)
        if rows:
            d = rows[0]
            lng, lat = _parse_center(d.get("center"))
            found = District(
                name=str(d.get("name") or key),
                adcode=str(d.get("adcode") or ""),
                level=str(d.get("level") or ""),
                lng=lng,
                lat=lat,
            )
    with _district_lock:
        if len(_district_cache) >= _DISTRICT_MAX:
            _district_cache.clear()
        _district_cache[key] = (now, found)
    return found


def adcode_under(poi_adcode: str, expected_adcode: str) -> bool | None:
    """POI adcode 是否属于期望行政区。任一为空返回 None（未知）。

    6 位 adcode：省 = 前 2 位，市 = 前 4 位，区县 = 全部 6 位。
    """
    a = str(poi_adcode or "").strip()
    e = str(expected_adcode or "").strip()
    if not a or not e or not a.isdigit() or not e.isdigit():
        return None
    if a == e:
        return True
    if e.endswith("0000"):
        return a[:2] == e[:2]
    if e.endswith("00"):
        return a[:4] == e[:4]
    return a == e


def _unwrap_city(city: str) -> str:
    c = (city or "").strip()
    return _NAME_SUFFIX.sub("", c) or c


_CITY_SPLIT_RE = re.compile(r"[+＋、/／,，\s]+")


def _city_parts(city: str) -> list[str]:
    return [x.strip() for x in _CITY_SPLIT_RE.split(city or "") if x.strip()]


def _city_ok(poi: dict[str, Any], city: str, district: District | None) -> bool | None:
    """POI 是否属于城市提示。优先 adcode 比对，退化到 cityname / pname 字符串。

    city 支持多城（「东京+大阪」）：命中任一城即可，此时 district 不再适用。
    """
    if not city:
        return None
    parts = _city_parts(city)
    if len(parts) > 1:
        return any(_city_ok(poi, p, None) for p in parts)
    adcode = str(poi.get("adcode") or "")
    if district is not None and district.adcode:
        rel = adcode_under(adcode, district.adcode)
        if rel is not None:
            return rel
    poi_cities = [
        _unwrap_city(str(poi.get("cityname") or "")),
        _unwrap_city(str(poi.get("pname") or "")),
    ]
    want = _unwrap_city(city)
    if not want:
        return None
    judged: bool | None = None
    for pc in poi_cities:
        if not pc:
            continue
        judged = want in pc or pc in want
        if judged:
            return True
    return judged


def _type_class(typecode: str, type_text: str) -> str:
    t = f"{typecode or ''}|{type_text or ''}"
    if any(p in t for p in _SCENIC_TYPE_PREFIXES):
        return "scenic"
    if any(p in t for p in _LOW_VALUE_TYPE_PREFIXES):
        return "commercial"
    return "other"


def score_poi(poi: dict[str, Any], query: str) -> int:
    """名称等级 + 类型加权。只用于相对排序与门槛。"""
    q = (query or "").strip()
    name = str(poi.get("name") or "").strip()
    if not q or not name:
        return 0
    if name == q:
        s = 100
    elif name.startswith(q) or q.startswith(name):
        s = 60
    elif q in name:
        s = 40
    else:
        s = 0
    if s and name != q:
        extra = name.replace(q, "", 1).strip(" -－·")
        if extra and _BIZ_WRAP_RE.search(extra):
            s -= 40
        # 「上海中心大厦地下停车场」不是「上海中心」本体：短查询 + 附属设施后缀。
        if len(q) >= 3 and _FACILITY_EXTRA_RE.search(extra):
            s -= 30
        # 本体优先：名字以查询词开头的（「东上海中心」里查询词不在开头）不该反超。
        if not name.startswith(q):
            s -= 10
    cls = _type_class(str(poi.get("typecode") or ""), str(poi.get("type") or ""))
    if cls == "scenic":
        s += 20
    elif cls == "commercial":
        s -= 10
    return s


def rank_candidates(
    pois: list[dict[str, Any]],
    *,
    query: str,
    city: str = "",
    district: District | None = None,
) -> list[Candidate]:
    out: list[Candidate] = []
    for p in pois:
        if not isinstance(p, dict):
            continue
        loc = str(p.get("location") or "").split(",")
        lng = lat = None
        if len(loc) == 2:
            try:
                lng, lat = float(loc[0]), float(loc[1])
            except ValueError:
                lng = lat = None
        out.append(
            Candidate(
                name=str(p.get("name") or ""),
                cityname=str(p.get("cityname") or ""),
                pname=str(p.get("pname") or ""),
                adcode=str(p.get("adcode") or ""),
                typecode=str(p.get("typecode") or ""),
                type_text=str(p.get("type") or ""),
                lng=lng,
                lat=lat,
                quality=score_poi(p, query),
                city_ok=_city_ok(p, city, district),
                poi=p,
            )
        )
    out.sort(key=lambda c: (1 if c.city_ok else 0, c.quality), reverse=True)
    return out


def pick_candidate(
    candidates: list[Candidate],
    *,
    city: str = "",
) -> tuple[Candidate | None, list[str]]:
    """从候选里选一个；返回 (选中, 诊断标记)。

    - 质量 < 门槛 → 不选（宁缺毋滥）。
    - 有城市提示时只接受同城候选；没有就返回 None，由调用方追问，
      绝不接受异地同名点。
    """
    if not candidates:
        return None, ["geo_no_candidates"]
    accepted = [c for c in candidates if c.quality >= _MIN_ACCEPT_QUALITY]
    if not accepted:
        return None, ["geo_low_quality"]
    if city:
        same_city = [c for c in accepted if c.city_ok]
        if not same_city:
            return None, ["geo_outside_city"]
        return same_city[0], []
    return accepted[0], []


def unique_strong_cities(candidates: list[Candidate]) -> list[str]:
    """同名候选所在的多个城市（自然特征常见：青海湖跨海北/海南州）。"""
    cities: list[str] = []
    for c in candidates:
        city = (c.cityname or "").strip()
        if city and city not in cities:
            cities.append(city)
    return cities[:5]


_PROVINCE_PREFIX_RE = re.compile(
    r"^(?:.*?(?:省|自治区|特别行政区))"
)
_CITY_IN_DISTRICT_RE = re.compile(r"^(.+?(?:市|自治州|地区|盟))")
_ETHNIC_SUFFIX_RE = re.compile(
    r"(?:蒙古|回|藏|维吾尔|哈萨克|柯尔克孜|土|撒拉|白|彝|羌|苗|壮|侗|瑶|布依|"
    r"朝鲜|满|达斡尔|鄂温克|鄂伦春|锡伯|哈尼|傣|景颇|傈僳|拉祜|佤|纳西|普米|"
    r"怒|独龙|基诺|布朗|阿昌|德昂|门巴|珞巴|裕固|保安|塔吉克|乌孜别克|俄罗斯|"
    r"塔塔尔|东乡|土家|黎|畲|高山|仡佬|仫佬|毛南|京|水)族"
)


def city_from_district(district: str) -> str:
    """「四川省成都市青羊区」→「成都」；「上海市黄浦区」→「上海」；「青海省海北藏族自治州」→「海北」。"""
    s = (district or "").strip()
    if not s:
        return ""
    s = _PROVINCE_PREFIX_RE.sub("", s) or s
    m = _CITY_IN_DISTRICT_RE.match(s)
    if not m:
        # 省直辖/自治州直接跟在省名后（青海省海北藏族自治州）
        m2 = re.match(r"^(.+?(?:自治州|地区|盟|市))", s)
        if not m2:
            return ""
        city = m2.group(1)
    else:
        city = m.group(1)
    if city.endswith("自治州"):
        core = city[: -len("自治州")]
        return _ETHNIC_SUFFIX_RE.sub("", core).strip() or core
    for suf in ("地区", "盟", "市"):
        if city.endswith(suf):
            city = city[: -len(suf)]
            break
    return city


def _kb_region_for(name: str) -> str:
    """知识库里有同名景点时，它的省份/城市就是最强消歧信号（外滩 → 上海）。"""
    key = (name or "").strip()
    if not key:
        return ""
    try:
        from app.travel.knowledge import load_legacy_knowledge

        for r in load_legacy_knowledge().get("regions") or []:
            if not isinstance(r, dict):
                continue
            for a in r.get("attractions") or []:
                n = a.get("name") if isinstance(a, dict) else str(a)
                if n and str(n).strip() == key:
                    return str(r.get("region") or "").strip()
    except Exception:  # pragma: no cover - KB 不可用时不影响主流程
        return ""
    return ""


def _preferred_region(name: str) -> str:
    """消歧先验：KB 同名景点区域 → 名字里自带的省份（青海湖 → 青海）。"""
    kb = _kb_region_for(name)
    if kb:
        return kb
    try:
        from app.travel.kb_normalize import PROVINCE_BASES

        for base in PROVINCE_BASES:
            if base and base in name:
                return base
    except Exception:  # pragma: no cover
        pass
    return ""


def inputtips_places(name: str, *, limit: int = 20) -> list[dict[str, str]]:
    """inputtips 模糊检索：同名地点在不同城市各有一条（人民公园有十几个城市）。

    返回 [{"name","district","adcode","city","location"}]，只保留名字完全等于
    查询词的条目（避免「人民公园东门」这类附属点把城市数放大）。
    """
    q = (name or "").strip()
    if not q:
        return []
    from app.config import get_settings
    from app.tools.amap import _get_json

    path = getattr(get_settings(), "amap_inputtips_path", None) or "/v3/assistant/inputtips"
    data = _get_json(path, {"keywords": q, "datatype": "poi", "offset": limit})
    if str(data.get("status")) != "1":
        return []
    out: list[dict[str, str]] = []
    for tip in data.get("tips") or []:
        if not isinstance(tip, dict):
            continue
        if str(tip.get("name") or "").strip() != q:
            continue
        district = str(tip.get("district") or "").strip()
        if not district:
            continue
        out.append(
            {
                "name": q,
                "district": district,
                "adcode": str(tip.get("adcode") or "").strip(),
                "city": city_from_district(district),
                "location": str(tip.get("location") or "").strip(),
            }
        )
    return out


def ambiguous_place_cities(name: str, *, preferred_region: str = "") -> list[str]:
    """同名地点是否跨省歧义（人民公园 → 成都/上海/天津…）。

    同一省内多候选（青海湖跨海北/海南州）不算歧义：自然特征本来就跨行政区。
    `preferred_region`（KB 同名景点区域 / 名字里的省份）用于消歧：
    外滩 → 上海，青海湖 → 青海，有先验时只在先验区域内判断。

    返回跨省的城市/地区名列表（去重保序），空列表 = 不歧义。
    """
    places = inputtips_places(name)
    pref = (preferred_region or "").strip()
    if pref:
        kept = [
            p
            for p in places
            if pref in (p.get("district") or "")
            or (p.get("city") or "") and (
                pref in p["city"] or p["city"] in pref
            )
        ]
        # 先验区域没有命中时不要误判成不歧义，退回全量判断。
        if kept:
            places = kept
    provinces: dict[str, str] = {}
    for p in places:
        adcode = p.get("adcode") or ""
        prov_key = adcode[:2] if len(adcode) >= 2 else p.get("district", "")[:2]
        if not prov_key:
            continue
        provinces.setdefault(prov_key, p.get("district") or "")
    if len(provinces) < 2:
        return []
    cities: list[str] = []
    for p in places:
        city = p.get("city") or city_from_district(p.get("district") or "")
        if city and city not in cities:
            cities.append(city)
    return cities[:5]


def geo_flags_for(c: Candidate | None) -> list[str]:
    if c is None:
        return []
    return [
        f"geo_picked:{c.name}",
        f"geo_adcode:{c.adcode or 'na'}",
        f"geo_quality:{c.quality}",
    ]


# ---------------------------------------------------------------------------
# 大湖/大山入口点解析
# ---------------------------------------------------------------------------
# 自然特征的几何中心（湖面/山体）往往不可达：去青海湖应到二郎剑景区/游客中心。
_NATURAL_TYPE_RE = re.compile(r"自然地名;(?:湖泊|山|山脉|江河|海洋)|自然地名;山峰")
_SCENIC_TYPE_RE = re.compile(r"风景名胜")
# 入口类 POI：游客中心/景区/入口/售票/大门/集散中心。
_ENTRANCE_NAME_RE = re.compile(
    r"(?:游客(?:服务)?中心|游客集散中心|旅游集散中心|服务中心|"
    r"景区|风景区|名胜区|入口|大门|售票|山门|索道站)"
)
# 分景区修饰：青海湖二郎剑景区/仙女湾景区 是好入口；「XX沙滩」「XX寺」不是。
_SUBSCENIC_RE = re.compile(r"(?:景区|风景区|名胜区|游客中心|服务中心|入口|大门|山门)")
# 不开放/临时景点的修饰词：尕海、月牙湖这类不是主入口。
_MINOR_SCENIC_RE = re.compile(
    r"(?:尕海|月牙湖|太阳湖|鸟岛|沙岛|沙滩|湿地|保护区|观景|码头|渔场|农场|林场|"
    r"寺|庙|宫|塔|亭|阁|碑|墓|洞|泉|井|桥)"
)
# 明显的非入口噪声：停车场、公交站、收费站、酒店、观景台不是「到达点」。
_ENTRANCE_NOISE_RE = re.compile(
    r"(?:停车场|停车楼|公交站|地铁站|车站|收费站|高速|酒店|宾馆|度假村|"
    r"观景台|观景点|售票处|售票大厅|厕所|洗手间|餐厅|商店|专卖|"
    r"取票处|咨询点|服务点|驿站|站$)"
)
# 带「不对外开放/暂停营业」的入口点不能用。
_ENTRANCE_CLOSED_RE = re.compile(r"(?:不对外开放|暂停开放|暂停营业|已关闭|闭园)")

# 大湖/大山名 → 首选入口检索词（按顺序尝试，先具体后泛化）。
_ENTRANCE_QUERIES: tuple[str, ...] = (
    "游客中心",
    "景区",
)
# 必须是「<地标> + 入口词」的结构：地标名后只能跟这些修饰。
_ENTRANCE_STRONG_RE = re.compile(
    r"(?:游客(?:服务)?中心|游客集散中心|旅游集散中心|服务中心|"
    r"风景区|名胜区|景区(?:入口|大门|游客中心)|景区$|入口|大门|山门|集散中心)"
)
# 地点类型必须是景区/游客服务，商业住宅、道路、桥梁一律不算入口。
_ENTRANCE_TYPE_OK_RE = re.compile(
    r"(?:风景名胜|公园广场|科教文化服务|体育休闲服务|生活服务|交通设施服务;公共)"
)
_ENTRANCE_TYPE_BAD_RE = re.compile(
    r"(?:商务住宅|购物服务|公司企业|餐饮服务|住宿服务|金融保险|医疗保健|"
    r"地名地址信息;交通地名|汽车服务|道路附属设施)"
)
# 入口点到地标的直线距离上限：大湖周长数百公里，入口离几何中心几十公里很正常，
# 但不能把完全同名异地的小景区算进来。
_ENTRANCE_MAX_KM = 70.0


def _looks_like_natural_landmark(poi: dict[str, Any]) -> bool:
    t = f"{poi.get('typecode') or ''}|{poi.get('type') or ''}"
    return bool(_NATURAL_TYPE_RE.search(t))


def _looks_like_scenic(poi: dict[str, Any]) -> bool:
    t = f"{poi.get('typecode') or ''}|{poi.get('type') or ''}"
    return bool(_SCENIC_TYPE_RE.search(t))


def is_natural_landmark(name: str) -> bool:
    """名字像大湖/大山/大风景区（需要入口点而非几何中心）。

    只做粗筛，真正是否替换由入口检索结果决定；宁可多查一次也不把普通点换掉。
    """
    q = (name or "").strip()
    if not q:
        return False
    if _NATURAL_NAME_HINT_RE.search(q):
        return True
    return False


_NATURAL_NAME_HINT_RE = re.compile(
    r"(?:湖|海|山|峰|岭|洲|漠|江|河|源头|天池|草原|峡谷|瀑布)$"
)


def _poi_km_to(poi: dict[str, Any], lng0: float, lat0: float) -> float | None:
    loc = str(poi.get("location") or "").split(",")
    if len(loc) != 2:
        return None
    try:
        lng, lat = float(loc[0]), float(loc[1])
    except ValueError:
        return None
    from math import asin, cos, radians, sin, sqrt

    lng1, lat1, lng2, lat2 = map(radians, (lng0, lat0, lng, lat))
    h = sin((lat2 - lat1) / 2) ** 2 + cos(lat1) * cos(lat2) * sin((lng2 - lng1) / 2) ** 2
    return 2 * 6371.0 * asin(sqrt(h))


def _entrance_score(
    poi: dict[str, Any],
    landmark: str,
    *,
    ref_lng: float | None = None,
    ref_lat: float | None = None,
) -> int:
    """入口点打分：必须是「<地标>入口词」结构 + 合理类型 + 离本体不远。"""
    name = str(poi.get("name") or "").strip()
    if not name or landmark not in name:
        return -1
    if _ENTRANCE_CLOSED_RE.search(name):
        return -1
    tail = name.replace(landmark, "", 1).strip(" -－·")
    if _ENTRANCE_NOISE_RE.search(tail):
        return -1
    # 尕海/月牙湖/鸟岛这类分景点不是主入口。
    if _MINOR_SCENIC_RE.search(tail):
        return -1
    t = f"{poi.get('typecode') or ''}|{poi.get('type') or ''}"
    if _ENTRANCE_TYPE_BAD_RE.search(t):
        return -1
    if not _ENTRANCE_STRONG_RE.search(name):
        return -1
    s = 20
    if "游客" in name:
        s += 20
    if _SUBSCENIC_RE.search(tail):
        s += 15
    # 「西湖风景区-苏堤」这种带连字符的是景区内部子景点，不是入口。
    if re.search(r"[-－·]", tail):
        s -= 15
    if "景区" in name or "风景名胜" in name:
        s += 10
    if _ENTRANCE_TYPE_OK_RE.search(t):
        s += 5
    if _looks_like_scenic(poi):
        s += 5
    if ref_lng is not None and ref_lat is not None:
        km = _poi_km_to(poi, ref_lng, ref_lat)
        if km is None or km > _ENTRANCE_MAX_KM:
            return -1
        # 距离主导：大湖/大山本体很大，但同名小镇/分景区越远越不可信。
        s -= int(km // 2)
    # 名字越长越可能是附属点（青海湖二郎剑景区游客中心 vs 青海湖）
    s -= max(0, len(name) - len(landmark)) // 6
    return s


def resolve_entrance(
    name: str,
    *,
    city: str = "",
    pois: list[dict[str, Any]] | None = None,
    ref_lng: float | None = None,
    ref_lat: float | None = None,
) -> Entrance | None:
    """大湖/大山 → 可达入口点（游客中心/景区大门），失败返回 None。

    `pois` 是主 POI 检索的原始结果：其中若已有「<地标>景区/游客中心」直接复用，
    避免再打一次高德；否则用「<地标>游客中心」「<地标>景区」二次检索。
    `ref_lng/ref_lat` 是地标本体坐标，用来排除同名异地小景区。
    """
    landmark = (name or "").strip()
    if not landmark:
        return None

    def _from_pois(rows: list[dict[str, Any]]) -> Entrance | None:
        best: tuple[int, Entrance] | None = None
        for p in rows:
            if not isinstance(p, dict):
                continue
            s = _entrance_score(p, landmark, ref_lng=ref_lng, ref_lat=ref_lat)
            if s < 0:
                continue
            loc = str(p.get("location") or "").split(",")
            if len(loc) != 2:
                continue
            try:
                lng, lat = float(loc[0]), float(loc[1])
            except ValueError:
                continue
            ent = Entrance(
                name=str(p.get("name") or ""),
                lng=lng,
                lat=lat,
                adcode=str(p.get("adcode") or ""),
                typecode=str(p.get("typecode") or ""),
                cityname=str(p.get("cityname") or ""),
                pname=str(p.get("pname") or ""),
            )
            if best is None or s > best[0]:
                best = (s, ent)
        return best[1] if best else None

    if pois:
        hit = _from_pois(pois)
        if hit is not None:
            return hit

    from app.tools.amap import _get_json

    # 先「<地标>游客中心」，再「<地标>景区」；都要求落在阈值距离内。
    for suffix in _ENTRANCE_QUERIES:
        params: dict[str, Any] = {
            "keywords": f"{landmark}{suffix}",
            "offset": 10,
            "page": 1,
            "extensions": "base",
        }
        if city:
            params["city"] = city
        data = _get_json("/v3/place/text", params)
        if str(data.get("status")) != "1":
            continue
        rows = [p for p in (data.get("pois") or []) if isinstance(p, dict)]
        hit = _from_pois(rows)
        if hit is not None:
            return hit

    # 兜底：高德常把湖泊/山体的真实入口登记成景点自身的「风景区/名胜区」条目
    # （青海湖 → 青海湖国家重点风景名胜区）。再搜一次「<地标>风景名胜区」。
    params = {"keywords": f"{landmark}风景名胜区", "offset": 10, "page": 1, "extensions": "base"}
    if city:
        params["city"] = city
    data = _get_json("/v3/place/text", params)
    if str(data.get("status")) == "1":
        rows = [p for p in (data.get("pois") or []) if isinstance(p, dict)]
        hit = _from_pois(rows)
        if hit is not None:
            return hit
    return None
