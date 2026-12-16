"""航班票价查询与归一化（飞常准 `getFlightPriceByCities`）。

为什么要有这个模块
------------------
`getFlightPriceByCities` 是飞常准里**唯一**给票价的工具，之前从未被调用。
但它是「区别于普通票务系统」的核心 —— 用户比价、问「哪班便宜」全靠它。

返回结构（实测）
----------------
每次调用返回**出发城市当天所有航班**（41 班量级），每班带：

    {
      "flightno": "CZ8197",
      "depaptcname": "上海浦东", "arraptcname": "成都天府",
      "flighthterminal": "T2", "flightterminal": "T2",
      "oilfee": "150",          # 燃油附加费
      "tax": "50",              # 机场建设费
      "distance": 1782,
      "cabins": [
        {"classname": "公务舱", "stprice": 5940, "price": 1490, "discount": 0.25, "seatnum": 2},
        {"classname": "明珠经济舱", "stprice": 2120, "price": 720, "discount": 0.34, "seatnum": 10},
        {"classname": "经济舱", "stprice": 2120, "price": 350, "discount": 0.17, "seatnum": 10}
      ],
      "airline": "中国南方航空股份有限公司", "airlineAbbrev": "南方航空"
    }

⚠️ join 的关键约束
------------------
票价工具收**城市码**、返回**全城航班**；而 `by_dep_arr` 收**机场码**、返回
**指定机场间的航班**。两者集合对不上：

    by_dep_arr  →  MU5867（上海虹桥 → 成都双流）
    price       →  MU9197（上海虹桥 → 成都天府）等全城 41 班

所以只能**按航班号 join**，join 不上的显示「—」（是事实，不是故障）。

价格口径
--------
用户要求「**最低价（不限舱位）**」→ 取所有 `cabins` 里 `price` 的最小值。

⚠️ 最低价可能来自**公务舱**（促销时公务舱比经济舱便宜）。所以同时保留
命中的舱位名，让用户知道这个价是哪个舱位的 —— 只给数字会误导。

费用构成
--------
`price` 是**舱位票价**，不含机场建设费（`tax`）和燃油附加费（`oilfee`）。
实际掏钱 = price + tax + oilfee。两个都要给，否则用户会觉得「标价 350，
怎么付了 550」。
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any

logger = logging.getLogger(__name__)

# 价格工具一次覆盖全城所有航班 → 单次调用成本高但摊薄到每班很低
PRICE_TOOL = "variflight_get_flight_price_by_cities"


def _first_records(data: Any) -> list[dict[str, Any]]:
    """从工具载荷里取出航班记录列表。"""
    if isinstance(data, dict):
        inner = data.get("data")
        if isinstance(inner, list):
            return [r for r in inner if isinstance(r, dict)]
        if isinstance(inner, dict):
            return [inner]
        return []
    if isinstance(data, list):
        return [r for r in data if isinstance(r, dict)]
    return []


def _num(v: Any) -> float | None:
    """转数字；不可转返回 None（不返回 0 —— 0 是假数据）。"""
    if v in (None, "", []):
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f


def _pick_cabin(cabins: list[dict[str, Any]]) -> dict[str, Any] | None:
    """挑出**最低价**的那个舱位（不限舱位）。

    返回 {price, cabin, cabin_code, original_price, discount, seats}。

     价格 **0 视为无价格**（不是 0 元票）—— 远端在没取到价时会给 0，
    当成有效价会让用户看到「¥0」，比不给更糟。
    """
    best: dict[str, Any] | None = None
    for c in cabins:
        if not isinstance(c, dict):
            continue
        price = _num(c.get("price"))
        if price is None or price <= 0:
            continue
        if best is None or price < float(best["price"]):
            best = {
                "price": price,
                "cabin": str(c.get("classname") or "").strip(),
                "cabin_code": str(c.get("cabincode") or "").strip(),
                "original_price": _num(c.get("stprice")),
                "discount": _num(c.get("discount")),
                "seats": int(_num(c.get("seatnum")) or 0) or None,
            }
    return best


def _ts_to_date(v: Any) -> str:
    """unix 秒 → YYYY-MM-DD（用于 join 校验：同航班号不同日期是不同的班）。"""
    n = _num(v)
    if n is None or n <= 0:
        return ""
    try:
        return datetime.fromtimestamp(int(n)).strftime("%Y-%m-%d")
    except (OverflowError, OSError, ValueError):
        return ""


def normalize_price_record(rec: dict[str, Any]) -> dict[str, Any] | None:
    """把一条票价记录归一成精简结构。

    **取不到价格也要保留这条记录**（价格显示为「—」），不能整条丢弃 ——
    丢弃的话这班在卡片里连价格位置都没有，用户看不出「有这班但没价」
    和「没这班」的区别。

    只有「连航班号都没有」才返回 None（那不是有效记录）。
    """
    flight_no = str(rec.get("flightno") or rec.get("FlightNo") or "").strip().upper()
    if not flight_no:
        return None
    cabins = rec.get("cabins") or rec.get("Cabins") or []
    if not isinstance(cabins, list):
        cabins = []
    picked = _pick_cabin(cabins)

    tax = _num(rec.get("tax"))
    oilfee = _num(rec.get("oilfee"))

    out: dict[str, Any] = {
        "flight_no": flight_no,
        # 没取到价格 → 价格字段留空，展示层显示「—」
        "price": None,
        "price_display": "",
        "cabin": "",
        "cabin_code": "",
        "original_price": None,
        "discount": None,
        "seats": None,
        "tax": tax,
        "oilfee": oilfee,
        "total_price": None,
        "total_display": "",
        "date": _ts_to_date(rec.get("flightdeptimeplandate")),
        "dep_airport": str(rec.get("depaptcname") or "").strip(),
        "arr_airport": str(rec.get("arraptcname") or "").strip(),
        "dep_terminal": str(rec.get("flighthterminal") or "").strip(),
        "arr_terminal": str(rec.get("flightterminal") or "").strip(),
        "airline": str(rec.get("airlineAbbrev") or rec.get("airline") or "").strip(),
    }
    if picked is None:
        # 该班**没有在售舱位**（不是 0 元票）→ 价格显示「—」
        return out

    price = float(picked["price"])
    total = price + (tax or 0) + (oilfee or 0)
    out.update(
        {
            "price": price,
            "price_display": f"¥{int(price)}",
            "cabin": picked["cabin"],
            "cabin_code": picked["cabin_code"],
            "original_price": picked["original_price"],
            "discount": picked["discount"],
            "seats": picked["seats"],
            "total_price": total,
            "total_display": f"¥{int(total)}",
        }
    )
    if picked["original_price"] and picked["original_price"] > price:
        out["original_display"] = f"¥{int(picked['original_price'])}"
    return out


def fetch_prices(
    dep_city: str,
    arr_city: str,
    date: str,
) -> tuple[dict[str, dict[str, Any]], list[str]]:
    """查一条航线的票价。返回 (航班号 → 归一价格, 标签)。

    标签：
        price_hit         查到并归一化成功
        price_empty       远端无数据（该航线当天没在售）
        price_service_unavailable 服务不可用（余额/鉴权/超时）
        price_error       调用异常
    """
    dep = str(dep_city or "").strip().upper()
    arr = str(arr_city or "").strip().upper()
    day = str(date or "").strip()
    if not dep or not arr or not day:
        return {}, ["price_missing_args"]

    from app.tools.broker import default_broker

    try:
        res = default_broker().call(
            PRICE_TOOL,
            {"dep_city": dep, "arr_city": arr, "dep_date": day},
        )
    except Exception as exc:
        logger.info("price fetch failed for %s-%s %s: %s", dep, arr, day, exc)
        return {}, ["price_error"]

    if not res.get("ok"):
        from app.aviation.comfort import _classify_failure

        tag, _note = _classify_failure(res)
        if tag == "comfort_service_unavailable":
            return {}, ["price_service_unavailable"]
        return {}, ["price_empty"]

    out: dict[str, dict[str, Any]] = {}
    for rec in _first_records(res.get("data")):
        normalized = normalize_price_record(rec)
        if normalized:
            out[normalized["flight_no"]] = normalized
    if not out:
        return {}, ["price_empty"]
    return out, ["price_hit"]


def join_prices(
    options: list[Any],
    price_map: dict[str, dict[str, Any]],
    date: str = "",
) -> int:
    """按航班号把价格贴到航班列表上。返回成功 join 的班数。

    join 失败（票价工具没返回这一班）**不是错误** —— 票价工具按城市返回
    全城航班，跟按机场查的航班集合天然不完全重合。
    """
    joined = 0
    for opt in options:
        fnum = str(getattr(opt, "flight_no", "") or "").strip().upper()
        if not fnum:
            continue
        rec = price_map.get(fnum)
        if not rec:
            continue
        # 日期校验：同航班号在不同日期是不同的班，别贴错
        if date and rec.get("date") and rec["date"] != date:
            continue
        opt.price = dict(rec)
        joined += 1
    return joined


# 判定「低价舱已售罄」的阈值
#
# ⚠️ 判定必须基于**同一班航班自己的**数据，不能跨航班比价
# ------------------------------------------------------------
# 不同航班的价格是各自独立的（同一航线、不同班次、不同舱位配置、
# 不同促销策略）—— 跨航班比价没有意义，拿别的班当基准会误判。
#
# 飞常准的票价载荷里**没有售罄标记**，可用字段只有：
#     price / stprice / discount / seatnum
#
# 所以唯一站得住脚的信号是**本班的折扣率**（discount）：
#
#     discount = 1 - 售价/原价
#
# 「低价舱售罄」在本班的体现是：便宜舱位卖光后，剩余舱位**不再打折**，
# 售价逼近原价。实测 2026-12-09 上海→成都 41 个班的折扣率分布：
#
#     0.088 ~ 0.214   绝大多数班（正常促销）
#     0.259 ~ 0.441   促销力度小
#     0.523           MU5867  ¥1615/¥3090  ← 本次要标的班
#     0.786           MU5401 / MU5409  ¥2430/¥3090
#     1.000           MU5403  ¥3090/¥3090  ← 完全没折扣
#
# 阈值 0.45 把「明显没折扣/折扣很浅」的班挑出来。
#
# 为什么不用「相对同航线最低价」：那是跨航班比较，违背「各班价格独立」
# 的事实，且实测会把 ¥500 的正常班误判成售罄。
_SOLD_OUT_DISCOUNT = 0.45


def mark_sold_out(
    options: list[Any],
    price_map: dict[str, dict[str, Any]],
    date: str = "",
    threshold: float = _SOLD_OUT_DISCOUNT,
) -> int:
    """标注「低价舱已售罄」的班次。返回被标注的班数。

    判定依据（**只用本班自己的数据**）
    ------------------------------
    飞常准票价载荷里没有售罄标记（只有 price / stprice / discount /
    seatnum）。能用的信号是**本班的折扣率**：

        discount = 1 - 售价/原价

    便宜舱位售罄后，剩余舱位不再打折 → 售价逼近原价 → 折扣率变浅。

    例（2026-12-09 上海→成都）：
        CZ8197 浦东→天府 经济舱 ¥350 / 原价 ¥2120 → discount 0.17（正常）
        MU5867 虹桥→双流 经济舱 ¥1615 / 原价 ¥3090 → discount 0.52 → 售罄

    ⚠️ **不跨航班比价**
    不同航班的价格各自独立（不同班次、不同舱位配置、不同促销），
    拿别的班当基准没有意义，且实测会误判。
    """
    marked = 0
    for opt in options:
        fnum = str(getattr(opt, "flight_no", "") or "").strip().upper()
        rec = getattr(opt, "price", None)
        if not rec:
            # 没 join 过价格 → 直接从 price_map 取（不依赖调用顺序）
            rec = price_map.get(fnum)
            if rec:
                opt.price = dict(rec)
        if not rec or not rec.get("price"):
            continue
        discount = rec.get("discount")
        if discount is None:
            continue
        if float(discount) < threshold:
            continue
        # 标记在这班的价格记录上（不覆盖价格本身）
        rec = dict(rec)
        rec["sold_out_low_cabin"] = True
        opt.price = rec
        marked += 1
    return marked
