# 飞常准 Variflight 接入（aviation MCP）

> MCP 服务端：`https://ai.variflight.com/servers/aviation/mcp`
> 鉴权：请求头 `X-API-Key`
> 协议：MCP Streamable HTTP + JSON-RPC 2.0，**无状态**（不需要 session id）

## 1. 协议形态（实测）

| 方法 | 请求 | 响应 |
|---|---|---|
| `initialize` | `{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2024-11-05","capabilities":{},"clientInfo":{...}}}` | `{"result":{"protocolVersion":"2024-11-05","capabilities":{...},"serverInfo":{"name":"aviation-server","version":"1.1.0"}}}` |
| `tools/list` | `{"jsonrpc":"2.0","id":2,"method":"tools/list","params":{}}` | `{"result":{"tools":[...9 个，含 inputSchema...]}}` |
| `tools/call` | `{"jsonrpc":"2.0","id":3,"method":"tools/call","params":{"name":"<远端工具名>","arguments":{...}}}` | `{"result":{"content":[{"type":"text","text":"<载荷>"}],"isError":false}}` |

要点：

- **无状态**：每次调用独立 JSON-RPC，不需先 initialize 再带 session id。
- **GET 不能用**：GET 会开 SSE 长连接并一直挂住（首次探测时卡死）。只用 POST。
- **响应是 JSON**（`content-type: application/json`），非 SSE 分块。
- **载荷在 `result.content[0].text]`，且是 Python repr 而非 JSON**：
  形如 `Flight search results: {'code': 200, 'data': [...]}`（单引号、`True/False/None`）。
  解析必须走 `ast.literal_eval` 兜底，否则 `data` 恒为 `null`。
  三种载荷形态：JSON、Python repr、纯文本（`getTodayDate` → `Today's date: 2026-12-03`）。
- **鉴权失败的表现**：`tools/list` 返回 200 但工具执行返回 `isError: true`，文本为
  `[HTTP 401] Invalid API key. Check the X-API-Key header value...`。
- **密钥缺失时 `tools/list` 直接 401**（空 header 不被接受）。

## 2. 远端工具 → 本地注册表工具

9 个远端工具一对一映射，本地统一 snake_case：

| 远端 | 本地 | required |
|---|---|---|
| `searchFlightsByDepArr` | `variflight_search_flights_by_dep_arr` | `date` |
| `searchFlightsByNumber` | `variflight_search_flights_by_number` | `fnum`, `date` |
| `getFlightTransferInfo` | `variflight_get_flight_transfer_info` | `depdate`, `depcity`, `arrcity` |
| `flightHappinessIndex` | `variflight_flight_happiness_index` | `fnum`, `date` |
| `getRealtimeLocationByAnum` | `variflight_get_realtime_location_by_anum` | `anum` |
| `getTodayDate` | `variflight_get_today_date` | （无） |
| `getFutureWeatherByAirport` | `variflight_get_future_weather_by_airport` | `airport` |
| `searchFlightItineraries` | `variflight_search_flight_itineraries` | `depCityCode`, `depDate`, `arrCityCode` |
| `getFlightPriceByCities` | `variflight_get_flight_price_by_cities` | `dep_city`, `arr_city`, `dep_date` |

本地 `parameters` 与远端 `inputSchema` 的 **props 与 required 完全一致**，
由 `tests/test_variflight_tools.py::test_schema_matches_remote_mcp` 守住
（对比快照 `data/variflight_mcp_tools.json`）。

## 3. 字段边界（实测结论）

34 个用例的完整报告见 `data/variflight_probe_report.txt`；
字段结构 dump 见 `data/variflight_fields_dump.txt`。

### 3.1 必填参数缺失 → 传输层报错

缺必填参数（如 `searchFlightsByDepArr` 不传 `date`）**不会**返回业务错误码，
而是 MCP 层直接失败（`variflight_unavailable`）。这是**参数校验发生在 MCP 网关**，
而非业务接口。

### 3.2 日期

- 格式固定 **YYYY-MM-DD**。以下全部返回 `error_code=3`（缺少参数或参数验证失败）：
  `""`、`"not-a-date"`、`"2026-13-45"`。
- **只有日期、缺出发/到达 → 也是 `error_code=3`**。虽然远端 schema 只把 `date` 标为
  required，但业务上至少要给出出发与到达之一。
- 远端 description 要求：只有月日时先调 `getTodayDate` 定年份；今天一律用 `getTodayDate`。

### 3.3 出发/到达两侧：机场码 vs 城市码

**同一侧只能二选一，不可混用。**

| 侧 | 机场码 | 城市码 |
|---|---|---|
| 出发 | `dep`（PEK / SHA / CAN / HFE） | `depcity`（BJS / SHA / CAN / HFE） |
| 到达 | `arr` | `arrcity` |

- 同侧同时给 `dep` + `depcity`（和 `arr` + `arrcity`）→ **`error_code=3`**。
- 城市码与机场码**取值域不同**：`BJS`（北京城市）与 `PEK`（北京首都机场）。
- 非法城市码（`depcity="XX"`）→ **`error_code=10`**（暂无数据），不是参数错误。
- 合法机场码 `dep=PEK, arr=SHA` → 返回该机场出发的直飞航班（38 条）；
  合法城市码 `depcity=BJS, arrcity=SHA` → 返回该城市**所有机场**的直飞（76 条）。
  **城市码口径更宽**（含 PEK 与 PKX）。

### 3.4 分页与 detail

| 参数 | 边界行为 |
|---|---|
| `limit` | `limit=2` → 返回 2 条 ✅；`limit=0` → **返回全部 76 条**（0 被当作未限制） |
| `offset` | `offset=0` → 返回全部 76 条 ✅ |
| `detail` | `summary` → 只返回核心字段（含 `FlightDepAirport`/`FlightTerminal`/`FlightState`）；`full` → 约 70 字段 |
| `detail="bogus"` | **不报错**，静默按 `full` 处理 |
| 未知参数 | **不报错**，静默忽略 |

外层响应带分页元信息：`total` / `offset` / `returned` / `next_offset`。

### 3.5 业务错误码

远端统一外壳 `{"code": 200, "message": "Success", "data": <payload>}`，
业务错误时 `data = {"error_code": N, "error": "..."}`：

| error_code | 含义 | 触发示例 |
|---|---|---|
| `3` | 缺少参数或参数验证失败 | 空日期 / 非法日期 / 混用城市码与机场码 |
| `4` | 暂无数据权限 | `fnum=""`、`airport=""`、`anum=""` |
| `10` | 暂无数据 | `depcity="XX"`、`fnum="2157"`（无航司二字码） |

**重要**：这些是「远端的明确答复」，不是传输故障。本地标 `soft_error=True` →
不计熔断、不触发降级、保留远端错误原文。
否则连续「暂无数据」会把熔断打开。

`fnum="2157"`（缺航司二字码）→ `error_code=10`，说明**航班号必须带航司码**才查得到。

### 3.6 响应字段结构

**`searchFlightsByDepArr` / `searchFlightsByNumber`**（约 70 字段）：

```
FlightNo / FlightCompany / FlightDepcode / FlightArrcode
FlightDepAirport / FlightArrAirport          机场中文名
FlightHTerminal / FlightTerminal             航站楼
FlightDeptimePlanDate / FlightArrtimePlanDate   计划起降 "2026-12-10 12:00:00"
FlightDeptimeDate / FlightArrtimeDate        实际起降（空 = 未起飞）
FlightState                                  航班状态：计划 / 提前取消
FlightDuration / distance                    时长(分) / 距离(km)
OntimeRate / ArrOntimeRate                   正点率
Food / CheckinTable / CheckDoor              餐食 / 值机柜台 / 登机口
deptel / arrtel / airlinetel                 机场 / 航司电话
DepAirportLat / DepAirportLon                机场经纬度（对外话术需剥离）
```

**`getFlightPriceByCities`**（72 字段，字段名全小写）：

```
flightno / flightcompany(MU) / airline / airlineAbbrev(东方航空)
flightdeptimeplandate = 1796895000          ⚠ Unix 时间戳（秒），非字符串
depdate / arrdate                           字符串日期
oilfee = 140 / tax = 50                     燃油附加费 / 机场建设费（CNY）
cabins = [{cabinclass:"C", classname:"公务舱", cabincode:"I", seatnum:5, stprice:8390, price:2660}]
```

**`searchFlightItineraries`**：`data` 是**中文自然语言长文本**（含最低价、最短时长、若干推荐方案），
不是结构化数据。要结构化票价必须用 `getFlightPriceByCities`。

**`getFlightTransferInfo`**：`data` 是 `list[list[dict]]` —— **外层按分段、中转段**：

```
DepCity/DepCityZh/DepCityCode / ArrCity/ArrCityZh/ArrCityCode
DepAirport/DepAirportZh/DepAirportCode / ArrAirport/...     城市 + 机场双层
DepTime/ArrTime / DepTimeZone(480) / ArrTimeZone(480)        +08:00 = 480 分钟偏移
AverageDelayTime                                              平均延误（负=早到）
DepTerminal / ArrTerminal
```

**`flightHappinessIndex`**：

```
AircraftNumber(B919A) / Generic(919) / FtypeDetail(C919)
OntimeRate / DepBridge / ArrBridge / AirService(三星) / DepService / ArrService
Comfort(7.6) / Seatlayout(2-2) / Cabin(J)
SeatSpace / SeatWidth / SeatTilt / Media / Socket / WiFi
Luggage = {"手提": [...], "托运": [...]}      ⚠ 结构化 JSON 字符串
FoodArray / SubCabin                        子舱位数组
FlightTopic / FlightPics / CabinPic          图片 URL
Anti-epidemic                                长文本
```

**`getFutureWeatherByAirport`**：`data = {current: {...}, future: {...}}`

```
current: AirportCity / Type(晴天) / Temperature / Visib / WindSpeed / WindDirection / PM2.5 / Aqi
future:  aptCode / cityCode / aptCname / aptEname / pubDate / longitude / latitude
```

**`getRealtimeLocationByAnum`**：

```
fnum(MU553) / anum(B2021) / position{lng,lat} / speed / height / angle / vspeed
updatetime(Unix 时间戳) / dep(PVG) / arr(CDG) / pic
```

## 4. Broker 策略

| 工具 | cost_units | 缓存 | 超时 |
|---|---|---|---|
| `..._search_flights_by_dep_arr` | 3 | 5min | 25s |
| `..._search_flights_by_number` | 2 | 5min | 25s |
| `..._get_flight_transfer_info` | 3 | 5min | 25s |
| `..._flight_happiness_index` | 2 | 1h | 25s |
| `..._get_realtime_location_by_anum` | 2 | **不可缓存** | 25s |
| `..._get_today_date` | 1 | 10min | 15s |
| `..._get_future_weather_by_airport` | 2 | 30min | 25s |
| `..._search_flight_itineraries` | 3 | 5min | 25s |
| `..._get_flight_price_by_cities` | 3 | 5min | 25s |

降级（`fallback`）：统一返回

```json
{"ok": false, "error": "variflight_unavailable", "hint": "航班信息暂不可用，请稍后再试或以航空公司官方渠道为准"}
```

**不编造航班号 / 价格 / 起降时间**（`test_fallback_never_fabricates_flight_data` 守着）。

## 5. 调试接口（8082）

| 端点 | 用途 |
|---|---|
| `POST /v1/aviation/variflight` | 单次调用：`{"tool": "searchFlightsByDepArr", "args": {...}}`（`tool` 可用本地名或远端 camelCase 名） |
| `POST /v1/aviation/variflight/probe` | 批量边界探测：`{"cases": [{"tool":..., "args":...}, ...]}`，返回逐条 `ok/error/error_code/soft_error/data` + 计费 + 熔断快照 |

配套脚本：

| 脚本 | 用途 |
|---|---|
| `scripts/probe_variflight_http.py` | 紧凑边界报告（34 用例） |
| `scripts/show_variflight_fields.py` | 逐工具字段结构 dump |
| `scripts/verify_variflight_registry.py` | 本地 schema vs 远端快照一致性 |
| `scripts/probe_variflight_boundaries.py` | 直连 MCP（不经 HTTP），需 key |

## 6. 配置

`.env`（**只保留一处定义**，避免后者覆盖前者）：

```
VARIFLIGHT_API_KEY=<飞常准API-KEY>
VARIFLIGHT_MCP_URL=https://ai.variflight.com/servers/aviation/mcp
```

密钥在 <https://ai.variflight.com/keys> 获取；**不进 Git**（`.env` 已被 `.gitignore` / `.dockerignore` 排除）。

> ⚠ `.env` 改动后需 `docker compose -f docker-compose.try8082.yml up -d --force-recreate api`
> （`env_file` 在容器创建时注入，改文件不会热更新）。
> 该 compose **不挂载 `./app`**，改代码必须 `build` 重建镜像，否则跑的是镜像里的旧代码。

## 7. 相关文件

| 文件 | 职责 |
|---|---|
| `app/tools/variflight.py` | MCP JSON-RPC 客户端 + `_parse_payload`（Python repr 解析） |
| `app/tools/variflight_tools.py` | 9 条 ToolSpec 注册 + `REMOTE_TO_LOCAL` + 业务错误码提取 |
| `app/tools/broker.py` | `soft_error` 支持（业务错误不计熔断） |
| `app/api/routes.py` | `/v1/aviation/variflight` + `/probe` 调试端点 |
| `tests/test_variflight_tools.py` | 注册 / schema 对齐 / 载荷解析 / 软错误熔断测试 |
| `data/variflight_mcp_tools.json` | 远端 schema 快照（对比基线） |
| `data/variflight_probe_cases.json` | 34 个边界用例 |
| `data/variflight_probe_report.txt` | 边界报告（实测输出） |
| `data/variflight_fields_dump.txt` | 字段结构 dump（实测输出） |
