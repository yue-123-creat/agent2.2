"""Variflight (飞常准) aviation MCP tools — registered into the global Registry.

每个远端 MCP 工具对应一条本地 ToolSpec：
  - name 用 snake_case（与其它工具一致）
  - description / parameters 取自远端 inputSchema（实测边界）
  - handler 走 MCP JSON-RPC tools/call

边界要点（实测自 ai.variflight.com/servers/aviation/mcp）：
  - 所有日期均为 YYYY-MM-DD；「今天」必须用 getTodayDate，不许硬编码
  - 出发/到达两侧各自二选一：机场码 (dep/arr) 或 城市码 (depcity/arrcity)，不可混用
  - IATA 三字码；城市码与机场码取值域不同
  - offset 分页：每页都是一次计费调用
  - detail: summary | full（默认 full）
"""

from __future__ import annotations

from typing import Any

from app.tools import variflight as vf
from app.tools.registry import ToolSpec, register

# 远端 MCP 工具名 → 本地注册表工具名（与其它工具一致的 snake_case 风格）
REMOTE_TO_LOCAL = dict(vf.REMOTE_TOOL_MAP)

_DATE_NOTE = (
    "日期格式 YYYY-MM-DD。若用户只说了月日，先用 get_today_date 确定年份；"
    "今天的日期一律用 get_today_date，不要硬编码。"
)
_AIRPORT_CODE = "机场 IATA 三字码，如 PEK、SHA、CAN、HFE"
_CITY_CODE = "城市 IATA 三字码，如 BJS、SHA、CAN、HFE"


def _handle(remote_name: str):
    def _handler(args: dict[str, Any], _ctx: Any) -> dict[str, Any]:
        # ---- 全局日限额闸门 ----
        # 飞常准按调用次数计费，账户余额有限（用完返回 403 Insufficient balance）。
        # 这里在**调远端之前**拦 —— 拦住就省下这次费用。
        from app.tools import variflight_quota

        local_name = vf.REMOTE_TOOL_MAP.get(remote_name, remote_name)
        allowed, reason = variflight_quota.allow_call(local_name)
        if not allowed:
            from app.quota import messages

            return {
                "ok": False,
                "error": reason or messages.VARIFLIGHT_QUOTA,
                "remote_tool": remote_name,
                "text": messages.flight_exhausted(),
                "quota_exceeded": True,
            }

        res = vf.call_remote_tool(remote_name, args)
        if not res.get("ok"):
            # 远端余额耗尽（403）→ 写当天标记，后续调用短路
            if res.get("error") == "variflight_balance_exhausted":
                variflight_quota.mark_balance_exhausted()
                from app.quota import messages

                return {
                    "ok": False,
                    "error": messages.VARIFLIGHT_BALANCE,
                    "remote_tool": remote_name,
                    "text": messages.flight_exhausted(balance=True),
                    "quota_exceeded": True,
                }
            # 远端工具级异常（MCP isError）：保留原文供排查
            return {
                "ok": False,
                "error": res.get("error") or "variflight_failed",
                "remote_tool": remote_name,
                "text": res.get("text"),
                **({"quota_bypass": True} if reason else {}),
            }
        payload: dict[str, Any] = {
            "ok": True,
            "remote_tool": remote_name,
            "text": res.get("text"),
        }
        data = res.get("data")
        if data is not None:
            payload["data"] = data
        # 远端业务错误码（error_code）位于 data 内：3=参数校验失败 4=无权限 10=暂无数据
        biz = _business_error(data)
        if biz is not None:
            payload.update(biz)
            # 业务错误是「远端明确答复」，不是传输故障：
            # 标 soft_error → 不计熔断、不降级、保留远端细节
            payload["soft_error"] = True
            return payload
        return _with_evidence(payload, data)

    return _handler


def _handle_today_date(args: dict[str, Any], _ctx: Any) -> dict[str, Any]:
    """今天的日期 —— **本地时钟**实现（不调远端）。

    远端 `getTodayDate` 仅返回日期字符串，本地实现额外带上星期/节假日，
    便于模型直接判断「今天周几」。远端载荷形态保持一致（`text` 字段）。
    """
    from app.clock import describe_now

    info = describe_now()
    return {
        "ok": True,
        "text": f"Today's date: {info['date']}",
        "data": {"date": info["date"], **info},
    }


def _business_error(data: Any) -> dict[str, Any] | None:
    """从远端载荷中提取业务错误码（不视为传输失败，但必须透出）。

    远端统一外壳：{"code": 200, "message": "Success", "data": <payload>}
    业务错误时 payload = {"error_code": N, "error": "..."}
      3 = 缺少参数或参数验证失败
      4 = 暂无数据权限
      10 = 暂无数据
    """
    if not isinstance(data, dict):
        return None
    payload = data.get("data")
    if not isinstance(payload, dict):
        return None
    code = payload.get("error_code")
    if code in (None, "", 0, "0"):
        return None
    return {
        "ok": False,
        "error": f"variflight_biz_error:{code}",
        "error_code": code,
        "remote_error": payload.get("error") or "",
    }


def _query_time(data: Any) -> str:
    """从远端外壳取数据时间戳（timestamp 字段）。

    实时档位必须带 updated_at；取不到则卡片视为「实时无时间戳」→ ⑤ 拦截。
    输出统一为「YYYY-MM-DD HH:MM:SS」，不把 ISO 时区串直接暴露给用户。
    """
    if not isinstance(data, dict):
        return ""
    ts = data.get("timestamp")
    if isinstance(ts, (int, float)) and ts > 0:
        try:
            from datetime import datetime, timezone

            return datetime.fromtimestamp(float(ts), tz=timezone.utc).astimezone().strftime(
                "%Y-%m-%d %H:%M:%S"
            )
        except (OverflowError, OSError, ValueError):
            return ""
    txt = str(ts or "").strip()
    if not txt:
        return ""
    # ISO8601（可能带时区/微秒）→ 归一化
    try:
        from datetime import datetime

        normalized = txt.replace("T", " ")
        for fmt in (
            "%Y-%m-%d %H:%M:%S.%f%z",
            "%Y-%m-%d %H:%M:%S%z",
            "%Y-%m-%d %H:%M:%S.%f",
            "%Y-%m-%d %H:%M:%S",
            "%Y-%m-%d %H:%M",
        ):
            try:
                return datetime.strptime(normalized, fmt).strftime("%Y-%m-%d %H:%M:%S")
            except ValueError:
                continue
    except (ImportError, ValueError):
        pass
    return txt


def _with_evidence(payload: dict[str, Any], data: Any) -> dict[str, Any]:
    """给成功载荷挂上 _evidence（来源类型 + 数据时间戳）。"""
    ts = _query_time(data)
    ev: dict[str, Any] = {
        "source_kind": "realtime",
        "commit_level": "realtime",
        "source_name": "飞常准航班动态",
    }
    if ts:
        ev["updated_at"] = ts
    payload["_evidence"] = ev
    return payload


def _fallback(
    result: dict[str, Any] | None, _exc: BaseException | None
) -> dict[str, Any]:
    """飞常准不可用时的统一降级：不编造航班信息，但保留远端错误细节。"""
    out: dict[str, Any] = {
        "ok": False,
        "error": "variflight_unavailable",
        "hint": "航班信息暂不可用，请稍后再试或以航空公司官方渠道为准",
    }
    # 保留远端原始错误（参数校验失败 / 无权限 / 无数据），便于排查与用户话术
    if isinstance(result, dict):
        for k in ("remote_tool", "text", "remote_error", "error_code"):
            if result.get(k) not in (None, ""):
                out[k] = result[k]
    return out


def _register() -> None:
    specs: list[ToolSpec] = [
        ToolSpec(
            name="variflight_search_flights_by_dep_arr",
            description=(
                "按出发地/到达地 + 日期搜索直飞航班。"
                "用户说城市（如北京、上海）用 depcity / arrcity；"
                "说具体机场（如首都、浦东）用 dep / arr。"
                "同一侧只用一种，不可把城市码和机场码混用。代码必须是合法 IATA 三字码。"
                + _DATE_NOTE
            ),
            parameters={
                "type": "object",
                "properties": {
                    "date": {"type": "string", "description": "航班日期 YYYY-MM-DD。" + _DATE_NOTE},
                    "dep": {
                        "type": ["string", "null"],
                        "description": "出发机场 IATA 三字码。" + _AIRPORT_CODE,
                        "default": None,
                    },
                    "depcity": {
                        "type": ["string", "null"],
                        "description": "出发城市 IATA 三字码。" + _CITY_CODE,
                        "default": None,
                    },
                    "arr": {
                        "type": ["string", "null"],
                        "description": "到达机场 IATA 三字码。" + _AIRPORT_CODE,
                        "default": None,
                    },
                    "arrcity": {
                        "type": ["string", "null"],
                        "description": "到达城市 IATA 三字码。" + _CITY_CODE,
                        "default": None,
                    },
                    "limit": {
                        "type": ["integer", "null"],
                        "description": "最多返回条数；不传则返回全部。",
                        "default": None,
                    },
                    "offset": {
                        "type": ["integer", "null"],
                        "description": "跳过的条数，取上次响应的 next_offset；每页都是一次计费调用。",
                        "default": None,
                    },
                    "detail": {
                        "type": ["string", "null"],
                        "enum": ["summary", "full"],
                        "description": "summary 只返回核心字段；full 返回全部字段（默认 full）。",
                        "default": None,
                    },
                },
                "required": ["date"],
            },
            handler=_handle("searchFlightsByDepArr"),            source_kind="realtime",
            commit_level="realtime",
            source_name="飞常准航班动态",

            tags=frozenset({"external", "flight", "aviation", "variflight"}),
            cost_units=3,
            cacheable=True,
            cache_ttl_sec=300,
            timeout_sec=25.0,
            fallback=_fallback,
        ),
        ToolSpec(
            name="variflight_search_flights_by_number",
            description=(
                "按航班号 + 日期查询航班。"
                "航班号须含航司二字码，如 MU2157、CZ3969。"
                "dep / arr 仅在确定具体机场时才填。" + _DATE_NOTE
            ),
            parameters={
                "type": "object",
                "properties": {
                    "fnum": {
                        "type": "string",
                        "description": "航班号含航司码，如 MU2157、CZ3969",
                    },
                    "date": {"type": "string", "description": "航班日期 YYYY-MM-DD。" + _DATE_NOTE},
                    "dep": {
                        "type": ["string", "null"],
                        "description": "出发机场 IATA 三字码。" + _AIRPORT_CODE,
                        "default": None,
                    },
                    "arr": {
                        "type": ["string", "null"],
                        "description": "到达机场 IATA 三字码。" + _AIRPORT_CODE,
                        "default": None,
                    },
                },
                "required": ["fnum", "date"],
            },
            handler=_handle("searchFlightsByNumber"),            source_kind="realtime",
            commit_level="realtime",
            source_name="飞常准航班动态",

            tags=frozenset({"external", "flight", "aviation", "variflight"}),
            cost_units=2,
            cacheable=True,
            cache_ttl_sec=300,
            timeout_sec=25.0,
            fallback=_fallback,
        ),
        ToolSpec(
            name="variflight_get_flight_transfer_info",
            description=(
                "查询两地之间的中转/衔接航班方案（按城市码）。"
                "用于中转行程，不是查机场天气、设施或实时动态。" + _DATE_NOTE
            ),
            parameters={
                "type": "object",
                "properties": {
                    "depdate": {"type": "string", "description": "出发日期 YYYY-MM-DD。" + _DATE_NOTE},
                    "depcity": {"type": "string", "description": "出发城市 IATA 三字码。" + _CITY_CODE},
                    "arrcity": {"type": "string", "description": "到达城市 IATA 三字码。" + _CITY_CODE},
                    "limit": {
                        "type": ["integer", "null"],
                        "description": "最多返回条数；不传则返回全部。",
                        "default": None,
                    },
                    "offset": {
                        "type": ["integer", "null"],
                        "description": "跳过的条数，取上次响应的 next_offset。",
                        "default": None,
                    },
                    "detail": {
                        "type": ["string", "null"],
                        "enum": ["summary", "full"],
                        "description": "summary 只返回核心字段；full 返回全部字段（默认 full）。",
                        "default": None,
                    },
                },
                "required": ["depdate", "depcity", "arrcity"],
            },
            handler=_handle("getFlightTransferInfo"),            source_kind="realtime",
            commit_level="realtime",
            source_name="飞常准航班动态",

            tags=frozenset({"external", "flight", "aviation", "transfer", "variflight"}),
            cost_units=3,
            cacheable=True,
            cache_ttl_sec=300,
            timeout_sec=25.0,
            fallback=_fallback,
        ),
        ToolSpec(
            name="variflight_flight_happiness_index",
            description=(
                "查询已知航班号 + 日期的舒适度/体验细节：准点率、机型、"
                "客舱布局、座位舒适度、餐食、娱乐等。"
                "不用于查票价、行程推荐或裸价格比较。"
            ),
            parameters={
                "type": "object",
                "properties": {
                    "fnum": {
                        "type": "string",
                        "description": "航班号含航司码，如 MU2157、CZ3969",
                    },
                    "date": {"type": "string", "description": "航班日期 YYYY-MM-DD。" + _DATE_NOTE},
                    "dep": {
                        "type": ["string", "null"],
                        "description": "出发机场 IATA 三字码。" + _AIRPORT_CODE,
                        "default": None,
                    },
                    "arr": {
                        "type": ["string", "null"],
                        "description": "到达机场 IATA 三字码。" + _AIRPORT_CODE,
                        "default": None,
                    },
                },
                "required": ["fnum", "date"],
            },
            handler=_handle("flightHappinessIndex"),            source_kind="realtime",
            commit_level="realtime",
            source_name="飞常准航班动态",

            tags=frozenset({"external", "flight", "aviation", "variflight"}),
            cost_units=2,
            cacheable=True,
            cache_ttl_sec=3600,
            timeout_sec=25.0,
            fallback=_fallback,
        ),
        ToolSpec(
            name="variflight_get_realtime_location_by_anum",
            description=(
                "按飞机号（机尾号）查实时位置，如 B2021、B2022、B2023。"
                "机尾号未知时，先用 search_flights_by_number 查到航班再取机尾号。"
            ),
            parameters={
                "type": "object",
                "properties": {
                    "anum": {
                        "type": "string",
                        "description": "飞机注册号 / 机尾号，如 B2021、B2022、B2023",
                    },
                },
                "required": ["anum"],
            },
            handler=_handle("getRealtimeLocationByAnum"),            source_kind="realtime",
            commit_level="realtime",
            source_name="飞常准航班动态",

            tags=frozenset({"external", "flight", "aviation", "realtime", "variflight"}),
            cost_units=2,
            cacheable=False,
            timeout_sec=25.0,
            fallback=_fallback,
        ),
        ToolSpec(
            name="variflight_get_today_date",
            description="获取今天的日期（YYYY-MM-DD）。需要今天的日期时必须调用本工具，禁止硬编码日期。",
            parameters={
                "type": "object",
                "properties": {
                    "random_string": {
                        "type": ["string", "null"],
                        "description": "占位参数，通常不传。",
                        "default": None,
                    },
                },
                "required": [],
            },
            # ⚠️ **本地实现，不走远端**。
            # 远端 getTodayDate 只是取个日期，却要一次网络往返 + API Key；
            # key 未配时「今天几号」直接失败。本地时钟零网络、零计费，
            # 且时区统一走 app/clock.py（默认 Asia/Shanghai）。
            # schema 仍与远端一致（远端工具集固定，schema parity 测试要求）。
            handler=_handle_today_date,
            source_kind="realtime",
            commit_level="realtime",
            source_name="本地时钟",

            tags=frozenset({"external", "flight", "aviation", "date", "variflight"}),
            cost_units=0,
            cacheable=False,
            timeout_sec=2.0,
        ),
        ToolSpec(
            name="variflight_get_future_weather_by_airport",
            description=(
                "按机场 IATA 三字码查今天、明天、后天三天的机场天气预报，"
                "如 PEK、SHA、CAN、HFE。"
            ),
            parameters={
                "type": "object",
                "properties": {
                    "airport": {"type": "string", "description": "机场 IATA 三字码。" + _AIRPORT_CODE},
                },
                "required": ["airport"],
            },
            handler=_handle("getFutureWeatherByAirport"),            source_kind="realtime",
            commit_level="realtime",
            source_name="飞常准航班动态",

            tags=frozenset({"external", "flight", "aviation", "weather", "variflight"}),
            cost_units=2,
            cacheable=True,
            cache_ttl_sec=1800,
            timeout_sec=25.0,
            fallback=_fallback,
        ),
        ToolSpec(
            name="variflight_search_flight_itineraries",
            description=(
                "查询两地间在售航班的自然语言行程摘要："
                "命中航班数、最低价、最短时长与若干推荐方案。只用城市 IATA 三字码。"
                "要结构化票价明细请用 get_flight_price_by_cities。"
            ),
            parameters={
                "type": "object",
                "properties": {
                    "depCityCode": {"type": "string", "description": "出发城市三字码。" + _CITY_CODE},
                    "depDate": {"type": "string", "description": "出发日期 YYYY-MM-DD。" + _DATE_NOTE},
                    "arrCityCode": {"type": "string", "description": "到达城市三字码。" + _CITY_CODE},
                },
                "required": ["depCityCode", "depDate", "arrCityCode"],
            },
            handler=_handle("searchFlightItineraries"),            source_kind="realtime",
            commit_level="realtime",
            source_name="飞常准航班动态",

            tags=frozenset({"external", "flight", "aviation", "variflight"}),
            cost_units=3,
            cacheable=True,
            cache_ttl_sec=300,
            timeout_sec=25.0,
            fallback=_fallback,
        ),
        ToolSpec(
            name="variflight_get_flight_price_by_cities",
            description=(
                "按城市码 + 出发日期查在售航班票价：每个航班各舱位最低价、"
                "航司全称与简称、机场建设费（tax）、燃油附加费（oilfee）。"
                "费用为航班级金额，单位人民币；缺失时返回字符串或 null。"
            ),
            parameters={
                "type": "object",
                "properties": {
                    "dep_city": {"type": "string", "description": "出发城市三字码。" + _CITY_CODE},
                    "arr_city": {"type": "string", "description": "到达城市三字码。" + _CITY_CODE},
                    "dep_date": {"type": "string", "description": "出发日期 YYYY-MM-DD。" + _DATE_NOTE},
                },
                "required": ["dep_city", "arr_city", "dep_date"],
            },
            handler=_handle("getFlightPriceByCities"),            source_kind="realtime",
            commit_level="realtime",
            source_name="飞常准航班动态",

            tags=frozenset({"external", "flight", "aviation", "price", "variflight"}),
            cost_units=3,
            cacheable=True,
            cache_ttl_sec=300,
            timeout_sec=25.0,
            fallback=_fallback,
        ),
    ]
    for spec in specs:
        register(spec)


_register()
