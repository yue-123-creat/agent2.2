"""航空域任务单（② 分诊台）与四个 Agent 的编排（③ 执行层）。

四个承诺档位对应四个 Agent：
  T1 机场静态知识 Agent  —— 官网 RAG（已由 search_airport_service 承接）
  T2 航班动态 Agent      —— 飞常准（已由 flight_dynamic 承接）
  T3 中转时间风险 Agent  —— 飞常准 + 官网 + 时间（本模块新落地）
  T4 机场服务 Agent      —— 官网 + 高德 POI（官网部分已覆盖，POI 部分待接）

编排原则：
  - **缺关键槽位 → 追问，不进执行**（② 的 missing_slots）
  - 证据缺失 → 降级为「无法评估」，不编造数字
  - 计算结论由确定性代码生成，不交给模型改写
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from typing import Any

from app.aviation.flight_dynamic import (
    FlightSnapshot,
    extract_flight_no,
    extract_transfer_flight_nos,
    fetch_flight_by_number,
)
from app.aviation.flight_search import (
    detect_flight_search_intent,
    parse_route,
)
from app.aviation.transfer_risk import (
    OfficialThresholds,
    TransferRiskResult,
    build_transfer_risk_text,
    compute_transfer_risk,
    extract_official_thresholds,
    contains_forbidden_claim,
)
from app.aviation.output_guard import validate_output
from app.tools.broker import default_broker
from app.tools.registry import ToolSpec

logger = logging.getLogger(__name__)

# --- ② 任务单 -----------------------------------------------------------

TaskKind = str  # static_kb | flight_dynamic | transfer_risk | airport_service


@dataclass
class SubTask:
    kind: TaskKind
    goal: str = ""
    candidate_tools: list[str] = field(default_factory=list)
    args: dict[str, Any] = field(default_factory=dict)
    depends_on: list[str] = field(default_factory=list)


@dataclass
class TaskTicket:
    """② 分诊台输出：域 / 子任务 / 候选工具 / 缺失槽位 / 承诺级别 / 并行标记。"""

    domain: str = "aviation"
    subtasks: list[SubTask] = field(default_factory=list)
    commit_tier: str = "T1_static_official"
    missing_slots: list[str] = field(default_factory=list)
    parallel: bool = False
    notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "domain": self.domain,
            "subtasks": [
                {
                    "kind": s.kind,
                    "goal": s.goal,
                    "candidate_tools": list(s.candidate_tools),
                    "args": dict(s.args),
                    "depends_on": list(s.depends_on),
                }
                for s in self.subtasks
            ],
            "commit_tier": self.commit_tier,
            "missing_slots": list(self.missing_slots),
            "parallel": self.parallel,
            "notes": list(self.notes),
        }


# --- 意图识别 -----------------------------------------------------------

# 中转衔接风险意图（要求算余量）
_TRANSFER_RISK_RE = re.compile(
    r"(?:"
    r"中转.{0,8}(?:时间|够|来得及|赶|衔接|风险)|"
    r"转机.{0,8}(?:时间|够|来得及|赶|衔接|风险)|"
    r"(?:衔接|转机|中转).{0,6}(?:够不够|来不来得及|赶得上吗|时间紧)|"
    r"(?:够|来得及|赶得上).{0,6}(?:转机|中转|衔接)|"
    r"时间紧.{0,8}(?:转机|中转|衔接)"
    r")"
)

# 「A 转 B」式表述：两个航班号之间的「转」是中转的强信号
_TRANSFER_VERB_RE = re.compile(
    r"[A-Z0-9]{2,4}\s*转\s*[A-Z0-9]{2,4}|转\s*机|中转"
)

# 余量类疑问（配合「转」出现才判中转，避免误伤）
_MARGIN_ASK_RE = re.compile(
    r"(?:够|时间|来得及|赶得上|衔接|风险|紧张|紧不紧|余量)"
)

# 航班动态意图：显式状态词，或句中带航班号
_FLIGHT_STATUS_RE = re.compile(
    r"(?:"
    r"航班动态|航班状态|准点|正点率|延误|提前取消|"
    r"取消了|取消没|落地了吗|起飞了吗|到哪了|"
    r"登机口变更|改登机口|登机口是"
    r")"
)

# 机场设施/周边（Agent 4）
_AIRPORT_SERVICE_RE = re.compile(
    r"(?:"
    r"机场附近|周边.{0,4}(?:酒店|餐饮|吃饭|餐厅|美食)|"
    r"附近有(?:酒店|餐厅|吃饭)|"
    r"到市区|怎么去市区|机场.{0,4}距离"
    r")"
)


def detect_transfer_risk_intent(query: str) -> bool:
    """是否中转衔接风险问。

    两类命中：
      1. 显式「中转/转机 + 时间/够/来得及」类表述
      2. 「A 转 B」式表述（两个航班号之间的「转」）+ 余量类疑问
         例：「MU2157 转 MU5136 时间够吗」
    """
    q = str(query or "")
    if _TRANSFER_RISK_RE.search(q):
        return True
    if _TRANSFER_VERB_RE.search(q) and _MARGIN_ASK_RE.search(q):
        return True
    return False


def detect_flight_dynamic_intent(query: str) -> bool:
    """是否航班动态问。

    判定：显式状态词，或句中出现完整航班号（含航司二字码）。
    注意「值机柜台/登机口在哪」属静态指引，不算动态——只在「变更/实时状态」
    语境下才算。
    """
    q = str(query or "")
    if _FLIGHT_STATUS_RE.search(q):
        return True
    return bool(extract_flight_no(q))


def detect_flight_focus_intent(
    query: str,
    *,
    slots: dict[str, Any] | None = None,
    history: list[dict[str, str]] | None = None,
) -> bool:
    """是否是**对某班航班的追问**（增量修正）。

    与 `detect_flight_dynamic_intent` 的区别：
      - 后者：句子里**有航班号**（或状态词）→ 查这一班
      - 本函数：句子里**没有**航班号，但上下文有，且问句在问航班属性
        （「到成都的哪个机场」「这趟的航站楼是几号」「延误多久」）

    实测会话 s_aeda61ee0e324d37 的最后一句「到成都的哪个机场」就属于这一类 ——
    之前它被判成机场静态知识问，答成了「成都双流国际机场 / 别名：…」的
    实体卡片（答非所问）。
    """
    from app.aviation.flight_focus import resolve_flight_focus, should_route_to_flight

    focus = resolve_flight_focus(query, slots=slots, history=history)
    return should_route_to_flight(query, focus)


def detect_airport_service_intent(query: str) -> bool:
    """是否机场周边服务问（Agent 4）。"""
    q = str(query or "")
    return bool(_AIRPORT_SERVICE_RE.search(q))


# --- ② 生成任务单 -------------------------------------------------------


def build_ticket(
    query: str,
    *,
    slots: dict[str, Any] | None = None,
    airport_code: str = "",
    history: list[dict[str, str]] | None = None,
) -> TaskTicket:
    """按意图生成任务单（模型分类拆解 + 规则兜底的规则侧实现）。

    规则优先：转机风险 / 航班动态 这两类句式明确，先用规则判定；
    规则不命中时回落静态知识域。

    ``history`` 用于**增量修正**：句子里没航班号、但上下文有航班焦点时，
    「到成都的哪个机场」这类问句要能定位到那一班。
    """
    s = dict(slots or {})
    ticket = TaskTicket(domain="aviation")
    q = str(query or "")

    fnum = extract_flight_no(q)
    if fnum:
        ticket.notes.append(f"识别到航班号 {fnum}")

    if detect_transfer_risk_intent(q):
        ticket.commit_tier = "T3_derived"
        ticket.subtasks.append(
            SubTask(
                kind="transfer_risk",
                goal="计算中转衔接余量并给出风险判断",
                candidate_tools=[
                    "variflight_search_flights_by_number",
                    "search_airport_service",
                ],
                args={"flight_no": fnum},
            )
        )
        # 关键槽位：后段航班号（没有就追问，不进执行）
        if not fnum:
            ticket.missing_slots.append("后段航班号（含航司二字码，如 MU2157）")
        return ticket

    if detect_flight_search_intent(q):
        ticket.commit_tier = "T2_realtime"
        ticket.subtasks.append(
            SubTask(
                kind="flight_search",
                goal="按航线+日期列出航班，并按时间窗过滤",
                candidate_tools=["variflight_search_flights_by_dep_arr"],
                args={},
            )
        )
        spec = parse_route(q, slots=s)
        if not spec.ok:
            ticket.missing_slots.append("出发地与目的地")
        return ticket

    if detect_flight_dynamic_intent(q):
        ticket.commit_tier = "T2_realtime"
        ticket.subtasks.append(
            SubTask(
                kind="flight_dynamic",
                goal="查询航班动态并标注数据更新时间",
                candidate_tools=["variflight_search_flights_by_number"],
                args={"flight_no": fnum},
            )
        )
        if not fnum:
            ticket.missing_slots.append("航班号（含航司二字码，如 MU2157）与日期")
        return ticket

    # 增量修正：句子里没有航班号，但上下文有**航班焦点**，且问句在问
    # 航班属性（「到成都的哪个机场」「这趟的航站楼是几号」）
    # → 按航班动态处理，承诺 T2 实时档。
    if detect_flight_focus_intent(q, slots=s, history=history):
        ticket.commit_tier = "T2_realtime"
        ticket.subtasks.append(
            SubTask(
                kind="flight_dynamic",
                goal="查询焦点航班的动态并标注数据更新时间",
                candidate_tools=["variflight_search_flights_by_number"],
                args={},
            )
        )
        ticket.notes.append("按上下文焦点航班作答")
        return ticket

    if detect_airport_service_intent(q):
        ticket.commit_tier = "T4_mixed"
        ticket.subtasks.append(
            SubTask(
                kind="airport_service",
                goal="官网设施 + 第三方 POI 周边服务",
                candidate_tools=["search_airport_service", "amap_nearby_pois"],
                args={"airport_code": airport_code},
            )
        )
        return ticket

    # 默认：官网静态知识
    ticket.commit_tier = "T1_static_official"
    ticket.subtasks.append(
        SubTask(
            kind="static_kb",
            goal="机场官方静态指引",
            candidate_tools=["search_airport_service"],
            args={"airport_code": airport_code},
        )
    )
    return ticket


# --- ③ 执行层：官网阈值取证 ---------------------------------------------

_CATEGORY_FOR_THRESHOLDS = ("navigation", "checkin")


def fetch_official_thresholds(
    airport_code: str,
    *,
    query: str = "",
) -> tuple[OfficialThresholds, list[str]]:
    """从官网库抽取中转相关阈值（导航 + 值机两类）。

    关键：必须取**整类**原文。阈值散落在不同服务行里
    （MTC 在「中转服务」、登机口关闭在「国内出发乘机路线」、值机截止在「值机截止时间」），
    逐条 query 精准匹配会漏掉其中大部分。

    返回 (阈值, 命中的来源标记)。
    """
    code = str(airport_code or "").strip().upper()
    if not code:
        return OfficialThresholds(), []

    from app.tools.airport_service import search_airport_service

    texts: list[str] = []
    flags: list[str] = []
    for cat in _CATEGORY_FOR_THRESHOLDS:
        try:
            res = search_airport_service(code, cat, query or "", include_all=True)
        except Exception as exc:  # noqa: BLE001 - 取证失败不应中断整体编排
            logger.warning("official threshold fetch failed: %s", exc)
            continue
        if not res.get("ok"):
            continue
        md = str(res.get("markdown") or "")
        if md:
            texts.append(md)
        ev = res.get("_evidence") or {}
        if ev.get("source_kind") == "official":
            flags.append("threshold_source_official")
        elif ev.get("source_kind") == "vector":
            flags.append("threshold_source_vector")

    thr = extract_official_thresholds(texts)
    return thr, flags


# --- ③ 执行层：Agent 3 完整编排 -----------------------------------------

_TODAY_HINT_RE = re.compile(r"(今天|今日|明天|后天|\d{1,2}\s*月\s*\d{1,2}\s*日|\d{4}-\d{2}-\d{2})")


def _resolve_date(query: str, *, today: str = "") -> str:
    """从问句取日期；取不到用 today（再取不到用应用时区当天）。"""
    m = re.search(r"\d{4}-\d{2}-\d{2}", query or "")
    if m:
        return m.group(0)

    from app.clock import parse_date, today as clock_today

    explicit = parse_date(today)
    if explicit is not None:
        return explicit.strftime("%Y-%m-%d")
    return clock_today().strftime("%Y-%m-%d")

def run_transfer_risk(
    query: str,
    *,
    airport_code: str = "",
    airport_label: str = "",
    outbound_flight_no: str = "",
    inbound_flight_no: str = "",
    date: str = "",
) -> tuple[str, dict[str, Any]]:
    """Agent 3：中转衔接风险评估。

    两类「缺信息」必须分开处理：
      - **缺槽位**（用户没给前段/后段航班号）→ **追问**，不进执行
      - **证据取不到**（给了航班号但查不到 / 官网无阈值）→ 说明边界，不编造

    返回 (结论文本, 诊断信息)。结论文本为**确定性生成**，不经模型改写。
    """
    diag: dict[str, Any] = {"flags": []}
    flags: list[str] = diag["flags"]

    # 「A 转 B」类表述：显式参数优先，否则从句子里切分前后段
    auto_in, auto_out = extract_transfer_flight_nos(query)
    if auto_in and auto_out:
        # 句子里有明确的「转」结构 → 以它为准（比「取第一个航班号」可靠）
        inbound_no = inbound_flight_no or auto_in
        outbound_no = outbound_flight_no or auto_out
    else:
        outbound_no = outbound_flight_no or auto_out or extract_flight_no(query)
        inbound_no = inbound_flight_no or auto_in

    # --- 缺槽位 → 追问（不进执行层） ---
    if not outbound_no and not inbound_no:
        flags.append("transfer_missing_all_flight_no")
        return (
            "要算中转衔接余量，我需要知道前后两段航班号（含航司二字码，比如 MU2157）。"
            "日期可不说，我会按航班日期或今天来算。",
            diag,
        )
    if not outbound_no:
        flags.append("transfer_missing_outbound_flight_no")
        return (
            "要算中转衔接余量，还需要后段航班号（含航司二字码，比如 MU2157）。"
            "日期可不说，我会按航班日期或今天来算。",
            diag,
        )
    if not inbound_no:
        flags.append("transfer_missing_inbound_flight_no")
        return (
            "要算中转衔接余量，我需要前段航班号（含航司二字码），"
            "这样才能取到前段的预计到达时间。方便的话两段航班号都给我。",
            diag,
        )

    flight_date = _resolve_date(query, today=date)

    # 官网阈值（官网有则用，取不到则降级）
    thr, tflags = fetch_official_thresholds(airport_code, query=query)
    flags.extend(tflags)
    diag["thresholds"] = thr.to_dict()

    # 后段航班：计划起飞
    out_snap, out_res = fetch_flight_by_number(outbound_no, flight_date)
    if out_snap is None:
        flags.append(f"transfer_outbound_lookup_failed:{out_res.get('error')}")
        diag["outbound_error"] = str(out_res.get("error") or "")
        return (
            f"后段航班 {outbound_no}（{flight_date}）的计划信息我这边没取到，"
            "没法计算衔接余量。建议您直接联系航司确认。",
            diag,
        )
    diag["outbound"] = out_snap.to_dict()

    # 前段航班：实际/预计到达
    inbound_snap: FlightSnapshot | None = None
    if inbound_no:
        inbound_snap, in_res = fetch_flight_by_number(inbound_no, flight_date)
        if inbound_snap is None:
            flags.append(f"transfer_inbound_lookup_failed:{in_res.get('error')}")
    diag["inbound"] = inbound_snap.to_dict() if inbound_snap else None

    # 机场码补全：问句没说机场时，用前段航班的**到达机场**推导
    # （中转发生地 = 前段到达机场 = 后段出发机场）
    if not airport_code and inbound_snap is not None:
        derived_code = (inbound_snap.arr_code or "").strip().upper()
        if len(derived_code) == 3 and derived_code.isalpha():
            airport_code = derived_code
            flags.append("transfer_airport_code_derived_from_inbound")
            diag["airport_code"] = airport_code
            # 阈值要在拿到机场码之后再取
            thr, tflags = fetch_official_thresholds(airport_code, query=query)
            flags.extend(tflags)
            diag["thresholds"] = thr.to_dict()

    inbound_arrival, basis = (None, "")
    if inbound_snap is not None:
        inbound_arrival, basis = inbound_snap.arrival_for_transfer()

    same_terminal: bool | None = None
    if inbound_snap is not None and out_snap.arr_terminal and out_snap.dep_terminal:
        same_terminal = inbound_snap.arr_terminal == out_snap.dep_terminal
        diag["same_terminal"] = same_terminal

    result: TransferRiskResult = compute_transfer_risk(
        inbound_arrival=inbound_arrival,
        inbound_basis=basis,
        outbound_departure=out_snap.departure_for_transfer(),
        thresholds=thr,
        same_terminal=same_terminal,
    )
    diag["result"] = result.to_dict()
    diag["flags"].append(f"transfer_derivation:{result.derivation}")

    text = build_transfer_risk_text(
        result,
        outbound_label=outbound_no,
        inbound_label=inbound_no,
        airport_label=airport_label,
    )
    # ⑤ 输出层校验（T3：必须带计算依据；禁止「能赶上」）
    vflags = validate_output(text, tier="T3_derived")
    diag["output_flags"] = vflags
    flags.extend(f"transfer_output:{f}" for f in vflags)
    return text, diag


# --- ③ 执行层：Agent 2 航班动态 -----------------------------------------

_FLIGHT_FIELD_LINES = (
    ("航班状态", "state"),
    ("出发机场", "dep_airport"),
    ("到达机场", "arr_airport"),
    ("计划起飞", "dep_plan"),
    ("预计/实际起飞", "dep_actual"),
    ("到达", "arr_plan"),
    # 出发/到达航站楼必须分开标：只写一个「航站楼」会把出发楼误当成到达楼。
    ("出发航站楼", "dep_terminal"),
    ("到达航站楼", "arr_terminal"),
    ("登机口", "gate"),
    ("值机柜台", "checkin_table"),
    ("值机截止", "checkin_deadline"),
    ("延误原因", "delay_reason"),
)


def run_flight_dynamic(
    query: str,
    *,
    date: str = "",
    focus: Any | None = None,
) -> tuple[str, dict[str, Any]]:
    """Agent 2：航班动态查询（确定性拼装 + 数据更新时间标注）。

    返回 (正文, 诊断)。

    ``focus``：增量修正的航班焦点（`app.aviation.flight_focus.FlightFocus`）。
    本轮问句里**没有**航班号时用它 —— 「到成都的哪个机场」这类追问就靠它定位。
    """
    diag: dict[str, Any] = {"flags": []}
    fnum = extract_flight_no(query)
    from_focus = False
    if not fnum and focus is not None and getattr(focus, "ok", lambda: False)():
        fnum = str(getattr(focus, "flight_no", "") or "").strip().upper()
        from_focus = True
        diag["flags"].append("flight_dynamic_focus_from_context")
    if not fnum:
        diag["flags"].append("flight_dynamic_missing_flight_no")
        return (
            "要我查航班动态，得先给我航班号（带航司二字码，比如 MU2157），"
            "另外说一下是哪天的航班。",
            diag,
        )

    flight_date = _resolve_date(query, today=date)
    if from_focus and focus is not None:
        from app.aviation.flight_search import has_explicit_date

        focus_date = str(getattr(focus, "date", "") or "")
        if focus_date and not has_explicit_date(query):
            flight_date = focus_date
    snap, res = fetch_flight_by_number(fnum, flight_date)
    if snap is None:
        diag["flags"].append(f"flight_dynamic_lookup_failed:{res.get('error')}")
        return (
            f"航班 {fnum}（{flight_date}）的动态我这边暂时没取到。"
            "建议您看航司 App 或机场航显屏确认。",
            diag,
        )
    diag["flight"] = snap.to_dict()

    # 用户明确问「到达哪个机场 / 哪个航站楼」→ **第一句就给答案**，
    # 不要让用户自己从字段列表里找。
    #
    # 增量修正的核心体验点：问句里没有航班号，但系统知道在问哪一班，
    # 所以回答必须**明说航班号**（否则用户不知道系统在答哪班）。
    from app.aviation.flight_focus import is_flight_followup

    arrival_answer = ""
    if is_flight_followup(query) and snap.arr_airport:
        arr_detail = snap.arr_airport
        if snap.arr_terminal:
            arr_detail = f"{arr_detail}{snap.arr_terminal}航站楼"
        arrival_answer = f"{snap.flight_no} 到达的是{arr_detail}。"
        diag["flags"].append("flight_dynamic_arrival_highlight")

    lines = [f"航班 {snap.flight_no}（{flight_date}）情况："]
    for label, attr in _FLIGHT_FIELD_LINES:
        val = getattr(snap, attr, "")
        if not val:
            continue
        lines.append(f"- {label}：{val}")
    if snap.arr_actual and snap.arr_ready:
        lines.append(f"- 预计/实际到达：{snap.arr_ready}")
    if snap.arr_ontime_rate:
        lines.append(f"- 到达正点率：{snap.arr_ontime_rate}")

    if arrival_answer:
        # 结论置顶，字段列表紧随其后
        lines.insert(0, arrival_answer)

    # T2 强制：数据更新时间
    if snap.updated_at:
        lines.append(f"\n数据更新时间：{snap.updated_at}")
    else:
        # 无时间戳 → 实时档位不可承诺，改为边界说明
        diag["flags"].append("flight_dynamic_missing_updated_at")
        lines.append(
            "\n说明：这批航班数据我这边没拿到明确的更新时间，"
            "具体状态请以航司 App 或机场航显屏为准。"
        )
    text = "\n".join(lines)
    # ⑤ 输出层校验（T2：必须带数据更新时间）
    vflags = validate_output(
        text,
        tier="T2_realtime",
        has_timestamp=bool(snap.updated_at),
    )
    diag["output_flags"] = vflags
    diag["flags"].extend(f"flight_output:{f}" for f in vflags)
    return text, diag
