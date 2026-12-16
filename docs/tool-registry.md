# 工具注册表（Registry）与 ToolBroker

> agent2.2 起：**全局只有一本工具字典**，所有可调用工具（外部 / 检索 / 系统）统一注册；
> 由 **ToolBroker** 统一做检索、执行、缓存、计费、降级与熔断；
> Pipeline 保持**函数式编排**（不建 Agent 类）。

## 1. 分层

```
ToolSpec（声明）  →  Registry（唯一字典）  →  ToolBroker（执行网关）
   name                TOOLS: dict[str,        cache / billing / breaker
   description         ToolSpec]               degrade / timeout / trace
   parameters
   handler
   + broker 策略字段
```

- **Registry** = 纯 schema 表 + 名字查表；不含任何 per-request 状态。
- **Broker** = 唯一执行路径；所有工具调用都必须经过它。
- **Pipeline** = 纯函数；只决定「挂哪些工具」+「用哪个 ctx」，不含工具逻辑。

## 2. ToolSpec

```python
@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    parameters: dict[str, Any]     # JSON Schema（object）
    handler: ToolHandler            # (args, ctx) -> dict
    tags: frozenset[str]
    status: Literal["ready", "reserved"]

    # broker 策略
    cost_units: int = 0             # 计费单位（0 = 免费）
    cacheable: bool = False
    cache_ttl_sec: int = 0
    timeout_sec: float = 0.0
    breaker_fail_threshold: int = 5
    breaker_cooldown_sec: float = 30.0
    fallback: ToolFallback | None = None   # 降级兜底结果
    degrade_to: str | None = None          # 降级改调另一工具
    expose: bool = True                    # False = 内部工具，不进 LLM 投影
```

`register()` 重名直接抛错（硬错误，不静默覆盖）。

## 3. ToolBroker

```python
broker = build_broker(ctx=ToolContext(spots=spot_index), names=[...])
res = broker.call("weather_query", {"city": "杭州"})
fn  = broker.dispatcher()        # 给 chat_with_tools 的回调
```

执行顺序（`call`）：

```
查表 → reserved? → 缓存命中? → 熔断允许? → 执行(超时/异常保护)
     → 软失败降级(degrade_to → fallback) → 写缓存 → 计费 → 记录 trace
```

- **缓存**：`ToolCache`（进程内 TTL，可选 Redis 后端）；key = 工具名 + 参数 JSON。
  仅 `cacheable=True` 的只读工具命中。
- **计费**：`ToolBilling` 记录每次调用（工具 / 单位 / 是否命中缓存 / 是否降级 / 是否失败 / 延迟）。
  与 `app/quota`（LLM token 配额）**分离**，互不干扰。
- **降级**：`degrade_to`（改调另一工具，结果带 `degraded_from`）→ `fallback`（固定兜底）→ 原错误。
- **熔断**：`CircuitBreaker` 按工具维度计连续失败；超阈值打开，半开冷却后放行一次试探。
- **超时**：worker 线程墙钟超时；超时视为失败并走降级。

### 统一错误码

| 场景 | error |
|---|---|
| 工具不存在 | `unknown_tool:<name>` |
| 预留槽位 | `tool_reserved:<name>` |
| 熔断打开 | `tool_circuit_open:<name>` |
| 执行异常 | `tool_failed:<name>` |

## 4. 已注册工具（31 = 22 ready + 9 reserved）

> 飞常准 9 个工具见 [variflight-integration.md](variflight-integration.md)。

### ready

| name | 暴露 | 计费 | 缓存 TTL | 超时 | 说明 |
|---|---|---|---|---|---|
| `amap_route` | LLM | 1 | 6h | 12s | 高德路径规划（景点 id） |
| `amap_poi_snapshot` | LLM | 1 | 6h | 12s | 开放时间 / 门票 |
| `amap_nearby_pois` | LLM | 1 | 6h | 12s | 周边检索 |
| `amap_distance` | LLM | 1 | 6h | 12s | 轻量距离备用 |
| `amap_route_coords` | 内部 | 1 | 6h | 12s | 按坐标算路线（预取用） |
| `amap_snapshot_by_name` | 内部 | 1 | 6h | 12s | 按名称查实况（补全 / 图片） |
| `amap_verify_poi` | 内部 | 1 | 6h | 12s | 按名称+城市验证存在并取坐标（世界知识核验） |
| `search_airport_service` | LLM | 2 | 10min | 8s | 机场服务详情 |
| `get_city_info` | LLM | 0 | 24h | — | 省市季节 / 美食卡片 |
| `weather_query` | LLM | 1 | 30min | 4s | 天气预报 |
| `get_current_datetime` | LLM | 0 | 不可缓存 | 2s | **本地时钟**：日期 + 星期 + 周末 + 节假日 |
| `resolve_travel_date` | LLM | 0 | 不可缓存 | 2s | **本地时钟**：「明天/下周六/12月20日/国庆」→ 绝对日期 |
| `get_holiday_info` | LLM | 0 | 1h | 2s | **内置节假日表**：法定节假日 / 调休上班日 |
| `variflight_search_flights_by_dep_arr` | LLM | 3 | 5min | 25s | 飞常准：按出发/到达搜航班 |
| `variflight_search_flights_by_number` | LLM | 2 | 5min | 25s | 飞常准：按航班号查 |
| `variflight_get_flight_transfer_info` | LLM | 3 | 5min | 25s | 飞常准：中转衔接方案 |
| `variflight_flight_happiness_index` | LLM | 2 | 1h | 25s | 飞常准：航班舒适度 |
| `variflight_get_realtime_location_by_anum` | LLM | 2 | 不可缓存 | 25s | 飞常准：机尾号实时位置 |
| `variflight_get_today_date` | LLM | 0 | 不可缓存 | 2s | 今天日期（**本地实现**，不调远端） |
| `variflight_get_future_weather_by_airport` | LLM | 2 | 30min | 25s | 飞常准：机场 3 天天气 |
| `variflight_search_flight_itineraries` | LLM | 3 | 5min | 25s | 飞常准：自然语言行程摘要 |
| `variflight_get_flight_price_by_cities` | LLM | 3 | 5min | 25s | 飞常准：各舱位票价 |

### reserved（占位符，后续接入）

| name | 类型 | 对应实现 |
|---|---|---|
| `search_travel_rag` | 检索 | `app/rag/search.py::search_travel_rag` |
| `search_aviation_rag` | 检索 | `app/rag/search.py::search_aviation_rag` |
| `search_attractions` | 检索 | `app/travel/knowledge.py::search_attractions` |
| `search_flights` | 外部 | 待接入航班计划数据源（飞常准 `searchFlightsByDepArr` 已可替代） |
| `get_real_time_flight_status` | 外部 | 待接入实时航班状态（飞常准 `getRealtimeLocationByAnum` 已可替代） |
| `search_train_tickets` | 外部 | 待接入车次 / 余票 |
| `search_hotels` | 外部 | 待接入住宿检索 |
| `get_ticket_price` | 外部 | 待接入票务 / 预约 |
| `list_user_preferences` | 系统 | 待接入 LTM 用户画像 |
| `record_user_feedback` | 系统 | 待接入反馈写入 |

占位符语义：schema 已入表，`status="reserved"`；dispatch 返回 `tool_reserved:*`；
默认不进 LLM 投影。接上线时把 `status` 改 `"ready"` 并补 handler 即可，**注册表结构无需变更**。

## 5. Pipeline 编排（纯函数）

```python
def itinerary_tool_names(*, multi_day: bool, skip_weather: bool) -> list[str]:
    """allowlist：只决定挂哪些，不定义 schema。"""

def select_itinerary_tools(*, multi_day: bool, skip_weather: bool) -> list[dict]:
    return openai_tools(itinerary_tool_names(multi_day=multi_day, skip_weather=skip_weather))
```

调用侧：

```python
tool_ctx = ToolContext(spots=_spot_index_from_spots(spots))
broker = build_broker(ctx=tool_ctx, names=itinerary_tool_names(...))
content, *_ , trace = await qwen.chat_with_tools(
    ...,
    tools=select_itinerary_tools(...),
    tool_dispatcher=broker.dispatcher(),
)
```

**注册 ≠ 每轮全开**：Registry 全量注册，每轮只挂 allowlist 子集
（多日去掉 `amap_nearby_pois` / `get_city_info`；预取天气去掉 `weather_query`）。

## 5.1 统一时钟（app/clock.py）

**全应用只有一个「现在」**。业务代码里不允许出现裸的 `datetime.now()`。

```python
from app.clock import now, today, today_str, day_key, parse_date
```

时区默认 `Asia/Shanghai`（`Settings.app_timezone` 可覆盖），**与容器 TZ 无关**。

为什么必须统一：改造前全站有 5 种取「今天」的写法（naive 本地 / UTC 混用），
容器 TZ=UTC 时，北京时间 00:00–08:00 之间「今天」会算成**昨天** ——
「今天几号」答错、配额日界错位、遥测落错文件。

配额日界（`quota:daily:*` / `variflight:daily_calls:*` / `comfort:session_day:*`）
一律用 `clock.day_key()` —— 日界必须是用户所在地的日界，不是 UTC 日界。

## 5.2 节假日表（app/holidays.py）

内置国务院办公厅通知原文（2026 国办发明电〔2025〕7号 / 2027 国办发明电〔2026〕10号），
区分三种日期：

| 类型 | 含义 | 用途 |
|---|---|---|
| `holiday` | 放假区间内 | 景区闭馆判断、行程不排景点 |
| `makeup_workday` | 调休上班日（周末但上班） | 按工作日对待，别当休息日 |
| `statutory` | 法定节假日本体 | 景区开放调整的核心日 |

⚠️ 表外年份返回 `holiday_known=False`，**不得**把「表里没有」当成「没有节假日」。

## 6. 铁律

1. **禁止在业务模块定义 `*_TOOL` 常量**。schema 一律进 Registry。
2. **禁止 if/else 工具路由**。分发只在 `ToolBroker.call` 一处。
3. **禁止绕过 Broker 直调底层实现**。直调路径（预取 / API 端点）也走 Broker，
   否则缓存与熔断形同虚设。
4. **禁止在 Registry / ToolSpec 上挂请求态**。上下文走 `ToolContext`。
5. 新增工具 = 在对应模块 `register(ToolSpec(...))`，编排层只加 allowlist 名字。
6. 检索 / 系统类占位符统一放 `app/tools/reserved.py`，避免散落。
7. 内部工具（不对模型开放）置 `expose=False`。
8. **禁止裸 `datetime.now()`**。面向用户/配额日界的「现在」一律走 `app/clock.py`；
   取日期、算星期、判断节假日一律走 `app/tools/datetime_tools.py` 或 `app/holidays.py`。

## 7. 相关文件

| 文件 | 职责 |
|---|---|
| `app/tools/registry.py` | `TOOLS`、`ToolSpec`、`register` / `reserve`、`openai_tools`、`dispatch` |
| `app/tools/broker.py` | `ToolBroker`、`ToolCache`、`ToolBilling`、`CircuitBreaker`、`build_broker`、`default_broker` |
| `app/tools/reserved.py` | 检索 / 外部 / 系统类占位符 |
| `app/tools/amap.py` | 高德 6 个工具实现 + 注册（含 2 个内部工具） |
| `app/tools/weather.py` | `weather_query` 实现 + 注册 |
| `app/tools/city_info.py` | `get_city_info` 实现 + 注册 |
| `app/tools/airport_service.py` | `search_airport_service` 实现 + 注册 |
| `app/tools/datetime_tools.py` | `get_current_datetime` / `resolve_travel_date` / `get_holiday_info`（本地，零计费） |
| `app/clock.py` | 统一时钟（唯一时间源，应用时区） |
| `app/holidays.py` | 内置法定节假日 + 调休表 |
| `app/travel/itinerary.py` | 行程 allowlist + 纯函数编排 |
| `app/aviation/service.py` | 机场检索走 Broker；`aviation_tools()` = Registry 投影 |
| `app/travel/service.py` | 天气 / 车程预取走 Broker |
| `app/graph/mixed_evidence.py` | 混合证据的机场检索走 Broker |
| `app/api/routes.py` | 管理端点走 Broker |
| `tests/test_tool_broker.py` | Broker 契约测试（缓存 / 计费 / 熔断 / 降级 / 超时） |
| `tests/test_tool_registry.py` | 注册表契约测试 |
| `tests/test_clock_and_holidays.py` | 时钟 + 节假日表 + 时间工具契约测试 |
