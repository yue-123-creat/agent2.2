"""航班检索（按航线 + 日期列航班）—— T2 实时档位。

与 `flight_dynamic`（查**单班**航班状态）的区别：
  - flight_dynamic：按**航班号**查 → `variflight_search_flights_by_number`
  - flight_search：按**航线 + 日期**列出当日航班 → `variflight_search_flights_by_dep_arr`

飞常准的 `by_dep_arr` **不支持时间窗过滤**（只接 date/limit/offset/detail），
所以「下午 2-4 点」这类条件由本模块在拿到全天结果后**本地过滤**。

过滤维度默认「起飞时间」；只有当用户**明确**说「到达/落地时间」时才切到到达。
过滤后为空 → 主动提示用户可以改按到达时间筛。

正文为**确定性生成**，不经模型改写（与其它航空 Agent 一致）。
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from app.aviation.airport_lookup import resolve_place
from app.clock import now as clock_now
from app.tools.broker import default_broker

logger = logging.getLogger(__name__)


# --- 意图识别 -------------------------------------------------------------

# 「把航班拉出来」「有哪些航班」「航班列表」「几点到几点的航班」等
# 注意语序不定：「航班拉出来」「把航班拉出来」「航班有哪些」都可能出现。
_FLIGHT_LIST_RE = re.compile(
    r"(?:"
    r"拉出.{0,4}航班|拉.{0,4}航班|列出.{0,4}航班|航班.{0,4}拉出|"
    r"航班.{0,4}拉一?拉?|把.{0,2}航班.{0,3}(?:拉|列|调|整)|"
    r"有哪些航班|有什么航班|航班有哪些|航班列表|航班清单|航班表|"
    r"哪些航班|几点到几点的航班|几点到几点.{0,4}航班|"
    r"查航班|查一下航班|看一下航班|找航班|找一下航班|"
    r"航班.{0,8}(?:安排|计划|时刻|选项|有哪些|有没有|有吗|是什么)|"
    r"(?:到达|抵达|落地).{0,8}的航班|"
    r"(?:几点|什么时候).{0,8}的航班|"
    r"飞哪几班|有哪几班|几班飞机|哪几个航班|"
    r"(?:有没有|有吗|有哪些).{0,4}航班|航班.{0,4}(?:有没有|有吗)"
    r")"
    # 「时间窗 + 航班」也算列航班诉求（如「下午2点到4点的航班」）
    r"|"
    r"\d{1,2}\s*[:：]\s*\d{2}\s*(?:到|至|-|~)\s*\d{1,2}\s*[:：]\s*\d{2}.{0,6}航班"
    r"|\d{1,2}\s*[点時时]\s*(?:到|至|-|~)\s*\d{1,2}\s*[点時时].{0,6}航班"
)

# 「航班」类名词 —— 表达的是同一个诉求
#
# 「机票」必须算进来：用户说「查一下明天从成都双流飞三亚的机票，明天下午
# 一点到两点」，字面没有「航班」，但要的是**按航线列航班**。
# 之前按字面「航班」判定 → 穿透到旅游支线，答成「建议您通过航空公司
# 官网或票务平台查询」（没有任何真实数据）。
_FLIGHT_NOUN_RE = re.compile(r"航班|机票")

# 「航班动态」类词 —— 出现这些说明是查**单班状态**，不是列航班
_FLIGHT_DYNAMIC_WORD_RE = re.compile(
    r"(?:"
    r"航班动态|航班状态|准点|正点率|延误|提前取消|取消了|取消没|"
    r"落地了吗|起飞了吗|到哪了|登机口变更|改登机口|登机口是|几点落地|"
    r"航班号"
    r")"
)

# 「到达/落地时间」—— 用户明确要求按到达时间筛选时才切维度。
# 注意：光有「到达」不够（「到达成都的航班」是问航线，不是问筛选维度），
# 必须同时有**时间语境**（时间窗 / 按…筛 / …时间）。
_ARRIVAL_WORD_RE = re.compile(r"(?:到达|抵达|落地)")
_ARRIVAL_FILTER_HINT_RE = re.compile(
    r"(?:按.{0,4}(?:到达|抵达|落地)|(?:到达|抵达|落地).{0,6}时间|筛)"
)

# 单个时刻：「下午2点」「14:30」
_SINGLE_TIME_RE = re.compile(
    r"(?:凌晨|早上|上午|中午|下午|傍晚|晚上|夜里|深夜)?\s*"
    r"(\d{1,2}|两|一|二|三|四|五|六|七|八|九|十)\s*"
    r"(?:[:：]\s*(\d{2}))?\s*[点時时]"
)

# 任意时间表达（单个时刻也算）：「下午2点」「14:30」「晚上8点」「两点」
_TIME_ANY_RE = re.compile(
    r"(?:凌晨|早上|上午|中午|下午|傍晚|晚上|夜里|深夜)?\s*"
    r"(?:\d{1,2}|两|一|二|三|四|五|六|七|八|九|十)\s*(?:[:：]\s*\d{2}|[点時时])"
)

# 中文数字 → 阿拉伯数字（时间解析用）
_CN_NUM = {"一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9, "十": 10, "十一": 11, "十二": 12}


def _cn_to_int(s: str) -> int:
    """中文数字转 int；失败返回 -1。"""
    t = str(s or "").strip()
    if not t:
        return -1
    if t.isdigit():
        return int(t)
    return _CN_NUM.get(t, -1)

# 时间窗：「下午2:00-4:00」「14:00到16:00」「晚上8点左右」
_TIME_WINDOW_RE = re.compile(
    r"(?:"
    r"(?:凌晨|早上|上午|中午|下午|傍晚|晚上|夜里|深夜)?\s*"
    r"\d{1,2}\s*[:：]\s*\d{2}"
    r"\s*(?:到|至|-|~|—|–)\s*"
    r"(?:凌晨|早上|上午|中午|下午|傍晚|晚上|夜里|深夜)?\s*"
    r"\d{1,2}\s*[:：]\s*\d{2}"
    r")"
)

# 「下午2点到4点」这种不带冒号的写法
_TIME_WINDOW_LOOSE_RE = re.compile(
    r"(?:凌晨|早上|上午|中午|下午|傍晚|晚上|夜里|深夜)?\s*"
    r"(\d{1,2}|两|一|二|三|四|五|六|七|八|九|十)\s*[点時时]\s*"
    r"(?:到|至|-|~|—|–)\s*"
    r"(?:凌晨|早上|上午|中午|下午|傍晚|晚上|夜里|深夜)?\s*"
    r"(\d{1,2}|两|一|二|三|四|五|六|七|八|九|十)\s*[点時时]"
)

_PERIOD_RE = re.compile(r"(凌晨|早上|上午|中午|下午|傍晚|晚上|夜里|深夜)")

# 中文时段 → 小时偏移（相对 00:00）
_PERIOD_HOURS = {
    "凌晨": 0,
    "早上": 6,
    "上午": 9,
    "中午": 12,
    "下午": 13,
    "傍晚": 18,
    "晚上": 19,
    "夜里": 22,
    "深夜": 23,
}


def detect_flight_search_intent(query: str) -> bool:
    """是否「按航线列航班」的检索意图（区别于查单班航班状态）。

    排除项：出现「航班动态/准点/延误/登机口」等状态词时，
    那属于 flight_dynamic（查单班状态），不归本模块。
    """
    q = str(query or "")
    if _FLIGHT_DYNAMIC_WORD_RE.search(q):
        return False
    # 「上海飞北京大概要多久」：说了坐飞机又问时长 → 用航班数据回答。
    from app.graph.capabilities import is_flight_duration_query

    if is_flight_duration_query(q):
        return True
    if _FLIGHT_LIST_RE.search(q):
        return True
    # 「A 到 B 的航班」「从 A 飞 B 的航班」→ 航线 + 航班词 = 列航班诉求
    #
    # ⚠️ 航班词要包含「机票」：用户说「查一下明天从成都双流飞三亚的机票」
    # 说的是同一个诉求，但字面没有「航班」，之前会穿透到机场静态知识 /
    # 旅游支线，答成「建议您通过航空公司官网或票务平台查询」（幻觉式推诿）。
    if _FLIGHT_NOUN_RE.search(q) and _ROUTE_IN_TEXT_RE.search(q):
        return True
    # 航班检索的续问：「那改从广州飞回来呢」「回程的航班呢」→ 沿用上一轮航线
    if _REVERSE_ROUTE_RE.search(q) and (
        "航班" in q or "机票" in q or "几点" in q or "有哪些" in q
    ):
        return True
    return False


def has_known_route(slots: dict[str, Any] | None) -> bool:
    """上下文里是否已有可用的航线（上一轮航班检索 / 行程槽位）。"""
    s = slots or {}
    if isinstance(s.get("flight_search_route"), dict) and s["flight_search_route"]:
        return True
    if s.get("dep") and s.get("arr"):
        return True
    legs = s.get("trip_legs")
    if isinstance(legs, list) and legs and isinstance(legs[0], dict):
        if legs[0].get("from") and legs[0].get("to"):
            return True
    return bool(s.get("origin") and s.get("destination"))


def is_flight_search_followup(query: str, slots: dict[str, Any] | None = None) -> bool:
    """本轮是否**航班检索的续问**（上一轮已经在查航班）。

    典型：「那改从成都飞回来呢」—— 句子里没有「航班」二字，
    但上一轮在查航班 → 继续查，不该掉到通用航空/旅游分支。
    """
    s = slots or {}
    if not s.get("flight_search_route"):
        return False
    q = str(query or "").strip()
    if not q:
        return False
    if detect_flight_search_intent(q):
        return True
    # 反向航线（「飞回来 / 回程 / 反过来」）→ 沿用上一轮航线
    if _REVERSE_ROUTE_RE.search(q):
        return True
    return False


def wants_arrival_filter(query: str) -> bool:
    """用户是否**明确**要求按到达时间筛选。

    判据：有「到达/抵达/落地」+ 时间语境。
    「到达成都的航班」不算（那是问航线）；「按到达时间筛」「要下午2点到达的」算。
    """
    q = str(query or "")
    if not _ARRIVAL_WORD_RE.search(q):
        return False
    # 有时间表达 + 到达词 → 明确是筛选维度（如「下午2点到达的航班」）
    if _TIME_ANY_RE.search(q):
        return True
    if not _ARRIVAL_FILTER_HINT_RE.search(q):
        return False
    # 「按到达时间筛」「落地时间」等显式说法
    return bool(re.search(r"(?:按|用).{0,4}(?:到达|抵达|落地)", q))


# --- 城市码映射 -----------------------------------------------------------

# 常用城市 IATA 三字码（飞常准城市码口径，含该城市所有机场）。
# 只覆盖高频航线；取不到 → 走机场码或追问。
CITY_CODES: dict[str, str] = {
    "北京": "BJS",
    "上海": "SHA",
    "广州": "CAN",
    "深圳": "SZX",
    "成都": "CTU",
    "杭州": "HGH",
    "南京": "NKG",
    "武汉": "WUH",
    "西安": "SIA",
    "重庆": "CKG",
    "天津": "TSN",
    "苏州": "SZV",
    "郑州": "CGO",
    "长沙": "CSX",
    "青岛": "TAO",
    "沈阳": "SHE",
    "大连": "DLC",
    "哈尔滨": "HRB",
    "济南": "TNA",
    "厦门": "XMN",
    "福州": "FOC",
    "昆明": "KMG",
    "贵阳": "KWE",
    "南宁": "NNG",
    "兰州": "LHW",
    "乌鲁木齐": "URC",
    "拉萨": "LXA",
    "银川": "INC",
    "西宁": "XNN",
    "呼和浩特": "HET",
    "太原": "TYN",
    "石家庄": "SJW",
    "合肥": "HFE",
    "南昌": "KHN",
    "珠海": "ZUH",
    "宁波": "NGB",
    "温州": "WNZ",
    "无锡": "WUX",
    "泉州": "JJN",
    "三亚": "SYX",
    "海口": "HAK",
    "桂林": "KWL",
    "洛阳": "LYA",
    "丽江": "LJG",
    "西双版纳": "JHG",
    "张家界": "DYG",
    "敦煌": "DNH",
    "大同": "DAT",
    "延吉": "YNJ",
    "衢州": "JUZ",
    "连云港": "LYG",
    "盐城": "YKH",
    "遵义": "ZYI",
    "柳州": "LZH",
    "宜昌": "YIH",
    "襄阳": "XFN",
    "南阳": "NNY",
    "常德": "CGD",
    "怀化": "HJJ",
    "喀什": "KHG",
    "库尔勒": "KRL",
    "伊宁": "YIN",
    "阿克苏": "AKU",
    "塔城": "TCG",
    "那拉提": "NRT",
    "且末": "IQM",
    "和田": "HTN",
    "哈密": "HMI",
    "格尔木": "GOQ",
    "武宁": "WUA",
    "九江": "JIU",
    "赣州": "KOW",
    "井冈山": "JGS",
    "临沂": "LYI",
    "济宁": "JNG",
    "东营": "DOY",
    "威海": "WEH",
    "烟台": "YNT",
    "潍坊": "WEF",
    "衡阳": "HNZ",
    "怀化": "HJJ",
    "信阳": "XAI",
    "南阳": "NNY",
}

# 机场名 → IATA 三字码（用户点名具体机场时用；城市名仍走城市码）
AIRPORT_CODES: dict[str, str] = {
    "浦东": "PVG",
    "虹桥": "SHA",
    "首都": "PEK",
    "大兴": "PKX",
    "天府": "TFU",
    "双流": "CTU",
    "白云": "CAN",
    "宝安": "SZX",
    "萧山": "HGH",
    "禄口": "NKG",
    "天河": "CAN",
    "大兴国际机场": "PKX",
    "浦东国际机场": "PVG",
    "虹桥国际机场": "SHA",
}

# 城市别名 → 标准名
_CITY_ALIASES: dict[str, str] = {
    "沪": "上海",
    "申": "上海",
    "京": "北京",
    "羊城": "广州",
    "穗": "广州",
    "鹏城": "深圳",
    "蓉": "成都",
    "锦": "成都",
    "杭": "杭州",
    "宁": "南京",
    "汉": "武汉",
    "长安": "西安",
    "渝": "重庆",
    "津": "天津",
    "锡": "无锡",
    "邕": "南宁",
    "榕": "福州",
    "厦": "厦门",
    "春": "昆明",
    "筑": "贵阳",
    "邕城": "南宁",
    "榕城": "福州",
    "鹏": "深圳",
    "洛": "洛阳",
    "丽江古城": "丽江",
    "西双版纳": "西双版纳",
    "版纳": "西双版纳",
}


def resolve_airport_code(place: str) -> str:
    """中文机场名 → IATA 三字码；取不到返回空串。

    优先查 airport_kb / city_kb（286 机场 + 274 城市，覆盖全部民用机场）。
    查库失败/未命中 → 回退到内置的常用机场小字典。
    """
    raw = str(place or "").strip()
    if not raw:
        return ""
    hit = resolve_place(raw)
    if hit.ok and hit.kind == "airport":
        return hit.code
    # 查库未命中 → 内置字典兜底
    if raw in AIRPORT_CODES:
        return AIRPORT_CODES[raw]
    for name, code in AIRPORT_CODES.items():
        if raw.startswith(name) or name in raw:
            return code
    return ""


def resolve_city_code(place: str) -> str:
    """中文地名 → 城市 IATA 三字码；取不到返回空串。

    优先查 city_kb（274 城市）；查库失败/未命中 → 回退到内置小字典。
    """
    raw = str(place or "").strip()
    if not raw:
        return ""
    hit = resolve_place(raw)
    if hit.ok:
        # 单机场城市返回的是机场码（走 dep/arr），这里仍按「城市码」语义给出
        return hit.code
    # 查库未命中 → 内置字典兜底
    up = raw.upper()
    if len(up) == 3 and up.isalpha() and up in set(CITY_CODES.values()):
        return up
    if raw in CITY_CODES:
        return CITY_CODES[raw]
    alias = _CITY_ALIASES.get(raw)
    if alias and alias in CITY_CODES:
        return CITY_CODES[alias]
    # 「上海市」「成都天府」等后缀 → 前缀匹配
    for name, code in CITY_CODES.items():
        if raw.startswith(name) or name in raw:
            return code
    return ""


# --- 时间窗解析 -----------------------------------------------------------


@dataclass
class TimeWindow:
    """一个时间窗（小时区间，闭区间）。"""

    start_hour: int
    start_minute: int = 0
    end_hour: int = 0
    end_minute: int = 0
    raw: str = ""

    def contains(self, dt: datetime | None) -> bool:
        if dt is None:
            return False
        minutes = dt.hour * 60 + dt.minute
        lo = self.start_hour * 60 + self.start_minute
        hi = self.end_hour * 60 + self.end_minute
        if lo <= hi:
            return lo <= minutes <= hi
        # 跨零点（如 23:00-01:00）
        return minutes >= lo or minutes <= hi

    def describe(self) -> str:
        return f"{self.start_hour:02d}:{self.start_minute:02d}-{self.end_hour:02d}:{self.end_minute:02d}"


def _period_base(text: str, hour: int) -> int:
    """把「下午2点」的 2 点还原成 14 点。"""
    m = _PERIOD_RE.search(text or "")
    if not m:
        return hour
    period = m.group(1)
    base = _PERIOD_HOURS.get(period, 0)
    if period in {"下午", "傍晚", "晚上", "夜里"} and hour < 12:
        return base + (hour - base) + (12 if hour < base else 0)
    if period in {"凌晨", "深夜"} and hour == 12:
        return 0
    return hour


def parse_time_window(query: str) -> TimeWindow | None:
    """从问句解析时间窗；解析不出返回 None。"""
    q = str(query or "")

    m = _TIME_WINDOW_RE.search(q)
    if m:
        raw = m.group(0)
        times = re.findall(r"(\d{1,2})\s*[:：]\s*(\d{2})", raw)
        if len(times) >= 2:
            (h1, m1), (h2, m2) = times[0], times[1]
            sh = _period_base(raw, int(h1))
            eh = _period_base(raw, int(h2))
            if sh > eh:
                eh += 24
            return TimeWindow(sh, int(m1), eh, int(m2), raw=raw)

    m = _TIME_WINDOW_LOOSE_RE.search(q)
    if m:
        raw = m.group(0)
        h1 = _cn_to_int(m.group(1))
        h2 = _cn_to_int(m.group(2))
        if h1 >= 0 and h2 >= 0:
            sh = _period_base(raw, h1)
            eh = _period_base(raw, h2)
            if sh > eh:
                eh += 24
            return TimeWindow(sh, 0, eh, 0, raw=raw)

    # 单个时刻（「下午2点」）→ 视作该小时的时间窗（14:00-14:59）
    m = _SINGLE_TIME_RE.search(q)
    if m:
        raw = m.group(0)
        h = _cn_to_int(m.group(1))
        if h >= 0:
            sh = _period_base(raw, h)
            return TimeWindow(sh, 0, sh, 59, raw=raw)

    return None


# --- 日期解析 -------------------------------------------------------------


def resolve_flight_date(query: str, *, today: str = "") -> str:
    """从问句解析日期；取不到用 today（再取不到用应用时区的当天）。"""
    q = str(query or "")

    m = re.search(r"(\d{4})-(\d{1,2})-(\d{1,2})", q)
    if m:
        try:
            return datetime(int(m.group(1)), int(m.group(2)), int(m.group(3))).strftime(
                "%Y-%m-%d"
            )
        except ValueError:
            pass

    # 基准日：显式 today > 应用时区当天（统一时钟，避免凌晨答成昨天）
    from app.clock import parse_date, today as clock_today

    base_dt = parse_date(today) or clock_today()

    if "后天" in q:
        return (base_dt + timedelta(days=2)).strftime("%Y-%m-%d")
    if "明天" in q or "明日" in q:
        return (base_dt + timedelta(days=1)).strftime("%Y-%m-%d")
    if "今天" in q or "今日" in q:
        return base_dt.strftime("%Y-%m-%d")

    m = re.search(r"(\d{1,2})\s*月\s*(\d{1,2})\s*日", q)
    if m:
        try:
            cand = base_dt.replace(
                year=base_dt.year, month=int(m.group(1)), day=int(m.group(2))
            )
            return cand.strftime("%Y-%m-%d")
        except ValueError:
            pass

    # 「25号左右」这类裸日期：与分诊归一同一实现（单一来源）。
    from app.clock import resolve_month_day

    d = resolve_month_day(q, base_dt)
    if d is not None:
        return d.strftime("%Y-%m-%d")

    return base_dt.strftime("%Y-%m-%d")


def has_explicit_date(query: str) -> bool:
    """问句里是否带了**明确**的日期表达（用于多轮续问时沿用上一轮日期）。"""
    q = str(query or "")
    if re.search(r"\d{4}-\d{1,2}-\d{1,2}", q):
        return True
    if re.search(r"(\d{1,2})\s*月\s*(\d{1,2})\s*日", q):
        return True
    from app.clock import _BARE_DAY_RE

    if _BARE_DAY_RE.search(q):
        return True
    return bool(re.search(r"今天|今日|明天|明日|后天|昨天", q))


# --- 航线解析 -------------------------------------------------------------


@dataclass
class RouteSpec:
    """航线：出发地 / 到达地。

    两侧各有三种取值方式（**同侧不可混用**，见 `tool_args`）：
      - `*_city`    单个：城市码（`depcity`/`arrcity`）
      - `*_airport` 单个：机场码（`dep`/`arr`）
      - `*_airports` 多个：多机场城市 → **逐机场查后合并**
    """

    dep_city: str = ""
    dep_airport: str = ""
    dep_airports: list[str] = field(default_factory=list)
    arr_city: str = ""
    arr_airport: str = ""
    arr_airports: list[str] = field(default_factory=list)
    dep_label: str = ""
    arr_label: str = ""

    @property
    def ok(self) -> bool:
        return bool(
            (self.dep_city or self.dep_airport or self.dep_airports)
            and (self.arr_city or self.arr_airport or self.arr_airports)
        )

    @property
    def dep_multi(self) -> bool:
        return bool(self.dep_airports)

    @property
    def arr_multi(self) -> bool:
        return bool(self.arr_airports)

    def tool_args(self, date: str) -> dict[str, Any]:
        """转成飞常准 `by_dep_arr` 的入参（单值航线）。

        注意：同侧**不可**同时给城市码与机场码（远端会报 error_code=3）。
        """
        args: dict[str, Any] = {"date": date}
        if self.dep_airport:
            args["dep"] = self.dep_airport
        elif self.dep_city:
            args["depcity"] = self.dep_city
        if self.arr_airport:
            args["arr"] = self.arr_airport
        elif self.arr_city:
            args["arrcity"] = self.arr_city
        return args

    def tool_args_list(self, date: str) -> list[dict[str, Any]]:
        """转成**一组**入参：多机场城市要逐机场查后合并。

        - 两侧都是单值 → 1 次调用（同 `tool_args`）
        - 一侧多机场 → 该侧逐个机场码，另一侧固定 → N 次调用
        - 两侧都多机场 → 笛卡尔积
        """
        if not self.dep_multi and not self.arr_multi:
            return [self.tool_args(date)]

        dep_choices = self.dep_airports if self.dep_multi else [self.dep_airport or self.dep_city]
        arr_choices = self.arr_airports if self.arr_multi else [self.arr_airport or self.arr_city]

        out: list[dict[str, Any]] = []
        for d in dep_choices:
            for a in arr_choices:
                args: dict[str, Any] = {"date": date}
                # 多机场一侧永远用机场码（dep/arr）；单值一侧按自身维度
                if self.dep_multi:
                    args["dep"] = d
                elif self.dep_airport:
                    args["dep"] = self.dep_airport
                else:
                    args["depcity"] = self.dep_city
                if self.arr_multi:
                    args["arr"] = a
                elif self.arr_airport:
                    args["arr"] = self.arr_airport
                else:
                    args["arrcity"] = self.arr_city
                out.append(args)
        return out


_ROUTE_RE = re.compile(
    r"(?:从|由)?\s*([\u4e00-\u9fa5A-Za-z]{2,12}?)\s*"
    r"(?:飞|到|前往|飞往|去|->|→)\s*"
    r"([\u4e00-\u9fa5A-Za-z]{2,12}?)"
    r"(?=的|有|吗|这|那|，|。|？|\?|$|\s)"
)

# 「航班」前面出现「A 到 B / 从 A 飞 B」→ 航线检索
#
# ⚠️ 后置断言要允许**日期/时间词**跟在航线后面：
#   「北京大兴机场飞上海浦东机场**明天**上午九点到10点内有航班吗」
#   ↑ 航线是「北京大兴机场→上海浦东机场」，后面紧跟「明天」，
#     原来的断言（只认 的/有/吗/，/。/？/$）不匹配 → 整条判定漏掉。
#
# 所以补上：今/明/后/昨/前 + 天/早/晚/上午/下午/凌晨/中午，
# 以及常见的「有没有/有吗/的」等助词。
_ROUTE_IN_TEXT_RE = re.compile(
    r"(?:从|由)?\s*[\u4e00-\u9fa5A-Za-z]{2,12}?\s*"
    r"(?:飞|到|前往|飞往|去|->|→)\s*"
    r"[\u4e00-\u9fa5A-Za-z]{2,12}?"
    r"(?=的|有|吗|这|那|，|。|？|\?|$|\s|"
    r"今|明|后|昨|前|大前|早|晚|上|下|凌晨|中午|傍晚|深夜|"
    r"周|星期|号|点|时|:|：)"
)

# 「改从X飞回来 / 反过来 / 回程」→ 反向航线
# 注意：**不能**吞掉「从X」里的 X —— X 是反向后的**出发地**。
# 所以只匹配动词部分，「从」留给地名提取。
_REVERSE_ROUTE_RE = re.compile(
    r"(?:飞回来|飞回|返回|反过来|反着|回程|返程|原路返回|原路)"
)

# 地点前缀里常见的非地名成分（要在匹配前剥掉）
_ROUTE_PREFIX_NOISE_RE = re.compile(
    r"^(?:我(?:想|要|需要)?|帮我|请|麻烦|今天|明天|后天|昨天|现在|马上|"
    r"今天|明天|后天|最近|近期|这周|下周|本周)"
)


def _clean_place(raw: str) -> str:
    """剥掉地点前面的时间/礼貌词/介词，留下真正的地名。"""
    s = str(raw or "").strip()
    changed = True
    while changed:
        changed = False
        m = _ROUTE_PREFIX_NOISE_RE.match(s)
        if m and len(s) > m.end():
            s = s[m.end() :]
            changed = True
        # 介词（从/由/自）也是噪声
        if s[:1] in {"从", "由", "自"} and len(s) > 1:
            s = s[1:]
            changed = True
        # 头部的「到/飞/往」等介词
        while s and s[0] in {"到", "飞", "往", "去"} and len(s) > 1:
            s = s[1:]
            changed = True
        # 尾部的「到/飞往」等介词
        while s and s[-1] in {"到", "飞", "去", "往"} and len(s) > 1:
            s = s[:-1]
            changed = True
    return s.strip()


def _spec_from_pair(
    dep_raw: str,
    arr_raw: str,
    dep_label: str = "",
    arr_label: str = "",
) -> RouteSpec:
    """由地名对构造 RouteSpec。

    码的**维度**由 `airport_lookup.resolve_place` 判定（查库）：
      - kind="airport" → 填 dep_airport / arr_airport（走 dep/arr）
        （单机场城市也归到这里：机场码即可代表整个城市）
      - kind="city"    → 填 dep_city / arr_city（走 depcity/arrcity）
        （多机场城市**且城市码已实测有效**，一次覆盖全部机场）
      - kind="group"   → 填 dep_airports / arr_airports（多机场城市但城市码未验证）
        → 逐机场走 dep/arr 查后合并，不依赖任何城市码
    """
    spec = RouteSpec()
    dep_raw = str(dep_raw or "").strip()
    arr_raw = str(arr_raw or "").strip()
    spec.dep_label = dep_label or dep_raw
    spec.arr_label = arr_label or arr_raw

    dep_hit = resolve_place(dep_raw)
    if dep_hit.ok:
        if dep_hit.kind == "airport":
            spec.dep_airport = dep_hit.code
        elif dep_hit.kind == "city":
            spec.dep_city = dep_hit.code
        else:  # group
            spec.dep_airports = list(dep_hit.airport_codes)
    arr_hit = resolve_place(arr_raw)
    if arr_hit.ok:
        if arr_hit.kind == "airport":
            spec.arr_airport = arr_hit.code
        elif arr_hit.kind == "city":
            spec.arr_city = arr_hit.code
        else:  # group
            spec.arr_airports = list(arr_hit.airport_codes)

    # 查库未命中 → 回退内置字典
    if not spec.dep_city and not spec.dep_airport and not spec.dep_airports:
        spec.dep_city = resolve_city_code(dep_raw)
        if not spec.dep_city:
            spec.dep_airport = resolve_airport_code(dep_raw)
    if not spec.arr_city and not spec.arr_airport and not spec.arr_airports:
        spec.arr_city = resolve_city_code(arr_raw)
        if not spec.arr_city:
            spec.arr_airport = resolve_airport_code(arr_raw)

    # 还是取不到 → 三字码当机场码
    if not spec.dep_city and not spec.dep_airport and not spec.dep_airports:
        if len(dep_raw) == 3 and dep_raw.isalpha():
            spec.dep_airport = dep_raw.upper()
            spec.dep_label = spec.dep_airport
    if not spec.arr_city and not spec.arr_airport and not spec.arr_airports:
        if len(arr_raw) == 3 and arr_raw.isalpha():
            spec.arr_airport = arr_raw.upper()
            spec.arr_label = spec.arr_airport
    return spec


def parse_route(query: str, *, slots: dict[str, Any] | None = None) -> RouteSpec:
    """从问句 + slots 解析航线。

    优先级：
      1. 本轮问句「A 到 B」（含反向说法「从A飞回来」）
      2. 上一轮 flight_search_route（多轮续问）
      3. trip_legs
      4. origin / destination

    反向（「飞回来/飞回/返回/回程」）：出发地 = 问句点名的那端，
    到达地 = 上一轮的出发地（飞回来的地方）。
    """
    q = str(query or "")
    s = slots or {}

    prior = s.get("flight_search_route")
    prior_spec = None
    if isinstance(prior, dict):
        prior_spec = _spec_from_pair(
            str(prior.get("dep") or ""),
            str(prior.get("arr") or ""),
            str(prior.get("dep_label") or ""),
            str(prior.get("arr_label") or ""),
        )

    reverse = bool(_REVERSE_ROUTE_RE.search(q))
    # 没有上一轮航班航线时，用行程槽位（trip_legs / origin-destination）当「上一轮航线」，
    # 否则「再从东京飞回来」只有出发端、推不出到达端，会退回正向航线。
    if (prior_spec is None or not prior_spec.ok) and reverse:
        legs = s.get("trip_legs") or []
        if isinstance(legs, list) and legs and isinstance(legs[0], dict):
            prior_spec = _spec_from_pair(
                str(legs[0].get("from") or ""), str(legs[0].get("to") or "")
            )
        if (prior_spec is None or not prior_spec.ok) and s.get("origin") and s.get("destination"):
            prior_spec = _spec_from_pair(
                str(s.get("origin") or ""), str(s.get("destination") or "")
            )
    # 反向词会把「飞回来」误当航线动词 → 匹配前先摘掉
    q_clean = _REVERSE_ROUTE_RE.sub(" ", q)

    # 1) 本轮问句点名航线
    m = _ROUTE_RE.search(q_clean)
    if m:
        dep_raw = _clean_place(m.group(1))
        arr_raw = _clean_place(m.group(2))
        spec = _spec_from_pair(dep_raw, arr_raw)
        if reverse:
            spec = _apply_reverse(spec, prior_spec, q_clean)
        if spec.ok:
            return spec

    # 2) 反向续问：只点了一端（「那改从广州飞回来呢」）
    if reverse and prior_spec is not None and prior_spec.ok:
        # 问句里点名的地名（反向时它是**出发地**）
        named = _named_place(q_clean)
        if named:
            spec = _spec_from_pair(named, "")
            spec = _apply_reverse(spec, prior_spec, q_clean)
            if spec.ok:
                return spec

    # 3) 上一轮航线
    if prior_spec is not None and prior_spec.ok:
        return prior_spec

    # 4) trip_legs
    legs = s.get("trip_legs") or []
    if isinstance(legs, list) and legs:
        leg = legs[0] if isinstance(legs[0], dict) else {}
        dep_raw = str(leg.get("from") or "").strip()
        arr_raw = str(leg.get("to") or "").strip()
        if dep_raw or arr_raw:
            spec = _spec_from_pair(dep_raw, arr_raw)
            if spec.ok:
                return spec

    # 5) origin / destination
    dep_raw = str(s.get("origin") or "").strip()
    arr_raw = str(s.get("destination") or "").strip()
    return _spec_from_pair(dep_raw, arr_raw)


def _apply_reverse(
    spec: RouteSpec,
    prior: RouteSpec | None,
    query: str,
) -> RouteSpec:
    """反向航线：出发地 = 问句点名端；到达地 = 上一轮出发地（飞回来的地方）。"""
    out = RouteSpec()
    # 问句点名的这一端 → 反向时它是**出发地**
    out.dep_city = spec.dep_city
    out.dep_airport = spec.dep_airport
    out.dep_airports = list(spec.dep_airports)
    out.dep_label = spec.dep_label
    if prior is not None and prior.ok:
        out.arr_city = prior.dep_city
        out.arr_airport = prior.dep_airport
        out.arr_airports = list(prior.dep_airports)
        out.arr_label = prior.dep_label
    else:
        # 无上一轮：反向词后面那一端（如「从广州飞回来」→ 广州出发，
        # 到达地未知）→ 先把反向词后的一端当到达地，交给缺槽追问
        out.arr_city = spec.arr_city
        out.arr_airport = spec.arr_airport
        out.arr_airports = list(spec.arr_airports)
        out.arr_label = spec.arr_label
    return out


def _named_place(query: str) -> str:
    """从问句里取出一个明确地名（反向续问补端点用）。"""
    q = str(query or "")
    # 「改从X」/「从X」/「换到X」—— 允许中间有「那/改/换/要/想」等虚词
    for pat in (
        r"(?:那|那么|就|再|又)?\s*(?:改|换|要|想)?\s*从\s*([\u4e00-\u9fa5A-Za-z]{2,12}?)\s*"
        r"(?:飞|出发|走|去|呢|呀|吧|啊|的|$|，|。|？|\?|\s)",
        r"(?:那|那么|就|再|又)?\s*(?:改|换)?\s*([\u4e00-\u9fa5]{2,10})\s*(?:的)?\s*航班",
    ):
        m = re.search(pat, q)
        if m:
            name = _clean_place(m.group(1))
            if name and (resolve_city_code(name) or resolve_airport_code(name)):
                return name
    return ""


# --- 飞常准调用 + 归一化 --------------------------------------------------


@dataclass
class FlightOption:
    """一条候选航班（已归一）。"""

    flight_no: str = ""
    airline: str = ""
    dep_plan: datetime | None = None
    arr_plan: datetime | None = None
    dep_code: str = ""
    arr_code: str = ""
    # 机场**名**（如「上海浦东」「成都双流」）。
    # ⚠️ 之前只取了 dep_code/arr_code（那是**城市码** SHA/CTU），
    # 机场名被丢在 raw 里没提取 —— 用户因此连问两次「到达哪个机场」。
    dep_airport: str = ""
    arr_airport: str = ""
    dep_terminal: str = ""
    arr_terminal: str = ""
    state: str = ""
    ontime_rate: str = ""
    # 舒适度（`flightHappinessIndex`）—— 按需查，可能为空
    comfort: dict[str, Any] = field(default_factory=dict)
    # 票价（`getFlightPriceByCities`）—— 按航班号 join，可能为空
    # 结构见 app/aviation/price.py 的 normalize_price_record
    price: dict[str, Any] = field(default_factory=dict)
    raw: dict[str, Any] = field(default_factory=dict)


def _parse_dt(value: Any) -> datetime | None:
    from app.aviation.transfer_risk import parse_flight_time

    return parse_flight_time(value)


def _records_of(data: Any) -> list[dict[str, Any]]:
    """从飞常准载荷里取出所有航班记录。"""
    if isinstance(data, list):
        return [x for x in data if isinstance(x, dict)]
    if isinstance(data, dict):
        inner = data.get("data")
        if isinstance(inner, list):
            return [x for x in inner if isinstance(x, dict)]
        if isinstance(inner, dict):
            inner = inner.get("data")
            if isinstance(inner, list):
                return [x for x in inner if isinstance(x, dict)]
    return []


def _normalize_option(rec: dict[str, Any]) -> FlightOption:
    def g(*keys: str) -> str:
        for k in keys:
            v = rec.get(k)
            if v not in (None, ""):
                return str(v).strip()
        return ""

    return FlightOption(
        flight_no=g("FlightNo", "flightno"),
        airline=g("FlightCompany", "FlightAirline"),
        dep_plan=_parse_dt(rec.get("FlightDeptimePlanDate")),
        arr_plan=_parse_dt(rec.get("FlightArrtimePlanDate")),
        dep_code=g("FlightDepcode", "FlightDepCode"),
        arr_code=g("FlightArrcode", "FlightArrCode"),
        # 机场名：用户问「到达哪个机场」时要的就是它（不是城市码）
        dep_airport=g("FlightDepAirport", "FlightDepAirportName", "depAirport"),
        arr_airport=g("FlightArrAirport", "FlightArrAirportName", "arrAirport"),
        dep_terminal=g("FlightHTerminal", "flighthterminal"),
        arr_terminal=g("FlightTerminal", "flightterminal"),
        state=g("FlightState"),
        ontime_rate=g("OntimeRate"),
        raw=dict(rec),
    )


def fetch_flights_by_route(
    spec: RouteSpec,
    date: str,
) -> tuple[list[FlightOption], dict[str, Any]]:
    """按航线 + 日期查当日直飞航班。返回 (航班列表, 原始响应)。

    结果按**起飞时间**升序排（远端返回顺序不保证有序）。

    多机场城市（`spec.dep_multi` / `spec.arr_multi`）→ **逐机场查后合并**，
    按 (航班号, 起飞时间, 到达时间) 去重。
    """
    arg_sets = spec.tool_args_list(date)
    merged: list[FlightOption] = []
    seen: set[tuple[str, str, str]] = set()
    last_res: dict[str, Any] = {}
    any_ok = False
    errors: list[str] = []

    for args in arg_sets:
        res = default_broker().call("variflight_search_flights_by_dep_arr", args)
        last_res = res
        if not res.get("ok"):
            errors.append(str(res.get("error") or "lookup_failed"))
            continue
        any_ok = True
        for opt in (_normalize_option(r) for r in _records_of(res.get("data"))):
            if not opt.flight_no:
                continue
            key = (
                opt.flight_no,
                opt.dep_plan.isoformat() if opt.dep_plan else "",
                opt.arr_plan.isoformat() if opt.arr_plan else "",
            )
            if key in seen:
                continue
            seen.add(key)
            merged.append(opt)

    if not any_ok:
        # 全部失败 → 返回**最后一个**错误（调用方按 error 文本区分「暂无数据」）
        err = errors[-1] if errors else "lookup_failed"
        return [], {"ok": False, "error": err, "_arg_sets": arg_sets}

    # 远端返回顺序不保证 → 按起飞时间排序（无时间的排最后）
    merged.sort(key=lambda o: (o.dep_plan is None, o.dep_plan or datetime.max))
    # 证据时间戳：取第一个成功响应里的
    evidence = last_res.get("_evidence") or {}
    out_res = {
        "ok": True,
        "data": [o.raw for o in merged],
        "_evidence": evidence,
        "_calls": len(arg_sets),
    }
    if errors:
        out_res["partial_errors"] = errors
    return merged, out_res


# --- 正文生成 -------------------------------------------------------------


def _fmt_hm(dt: datetime | None) -> str:
    return f"{dt.hour:02d}:{dt.minute:02d}" if dt else "—"


def build_flight_table(
    options: list[FlightOption],
    *,
    date: str,
    dep_label: str,
    arr_label: str,
    updated_at: str = "",
) -> dict[str, Any]:
    """构造**结构化**的航班列表（供前端渲染，不解析正文）。

    与正文的区别：正文是**卡片形态**（窄屏可读），这里是**字段化数据**，
    小程序端可以用 `wx:for` 渲染成真表格、可点列表、横向滚动等。

    每行的字段：
        flight_no      航班号
        dep_time/arr_time   起飞/到达（HH:MM）
        dep_airport/arr_airport  起飞机场/到达机场（**核心差异点**）
        dep_terminal/arr_terminal  航站楼
        price          最低价（数值，不限舱位）
        price_display  价格展示串（¥350）
        total_display  含机建+油费的合计
        cabin          命中最低价的舱位名
        aircraft       机型
        comfort_score  舒适度评分
        state          航班状态
        airline        航司简称
    """
    rows: list[dict[str, Any]] = []
    for o in options:
        price = o.price or {}
        comfort = o.comfort or {}
        row: dict[str, Any] = {
            "flight_no": o.flight_no,
            "dep_time": _fmt_hm(o.dep_plan),
            "arr_time": _fmt_hm(o.arr_plan),
            "dep_airport": o.dep_airport,
            "arr_airport": o.arr_airport,
            "dep_terminal": o.dep_terminal,
            "arr_terminal": o.arr_terminal,
            "state": o.state,
            "airline": o.airline or str(price.get("airline") or ""),
            "aircraft": str(comfort.get("aircraft") or ""),
            "comfort_score": str(comfort.get("score") or ""),
            "price": price.get("price"),
            # 没取到价格 → 「—」（前端直接渲染，不用自己判空）
            "price_display": str(price.get("price_display") or "—") if price else "—",
            "total_display": str(price.get("total_display") or ""),
            "cabin": str(price.get("cabin") or ""),
            "original_display": str(price.get("original_display") or ""),
            # 低价舱售罄（本班折扣率过浅 → 便宜舱位已卖光）
            "sold_out_low_cabin": bool(price.get("sold_out_low_cabin")),
            "discount": price.get("discount"),
        }
        rows.append(row)
    return {
        "date": date,
        "dep_label": dep_label,
        "arr_label": arr_label,
        "count": len(rows),
        "updated_at": updated_at,
        "rows": rows,
    }


def build_flight_search_text(
    options: list[FlightOption],
    *,
    date: str,
    dep_label: str,
    arr_label: str,
    window: TimeWindow | None,
    by_arrival: bool,
    total_count: int,
    updated_at: str = "",
    comfort_note: str = "",
    comfort_queried_count: int = 0,
    price_note: str = "",
    price_joined: int = 0,
) -> str:
    """确定性生成正文（不经模型改写）。

    命中场景：有航班命中时间窗 → 航班卡片列表 + 备注「本次按X时间筛选」。

    **卡片形态**（不是横表）：每班两行 ——

        MU5867  14:15→17:30  上海虹桥 → 成都双流  ¥350
                经济舱 · B737-800 · 舒适度 7.6 · T2 · 东方航空

    为什么用卡片而不是横表
    ----------------------
    1. **列数装不下**：核心信息（航班/起飞/到达/起飞机场/到达机场/价格/
       舒适度）有 7 列，窄屏横排会溢出到需要横向滚动。
    2. **对比性**：卡片把「同一维度」纵向排列（时间一列、价格一列），
       眼睛顺着往下扫就能比较，比横着找更快。
    3. **小程序好渲染**：卡片是「标题 + 明细」两层结构，前端用 flex 就能
       还原，不需要处理等宽对齐（横表在手机上对不齐是必然的）。

    区别于普通票务系统
    ------------------
    这里多给了**起飞机场 / 到达机场**（用户真正关心「落到哪个机场」）、
    **价格**（含舱位与税费拆解）、**舒适度**。
    """
    dim = "预计到达时间" if by_arrival else "起飞时间"
    head = f"{date} {dep_label} → {arr_label} 航班"

    show_comfort = any(o.comfort.get("score") for o in options)
    # 价格列：**只要价格查询有返回过**就显示（没价的那班显示「—」）。
    # 不能用「有没有班拿到有效价格」判定 —— 那样全都没价时整列消失，
    # 用户看到的是「没有价格」而不是「这些班都没查到价格」。
    show_price = any(o.price for o in options) or price_note in ("price_ok", "price_partial")
    show_terminal = any(o.dep_terminal or o.arr_terminal for o in options)
    show_aircraft = any(o.comfort.get("aircraft") for o in options)
    show_state = any(o.state for o in options)

    lines = [f"{head}（共 {len(options)} 班）：", ""]
    for o in options:
        dep = _fmt_hm(o.dep_plan)
        arr = _fmt_hm(o.arr_plan)

        # --- 第一行：航班号 / 时间 / 航线 / 价格 ---
        head_parts = [f"{o.flight_no}  {dep}→{arr}"]
        route = " → ".join(x for x in (o.dep_airport, o.arr_airport) if x)
        if route:
            head_parts.append(route)
        if show_price:
            # 没取到价格 → 显示「—」（不是空白，也不是 ¥0）
            head_parts.append(str(o.price.get("price_display") or "—") if o.price else "—")
            # 低价舱售罄 → 这班只剩贵舱位在售，价格明显高于同航线最低价
            if o.price and o.price.get("sold_out_low_cabin"):
                head_parts.append("（低价舱已售罄）")
        lines.append("  ".join(head_parts))

        # --- 第二行：明细 ---
        detail: list[str] = []
        if show_price and o.price:
            cabin = str(o.price.get("cabin") or "")
            if cabin:
                detail.append(cabin)
            total = str(o.price.get("total_display") or "")
            if total and total != str(o.price.get("price_display") or ""):
                # 票价 ≠ 实付（含机建+燃油）→ 说清楚，避免用户觉得标价不符
                detail.append(f"含机建油费共 {total}")
        if show_aircraft and o.comfort.get("aircraft"):
            detail.append(str(o.comfort["aircraft"]))
        if show_comfort and o.comfort.get("score"):
            detail.append(f"舒适度 {o.comfort['score']}")
        # 航站楼**起降分别标注** —— 混着写一个「T2航站楼」会误导：
        # 用户以为是到达航站楼，实际可能是起飞的。
        if show_terminal:
            dep_t = str(o.dep_terminal or "")
            arr_t = str(o.arr_terminal or "")
            if dep_t and arr_t and dep_t != arr_t:
                detail.append(f"起{dep_t}/到{arr_t}航站楼")
            elif arr_t:
                detail.append(f"到{arr_t}航站楼")
            elif dep_t:
                detail.append(f"起{dep_t}航站楼")
        if show_state and o.state:
            detail.append(str(o.state))
        if detail:
            lines.append("        " + " · ".join(detail))
        lines.append("")

    # 有时间窗 → 备注筛选维度 + 提供切换到达时间的选项
    if window:
        lines.append(f"（本次按{dim}筛选：{window.describe()}）")
        if not by_arrival:
            lines.append("如果您想筛选的是航班到达时间，可以告诉我。")
    elif total_count > len(options):
        lines.append(f"（当日该航线共 {total_count} 班，以上为全部命中）")

    if show_price:
        lines.append(
            "（价格为飞常准当前在售舱位最低价，含折扣；"
            "另标了含机场建设费与燃油附加费的实际合计。）"
        )
    if show_comfort:
        lines.append(
            "（舒适度评分为飞常准按航班统计的体验分，满分 10 分。）"
        )

    # 舒适度**为什么缺** —— 必须说清楚，不能让用户以为是数据本身没有
    if comfort_note == "comfort_service_unavailable":
        lines.append(
            "（舒适度暂时查不到：飞常准数据源当前不可用，"
            "不是这一班没有体验数据。恢复后我可以再补上。）"
        )
    elif comfort_note == "comfort_quota_exhausted":
        from app.quota import messages

        lines.append(f"（{messages.comfort_exhausted()}）")
    elif comfort_note == "comfort_quota_partial":
        lines.append(
            f"（舒适度只查了前 {comfort_queried_count} 班，其余未查；"
            "您指定某一班，我可以单独查那一班的舒适度。）"
        )

    # 价格**为什么缺** —— 同样要区分「查不到」和「本来就没有」
    if price_note == "price_service_unavailable":
        lines.append(
            "（票价暂时查不到：飞常准数据源当前不可用，恢复后我可以再补上。）"
        )
    elif price_note == "price_partial" and price_joined:
        lines.append(
            f"（票价已匹配到 {price_joined} 班；其余班次飞常准暂未返回在售价格，"
            "可以指定具体某班我再单独查。）"
        )

    # 末尾：主动问要不要查体验细节（座位/娱乐/WiFi/行李额）
    lines.append("")
    lines.append(
        "需要某一班的座位、娱乐、WiFi、行李额这些细节吗？"
        "您指定航班号（比如 MU5867），我单独给您展开。"
    )

    if updated_at:
        lines.append(f"\n数据更新时间：{updated_at}")
    else:
        lines.append(
            "\n说明：这批航班数据我这边没拿到明确的更新时间，"
            "具体时刻请以航司 App 或机场航显屏为准。"
        )
    return "\n".join(lines)


def build_empty_window_text(
    *,
    date: str,
    dep_label: str,
    arr_label: str,
    window: TimeWindow | None,
    by_arrival: bool,
    total_count: int = 0,
    updated_at: str = "",
) -> str:
    """时间窗筛空时的正文（与有结果时的措辞区分）。"""
    dim = "预计到达时间" if by_arrival else "起飞时间"
    lines = [f"{date} {dep_label} → {arr_label}："]
    if window:
        lines.append(
            f"按{dim}筛选「{window.describe()}」这个时段，当天没有符合条件的航班。"
        )
        if total_count:
            lines.append(f"（该航线当日共 {total_count} 班，均不在这个时段内。）")
        # 默认按起飞 → 主动问是否切换到到达时间
        if not by_arrival:
            lines.append(
                "如果您想筛选的是航班到达时间，可以告诉我，我再帮您按到达时间查一次。"
            )
        else:
            lines.append("也可以让我列出当天全部航班，或换个时段再看看。")
    else:
        lines.append("当天没有查到直飞航班。")
        lines.append("可以换个日期或换个出发地再看看。")

    # T2 档位必须有数据更新时间（这批数据确实是实时查的）
    if updated_at:
        lines.append(f"\n数据更新时间：{updated_at}")
    else:
        lines.append(
            "\n说明：这批航班数据我这边没拿到明确的更新时间，"
            "具体时刻请以航司 App 或机场航显屏为准。"
        )
    return "\n".join(lines)


# --- 顶层编排 -------------------------------------------------------------


def _apply_comfort(
    options: list[FlightOption],
    query: str,
    date: str,
    session_id: str,
    comfort_quota: Any | None,
    diag: dict[str, Any],
) -> None:
    """给航班列表补舒适度（就地写回 ``opt.comfort``）。

    触发条件：**默认就查**（用户看航班列表时，舒适度是核心对比维度之一）。
    可通过 `FLIGHT_COMFORT_ONLY_WHEN_ASKED=true` 退回「只在用户明说时查」。

    三种「没有舒适度」的情况要在正文里**说清楚是哪种**：
      - 额度用尽   → 「今天这批只查了前 N 班的舒适度，其余未查」
      - 服务不可用 → 「舒适度数据源暂时不可用（余额/超时）」，不能装作是数据缺失
      - 远端无数据 → 事实性缺失，不用解释

    额度不足 → 部分航班有舒适度、部分没有 → 卡片里那班就不显示这一项。
    """
    from app.aviation.comfort import fetch_comfort_batch, query_mentions_comfort

    flags = diag.setdefault("flags", [])
    if not options:
        return

    only_when_asked = True
    try:
        from app.config import get_settings

        only_when_asked = bool(
            getattr(get_settings(), "flight_comfort_only_when_asked", True)
        )
    except Exception:
        only_when_asked = True
    if only_when_asked and not query_mentions_comfort(query):
        flags.append("comfort_not_requested")
        return

    try:
        cflags, queried = fetch_comfort_batch(
            options,
            date,
            quota=comfort_quota,
            session_id=session_id,
        )
    except Exception as exc:
        flags.append("comfort_error")
        flags.append(f"comfort_err:{type(exc).__name__}")
        return
    flags.extend(cflags)
    if queried:
        flags.append(f"comfort_queried:{len(queried)}")

    # 供正文渲染用的状态
    note = ""
    if "comfort_service_unavailable" in cflags:
        note = "comfort_service_unavailable"
    elif "comfort_quota_exhausted" in cflags:
        note = "comfort_quota_exhausted"
    elif "comfort_quota_partial" in cflags:
        note = "comfort_quota_partial"
    diag["comfort_note"] = note
    diag["comfort_queried_count"] = len(queried)


def _apply_price(
    options: list[FlightOption],
    spec: RouteSpec,
    date: str,
    diag: dict[str, Any],
) -> int:
    """给航班列表补票价（就地写回 ``opt.price``）。返回成功 join 的班数。

    价格工具收**城市码**、返回**全城航班**；航班列表来自**机场码**查询。
    两者集合天然不完全重合 → 只能按航班号 join，join 不上就是「无在售价格」
    （事实，不是故障）。

    ⚠️ 一次调用覆盖全城所有航班（41 班量级），所以**成本是按次不是按班** ——
    比逐班查舒适度划算得多。
    """
    from app.aviation.price import fetch_prices, join_prices

    flags = diag.setdefault("flags", [])
    if not options:
        return 0

    # 价格工具**只收城市码**；航线可能是机场码（用户点名「虹桥」「双流」）。
    dep_city = spec.dep_city or ""
    arr_city = spec.arr_city or ""
    if not dep_city or not arr_city:
        from app.aviation.airport_lookup import resolve_city_code_of_airport

        if not dep_city:
            dep_airport = spec.dep_airport or (spec.dep_airports[0] if spec.dep_airports else "")
            dep_city = resolve_city_code_of_airport(dep_airport)
        if not arr_city:
            arr_airport = spec.arr_airport or (spec.arr_airports[0] if spec.arr_airports else "")
            arr_city = resolve_city_code_of_airport(arr_airport)
    if not dep_city or not arr_city:
        flags.append("price_missing_city")
        return 0

    try:
        price_map, pflags = fetch_prices(dep_city, arr_city, date)
    except Exception as exc:
        flags.append("price_error")
        flags.append(f"price_err:{type(exc).__name__}")
        return 0
    flags.extend(pflags)

    joined = join_prices(options, price_map, date=date)
    # 标注「低价舱已售罄」（该班价格显著高于同航线最低价）
    from app.aviation.price import mark_sold_out

    sold_out = mark_sold_out(options, price_map, date=date)
    diag["price_joined"] = joined
    diag["price_sold_out"] = sold_out
    if joined and joined < len(options):
        flags.append("price_partial")
        diag["price_note"] = "price_partial"
    elif joined:
        diag["price_note"] = "price_ok"
    elif "price_service_unavailable" in pflags:
        diag["price_note"] = "price_service_unavailable"
    else:
        diag["price_note"] = "price_empty"
    return joined


def run_flight_search(
    query: str,
    *,
    slots: dict[str, Any] | None = None,
    today: str = "",
    session_id: str = "",
    comfort_quota: Any | None = None,
) -> tuple[str, dict[str, Any]]:
    """航班检索（按航线 + 日期列航班）—— T2 实时档位。

    返回 (正文, 诊断)。正文为**确定性生成**，不经模型改写。

    流程：
      1. 解析航线（问句「A 到 B」> 上一轮 flight_search_route > trip_legs）
      2. 解析日期（「明天」/具体日期 > 上一轮 flight_search_date）
      3. 调飞常准 `by_dep_arr` 拿全天航班
      4. 本地按时间窗过滤（默认起飞时间；用户明确说到达才切）
      5. 生成正文

    舒适度（`flightHappinessIndex`）：
      - 默认就查（舒适度是核心对比维度）；`FLIGHT_COMFORT_ONLY_WHEN_ASKED`
        为 true 时退回「只在用户明说时查」
      - 限量由 `comfort_quota`（Redis 计数器）把关，超额则不给该项

    票价（`getFlightPriceByCities`）：
      - 默认就查（价格是最重要的对比维度）
      - 一次调用覆盖全城航班，按航班号 join 到列表上
      - join 不上 → 该班无在售价格（事实，不是故障）

    多轮续问：
      - 「那你把航班拉出来我看看呢」→ 沿用上一轮的航线/日期/时间窗
      - 「我要下午2点到达的」→ 保留航线/日期，时间窗仍用原来的，
        但筛选维度切成到达时间
    """
    diag: dict[str, Any] = {"flags": [], "tier": "T2_realtime"}
    s = dict(slots or {})

    spec = parse_route(query, slots=s)
    if not spec.ok:
        diag["flags"].append("flight_search_missing_route")
        diag["missing_slots"] = ["route"]
        return (
            "要查航班的话，麻烦告诉我出发地和目的地，"
            "比如「明天从上海飞成都有哪些航班」。",
            diag,
        )

    # 日期：本轮明确 > 槽位已归一（分诊抽取） > 上一轮 > today
    prior_date = str(s.get("flight_search_date") or "").strip()
    slot_date = str(s.get("date") or "").strip()
    if has_explicit_date(query) or not prior_date:
        date = resolve_flight_date(query, today=today)
        # 「25号左右」这类裸日期 resolve_flight_date 不认，用分诊归一出的 date 兜底。
        if slot_date and not has_explicit_date(query):
            date = slot_date
            diag["flags"].append("flight_search_date_from_slot")
    else:
        date = prior_date
        diag["flags"].append("flight_search_date_from_prior")

    # 时间窗：本轮有 > 上一轮
    window = parse_time_window(query)
    if window is None:
        prior_window = str(s.get("flight_search_window") or "").strip()
        # 上一轮该时段**筛空了**，用户再说「拉出来」→ 意图是看全部 → 放开窗口
        if prior_window and s.get("flight_search_window_empty"):
            diag["flags"].append("flight_search_window_released")
            prior_window = ""
        if prior_window:
            hh1, _, rest = prior_window.partition("-")
            hh2 = rest
            try:
                h1, m1 = (int(x) for x in hh1.split(":"))
                h2, m2 = (int(x) for x in hh2.split(":"))
                window = TimeWindow(h1, m1, h2, m2, raw=prior_window)
                diag["flags"].append("flight_search_window_from_prior")
            except (ValueError, TypeError):
                window = None

    # 筛选维度：本轮明确说到达/落地 → 到达；否则沿用上一轮；默认起飞
    by_arrival = wants_arrival_filter(query)
    if not by_arrival and s.get("flight_search_by_arrival"):
        by_arrival = True
        diag["flags"].append("flight_search_arrival_from_prior")

    # 多机场城市没有单一码 → 存**中文地名**（下一轮按地名重新解析，仍走逐机场）
    dep_slot = spec.dep_city or spec.dep_airport or (spec.dep_label if spec.dep_multi else "")
    arr_slot = spec.arr_city or spec.arr_airport or (spec.arr_label if spec.arr_multi else "")

    diag["route"] = {
        "dep": dep_slot,
        "arr": arr_slot,
        "date": date,
        "window": window.describe() if window else None,
        "by_arrival": by_arrival,
    }
    # 供下一轮续问沿用
    diag["slots_patch"] = {
        "flight_search_route": {
            "dep": dep_slot,
            "arr": arr_slot,
            "dep_label": spec.dep_label,
            "arr_label": spec.arr_label,
        },
        "flight_search_date": date,
        "flight_search_window": window.describe() if window else "",
        "flight_search_by_arrival": bool(by_arrival),
        "flight_search_window_empty": False,
    }
    diag["date"] = date

    opts, res = fetch_flights_by_route(spec, date)
    if not res.get("ok"):
        err = str(res.get("error") or "lookup_failed")
        diag["flags"].append(f"flight_search_tool_{err}")
        if err == "variflight_quota_exhausted":
            # 今日航班查询额度已用完：不再说「暂时查不到」，与每日额度同口径
            from app.quota import messages

            diag["flags"].append("flight_variflight_quota_exhausted")
            return messages.flight_exhausted(), diag
        if err.endswith(":10"):
            # 远端明确答复「暂无数据」→ 不是故障，如实说没有
            return (
                f"{date} {spec.dep_label} → {spec.arr_label} 暂时没有查到直飞航班。\n"
                "可以换个日期或换个出发地再看看。",
                diag,
            )
        return (
            f"抱歉，{date} {spec.dep_label} → {spec.arr_label} 的航班信息暂时查不到，"
            "请稍后再试，或以航司 App / 机场航显屏为准。",
            diag,
        )

    total = len(opts)
    evidence = res.get("_evidence") or {}
    updated_at = str(evidence.get("updated_at") or "")

    # 问飞行时长：用当天航班的最短/最长实际计划时长回答，不估。
    # 只问时长 → 只答时长，不再把整张航班列表带出来。
    from app.graph.capabilities import is_flight_duration_query

    if is_flight_duration_query(query):
        spans = [
            (o.arr_plan - o.dep_plan)
            for o in opts
            if o.dep_plan is not None and o.arr_plan is not None and o.arr_plan > o.dep_plan
        ]
        if spans:
            shortest = min(spans)
            longest = max(spans)
            mins = int(shortest.total_seconds() // 60)
            h, m = divmod(mins, 60)
            dur = f"{h}小时{m}分钟" if h else f"{m}分钟"
            if longest != shortest:
                lmins = int(longest.total_seconds() // 60)
                lh, lm = divmod(lmins, 60)
                span_text = f"当天航班多在 {dur} 到 {lh}小时{lm}分钟 之间"
            else:
                span_text = f"当天航班基本都是 {dur}"
            diag["flags"].append("flight_search_duration_answer")
            diag["options"] = list(opts)
            return (
                f"{spec.dep_label}飞{spec.arr_label}，直飞大约 {dur}（{span_text}）。\n"
                f"{date} 共 {len(opts)} 班直飞，具体班次需要的话我再列出来。",
                diag,
            )

    # 本地时间窗过滤
    if window:
        key = (lambda o: o.arr_plan) if by_arrival else (lambda o: o.dep_plan)
        hits = [o for o in opts if window.contains(key(o))]
        diag["flags"].append(
            f"flight_search_filter_{'arrival' if by_arrival else 'departure'}"
        )
        diag["matched"] = len(hits)
        if not hits:
            diag["flags"].append("flight_search_empty_window")
            # 记下「该时段筛空」→ 下一轮用户说「拉出来」时放开窗口
            patch = dict(diag.get("slots_patch") or {})
            patch["flight_search_window_empty"] = True
            diag["slots_patch"] = patch
            return (
                build_empty_window_text(
                    date=date,
                    dep_label=spec.dep_label,
                    arr_label=spec.arr_label,
                    window=window,
                    by_arrival=by_arrival,
                    total_count=total,
                    updated_at=updated_at,
                ),
                diag,
            )
        _apply_comfort(hits, query, date, session_id, comfort_quota, diag)
        _apply_price(hits, spec, date, diag)
        diag["options"] = list(hits)
        diag["flight_table"] = build_flight_table(
            hits,
            date=date,
            dep_label=spec.dep_label,
            arr_label=spec.arr_label,
            updated_at=updated_at,
        )
        return (
            build_flight_search_text(
                hits,
                date=date,
                dep_label=spec.dep_label,
                arr_label=spec.arr_label,
                window=window,
                by_arrival=by_arrival,
                total_count=total,
                updated_at=updated_at,
                comfort_note=str(diag.get("comfort_note") or ""),
                comfort_queried_count=int(diag.get("comfort_queried_count") or 0),
                price_note=str(diag.get("price_note") or ""),
                price_joined=int(diag.get("price_joined") or 0),
            ),
            diag,
        )

    # 无时间窗 → 列出全部
    diag["flags"].append("flight_search_list_all")
    if not opts:
        return (
            f"{date} {spec.dep_label} → {spec.arr_label} 当天没有查到直飞航班。\n"
            "可以换个日期或换个出发地再看看。"
            + (f"\n\n数据更新时间：{updated_at}" if updated_at else ""),
            diag,
        )
    diag["options"] = list(opts)
    _apply_comfort(opts, query, date, session_id, comfort_quota, diag)
    _apply_price(opts, spec, date, diag)
    diag["options"] = list(opts)
    diag["flight_table"] = build_flight_table(
        opts,
        date=date,
        dep_label=spec.dep_label,
        arr_label=spec.arr_label,
        updated_at=updated_at,
    )
    return (
        build_flight_search_text(
            opts,
            date=date,
            dep_label=spec.dep_label,
            arr_label=spec.arr_label,
            window=None,
            by_arrival=by_arrival,
            total_count=total,
            updated_at=updated_at,
            comfort_note=str(diag.get("comfort_note") or ""),
            comfort_queried_count=int(diag.get("comfort_queried_count") or 0),
            price_note=str(diag.get("price_note") or ""),
            price_joined=int(diag.get("price_joined") or 0),
        ),
        diag,
    )
