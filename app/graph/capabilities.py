"""Capability Registry（① 能力清单）。

设计原则（agent2.2 重构）：
  - **能力是一等公民**：系统能做什么，先 enumerate，再让路由/分诊/汇总都围绕它。
  - **cap_id 是枚举内字符串**：路由 LLM 只能在枚举里选，或选 `cap_clarify`（承认不在清单内）。
  - **规则优先、LLM 灰区**：确定性规则先过，命中即锁定 cap_id；LLM 只在灰区判别。
  - **预留扩展位**：新增能力 = 在 `CAPABILITIES` 里加一条 + 在 `RULES` 里加规则，不改主流程。

本模块只做"定义 + 匹配"，不做执行（执行在各 agent）。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Callable, Literal

CapSource = Literal["rule", "slot", "llm", "fallback"]

# --- 能力枚举（cap_id） -------------------------------------------------

CAP_FLIGHT_SEARCH = "cap_flight_search"        # 按航线列航班（含机票）
CAP_FLIGHT_STATUS = "cap_flight_status"        # 单班航班动态（状态/准点/登机口/航站楼）
CAP_FLIGHT_FOCUS = "cap_flight_focus"          # 增量修正：对上文航班的属性追问
CAP_TRANSFER_RISK = "cap_transfer_risk"        # 中转/转机衔接余量
CAP_AIRPORT_STATIC = "cap_airport_static"      # 机场官网静态知识（值机/安检/设施/政策）
CAP_AIRPORT_NEARBY = "cap_airport_nearby"      # 周边/营业状态（双源仲裁）
CAP_TRAVEL_GUIDE = "cap_travel_guide"          # 行程/攻略/几天怎么排
CAP_TRAVEL_SPOTS = "cap_travel_spots"          # 景点/美食/游玩推荐
CAP_POI_ROUTE = "cap_poi_route"                # A 到 B 要多久/多远/怎么走（高德路径）
CAP_POI_NEARBY = "cap_poi_nearby"              # 城区某地附近找店（高德周边）
CAP_DATETIME = "cap_datetime"                  # 日期/星期/时间（本地确定性，不调 LLM）
CAP_CHAT = "cap_chat"                          # 闲聊/身份/能力/打招呼
CAP_WEATHER = "cap_weather"                    # 天气查询（预留，后续接 QWeather）
CAP_CLARIFY = "cap_clarify"                    # 歧义/缺槽/无法归属 → 引导用户重输

# 预留扩展位（暂未启用，占位供后续扩展）
CAP_RESERVED_1 = "cap_reserved_1"
CAP_RESERVED_2 = "cap_reserved_2"

ALL_CAPS: tuple[str, ...] = (
    CAP_FLIGHT_SEARCH,
    CAP_FLIGHT_STATUS,
    CAP_FLIGHT_FOCUS,
    CAP_TRANSFER_RISK,
    CAP_AIRPORT_STATIC,
    CAP_AIRPORT_NEARBY,
    CAP_TRAVEL_GUIDE,
    CAP_TRAVEL_SPOTS,
    CAP_POI_ROUTE,
    CAP_POI_NEARBY,
    CAP_DATETIME,
    CAP_CHAT,
    CAP_WEATHER,
    CAP_CLARIFY,
    CAP_RESERVED_1,
    CAP_RESERVED_2,
)

# cap_id → 归属 agent（用于分诊分配）
CAP_AGENT: dict[str, str] = {
    CAP_FLIGHT_SEARCH: "agent_flight",
    CAP_FLIGHT_STATUS: "agent_flight",
    CAP_FLIGHT_FOCUS: "agent_flight",
    CAP_TRANSFER_RISK: "agent_transfer",
    CAP_AIRPORT_STATIC: "agent_airport_static",
    CAP_AIRPORT_NEARBY: "agent_airport_service",
    CAP_TRAVEL_GUIDE: "agent_travel_guide",
    CAP_TRAVEL_SPOTS: "agent_travel_spot",
    CAP_POI_ROUTE: "agent_travel_route",
    CAP_POI_NEARBY: "agent_travel_route",
    CAP_DATETIME: "agent_local",
    CAP_CHAT: "agent_chat",
    CAP_WEATHER: "agent_weather",
    CAP_CLARIFY: "agent_triage",
    CAP_RESERVED_1: "agent_reserved",
    CAP_RESERVED_2: "agent_reserved",
}

# cap_id → 承诺档位（None = 不承诺档位，如追问/边界话术）
CAP_TIER: dict[str, str | None] = {
    CAP_FLIGHT_SEARCH: "T2_realtime",
    CAP_FLIGHT_STATUS: "T2_realtime",
    CAP_FLIGHT_FOCUS: "T2_realtime",
    CAP_TRANSFER_RISK: "T3_derived",
    CAP_AIRPORT_STATIC: "T1_static_official",
    CAP_AIRPORT_NEARBY: "T4_mixed",
    CAP_TRAVEL_GUIDE: None,
    CAP_TRAVEL_SPOTS: None,
    CAP_POI_ROUTE: None,
    CAP_POI_NEARBY: None,
    CAP_DATETIME: None,
    CAP_CHAT: None,
    CAP_WEATHER: None,
    CAP_CLARIFY: None,
    CAP_RESERVED_1: None,
    CAP_RESERVED_2: None,
}

# cap_id → 必需槽位（缺了就 cap_clarify 追问，不进执行）
CAP_REQUIRED_SLOTS: dict[str, tuple[str, ...]] = {
    CAP_FLIGHT_SEARCH: ("dep", "arr", "date"),
    CAP_FLIGHT_STATUS: ("flight_no",),
    CAP_FLIGHT_FOCUS: ("flight_no",),       # 由上下文提供
    CAP_TRANSFER_RISK: ("inbound_flight_no", "outbound_flight_no"),
    CAP_AIRPORT_STATIC: ("airport_code",),
    CAP_AIRPORT_NEARBY: ("airport_code",),
    CAP_TRAVEL_GUIDE: ("destination",),
    CAP_TRAVEL_SPOTS: ("city",),
    CAP_POI_ROUTE: ("origin_poi", "destination_poi"),
    CAP_POI_NEARBY: ("nearby_anchor",),
    CAP_DATETIME: (),
    CAP_CHAT: (),
    CAP_WEATHER: ("city",),
    CAP_CLARIFY: (),
    CAP_RESERVED_1: (),
    CAP_RESERVED_2: (),
}


@dataclass
class Capability:
    """一条能力的元信息（供分诊/汇总/前端展示）。"""

    cap_id: str
    label: str                       # 用户可见的短名（能力自述用）
    description: str                 # 给 LLM 分诊用的语义描述
    examples: list[str] = field(default_factory=list)   # few-shot 示例
    agent: str = ""
    tier: str | None = None
    required_slots: tuple[str, ...] = ()


# 供能力自述/前端展示的清单（按用户可理解的顺序）
CAPABILITIES: list[Capability] = [
    Capability(CAP_FLIGHT_SEARCH, "查航班列表", "按航线+日期列出航班，支持时间窗/舱位/价格/舒适度", ["明天下午上海飞成都的航班", "查下成都到三亚的机票"], "agent_flight", "T2_realtime", ("dep", "arr", "date")),
    Capability(CAP_FLIGHT_STATUS, "查单班航班动态", "按航班号查状态/准点/登机口/航站楼", ["MU2157 准点吗", "MU5867 到达哪个机场"], "agent_flight", "T2_realtime", ("flight_no",)),
    Capability(CAP_FLIGHT_FOCUS, "航班属性追问", "对上文某班航班的属性追问（到哪/航站楼/舒适度）", ["到成都的哪个机场", "这趟的航站楼是几号"], "agent_flight", "T2_realtime", ("flight_no",)),
    Capability(CAP_TRANSFER_RISK, "中转衔接余量", "算两段航班中转是否来得及（日期可选，缺省按航班日期/今天）", ["MU2157 转 MU5136 时间够吗"], "agent_transfer", "T3_derived", ("inbound_flight_no", "outbound_flight_no")),
    Capability(CAP_AIRPORT_STATIC, "机场指引", "机场官网静态：值机/安检/设施/政策/交通", ["浦东 T2 值机柜台在哪", "虹桥 Terminal 2 休息区"], "agent_airport_static", "T1_static_official", ("airport_code",)),
    Capability(CAP_AIRPORT_NEARBY, "机场周边", "机场周边餐饮/酒店/交通（双源仲裁）", ["浦东机场附近有什么好吃的"], "agent_airport_service", "T4_mixed", ("airport_code",)),
    Capability(CAP_TRAVEL_GUIDE, "行程规划", "几天怎么玩/攻略/路线安排", ["成都 3 天怎么玩"], "agent_travel_guide", None, ("destination",)),
    Capability(CAP_TRAVEL_SPOTS, "景点/美食咨询", "介绍景点/美食/游玩地（好不好玩、适合谁、历史）", ["成都有什么好玩的", "迪士尼适合带小孩吗"], "agent_travel_spot", None, ("city",)),
    Capability(CAP_POI_ROUTE, "路径规划", "两点之间多久/多远/怎么走（高德路径，不臆测）", ["从东方明珠到迪士尼要多久", "人民广场到外滩怎么走"], "agent_travel_route", None, ("origin_poi", "destination_poi")),
    Capability(CAP_POI_NEARBY, "附近找店", "城区某地附近的美食/酒店/便利店（高德周边）", ["春熙路附近有什么好吃的", "西湖附近有酒店吗"], "agent_travel_route", None, ("nearby_anchor",)),
    Capability(CAP_DATETIME, "日期时间", "今天/明天是几号、星期几", ["明天是几号", "今天星期几"], "agent_local", None, ()),
    Capability(CAP_CHAT, "闲聊", "打招呼/身份/能力/情绪", ["你好", "你能做什么"], "agent_chat", None, ()),
    Capability(CAP_WEATHER, "天气查询", "某地天气预报（预留）", ["成都明天天气"], "agent_weather", None, ("city",)),
    Capability(CAP_CLARIFY, "澄清追问", "歧义/缺槽/无法归属时引导用户重输", [], "agent_triage", None, ()),
]


def capability_label(cap_id: str) -> str:
    for c in CAPABILITIES:
        if c.cap_id == cap_id:
            return c.label
    return cap_id


def capability_menu() -> list[dict[str, Any]]:
    """给分诊 LLM 的能力菜单（cap_id + 描述 + 示例），枚举之外一律不许选。"""
    return [
        {"cap_id": c.cap_id, "label": c.label, "description": c.description, "examples": list(c.examples)}
        for c in CAPABILITIES
        if c.cap_id != CAP_CLARIFY
    ]


def get_triage_tools(cap_ids: list[str] | None = None) -> list[dict[str, Any]]:
    """分诊用的「空壳工具」：name=cap_id，只带 intent_reason，不承载执行参数。

    这些工具只负责引导模型输出正确意图，不需要真正执行：
    - 工具名就是 cap_id（经 CAP_AGENT 映射到具体 agent，如 cap_flight_status
      → agent_flight）；
    - 参数只有可选的 intent_reason（判定原因），供诊断用；
    - 槽位提取仍交给原来的正则/JSON 逻辑，工具不碰槽位。
    `cap_ids` 给定时只生成这些候选能力的工具（灰区收窄，省 token）。
    """
    wanted = set(cap_ids) if cap_ids else None
    out: list[dict[str, Any]] = []
    for c in CAPABILITIES:
        if c.cap_id == CAP_CLARIFY:
            continue
        if wanted is not None and c.cap_id not in wanted:
            continue
        out.append(
            {
                "type": "function",
                "function": {
                    "name": c.cap_id,
                    "description": c.description,
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "intent_reason": {
                                "type": "string",
                                "description": "判定为该意图的原因",
                            }
                        },
                    },
                },
            }
        )
    return out


def capability_description(cap_id: str) -> str:
    for c in CAPABILITIES:
        if c.cap_id == cap_id:
            return c.description
    return ""


# --- 确定性规则（规则优先） ---------------------------------------------

# 每条规则：(cap_id, pattern, 优先级 weight)；weight 越大越优先
Rule = tuple[str, re.Pattern[str], int]

_RULES: list[Rule] = [
    # 日期时间：仅在问句本身就是日期问时才 cap_datetime；含航班/机票/航线时让步
    # （把 weight 调低，且在 match_capabilities 里做互斥：含航班/机票时剔除 cap_datetime）
    # 强弱日期词判定见 datetime_cap.is_datetime_query：「今天心情不好」不算日期问。
    (CAP_DATETIME, re.compile(r"(?:几号|多少号|星期几|周几|礼拜几|哪天|日期|几月几[日号])"), 60),
    # 中转衔接
    (CAP_TRANSFER_RISK, re.compile(r"(?:中转|转机).{0,12}(?:时间|够|来得及|赶|衔接|风险|紧)|.{0,6}转.{0,6}(?:够|时间|来得及|赶)"), 95),
    # 单班航班动态：状态词或航班号 + 属性词
    (CAP_FLIGHT_STATUS, re.compile(r"(?:航班动态|航班状态|准点|正点率|延误|取消了|取消没|落地了吗|起飞了吗|到哪了|登机口变更|改登机口|登机口是|航班号)"), 90),
    # 航班检索：机票/航班 + 航线
    (CAP_FLIGHT_SEARCH, re.compile(r"(?:航班|机票).{0,12}(?:从|飞|到|前往|拉|列|查|找|看|有|吗)|从.{0,8}飞.{0,8}(?:航班|机票)"), 85),
    # 机场周边（空间外部限定词 + 品类词）；是否有机场线索在 match_capabilities 里门控
    (CAP_AIRPORT_NEARBY, re.compile(r"(?:附近|周边|周围|旁边|机场外|出机场|出航站楼).{0,12}(?:酒店|餐厅|吃饭|餐饮|美食|好吃的|小吃|吃点|饭|店|停车|住宿|过夜|便利店|超市|药店|医院|银行|ATM|购物|购物中心|商场|商圈|逛街|免税|咖啡|茶馆|酒吧|景点|公园)"), 80),
    # 机场静态：航站业务/楼内设施/值机/安检/行李
    (CAP_AIRPORT_STATIC, re.compile(r"(?:值机|安检|登机|行李|航站楼|T\s*[123]|候机|柜台|几号门|几号口|休息区|母婴室|洗手间|厕所|饮水机|插座|充电|贵宾|休息室|机场怎么走|机场怎么去|到市区|怎么去市区|机场.{0,4}距离)"), 75),
    # 行程规划
    # 「安排」是裸词，不进规则表：由 capability_scores 的组合判定（见 _PLAN_ARRANGE_RE）。
    (CAP_TRAVEL_GUIDE, re.compile(r"(?:攻略|行程|路线|规划|计划|怎么玩|自由行|一日游|两日游|三日游|多日游|\d+\s*日游|几天)"), 70),
    # 两点间路径（A 到 B 多久/多远/怎么走）：由 match_capabilities 里的结构判定抬高优先级
    (CAP_POI_ROUTE, re.compile(r"(?:多久|多远|几公里|多少公里|多长时间|怎么走|怎么去|开车|驾车|打车|地铁|步行)"), 62),
    # 景点/美食咨询（含「有什么好玩/推荐」与定性追问「适合带娃吗/值得去吗」）
    (CAP_TRAVEL_SPOTS, re.compile(r"(?:推荐|好玩|必去|榜单|打卡|有什么好去处|有哪些景点|有什么景点|有什么好吃|美食|景点|适合带|带孩子|带小孩|带娃|亲子|值得去|值得吗|怎么样)"), 65),
    # 天气（预留，暂不启用执行，但先占位）
    (CAP_WEATHER, re.compile(r"(?:查(?:一?下)?天气|天气(?:怎么样|如何|好吗|咋样)?|气温|温度|会不会下雨|下不下雨|下雨吗|下雪吗|带伞吗|要不要带伞|穿什么|冷不冷|热不热|几度|天气预报|气象)"), 60),
    # 闲聊/身份/能力
    (CAP_CHAT, re.compile(r"(?:你|您|途途).{0,6}(?:是谁|叫什么|的名字|干嘛|做什么|干什么|干啥|自己|是.*助手|是机器人吗)|(?:介绍一下)?(?:你|您)自己|自我介绍|有什么功能|你会什么"), 50),
]

# --- 航班号提取（复用 aviation 侧） -------------------------------------

def _extract_flight_no(q: str) -> str:
    try:
        from app.aviation.flight_dynamic import extract_flight_no as _efn

        return _efn(q) or ""
    except Exception:
        return ""


def _detect_flight_focus(q: str, slots: dict[str, Any] | None, history) -> bool:
    try:
        from app.aviation.flight_focus import resolve_flight_focus, should_route_to_flight

        focus = resolve_flight_focus(q, slots=slots, history=history)
        return bool(should_route_to_flight(q, focus))
    except Exception:
        return False


# 机场线索：问句里真的涉及机场/航班/航站楼，才允许判「机场周边」。
# 「人民广场附近有酒店吗」「西湖附近有什么餐厅」没有机场线索，
# 应走城区周边（cap_travel_spots），而不是拿最近的机场当圆心。
_AIRPORT_CUE_RE = re.compile(
    r"(?:机场|航站楼|航站|候机|值机|登机|安检|出发层|到达层|接机|送机|"
    r"航班|航显|转机|中转|摆渡车|[A-Z]{2}\d{3,4}|[A-Z]{3}(?![A-Za-z]))"
)

# 城区「附近 + 品类」：没有机场线索时归到路径 agent 的高德周边。
_CITY_NEARBY_CUE_RE = re.compile(
    r"(?:附近|周边|周围|旁边|一带|街区|步行街)"
)

# 品类词：有它才算「找店」，否则只是普通景点咨询。
_NEARBY_CATEGORY_RE = re.compile(
    r"(?:酒店|餐厅|吃饭|餐饮|美食|好吃|小吃|吃点|饭|面|粉|店|咖啡|茶馆|酒吧|"
    r"便利店|超市|药店|医院|银行|ATM|购物|商场|停车|住宿|过夜|民宿|景点|公园)"
)

# 机场业务类名词：与机场线索同时出现才算机场静态业务（泛称机场也行）。
# 只放「机场里/机场办事」才成立的词；「停车」等生活词由机场线索门控。
_GENERIC_AIRPORT_SERVICE_RE = re.compile(
    r"(?:停车|收费|多少钱|轮椅|无障碍|母婴|医疗|急救|医务|失物|招领|问询|服务台|"
    r"临时身份证|办证|寄存|托运|摆渡|过夜|休息|淋浴|充电|饮水|洗手间|厕所|免税)"
)

# 「附近」前的锚点：到标点/空白为止的片段，再去掉口语前缀。
_ANCHOR_PREFIX_RE = re.compile(
    r"^(?:我|我们|你|俺|请|帮我|帮忙|想问|问下|想问下|想去|想找|找个|找家|找|想|要|去|在|到|顺便|然后|再|还有|的|有)+"
)
_ANCHOR_STOPWORDS = frozenset({"这里", "那里", "这儿", "那儿", "附近", "周边", "这边", "那边"})

# 两点路径：A 到/去/至 B + 路程词。token 排除连接词，避免把整句吞成一个地名。
_POI_TOKEN = r"[^，,。；;！!？?\s到去至]{2,20}"
# 地名后面常跟的语气字（「人民公园有」「外滩呢」），不能算进地名。
_POI_TOKEN_TAIL = (
    r"有没|有没有|有|是否|呢|啊|呀|吗|吧|自驾|开车|驾车|打车|骑车|骑行|"
    r"坐地铁|乘地铁|地铁|坐公交|坐大巴|坐车|乘车|怎么坐车|怎么乘车|"
    r"交通|怎么去|怎么走|怎么到|如何到|如何去"
)
_POI_PAIR_RE = re.compile(
    rf"(?:从)?\s*({_POI_TOKEN}?)\s*(?:到|去|至|前往)\s*({_POI_TOKEN}?)(?:{_POI_TOKEN_TAIL})?\s*"
    r"(?:(?:要|得|需要|大概|大约)\s*(?:多久|多远|多长时间)|几公里|多少公里|怎么走|怎么去|"
    r"开车|驾车|打车|地铁|步行|路程|耗时|多久|多远|多长时间|呢|啊|呀|吗|有没|有没有|有|是否|？|\?|$)"
)
_ROUTE_WORD_RE = re.compile(
    r"(?:多久|多远|几公里|多少公里|多长时间|怎么走|怎么去|怎么到|如何到|如何去|怎样去|"
    r"开车|驾车|打车|地铁|步行|路程|耗时|前往|坐车|乘车|怎么坐车|怎么乘车|"
    r"的?交通|交通方便|怎么过去)"
)
# 「从A到B / A去B」本身就是路径请求（无路程词也算），但必须带明确起点结构词，
# 避免把「成都到上海的航班」这类航线、「成都的交通」这类评价误判成两点路径。
_FROM_TO_CUE_RE = re.compile(r"(?:从|由|自).{1,20}(?:到|去|至|前往)|(?:到|去|前往).{1,20}(?:怎么|如何|坐车|乘车|交通)")
# 路径追问：上一轮已算过 A→B，这一轮只问交通方式/耗时（「可以坐地铁吗」「打车要多久」）。
# slots 里必须有起终点（由上一轮成功路径写回），否则不续判。
_ROUTE_FOLLOWUP_RE = re.compile(
    r"(?:坐地铁|地铁|坐公交|公交|大巴|机场大巴|打车|出租车|网约车|开车|自驾|驾车|步行|走路|骑行|"
    r"有直达|直达|怎么去|怎么走|多久|多远|多长时间|几点|末班|首班|票价|多少钱)"
)
# 有这些词时是「行程规划」，不是两点路径。
_GUIDE_STRONG_RE = re.compile(
    r"(?:攻略|行程|规划|计划|怎么玩|自由行|一日游|两日游|三日游|多日游|\d+\s*日游|几天)"
)
_POI_PAIR_STOP = frozenset({"这里", "那里", "这儿", "那儿", "这边", "那边", "我", "你"})
# 航班/机票语境：此时「A 前往 B」是航线，不是两点路径。
_FLIGHT_NOUN_RE = re.compile(r"(?:航班|机票|飞机|航线|班次)")
# 「从成都出发怎么去…」「从成都应该怎么前往…」里动词/语气残片被吞进地名：
# 反复剥掉尾部这些虚词，只留地名本体。
_POI_TOKEN_JUNK_RE = re.compile(
    r"(?:(?:请问|帮我|帮忙|想问|想|应该|可以|能|要|得|大概|大约|一般|通常|"
    r"出发|动身|启程|怎么|如何|怎样|咋|坐车|走|去|到|前往|到达|"
    r"的?交通|交通工具|"
    r"呢|啊|呀|吗|吧|的|了))+$"
)


_POI_TOKEN_LEAD_JUNK_RE = re.compile(
    r"^(?:(?:请问|帮我|帮忙|想问|问下|想问下|我想|想|应该|可以|能|要|得|"
    r"怎么|如何|怎样|咋|从|由|坐车|走|去|到|前往|到达|我在|我))+"
)


def _clean_poi_token(tok: str) -> str:
    t = (tok or "").strip("的了吗呢啊呀吧 ")
    if not t:
        return ""
    cleaned = _POI_TOKEN_JUNK_RE.sub("", t).strip("的了吗呢啊呀吧 ")
    cleaned = _POI_TOKEN_LEAD_JUNK_RE.sub("", cleaned).strip("的了吗呢啊呀吧 ")
    # 清理后太短（只剩单字）就保留原名，避免把「外滩」这类两字地名削成「外」。
    return cleaned if len(cleaned) >= 2 else t

# 「A 飞 B」：明确说了坐飞机 → 归航班 agent，不再当两点驾车路径。
# 也接受「A 到/去 B 飞多久」：句子里只要有「飞」就算航空方式。
_FLY_ROUTE_RE = re.compile(
    r"(?:从|由)?\s*([\u4e00-\u9fffA-Za-z]{2,10}?)\s*(?:飞(?:往|到|去)?|到|至|去)\s*"
    r"([\u4e00-\u9fffA-Za-z]{2,10}?)"
    r"(?=大概|大约|要|得|需要|多久|多长时间|几个?小时|多少小时|飞多久|"
    r"的?(?:航班|机票|飞机|航线|班次)|，|,|。|？|\?|$|\s)"
)
_FLIGHT_DURATION_RE = re.compile(
    r"(?:飞)?(?:多久|多长时间|几个小时|几小时|多少小时|飞行时间|飞多久)"
)
_FLY_TOKEN_BAD_RE = re.compile(r"多久|大概|大约|小时|分钟|时间|要|得|需要|的|是|有|飞机|型号|设施")
# 功能词/虚词：地点 token 里出现即判为非地名（防长句误切）
_FLY_TOKEN_FUNC_RE = re.compile(r"[的了吗呢啊呀是在把被给对从到飞乘坐]+")
# 时间状语不是地点：匹配航线前先剥掉，避免 dep 变成「明天上海」
_FLY_TIME_ADVERB_RE = re.compile(
    r"(?:今天|明天|后天|大后天|昨天|今晚|明晚|今早|明早|"
    r"本周|下周|这周|周[一二三四五六日天]|星期[一二三四五六日天]|"
    r"\d{1,2}\s*月\s*\d{1,2}\s*[日号])"
)


def _is_place_token(tok: str) -> bool:
    """地点级 token 校验：必须是已知城市/省/海外目的地（可带短区名后缀）。

    不接受整句残片（「飞上海浦东的」「机型号是多少」）。
    """
    tok = (tok or "").strip()
    if not (2 <= len(tok) <= 8):
        return False
    if _FLY_TOKEN_BAD_RE.search(tok):
        return False
    try:
        from app.graph.topic_gate import _known_place_names

        names = _known_place_names()
    except Exception:
        return False
    if not names:
        return False
    if tok in names:
        return True
    for n in names:
        if len(n) < 2 or not tok.startswith(n):
            continue
        rest = tok[len(n):]
        # 允许「上海浦东」「成都双流」这类城市+短区名；不接受再接功能词/长残片
        if 0 < len(rest) <= 4 and not _FLY_TOKEN_FUNC_RE.search(rest) and not _FLY_TOKEN_BAD_RE.search(rest):
            return True
    return False


def extract_flight_no(q: str) -> str:
    """从问句抽航班号（公开入口，供分诊填槽用）。"""
    return _extract_flight_no(q)


def extract_fly_pair(q: str) -> tuple[str, str]:
    """「A 飞 B」/「A 到 B 飞多久」→ (dep, arr)；不是航空表达返回 ("", "")。

    两端必须是城市/机场级 token：先过功能词与黑名单，再过地名词典校验，
    防止「飞上海浦东的飞机型号是多少」被切成长句残片。
    """
    text = str(q or "")
    if "飞" not in text:
        return "", ""
    # 时间状语不是地点，先剥掉再匹配航线
    text = _FLY_TIME_ADVERB_RE.sub(" ", text)
    m = _FLY_ROUTE_RE.search(text)
    if not m:
        return "", ""
    dep = (m.group(1) or "").strip()
    arr = (m.group(2) or "").strip()
    if len(dep) < 2 or len(arr) < 2:
        return "", ""
    if dep in _POI_PAIR_STOP or arr in _POI_PAIR_STOP:
        return "", ""
    if _FLY_TOKEN_BAD_RE.search(dep) or _FLY_TOKEN_BAD_RE.search(arr):
        return "", ""
    if _FLY_TOKEN_FUNC_RE.search(dep) or _FLY_TOKEN_FUNC_RE.search(arr):
        return "", ""
    if not _is_place_token(dep) or not _is_place_token(arr):
        return "", ""
    return dep, arr


def extract_flight_entities(q: str) -> dict[str, Any]:
    """航班号/航线的唯一抽取入口：规则层与分诊共用同一结果。"""
    fnum = _extract_flight_no(q)
    dep, arr = extract_fly_pair(q)
    out: dict[str, Any] = {}
    if fnum:
        out["flight_no"] = fnum
    if dep and arr:
        out["dep"] = dep
        out["arr"] = arr
    return out


def is_flight_duration_query(q: str) -> bool:
    """「上海飞北京大概要多久」这类问飞行时长的问句。"""
    dep, arr = extract_fly_pair(q)
    return bool(dep and arr and _FLIGHT_DURATION_RE.search(str(q or "")))


def extract_poi_pair(q: str) -> tuple[str, str]:
    """「A 到 B 要多久/怎么走」→ (origin, destination)；拿不准返回 ("", "")。"""
    text = str(q or "")
    # 行程/攻略题里的「上海到巴黎」是多段行程的一站，不是两点路径。
    if _GUIDE_STRONG_RE.search(text):
        return "", ""
    # 明确在说「飞」→ 归航班 agent，不是驾车路径。
    if extract_fly_pair(text)[0]:
        return "", ""
    # 航班/机票语境（「从成都前往上海的航班有哪些」）同理：这里的 B 是航线，
    # 不是两点路径终点，交给航班能力。
    if _FLIGHT_NOUN_RE.search(text):
        return "", ""
    m = _POI_PAIR_RE.search(text)
    if not m:
        return "", ""
    origin = _clean_poi_token((m.group(1) or "").strip())
    dest = _clean_poi_token((m.group(2) or "").strip())
    if origin in _POI_PAIR_STOP or dest in _POI_PAIR_STOP:
        return "", ""
    if len(origin) < 2 or len(dest) < 2:
        return "", ""
    return origin, dest


def extract_nearby_anchor(q: str) -> str:
    """「X 附近找店」→ X；没有可辨识锚点返回空串。"""
    text = str(q or "")
    m = _CITY_NEARBY_CUE_RE.search(text)
    if not m:
        return ""
    before = text[: m.start()]
    # 只看最后一个标点之后的片段
    before = re.split(r"[，,。；;！!？?、\s]+", before)[-1] if before else ""
    anchor = _ANCHOR_PREFIX_RE.sub("", before.strip())
    anchor = anchor.strip("的了吗呢啊呀")
    if not anchor or anchor in _ANCHOR_STOPWORDS or len(anchor) < 2:
        return ""
    return anchor[:20]


def _has_outside_cue(q: str) -> bool:
    return bool(re.search(r"(?:附近|周边|周围|旁边|机场外|出机场|出航站楼)", q))


# 16日测试问题：安检/携带类问句（打火机、充电宝、液体、锂电池…）是民航全国统一规定，
# 不该交给闲聊自由发挥（实测 chat 把「打火机」答成可以随身携带，与规定相反）。
# 命中后走机场静态能力，没有机场码时由 GEN 通用规则兜底作答。
_SECURITY_POLICY_RE = re.compile(
    r"(?:能带|可带|可以带|能不能带|可不可以带|让带|允许带|带上飞机|带上机|随身带|随身携带|"
    r"托运|过安检|安检|违禁|禁带|禁止携带|限制携带|液体|充电宝|锂电池|打火机|火柴|"
    r"刀具|剪刀|喷雾|酒精|电子烟|烟弹)"
)
# 只有和「带/托运/安检」这类动作同现才算携带规定，纯设施问句（「机场有充电宝吗」）不算。
_SECURITY_POLICY_ACTION_RE = re.compile(
    r"(?:带|携带|托运|安检|禁|允许|限制|能不能|可不可以)"
)


def _is_security_policy_query(q: str) -> bool:
    # 16日测试问题：联程/中转的行李直挂、重新托运是转机流程问题，
    # 不是违禁品目录问题（实测被 GEN 安检规定整篇抢答）。
    if re.search(r"(?:联程|中转|转机|直挂)", str(q or "")):
        return False
    return bool(
        _SECURITY_POLICY_RE.search(q) and _SECURITY_POLICY_ACTION_RE.search(q)
    )


# 16日测试问题：机场基础事实问句（代码、几个机场、机场间区别/怎么选）。
# 这类问句既没有航站业务词，也没有景点/攻略词，规则零命中后被闲聊接走，
# 实测答错码（双流说成 TFU）或干脆「没太接住」。统一归到机场静态能力，
# 由 airport_facts 用 airport_kb 的硬事实作答。
_AIRPORT_FACT_CODE_RE = re.compile(
    r"(?:代码|三字码|iata|IATA|机场码)"
)
_AIRPORT_FACT_COUNT_RE = re.compile(
    r"(?:几个|几座|哪些|都有哪|有几家?)\s*(?:机场|航站楼)"
)
_AIRPORT_FACT_COMPARE_RE = re.compile(
    r"(?:区别|差别|不同|对比|哪个好|怎么选|该选|选哪)"
)
_AIRPORT_FACT_NOUN_RE = re.compile(r"(?:机场|航站楼|[A-Z]{3}\b)")


def _is_airport_fact_query(q: str) -> bool:
    """机场基础事实：代码/数量/对比。带航站业务词或行程词时不算（交给原能力）。"""
    text = str(q or "")
    if not _AIRPORT_FACT_NOUN_RE.search(text):
        return False
    if not (
        _AIRPORT_FACT_CODE_RE.search(text)
        or _AIRPORT_FACT_COUNT_RE.search(text)
        or _AIRPORT_FACT_COMPARE_RE.search(text)
    ):
        return False
    # 「T3 怎么去」「值机柜台在哪」这类是业务指引，不是机场名片事实。
    if re.search(r"(?:怎么去|怎么走|怎么到|值机|安检|登机|柜台|行李|母婴|休息|停车)", text):
        return False
    return True


# 天气线索：问天气时日期只是定语（「明天上海天气」），不该被 cap_datetime 吞掉。
_WEATHER_CUE_RE = re.compile(
    r"(?:查(?:一?下)?天气|天气(?:怎么样|如何|好吗|咋样)?|气温|温度|会不会下雨|下不下雨|"
    r"下雨吗|下雪吗|带伞吗|要不要带伞|穿什么|冷不冷|热不热|几度|天气预报|气象)"
)
# 出行动词：轻量 travel 路由只认「去/到某地」这类真出行表达。
_LIGHT_TRAVEL_VERB_RE = re.compile(
    r"(?:打算|计划|准备|想|要)?(?:去|到|飞|玩|待|住|逛|游|走一趟|出差)"
)

# 景点/美食咨询：强线索本身就指向出行场景；弱线索（推荐/值得吗/怎么样/好玩）
# 必须叠加旅行上下文，否则「推荐一本好看的书」「哈哈这个笑话太好玩了」
# 也会被吞进 travel。
_SPOT_STRONG_RE = re.compile(
    r"(?:景点|美食|必去|榜单|打卡|有什么好去处|有哪些景点|有什么景点|有什么好吃|"
    r"适合带|带孩子|带小孩|带娃|亲子)"
)
_SPOT_WEAK_RE = re.compile(r"(?:推荐|值得去|值得吗|怎么样|好玩|哪家|哪里方便|住哪|住哪里)")
# 住宿类问句：即使只有「推荐住宿」「住哪里方便」也要落到 travel 咨询，
# 不要求句中出现具体城市（城市由 STM 槽位补）。
_LODGING_RE = re.compile(r"(?:住宿|住哪|住哪里|住在|落脚|过夜|住一晚|住哪个|酒店|民宿|宾馆|客栈)")
# 夸奖/感谢/确认：本身是闲聊，不该因为没有业务能力就被澄清模板顶回。
_PRAISE_CUE_RE = re.compile(
    r"(?:好棒|真棒|太棒|棒极了|太好了|好啊|好呀|挺好的|不错|真好|挺好|很好|"
    r"好厉害|太厉害|厉害了|辛苦了|谢谢|感谢|多谢|满意|喜欢|靠谱|贴心|给力|赞|绝了|完美|nice)"
)
# 弱线索的旅行上下文：旅行类名词（城市由 match_known_place 另判）。
_SPOT_CONTEXT_RE = re.compile(
    r"(?:餐厅|小吃|公园|博物馆|古镇|夜市|酒店|民宿|住宿|宾馆|客栈|海边|沙滩|爬山|登山|景区|展馆|门票|"
    r"一日游|两日游|三日游|几天|行程|攻略|旅游|旅行|度假)"
)
# 抽象地理场景词（海边/山上/草原…）：属于旅行语境，但**不算**「旅行名词」，
# 以免「推荐一本关于草原的书」被当作旅行对象。
_GEO_SCENE_RE = re.compile(
    r"(?:海边|海滩|海滨|海岛|岛上|山上|山里|山区|草原|湖边|湖畔|雪山|沙漠|戈壁|森林|湿地|温泉|乡村|村庄)"
)

# 非旅行推荐对象：书/电影/歌/游戏……「推荐」后跟这些词时，领域由**对象**决定。
# 不能因为句子里出现城市名、或上一轮聊过旅游，就把「推荐一本好看的书」
# 判成景点咨询（用户的问题根本没人看）。
_NON_TRAVEL_RECO_OBJECT_RE = re.compile(
    r"(?:书|书籍|小说|绘本|漫画|电影|影片|电视剧|美剧|综艺|番剧|动漫|动画|"
    r"歌|歌曲|音乐|专辑|乐队|歌手|播客|游戏|手游|软件|app|应用|手机|电脑|耳机|"
    r"相机|纪录片|博主|视频|教程|课程|文章|论文)",
    re.IGNORECASE,
)
# 旅行名词（含强线索里的景点/美食等）：有它时对象词不再覆盖旅行判定。
_TRAVEL_NOUN_RE = re.compile(
    _SPOT_CONTEXT_RE.pattern
    + r"|景点|景区|旅游|旅行|攻略|行程|美食|机票|航班|机场|酒店|民宿|亲子|带娃|书店|图书馆"
)
# 指代式追问：「那推荐几个」「还有别的吗」——上下文只在此时参与判定。
_REFERENTIAL_CUE_RE = re.compile(
    r"(?:那|还有|再|这几个|那些|上面|刚才|刚说|继续|别的|其他|之前)"
)


def non_travel_reco_object(query: str) -> bool:
    """本轮问的是非旅行对象（书/电影/歌…）且没有任何旅行名词。"""
    q = str(query or "")
    return bool(_NON_TRAVEL_RECO_OBJECT_RE.search(q)) and not _TRAVEL_NOUN_RE.search(q)

# 裸「安排」不是行程规划：「这个安排不错」「安排得挺好」都是闲聊评价。
# 只有与出行语境同现才算 cap_travel_guide（「帮我安排一下杭州三天行程」）。
_PLAN_STRONG_RE = re.compile(r"(?:规划|制定|设计|怎么走|路线|行程|攻略)")
_PLAN_ARRANGE_RE = re.compile(r"安排")
_PLAN_CONTEXT_RE = re.compile(
    r"(?:去|到|玩|游|逛|出发|天|日游|城市|景点|景区|机票|航班|酒店|旅游|旅行|度假|"
    r"自由行|行程|攻略|路线|几天|\d+\s*日游)"
)
_GUIDE_RULE_RE = re.compile(
    r"(?:攻略|行程|路线|规划|计划|怎么玩|自由行|一日游|两日游|三日游|多日游|\d+\s*日游|几天)"
)

# 玩笑/情绪类闲聊：这类词出现且本轮没有旅行语境时，剔除 travel 家族的裸词命中。
# 只作负向排除，不新增能力；有机场线索、已知地名或续办帧时一律不排除。
_CASUAL_CHITCHAT_RE = re.compile(
    r"(?:笑话|段子|好笑|太逗|逗我|哈哈|嘿嘿|心情|心累|好累|难受|郁闷|失恋|"
    r"吐槽|陪我聊|聊会儿|讲个|开个玩笑)"
)
_TRAVEL_CAP_FAMILY = frozenset(
    {CAP_TRAVEL_GUIDE, CAP_TRAVEL_SPOTS, CAP_POI_ROUTE, CAP_POI_NEARBY}
)
_BUSINESS_CAP_PREFIX = ("cap_travel", "cap_poi", "cap_airport", "cap_flight", "cap_transfer")


def _is_casual_chitchat(q: str, slots: dict[str, Any] | None) -> bool:
    """纯玩笑/情绪闲聊：命中闲聊词、且本轮没有可辨识的业务语境。"""
    if not _CASUAL_CHITCHAT_RE.search(q):
        return False
    if _SPOT_CONTEXT_RE.search(q) or match_known_place(q):
        return False
    if _AIRPORT_CUE_RE.search(q):
        return False
    if slots:
        cap = str(slots.get("pending_cap_id") or slots.get("cap_id") or "")
        if cap.startswith(_BUSINESS_CAP_PREFIX):
            return False
        frame = slots.get("task_frame")
        if isinstance(frame, dict) and str(frame.get("cap_id") or "").startswith(
            _BUSINESS_CAP_PREFIX
        ):
            return False
    return True


def _has_spot_context(
    q: str,
    slots: dict[str, Any] | None,
    history: list[dict[str, str]] | None,
) -> bool:
    """「推荐/值得吗」这类弱线索是否处在旅行语境里。

    - 句中已有旅行名词/已知城市：直接算旅行语境；
    - 仅靠上下文（旧 travel 帧、历史攻略）时，只认**指代式追问**
      （「那推荐几个？」）：本轮若带了新的非旅行对象（书/电影/歌），
      领域由对象决定，上下文不得覆盖用户的问题。
    """
    if _SPOT_CONTEXT_RE.search(q) or match_known_place(q):
        return True
    if non_travel_reco_object(q):
        return False
    # 抽象地理场景（海边/山上/草原…）：属于旅行语境，但当槽位/修饰词，不当城市。
    if _GEO_SCENE_RE.search(q):
        return True
    if not _REFERENTIAL_CUE_RE.search(q):
        return False
    if slots:
        cap = str(slots.get("pending_cap_id") or slots.get("cap_id") or "")
        if cap.startswith("cap_travel"):
            return True
        frame = slots.get("task_frame")
        if isinstance(frame, dict) and str(frame.get("cap_id") or "").startswith("cap_travel"):
            return True
    for msg in reversed(list(history or [])[-4:]):
        content = str((msg or {}).get("content") or "")
        if _SPOT_STRONG_RE.search(content) or _SPOT_CONTEXT_RE.search(content):
            return True
    return False



def match_known_place(query: str) -> str:
    """问句里第一个已知地名（城市优先、长名优先）；没有返回空串。

    与 topic_gate 同一份地名表，避免「上海」这类城名在 capabilities 里不可见。
    """
    try:
        from app.graph.topic_gate import _known_place_names

        names = _known_place_names()
    except Exception:
        return ""
    q = str(query or "").strip()
    if not q or not names:
        return ""
    from app.travel.kb_normalize import CITY_BASES, OVERSEAS_CITY_BASES

    for group in (CITY_BASES, OVERSEAS_CITY_BASES):
        for city in group:
            if city and city in q:
                return city
    for name in names:
        if len(name) >= 2 and name in q:
            return name
    return ""


def light_travel_intent(
    query: str,
    *,
    slots: dict[str, Any] | None = None,
    caps: dict[str, int] | None = None,
) -> dict[str, Any] | None:
    """灰区兜底：有城市 + 出行动词、且没有更强 cap 时，轻量走 travel。

    返回 {"city": ..., "cap_id": "cap_travel_guide"} 或 None。
    「强 cap」= 航班/机场/路径/中转/天气/景点清单等；datetime 不算强。
    """
    q = str(query or "").strip()
    if not q:
        return None
    scores = caps if caps is not None else capability_scores(q, slots=slots)
    # 只兜「除日期外什么都没判出」的灰区；已有任何业务 cap（含景点/攻略）都不抢。
    if set(scores) - {CAP_DATETIME}:
        return None
    # 机场线索优先给航空静态/周边，不做轻量 travel。
    if _AIRPORT_CUE_RE.search(q):
        return None
    city = match_known_place(q)
    if not city:
        return None
    if not _LIGHT_TRAVEL_VERB_RE.search(q):
        return None
    return {"city": city, "cap_id": CAP_TRAVEL_GUIDE}


def capability_scores(
    query: str,
    *,
    slots: dict[str, Any] | None = None,
    history: list[dict[str, str]] | None = None,
) -> dict[str, int]:
    """每个 cap 的规则证据分（cap_id → 分数，越高越确定）。

    与 `match_capabilities` 同一套规则，只是保留分数供自检/调参使用：
    - 规则优先：先过 `_RULES`，同一 cap 取最高权重；
    - 航班号/焦点修正：有航班号或上下文焦点 → cap_flight_status/focus；
    - 机场周边：仅在有空间外部限定词时才判 cap_airport_nearby。
    空问句返回 {}（由调用方决定是否 cap_clarify）。
    """
    q = str(query or "").strip()
    if not q:
        return {}

    hits: list[tuple[int, str]] = []
    has_transfer = bool(re.search(r"(?:中转|转机)", q)) or bool(
        re.search(r"[A-Z0-9]{2,4}\s*转\s*[A-Z0-9]{2,4}", q)
    )
    transfer_risk = bool(re.search(r"(?:时间|够|来得及|赶|衔接|风险|紧|余量)", q))
    if has_transfer and transfer_risk:
        hits.append((95, CAP_TRANSFER_RISK))

    # 明确说了坐飞机（「上海飞北京大概要多久」）→ 航班 agent。
    # 「飞」已经指明交通方式，不再落到两点驾车路径。
    fly_dep, fly_arr = extract_fly_pair(q)
    if fly_dep and fly_arr:
        hits.append((91, CAP_FLIGHT_SEARCH))

    # 两点路径：A 到 B + 路程词，且不是行程规划。
    # 「从A到B」本身（无路程词）也是路径请求：「从双流机场到天府机场的交通」
    # 「从机场出发去春熙路」都归 cap_poi_route，不落到 aviation/澄清。
    poi_origin, poi_dest = extract_poi_pair(q)
    poi_route = bool(
        poi_origin
        and poi_dest
        and (_ROUTE_WORD_RE.search(q) or _FROM_TO_CUE_RE.search(q))
        and not _GUIDE_STRONG_RE.search(q)
    )
    if poi_route:
        hits.append((90, CAP_POI_ROUTE))
    elif (
        _ROUTE_FOLLOWUP_RE.search(q)
        and str((slots or {}).get("origin_poi") or "").strip()
        and str((slots or {}).get("destination_poi") or "").strip()
        and not _GUIDE_STRONG_RE.search(q)
    ):
        # 方式/耗时追问（「可以坐地铁吗」）沿用上一轮的 A→B，仍归路径规划：
        # 交给 chat 会让模型编线路、时长和票价。
        hits.append((86, CAP_POI_ROUTE))

    # 方案规划不等于查询具体航班；长线/多段规划由 travel guide 主导。
    # 裸「安排」不算规划，须叠加出行语境（「这个安排不错」是闲聊评价）。
    planning = bool(
        _PLAN_STRONG_RE.search(q)
        or (_PLAN_ARRANGE_RE.search(q) and _PLAN_CONTEXT_RE.search(q))
    ) and not poi_route
    if planning:
        hits.append((88, CAP_TRAVEL_GUIDE))

    # 查具体航班/机票（不把长线多段行程规划误判成查某个航班）
    # 查具体航班/机票（含自然表达「X飞Y的航班」）
    concrete_flight_query = bool(
        re.search(r"(?:航班|机票)", q)
        and re.search(r"(?:查|查询|找|看|列出|有哪些|从|飞|到|前往)", q)
    )
    if concrete_flight_query and not planning:
        hits.append((85, CAP_FLIGHT_SEARCH))

    # 单班航班动态：状态词 / 航班号，转机结构本身不构成单班查询。
    is_transfer = has_transfer
    if not is_transfer and re.search(r"(?:航班动态|航班状态|准点|正点率|延误|取消|落地|起飞|到哪|登机口|航站楼|航班号)", q):
        hits.append((90, CAP_FLIGHT_STATUS))
    fnum = _extract_flight_no(q)
    if fnum and not is_transfer:
        hits.append((92, CAP_FLIGHT_STATUS))

    # 4) 机场周边
    if re.search(r"(?:附近|周边|周围|旁边|机场外|出机场)", q) and (
        re.search(r"(?:酒店|餐厅|吃饭|餐饮|美食|好吃的|小吃|吃点|饭|店|停车|住宿|过夜|便利店|超市|药店|医院|银行|ATM|购物|购物中心|商场|商圈|逛街|免税|咖啡|茶馆|酒吧|景点|公园)", q)
        or (
            re.search(r"(?:有没有|哪有|哪里|哪家|找家|找个)", q)
            and re.search(r"(?:店|吃|饭|餐|小吃|面|粉)", q)
        )
    ):
        hits.append((80, CAP_AIRPORT_NEARBY))

    airport_static_match = bool(re.search(r"(?:值机|安检|登机|行李|航站楼|候机|柜台|几号门|几号口|休息区|母婴室|洗手间|厕所|饮水机|插座|充电|贵宾|休息室|机场.{0,4}(?:距离|怎么走|怎么去|到市区))", q))
    # A→B 两点路径已由 cap_poi_route 接管时，不再判机场静态：
    # 「双流机场怎么去天府机场」里的「机场怎么去」是路径，不是机场指引。
    if airport_static_match and not poi_route:
        hits.append((75, CAP_AIRPORT_STATIC))
    # 泛称机场 + 业务名词：没点名哪个机场也是业务问（「机场停车一天多少钱」
    # 「机场轮椅服务怎么申请」），缺 airport_code 时由分诊固定追问「哪个机场」。
    # 必须两个条件同时满足：「商场停车多少钱」没有机场线索，不算。
    elif _AIRPORT_CUE_RE.search(q) and _GENERIC_AIRPORT_SERVICE_RE.search(q):
        hits.append((75, CAP_AIRPORT_STATIC))
    # 中转规则仍由 airport_static 检索；+1 是条件附加分，普通静态问题仍为 75。
    transfer_policy_match = has_transfer and bool(
        re.search(r"(?:行李|签证|流程|安检|怎么|政策|要.{0,3}吗|需要|是否)", q)
    )
    if transfer_policy_match:
        hits.append((76, CAP_AIRPORT_STATIC))
    # 16日测试问题：安检/携带规定属全国统一政策 → 机场静态能力（缺机场码时走 GEN）。
    if _is_security_policy_query(q):
        hits.append((77, CAP_AIRPORT_STATIC))
    # 16日测试问题：机场名片事实（三字码/几座机场/两场对比）→ 机场静态能力，
    # 由 airport_facts 用机场库硬事实作答，不交给闲聊。
    if _is_airport_fact_query(q):
        hits.append((78, CAP_AIRPORT_STATIC))

    # 6) 行程规划（两点路径已由 cap_poi_route 接管时不再重复判 guide）
    if not poi_route and (
        _GUIDE_RULE_RE.search(q)
        or (_PLAN_ARRANGE_RE.search(q) and _PLAN_CONTEXT_RE.search(q))
    ):
        hits.append((70, CAP_TRAVEL_GUIDE))

    # 7) 景点推荐：强线索直接命中；弱线索（推荐/值得吗/怎么样）需旅行上下文。
    if _SPOT_STRONG_RE.search(q) or (
        _SPOT_WEAK_RE.search(q) and _has_spot_context(q, slots, history)
    ):
        hits.append((65, CAP_TRAVEL_SPOTS))
    # 7b) 住宿咨询：不必带城市（沿用 STM 槽位），但纯「酒店」名词句不硬判。
    if _LODGING_RE.search(q) and (
        _SPOT_WEAK_RE.search(q)
        or re.search(r"(?:有没有|有什么|哪里|哪家|怎么选|选哪|方便|预算|便宜|安静|位置)", q)
        or match_known_place(q)
    ):
        hits.append((64, CAP_TRAVEL_SPOTS))

    # 8) 日期时间：强日期词直接命中；弱日期词（今天/明天）需去掉日期与客套词后
    #    几乎没有剩余内容（「今天几号」算，「今天心情不太好」不算）。
    from app.graph.datetime_cap import is_datetime_query

    if is_datetime_query(q) and not re.search(r"航班|机票|飞.{0,6}(?:到|前往|去)", q):
        hits.append((60, CAP_DATETIME))

    # 9) 天气
    if re.search(r"(?:天气|气温|温度|下雨|下雪|带伞|穿什么|冷不冷|热不热|几度|预报|气象)", q):
        # 陈述句（「今天天气不错，随便聊聊」）不是查天气：除非带问句信号。
        from app.intent_guards import is_weather_statement

        if not is_weather_statement(q):
            hits.append((55, CAP_WEATHER))

    # 10) 闲聊/身份
    if re.search(r"(?:你|您|途途).{0,6}(?:是谁|叫什么|干嘛|做什么|干什么|干啥|自己|是.*助手|是机器人吗)|(?:介绍一下)?(?:你|您)自己|自我介绍|有什么功能|你会什么", q):
        hits.append((50, CAP_CHAT))
    # 10b) 夸奖/感谢/确认类短句：本身就是闲聊，给 chat 一个落点，
    #      避免 route=travel 但零能力时落到固定澄清模板。
    if _PRAISE_CUE_RE.search(q) and not (
        _SPOT_CONTEXT_RE.search(q) or _GUIDE_RULE_RE.search(q) or _AIRPORT_CUE_RE.search(q)
    ):
        hits.append((45, CAP_CHAT))

    # 航班号 → 单班动态；中转结构排除，避免把双航班问题误发单班查询
    fnum = _extract_flight_no(q)
    if fnum and not is_transfer:
        hits.append((92, CAP_FLIGHT_STATUS))

    # 增量修正：句中无航班号但上下文有焦点航班 → cap_flight_focus
    if not fnum and _detect_flight_focus(q, slots, history):
        hits.append((93, CAP_FLIGHT_FOCUS))

    # 机场周边必须有空间外部限定词，避免「可以过夜吗」误判；
    # 且必须有机场线索，否则「市区某地附近找店」不该走机场 POI。
    if CAP_AIRPORT_NEARBY in [h[1] for h in hits]:
        if not _has_outside_cue(q) or not _AIRPORT_CUE_RE.search(q):
            hits = [h for h in hits if h[1] != CAP_AIRPORT_NEARBY]
            # 城区附近的找店问题 → 路径 agent 的高德周边（不臆测店名）。
            if _CITY_NEARBY_CUE_RE.search(q) and _NEARBY_CATEGORY_RE.search(q):
                hits.append((66, CAP_POI_NEARBY))

    # 互斥：含航班/机票/航线时，cap_datetime 让步
    if re.search(r"航班|机票|飞.{0,6}(?:到|前往|去)", q):
        hits = [h for h in hits if h[1] != CAP_DATETIME]

    # 互斥：「附近找店」由路径 agent 的高德周边负责，不再拆一个缺城市的咨询子任务。
    if CAP_POI_NEARBY in [h[1] for h in hits]:
        hits = [h for h in hits if h[1] != CAP_TRAVEL_SPOTS]

    # 互斥：问天气时日期只是定语（「明天上海天气」），由 weather 回答
    if _WEATHER_CUE_RE.search(q):
        hits = [h for h in hits if h[1] != CAP_DATETIME]

    # 玩笑/情绪闲聊的负向排除：无旅行语境时，裸词（好玩/安排/推荐…）不该
    # 把「哈哈这个笑话太好玩了」这类话拉进 travel 追问城市。
    if _is_casual_chitchat(q, slots):
        hits = [h for h in hits if h[1] not in _TRAVEL_CAP_FAMILY]

    # 非旅行推荐对象（书/电影/歌/游戏…）：领域由对象决定。
    # 句中没有任何旅行名词时，不因城市槽/旧 travel 帧/历史攻略而判成景点咨询。
    if non_travel_reco_object(q):
        hits = [h for h in hits if h[1] not in _TRAVEL_CAP_FAMILY]

    best: dict[str, int] = {}
    for w, cid in hits:
        if cid not in best or w > best[cid]:
            best[cid] = w
    return best


def match_capabilities(
    query: str,
    *,
    slots: dict[str, Any] | None = None,
    history: list[dict[str, str]] | None = None,
) -> list[str]:
    """按优先级返回命中的 cap_id 列表（高 → 低，同分按 cap_id 字典序）。"""
    scores = capability_scores(query, slots=slots, history=history)
    ordered = sorted(scores.items(), key=lambda kv: (-kv[1], kv[0]))
    return [cid for cid, _ in ordered]


# 子句切分：标点与次要诉求连接词。切分只在每个片段仍像完整问句时生效，
# 否则（「从A到B」「1 日游」这类被标点/连接词打断的结构）退回整句匹配。
_CLAUSE_SPLIT_RE = re.compile(r"[，,。；;！!？?、\n]+|(?:顺便|另外|还有|同时|然后再|再帮我|顺带|一并)")
# 片段太短或没有实质词时，整句匹配更可靠（如「杭州，3 天怎么玩」）。
_CLAUSE_MIN_LEN = 4


def _clauses(q: str) -> list[str]:
    parts = [p.strip() for p in _CLAUSE_SPLIT_RE.split(q) if p and p.strip()]
    return [p for p in parts if len(p) >= _CLAUSE_MIN_LEN]


def match_capabilities_by_clause(
    query: str,
    *,
    slots: dict[str, Any] | None = None,
    history: list[dict[str, str]] | None = None,
) -> list[str]:
    """逐子句匹配能力，再与整句匹配结果合并（分数取最大值）。

    - 子句各自打分：一段问「景点」、一段问「路径」时两者都保留，不再被整句最长正则吞掉；
    - 整句结果始终并入：结构判定（「A 到 B」、航班号、「A 飞 B」）只在整句上可靠；
    - 排序仍按分数（同分按字典序），与 `match_capabilities` 一致。
    """
    q = str(query or "").strip()
    if not q:
        return []
    merged = dict(capability_scores(q, slots=slots, history=history))
    parts = _clauses(q)
    if len(parts) >= 2:
        for part in parts:
            for cid, score in capability_scores(part, slots=None, history=history).items():
                if score > merged.get(cid, 0):
                    merged[cid] = score
    ordered = sorted(merged.items(), key=lambda kv: (-kv[1], kv[0]))
    return [cid for cid, _ in ordered]


def primary_capability(
    query: str,
    *,
    slots: dict[str, Any] | None = None,
    history: list[dict[str, str]] | None = None,
) -> str:
    """返回本轮主 cap_id；无命中 → cap_clarify。"""
    caps = match_capabilities(query, slots=slots, history=history)
    if not caps:
        return CAP_CLARIFY
    # cap_clarify 永不作为主 cap（它只是兜底）
    for c in caps:
        if c != CAP_CLARIFY:
            return c
    return CAP_CLARIFY


def is_multi_task(query: str, *, slots=None, history=None) -> bool:
    """是否一句话包含 ≥2 个不同 cap（需拆解）。"""
    caps = match_capabilities(query, slots=slots, history=history)
    distinct = [c for c in caps if c != CAP_CLARIFY]
    return len(distinct) >= 2
