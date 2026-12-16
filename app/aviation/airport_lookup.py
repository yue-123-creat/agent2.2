"""机场 / 城市解析：查 airport_kb + city_kb，把中文地名解析成飞常准可用的码。

为什么需要这个模块
------------------
飞常准的 `searchFlightsByDepArr` **只认 IATA 三字码**，且两侧不能混用
「城市码」与「机场码」：

    dep/arr      → 机场码（PEK / PVG / TFU）
    depcity/arrcity → 城市码（BJS / SHA / CTU）

实测（2026-12-10，航段 北京→上海）：
    depcity=PEK → 暂无数据        depcity=BJS → 76 班
    depcity=XIY → 暂无数据        depcity=SIA → 40 班
    depcity=YNZ → 暂无数据        depcity=YKH → 1 班
→ **机场码不能当城市码用**，单机场城市必须走 dep/arr。

解析策略
--------
1. 用户点名**具体机场**（浦东 / 天府 / 曹家堡）→ 走 `dep`/`arr`。
2. 用户说**城市**（上海 / 成都 / 西双版纳）：
   - 该城市只有 1 个机场 → 走 `dep`/`arr`（机场码），语义等价且**一定查得到**
   - 该城市有多个机场 → 走 `depcity`/`arrcity`（城市码），覆盖全部机场
3. 用户直接给三字码 → 按「已知机场码」查库判定是机场还是城市。

数据来源：airport_kb（286 行）/ city_kb（274 行），由
`scripts/import_airport_city_kb.py` 从《中国民用运输机场_城市机场IATA汇总表.xlsx》导入。

多机场城市的两种查法
---------------------
多机场城市（北京/上海/成都/重庆/赣州/遵义/日喀则/海西/甘孜/阿里/马祖）
可以用**城市码**一次查完，也可以**逐机场**查后合并。取舍如下：

1. **城市码**（`depcity`/`arrcity`）—— 一次调用覆盖该城市全部机场。
   但**只有部分城市有可用城市码**，实测有效的见 `VERIFIED_CITY_CODES`。
2. **逐机场**（`dep`/`arr` 逐个机场码）+ 结果合并 —— **机场码永远合法**，
   不依赖任何城市码，代价是每机场一次调用。

实测（2026-12-10，`searchFlightsByDepArr`）：

    depcity=BJS, arrcity=SHA → 76 班，覆盖 PEK+PKX
    depcity=CTU, arrcity=SHA → 57 班，覆盖 CTU+TFU   ← 城市码自动带上天府
    dep=CTU,          arr=SHA → 16 班，仅 CTU（双流）
    depcity=HXD, arrcity=SHA → 暂无数据；dep=HXD, arr=SHA 也无 → 当天本就无直飞

→ 城市码**不等于**机场码（西安 SIA≠XIY、盐城 YKH≠YNZ），但对多机场城市，
   城市码通常等于其主机场码。无法确认的城市码一律走逐机场模式。
"""

from __future__ import annotations

import logging
import re
import threading
import time
from dataclasses import dataclass, field
from typing import Any

logger = logging.getLogger(__name__)

# 进程内缓存：机场/城市表几乎不变，TTL 10 分钟足够，且避免每轮查库
_CACHE_TTL_SEC = 600.0
_cache_lock = threading.Lock()
_cache: dict[str, Any] = {"at": 0.0, "data": None}


@dataclass
class AirportRow:
    airport_code: str
    name: str
    city: str
    city_code: str
    has_services: bool = False
    aliases_airport: list[str] = field(default_factory=list)


@dataclass
class CityRow:
    city_code: str
    name: str
    aliases: list[str] = field(default_factory=list)


@dataclass
class PlaceResolution:
    """一个地名的解析结果。"""

    code: str = ""
    # "airport" → 用 dep/arr（单机场，或用户点名了具体机场）
    # "city"    → 用 depcity/arrcity（多机场城市，且城市码已实测有效）
    # "group"   → 用 dep/arr 逐机场查后合并（多机场城市，城市码未验证）
    kind: str = ""
    label: str = ""
    # 该城市下所有机场（kind=airport 时长度为 1；kind=city/group 时可能 >1）
    airport_codes: list[str] = field(default_factory=list)
    matched_on: str = ""

    @property
    def ok(self) -> bool:
        return bool(self.code and self.kind)

    @property
    def is_multi(self) -> bool:
        """是否需要**逐机场**查（多机场城市且城市码不可信）。"""
        return self.kind == "group"


# 实测有效的**城市码**（2026-12-10 探针，searchFlightsByDepArr 返回 code=200）。
# 只有列在这里的城市码才允许走 depcity/arrcity；其余多机场城市走逐机场模式。
VERIFIED_CITY_CODES: frozenset[str] = frozenset({
    "BJS",  # 北京（PEK+PKX，76 班）
    "SHA",  # 上海（SHA+PVG，76 班）
    "CTU",  # 成都（CTU+TFU，57 班）
    "CKG",  # 重庆（36 班）
    "KOW",  # 赣州（2 班）
    "ZYI",  # 遵义（2 班）
    "RKZ",  # 日喀则（1 班）
})


# ---------------------------------------------------------------------------
# 载入
# ---------------------------------------------------------------------------


def _load_rows() -> tuple[list[AirportRow], list[CityRow]]:
    """读 airport_kb / city_kb。失败返回空列表（调用方按未命中处理）。"""
    try:
        import psycopg
        from psycopg.rows import dict_row

        from app.config import get_settings

        url = get_settings().database_url
        with psycopg.connect(url, row_factory=dict_row) as conn:
            airports = [
                AirportRow(
                    airport_code=str(r["airport_code"] or "").strip().upper(),
                    name=str(r["name"] or "").strip(),
                    city=str(r["city"] or "").strip(),
                    city_code=str(r["city_code"] or "").strip().upper(),
                    has_services=bool(r["has_services"]),
                    aliases_airport=[str(a) for a in (r["aliases_airport"] or []) if str(a).strip()],
                )
                for r in conn.execute(
                    """
                    SELECT airport_code, name, city, city_code, has_services, aliases_airport
                    FROM airport_kb
                    """
                ).fetchall()
            ]
            cities = [
                CityRow(
                    city_code=str(r["city_code"] or "").strip().upper(),
                    name=str(r["name"] or "").strip(),
                    aliases=[str(a) for a in (r["aliases"] or []) if str(a).strip()],
                )
                for r in conn.execute(
                    "SELECT city_code, name, aliases FROM city_kb"
                ).fetchall()
            ]
        return airports, cities
    except Exception as exc:  # noqa: BLE001 - 查库失败不能拖垮主链路
        logger.warning("load airport/city kb failed: %s", exc)
        return [], []


def load_kb(*, force: bool = False) -> tuple[list[AirportRow], list[CityRow]]:
    """带 TTL 缓存的载入。"""
    now = time.time()
    with _cache_lock:
        if (
            not force
            and _cache["data"] is not None
            and now - float(_cache["at"]) < _CACHE_TTL_SEC
        ):
            return _cache["data"]  # type: ignore[return-value]
    data = _load_rows()
    with _cache_lock:
        _cache["at"] = now
        _cache["data"] = data
    return data


def invalidate_cache() -> None:
    """导入后调用，立即失效缓存。"""
    with _cache_lock:
        _cache["at"] = 0.0
        _cache["data"] = None


# ---------------------------------------------------------------------------
# 匹配
# ---------------------------------------------------------------------------

_CODE_RE = re.compile(r"^[A-Za-z]{3}$")


def _norm(text: str) -> str:
    return str(text or "").strip()


# 「丽江市」「西安市」这类带行政区后缀的地名 → 去掉后缀再匹配
_CITY_SUFFIXES = ("市", "地区", "自治州", "盟", "县")


def _strip_suffix(raw: str) -> str:
    """去掉「市/县/地区…」等行政区后缀；「市」只脱一次（「市中区」仍保留）。"""
    text = _norm(raw)
    for suf in _CITY_SUFFIXES:
        if text.endswith(suf) and len(text) > len(suf) + 1:
            return text[: -len(suf)]
    return text


def _match_by_name(
    raw: str,
    airports: list[AirportRow],
    cities: list[CityRow],
) -> PlaceResolution | None:
    """按名称/别名精确匹配机场或城市。"""
    # 1) 机场名 / 机场别名 / 机场所在城市名
    for a in airports:
        if raw == a.name or raw == a.city:
            if raw == a.city:
                # 命中的是城市名 → 交给城市分支处理
                continue
            return PlaceResolution(
                code=a.airport_code,
                kind="airport",
                label=a.name,
                airport_codes=[a.airport_code],
                matched_on="airport_name",
            )
    for a in airports:
        for al in a.aliases_airport:
            if raw == al:
                return PlaceResolution(
                    code=a.airport_code,
                    kind="airport",
                    label=a.name,
                    airport_codes=[a.airport_code],
                    matched_on="airport_alias",
                )
    for c in cities:
        if raw == c.name:
            return _city_resolution(c, airports)
        for al in c.aliases:
            if raw == al:
                return _city_resolution(c, airports)
    return None


def _city_resolution(c: CityRow, airports: list[AirportRow]) -> PlaceResolution:
    """城市 → 解析结果。

    - **单机场城市** → kind="airport"：机场码即可代表整个城市，走 `dep`/`arr`。
    - **多机场城市 + 城市码已实测有效** → kind="city"：走 `depcity`/`arrcity`，
      一次调用覆盖该城市全部机场。
    - **多机场城市 + 城市码未验证** → kind="group"：逐机场走 `dep`/`arr` 后合并，
      不依赖任何城市码。
    """
    member = [a for a in airports if a.city_code == c.city_code]
    if len(member) == 1:
        # 单机场城市：机场码即可代表整个城市
        return PlaceResolution(
            code=member[0].airport_code,
            kind="airport",
            label=c.name,
            airport_codes=[member[0].airport_code],
            matched_on="city_single_airport",
        )
    codes = [a.airport_code for a in member]
    if c.city_code in VERIFIED_CITY_CODES:
        # 多机场城市：用城市码，覆盖该城市全部机场
        return PlaceResolution(
            code=c.city_code,
            kind="city",
            label=c.name,
            airport_codes=codes,
            matched_on="city_multi_airport_verified",
        )
    # 多机场城市但城市码未验证 → 逐机场查
    return PlaceResolution(
        code=codes[0],
        kind="group",
        label=c.name,
        airport_codes=codes,
        matched_on="city_multi_airport_unverified",
    )


def _match_by_code(
    raw: str,
    airports: list[AirportRow],
    cities: list[CityRow],
) -> PlaceResolution | None:
    """按三字码匹配。

    **城市优先于机场**：三字码可能同时是机场码和城市码（`SHA` 既是上海虹桥机场
    的机场码，也是上海的城���码）。已实测有效的城市码优先按城市解析，
    否则按机场码解析。
    """
    code = raw.upper()
    for c in cities:
        if c.city_code == code and code in VERIFIED_CITY_CODES:
            return _city_resolution(c, airports)
    for a in airports:
        if a.airport_code == code:
            return PlaceResolution(
                code=code,
                kind="airport",
                label=a.name,
                airport_codes=[code],
                matched_on="airport_code",
            )
    for c in cities:
        if c.city_code == code:
            return _city_resolution(c, airports)
    return None


def _match_by_contains(
    raw: str,
    airports: list[AirportRow],
    cities: list[CityRow],
) -> PlaceResolution | None:
    """模糊包含：地名里带机场名/城市名（如「从浦东飞」）。取**最长**匹配，避免
    「北京」抢在「北京大兴国际机场」前面命中。"""
    best: tuple[int, PlaceResolution] | None = None

    def _consider(length: int, res: PlaceResolution) -> None:
        nonlocal best
        if best is None or length > best[0]:
            best = (length, res)

    # 单字别名（如北京别名「京」）不参与后缀/包含匹配：
    # 「东京」以「京」结尾会被错认成北京。
    def _usable(alias: str) -> bool:
        return len(alias or "") >= 2

    for a in airports:
        if a.name and raw.endswith(a.name):
            _consider(len(a.name), PlaceResolution(
                code=a.airport_code, kind="airport", label=a.name,
                airport_codes=[a.airport_code], matched_on="airport_name_suffix",
            ))
        for al in a.aliases_airport:
            if al and _usable(al) and raw.endswith(al):
                _consider(len(al), PlaceResolution(
                    code=a.airport_code, kind="airport", label=a.name,
                    airport_codes=[a.airport_code], matched_on="airport_alias_suffix",
                ))
    for c in cities:
        if c.name and raw.endswith(c.name):
            _consider(len(c.name), _city_resolution(c, airports))
        for al in c.aliases:
            if al and _usable(al) and raw.endswith(al):
                _consider(len(al), _city_resolution(c, airports))
    return best[1] if best else None


# 海外城市兜底：airport_kb/city_kb 只收录国内机场，海外城市（东京/大阪…）
# 在库里查不到，会被误当未识别。这里给常用海外城市 → 城市码 + 机场码。
# 码为飞常准/民航口径的城市码；单机场城市直接用机场 IATA。
OVERSEAS_PLACES: dict[str, tuple[str, str, list[str]]] = {
    # 中文名: (城市码, 展示名, 机场码列表)
    "东京": ("TYO", "东京", ["NRT", "HND"]),
    "大阪": ("OSA", "大阪", ["KIX", "ITM"]),
    "京都": ("OSA", "大阪", ["KIX", "ITM"]),
    "名古屋": ("NGO", "名古屋", ["NGO"]),
    "札幌": ("SPK", "札幌", ["CTS"]),
    "福冈": ("FUK", "福冈", ["FUK"]),
    "冲绳": ("OKA", "冲绳", ["OKA"]),
    "首尔": ("SEL", "首尔", ["ICN", "GMP"]),
    "釜山": ("PUS", "釜山", ["PUS"]),
    "曼谷": ("BKK", "曼谷", ["BKK", "DMK"]),
    "普吉": ("HKT", "普吉", ["HKT"]),
    "清迈": ("CNX", "清迈", ["CNX"]),
    "新加坡": ("SIN", "新加坡", ["SIN"]),
    "吉隆坡": ("KUL", "吉隆坡", ["KUL"]),
    "雅加达": ("JKT", "雅加达", ["CGK"]),
    "巴厘": ("DPS", "巴厘岛", ["DPS"]),
    "河内": ("HAN", "河内", ["HAN"]),
    "胡志明": ("SGN", "胡志明市", ["SGN"]),
    "芽庄": ("CXR", "芽庄", ["CXR"]),
    "岘港": ("DAD", "岘港", ["DAD"]),
    "马尼拉": ("MNL", "马尼拉", ["MNL"]),
    "迪拜": ("DXB", "迪拜", ["DXB", "DWC"]),
    "伦敦": ("LON", "伦敦", ["LHR", "LGW"]),
    "巴黎": ("PAR", "巴黎", ["CDG", "ORY"]),
    "法兰克福": ("FRA", "法兰克福", ["FRA"]),
    "慕尼黑": ("MUC", "慕尼黑", ["MUC"]),
    "罗马": ("ROM", "罗马", ["FCO", "CIA"]),
    "米兰": ("MIL", "米兰", ["MXP", "LIN"]),
    "马德里": ("MAD", "马德里", ["MAD"]),
    "巴塞罗那": ("BCN", "巴塞罗那", ["BCN"]),
    "阿姆斯特丹": ("AMS", "阿姆斯特丹", ["AMS"]),
    "苏黎世": ("ZRH", "苏黎世", ["ZRH"]),
    "维也纳": ("VIE", "维也纳", ["VIE"]),
    "伊斯坦布尔": ("IST", "伊斯坦布尔", ["IST"]),
    "莫斯科": ("MOW", "莫斯科", ["SVO", "DME"]),
    "纽约": ("NYC", "纽约", ["JFK", "EWR"]),
    "洛杉矶": ("LAX", "洛杉矶", ["LAX"]),
    "旧金山": ("SFO", "旧金山", ["SFO"]),
    "西雅图": ("SEA", "西雅图", ["SEA"]),
    "芝加哥": ("CHI", "芝加哥", ["ORD"]),
    "温哥华": ("YVR", "温哥华", ["YVR"]),
    "多伦多": ("YTO", "多伦多", ["YYZ"]),
    "悉尼": ("SYD", "悉尼", ["SYD"]),
    "墨尔本": ("MEL", "墨尔本", ["MEL"]),
    "奥克兰": ("AKL", "奥克兰", ["AKL"]),
    "开罗": ("CAI", "开罗", ["CAI"]),
    "约翰内斯堡": ("JNB", "约翰内斯堡", ["JNB"]),
}


def _match_overseas(raw: str) -> PlaceResolution | None:
    """海外城市兜底匹配；未命中返回 None（继续走 KB）。"""
    text = str(raw or "").strip()
    if not text:
        return None
    # 先精确、再包含（取最长，避免「东京」被「京」类短别名截胡）。
    best: tuple[int, str] | None = None
    for name in OVERSEAS_PLACES:
        if text == name:
            best = (len(name), name)
            break
        if name in text and (best is None or len(name) > best[0]):
            best = (len(name), name)
    if best is None:
        return None
    city_code, label, airport_codes = OVERSEAS_PLACES[best[1]]
    kind = "airport" if len(airport_codes) == 1 else "city"
    code = airport_codes[0] if kind == "airport" else city_code
    return PlaceResolution(
        code=code,
        kind=kind,
        label=label,
        airport_codes=list(airport_codes),
        matched_on="overseas_fallback",
    )


def resolve_place(place: str) -> PlaceResolution:
    """中文地名 → 飞常准可用的码。取不到返回 ok=False 的结果。"""
    raw = _norm(place)
    if not raw:
        return PlaceResolution()

    airports, cities = load_kb()
    # 知识库只覆盖国内机场：海外城市先查兜底表，再走 KB。
    _overseas = _match_overseas(raw)
    if _overseas is not None:
        return _overseas
    if not airports and not cities:
        return PlaceResolution()

    if _CODE_RE.match(raw):
        hit = _match_by_code(raw, airports, cities)
        if hit:
            return hit

    hit = _match_by_name(raw, airports, cities)
    if hit:
        return hit

    # 带行政区后缀（「丽江市」「巴音郭楞州」）→ 脱一次后缀再试
    stripped = _strip_suffix(raw)
    if stripped != raw:
        hit = _match_by_name(stripped, airports, cities)
        if hit:
            return hit

    hit = _match_by_contains(raw, airports, cities)
    if hit:
        return hit

    return PlaceResolution()


def resolve_city_code(place: str) -> str:
    """中文地名 → 城市码（city_kb.city_code 口径）。取不到返回空串。

    注意：多机场城市但城市码**未实测有效**时，`resolve_place` 返回 kind="group"，
    此处**不返回**码（避免把未验证的城市码喂给飞常准的 depcity）。
    """
    raw = _norm(place)
    if not raw:
        return ""
    airports, cities = load_kb()
    for c in cities:
        if raw == c.name or raw in c.aliases:
            # 城市码未验证 → 不给（调用方会走逐机场模式）
            return c.city_code if c.city_code in VERIFIED_CITY_CODES else ""
    res = resolve_place(raw)
    if res.ok and res.kind == "city":
        return res.code
    return ""


def resolve_airport_code(place: str) -> str:
    """中文地名 → 机场码。取不到返回空串。"""
    raw = _norm(place)
    if not raw:
        return ""
    res = resolve_place(raw)
    if res.ok and res.kind == "airport":
        return res.code
    return ""


def resolve_city_code_of_airport(airport_code: str) -> str:
    """机场码 → 该机场所属的**城市码**。

    为什么需要
    ----------
    飞常准的**票价工具**（`getFlightPriceByCities`）只收**城市码**，
    但航班检索（`by_dep_arr`）常用**机场码**（用户点名「虹桥」「双流」时）。

    例：用户问「上海虹桥 → 成都双流」→ 检索用 `dep=SHA, arr=CTU`，
    票价必须用 `dep_city=SHA, arr_city=CTU`（城市码）。

    ⚠️ 城市码**不等于**机场码（西安 SIA≠XIY、盐城 YKH≠YNZ），所以必须查表，
    不能直接拿机场码当城市码用。

    取不到返回空串 → 调用方跳过价格查询（不给假的「—」列）。
    """
    code = str(airport_code or "").strip().upper()
    if not code:
        return ""
    airports, _cities = load_kb()
    for a in airports:
        if a.airport_code == code:
            return str(a.city_code or "").strip().upper()
    return ""


def known_airport_codes() -> set[str]:
    """库里所有机场码（用于校验用户直接给的码）。"""
    airports, _cities = load_kb()
    return {a.airport_code for a in airports}
