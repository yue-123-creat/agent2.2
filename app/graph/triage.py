"""多任务分诊（②）：把一句话拆成多个 TriageTask，每个带 cap_id + agent + 依赖。

设计：
  - `TriageTask`：单个任务（cap_id / agent / goal / args / missing_slots / depends_on）
  - `TriageTicket`：整句的分诊结果（tasks 列表 + primary + clarify + multi）
  - `build_triage_ticket(query, slots, history)`：规则优先 + 上下文继承 + 缺槽追问

执行层按 tasks 跑（可并行/串行），汇总层按 primary 定主序，代码做仲裁与排版。
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any

from app.graph.capabilities import (
    CAP_AGENT,
    CAP_REQUIRED_SLOTS,
    match_capabilities_by_clause,
    primary_capability,
)


TRIAGE_EXTRACTOR_SYSTEM = """你是任务槽位提取器。根据用户本轮补充内容和给定任务，只抽取能明确确认的槽位值。
只输出一个 JSON 对象，格式必须是 {\"slots\": {\"槽位名\": \"值\"}}。
不得输出 route、intent、query、解释、Markdown 或任何 JSON 之外的内容。
只可使用允许的槽位名；未明确提供或无法确定的槽位不要输出，不得猜测或沿用未知值。
如果用户明确清空某槽位，可将其值输出为 null。"""

# 槽位中文名（追问话术用）：两大业务域（航空 / 旅行）现有可抽取槽位的全集。
# 未登记的槽位回退成原字段名，保证不会缺。
SLOT_LABELS: dict[str, str] = {
    # 航空
    "dep": "出发城市",
    "arr": "到达城市",
    "date": "出行日期",
    "time_window": "时间段",
    "cabin": "舱位",
    "price": "价格范围",
    "flight_no": "航班号",
    "flight_focus": "想了解的航班属性",
    "inbound_flight_no": "第一程航班号",
    "outbound_flight_no": "第二程航班号",
    "airport_code": "机场（三字码或名称）",
    "airport_name": "机场名称",
    "terminal": "航站楼",
    "category": "周边品类（餐饮/酒店等）",
    # 旅行
    "destination": "目的地",
    "city": "城市",
    "origin": "出发地",
    "trip_days": "游玩天数",
    "waypoints": "途经地",
    "spot": "景点名称",
    # 路径 / 周边
    "origin_poi": "起点",
    "destination_poi": "终点",
    "nearby_anchor": "附近的地点",
    "mode": "出行方式",
    "category": "周边品类（美食/酒店等）",
}

# 每个能力的追问示例：缺槽时给用户一个可照抄的句式。
CAP_CLARIFY_EXAMPLES: dict[str, str] = {
    "cap_flight_search": "例如：明天下午上海飞成都的航班",
    "cap_flight_status": "例如：MU2157 今天准点吗",
    "cap_flight_focus": "例如：这趟航班到哪个航站楼",
    "cap_transfer_risk": "例如：MU2157 转 MU5136 时间够吗（日期可不说，我按航班日期或今天算）",
    "cap_airport_static": "例如：上海浦东机场 T2 值机柜台在哪",
    "cap_airport_nearby": "例如：浦东机场附近有什么好吃的",
    "cap_travel_guide": "例如：成都 3 天怎么玩",
    "cap_travel_spots": "例如：成都有什么好玩的",
    "cap_poi_route": "例如：从东方明珠到迪士尼要多久",
    "cap_poi_nearby": "例如：春熙路附近有什么好吃的",
    "cap_weather": "例如：成都明天天气",
}


def slot_label(key: str) -> str:
    """槽位中文名；未登记的回退成原字段名。"""
    return SLOT_LABELS.get(key, key)


def build_slot_clarify(
    cap_id: str,
    missing: list[str] | tuple[str, ...],
    *,
    known: dict[str, Any] | None = None,
) -> str:
    """缺槽追问：中文槽名 + 示例 +（可选）已知槽回显。"""
    labels = "、".join(slot_label(k) for k in missing)
    text = f"要继续处理，我还需要：{labels}。方便补充一下吗？"
    known_bits = [
        f"{slot_label(k)}「{v}」"
        for k, v in (known or {}).items()
        if k != "query" and v not in (None, "", [], {})
    ]
    if known_bits:
        text = f"已知道：{'，'.join(known_bits)}。还要：{labels}。方便补充一下吗？"
    example = CAP_CLARIFY_EXAMPLES.get(cap_id or "")
    if example:
        text = f"{text}{example}"
    return text


def _extractor_slot_allowlist(intent: str) -> set[str]:
    common = set(CAP_REQUIRED_SLOTS.get(intent, ()))
    extras = {
        "cap_flight_search": {"dep", "arr", "date", "time_window", "cabin", "price"},
        "cap_flight_status": {"flight_no", "date"},
        "cap_flight_focus": {"flight_no", "flight_focus"},
        "cap_transfer_risk": {"inbound_flight_no", "outbound_flight_no", "date"},
        "cap_airport_static": {"airport_code", "airport_name", "terminal", "city"},
        "cap_airport_nearby": {"airport_code", "airport_name", "city", "category"},
        "cap_travel_guide": {"destination", "city", "origin", "trip_days", "waypoints"},
        "cap_travel_spots": {"city", "destination", "spot"},
        "cap_poi_route": {"origin_poi", "destination_poi", "city", "mode"},
        "cap_poi_nearby": {"nearby_anchor", "city", "category"},
        "cap_weather": {"city", "date"},
    }
    return common | extras.get(intent, set())


async def extract_pending_slots(
    qwen: Any,
    *,
    intent: str,
    missing_slots: list[str],
    user_input: str,
    current_slots: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], int, int]:
    """仅抽取指定 Pending Task 的槽位增量；失败时返回空 patch。"""
    allowed = _extractor_slot_allowlist(intent)
    allowed_missing = [key for key in missing_slots if key in allowed]
    if not allowed_missing or not user_input.strip():
        return {}, 0, 0
    payload = {
        "intent": intent,
        "missing_slots": allowed_missing,
        "current_slots": {k: v for k, v in (current_slots or {}).items() if k in allowed},
        "user_input": user_input.strip(),
    }
    try:
        content, tokens_in, tokens_out = await qwen.chat(
            system=TRIAGE_EXTRACTOR_SYSTEM,
            user=json.dumps(payload, ensure_ascii=False),
            temperature=0,
            max_tokens=256,
            json_mode=True,
        )
        data = json.loads(content)
        extracted = data.get("slots") if isinstance(data, dict) else None
        if not isinstance(extracted, dict):
            return {}, tokens_in, tokens_out
        patch = {k: v for k, v in extracted.items() if k in allowed_missing and (v is None or isinstance(v, (str, int, float, bool, list, dict)))}
        return patch, tokens_in, tokens_out
    except Exception:
        return {}, 0, 0


@dataclass
class TriageTask:
    cap_id: str
    agent: str = ""
    goal: str = ""
    args: dict[str, Any] = field(default_factory=dict)
    missing_slots: list[str] = field(default_factory=list)
    depends_on: list[str] = field(default_factory=list)
    source: str = "rule"  # rule | slot | llm
    role: str = "primary"  # primary | subquery | filter | followup
    # 计划校验状态：READY 进 dispatch；PENDING 未齐（只有主任务可追问）
    status: str = "READY"
    # 非主任务被丢弃/降级的原因（dropped_missing_slots / aux_degraded）
    dropped_reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "cap_id": self.cap_id,
            "agent": self.agent,
            "goal": self.goal,
            "args": dict(self.args),
            "missing_slots": list(self.missing_slots),
            "depends_on": list(self.depends_on),
            "source": self.source,
            "role": self.role,
            "status": self.status,
            "dropped_reason": self.dropped_reason,
        }


@dataclass
class TriageTicket:
    tasks: list[TriageTask] = field(default_factory=list)
    primary: str = ""               # 主诉求 cap_id
    clarify: str = ""               # 非空 → 只回澄清话术，不进执行
    clarify_slots: dict[str, Any] = field(default_factory=dict)
    task_frame: dict[str, Any] = field(default_factory=dict)
    multi: bool = False
    caps: list[str] = field(default_factory=list)
    # 计划校验时被丢弃/降级的非主任务（不追问，只留档）
    dropped: list["TriageTask"] = field(default_factory=list)
    # 重要辅助任务缺槽时的降级附注（代码模板）
    degrade_notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "tasks": [t.to_dict() for t in self.tasks],
            "primary": self.primary,
            "clarify": self.clarify,
            "clarify_slots": dict(self.clarify_slots),
            "task_frame": dict(self.task_frame),
            "multi": self.multi,
            "caps": list(self.caps),
            "pending_plan": [t.to_dict() for t in self.dropped] + [
                t.to_dict() for t in self.tasks if t.missing_slots
            ],
        }


# 非主任务缺槽时的处理策略：
#  - 白名单内的重要辅助任务 → 不追问，由代码给一行「降级附注」；
#  - 其余（subquery/filter）→ 静默丢弃。
# 永远不为非主任务触发打断式追问。
AUX_IMPORTANT_CAPS: tuple[str, ...] = ("cap_flight_focus",)


def degrade_note_for(task: TriageTask) -> str:
    """重要辅助任务缺槽时的降级附注（代码模板，不调 LLM，最多一行）。"""
    labels = "、".join(slot_label(k) for k in task.missing_slots)
    goal = _goal_for(task.cap_id)
    return f"另：{goal}这项还需要{labels}，补齐后可再查。"


def normalize_flight_slots(
    slots: dict[str, Any] | None,
    *,
    query: str = "",
    history: list[dict[str, str]] | None = None,
) -> dict[str, Any]:
    """把 STM 里已有的航线/日期上下文归一成航班能力槽位 dep/arr/date。

    背景：STM 跨轮存的是 origin/destination/trip_legs/airport_code，
    而 cap_flight_search 的必需槽位是 dep/arr/date。不归一就会出现
    「用户前两轮已经说了上海去东京，第 3 轮却被追问出发城市、到达城市」。

    - 航线：复用 flight_search.parse_route（问句 > 上一轮航线 > trip_legs > origin/destination），
      单一来源，不在分诊里另写一套。
    - 日期：「25号左右」这类裸日期由 clock.resolve_month_day 解析；
      上一轮说过「下个月」时按那个月份解释。
    """
    out = dict(slots or {})
    # 问句本身已写明「A 飞 B」：航线由 extract_flight_entities 原样提供（保留用户说法），
    # 这里不再归一覆盖，只补日期。
    _explicit_pair = False
    try:
        from app.graph.capabilities import extract_fly_pair

        _fd, _fa = extract_fly_pair(str(query or ""))
        _explicit_pair = bool(_fd and _fa)
    except Exception:
        pass
    if not _explicit_pair:
        try:
            from app.aviation.flight_search import parse_route

            spec = parse_route(query, slots=out)
            if spec.ok:
                if not out.get("dep"):
                    out["dep"] = spec.dep_airport or spec.dep_city
                if not out.get("arr"):
                    out["arr"] = spec.arr_airport or spec.arr_city
        except Exception:
            pass
    # 本轮点名了某个机场（「浦东的机票」）→ 出发侧用机场码，比城市码更准。
    # 但问句本身已写明「A 飞 B」航线时不动它（否则「上海飞北京」会被改成北京出发）。
    try:
        from app.graph.capabilities import extract_fly_pair

        _fly = extract_fly_pair(str(query or ""))
        if not (_fly[0] and _fly[1]):
            from app.aviation.service import _match_airport_in_text

            _named = _match_airport_in_text(str(query or ""))
            if _named:
                out["dep"] = str(_named).upper()
    except Exception:
        pass
    if not out.get("date"):
        try:
            from app.clock import resolve_month_day, today

            hint = ""
            for msg in reversed(list(history or [])):
                if str(msg.get("role") or "") != "user":
                    continue
                content = str(msg.get("content") or "")
                m = re.search(r"(下个?月|这个?月|本月)", content)
                if m:
                    hint = m.group(1)
                    break
            d = resolve_month_day(query, today(), month_hint=hint)
            if d is not None:
                out["date"] = d.strftime("%Y-%m-%d")
        except Exception:
            pass
    return out


def _slots_ok(slots: dict[str, Any] | None, cap_id: str) -> list[str]:
    """返回该 cap 缺失的必需槽位。"""
    s = dict(slots or {})
    if cap_id == "cap_flight_search":
        s = normalize_flight_slots(s)
    missing: list[str] = []
    for sk in CAP_REQUIRED_SLOTS.get(cap_id, ()):
        if cap_id == "cap_flight_search" and sk == "date":
            # 问飞行时长不需要日期：只问「上海飞北京大概要多久」时不必追问日期。
            from app.graph.capabilities import is_flight_duration_query

            if is_flight_duration_query(str(s.get("query") or "")):
                continue
        if cap_id == "cap_airport_static" and sk == "airport_code":
            # 16日测试问题：安检/携带规定属全国统一政策，无机场码时由 GEN 通用规则
            # 作答，不再追问「哪个机场」。
            from app.graph.capabilities import (
                _is_airport_fact_query,
                _is_security_policy_query,
            )

            _q = str(s.get("query") or "")
            if _is_security_policy_query(_q):
                continue
            # 16日测试问题：机场名片事实（代码/几座机场/对比）由机场库直接作答，
            # 城市级问句（「成都有几个机场」）不该因为没锁定单一机场而追问。
            if _is_airport_fact_query(_q):
                continue
        if not s.get(sk):
            missing.append(sk)
    return missing


def triage_selfcheck(
    ticket: "TriageTicket",
    *,
    query: str,
    cap_scores: dict[str, int] | None = None,
    tool_marks: list[dict[str, Any]] | None = None,
    json_tasks: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """分诊自检：只记录可比较的信号，不改变分诊结果。

    字段：
    - primary：最终主任务 cap_id；
    - cap_scores：规则证据分（cap_id → 分数），用于调权重；
    - tool_marks：空壳工具标出的意图（name=cap_id，无槽位）；
    - json_tasks：Ingest LLM 的 JSON 任务（权威来源）；
    - signals：需要人工看的偏差标记。
    """
    signals: list[str] = []
    tasks = list(ticket.tasks) + list(ticket.dropped)
    primary_task = next((t for t in ticket.tasks if t.role == "primary"), None)
    if primary_task is not None and primary_task.missing_slots:
        # 主任务缺槽 → 追问；记录缺的是哪些槽，便于发现「其实问句里给了」的误判。
        signals.append("triage_slot_false_missing:" + ",".join(primary_task.missing_slots))
    scores = cap_scores or {}
    if scores and ticket.primary and ticket.primary not in scores:
        signals.append("triage_primary_no_rule_evidence")
    if scores and ticket.primary in scores:
        top = max(scores.values())
        if scores[ticket.primary] < top:
            signals.append(f"triage_primary_not_top_score:{scores[ticket.primary]}<{top}")
    mark_caps = [str(m.get("cap_id") or "") for m in (tool_marks or []) if m.get("cap_id")]
    json_caps = [str(t.get("cap_id") or "") for t in (json_tasks or []) if t.get("cap_id")]
    if mark_caps and ticket.primary and ticket.primary not in mark_caps:
        signals.append("triage_tool_llm_disagree")
    if json_caps and ticket.primary and ticket.primary not in json_caps:
        signals.append("triage_json_llm_disagree")
    if ticket.dropped:
        signals.append("triage_subtask_dropped:" + ",".join(t.cap_id for t in ticket.dropped))
    if ticket.degrade_notes:
        signals.append("triage_aux_degraded")
    return {
        "primary": ticket.primary,
        "multi": ticket.multi,
        "caps": list(ticket.caps),
        "cap_scores": dict(sorted(scores.items(), key=lambda kv: (-kv[1], kv[0]))),
        "tool_marks": mark_caps,
        "json_tasks": json_caps,
        "tasks": [t.to_dict() for t in tasks],
        "signals": signals,
    }


def build_triage_ticket(
    query: str,
    *,
    slots: dict[str, Any] | None = None,
    history: list[dict[str, str]] | None = None,
    preferred_cap: str | None = None,
    llm_tasks: list[dict[str, Any]] | None = None,
    force_caps: list[str] | None = None,
    route: str | None = None,
) -> TriageTicket:
    """按能力造任务列表。

    `llm_tasks`：Ingest LLM 输出并经 `parse_llm_tasks` 校验过的任务
    （[{cap_id, role, slots}]）。给了就用它定任务次序与主任务，
    槽位仍由代码 `_args_for` 从问句/STM 抽取。
    `route`：路由层本轮定案的支线。route=chat 且规则没判出强业务能力时，
    分诊锁死 cap_chat，不再被旧帧/LLM 任务列表重判回业务。
    """
    q = str(query or "").strip()
    slots = dict(slots or {})
    ticket = TriageTicket()

    if not q:
        ticket.clarify = "请告诉我您想问什么，我可以帮您查航班、机场指引、行程安排等。"
        return ticket

    caps = match_capabilities_by_clause(q, slots=slots, history=history)
    caps = [c for c in caps if c != "cap_clarify"]
    # 确定性规则结果：route 权威判定只认它，不被 force_caps / 续办偏好 / LLM 任务改写。
    rule_caps = list(caps)
    if force_caps:
        # 路由层已定案的能力（如轻量 travel 兜底）优先，其余命中按原序跟随。
        forced = [c for c in force_caps if c and c != "cap_clarify"]
        caps = forced + [c for c in caps if c not in forced]
    if preferred_cap and preferred_cap in CAP_REQUIRED_SLOTS and preferred_cap != "cap_clarify":
        # 续办偏好只在本轮没判出能力、或同域能力时生效。
        # 本轮已明确判出另一域的能力（如「双流机场有没有充电的地方」→
        # cap_airport_static）时不得被旧 PendingTask 挤掉，否则会答非所问。
        from app.graph.task_frame_cap import infer_domain

        if not caps or infer_domain(preferred_cap) == infer_domain(caps[0]):
            caps = [preferred_cap]
    # LLM 任务列表：代码已校验过 cap 枚举/allowlist/数量，这里只决定次序与主任务。
    llm_roles: dict[str, str] = {}
    llm_slots: dict[str, dict[str, Any]] = {}
    if llm_tasks:
        ordered = [str(t.get("cap_id") or "") for t in llm_tasks if str(t.get("cap_id") or "")]
        # JSON 任务列表已由 lock_single_primary 锁过主次（primary 在首位）。
        if ordered:
            ordered = [ordered[0]] + [c for c in ordered if c != ordered[0]]
        extra = [c for c in caps if c not in ordered]
        caps = ordered + extra
        for t in llm_tasks:
            cap = str(t.get("cap_id") or "")
            if cap:
                llm_roles[cap] = str(t.get("role") or "subquery")
                llm_slots[cap] = dict(t.get("slots") or {})
    # 路由层已定案进 chat 支线 → 分诊不得再按问句/旧帧/LLM 任务重判回业务。
    # 例外：规则本身判出了强业务能力（如点名机场、具体航班号），此时规则优先，
    # 避免 Ingest LLM 一次误判把真实业务问句丢给闲聊。
    if route == "chat" and not [
        c for c in rule_caps if c not in ("cap_chat", "cap_datetime")
    ]:
        caps = ["cap_chat"]
        llm_roles = {}
        llm_slots = {}
    # 零能力但不是纯闲聊对象：只要有地名/机场/攻略/景点语境，仍按澄清处理；
    # 否则（「你安排的好好啊」「哈哈」这类）交给 chat agent 自然接话，
    # 不再用固定澄清模板把用户顶回去。
    if not caps:
        from app.graph.capabilities import (
            _AIRPORT_CUE_RE,
            _GUIDE_RULE_RE,
            _SPOT_CONTEXT_RE,
            match_known_place,
        )

        if not (
            match_known_place(q)
            or _GUIDE_RULE_RE.search(q)
            or _SPOT_CONTEXT_RE.search(q)
            or _AIRPORT_CUE_RE.search(q)
        ):
            caps = ["cap_chat"]
    if not caps:
        ticket.clarify = (
            "这句我没太接住，方便换个说法吗？您可以直接问我："
            "查航班列表、单班航班动态、中转衔接时间、机场值机与设施、行程安排、景点推荐。"
        )
        return ticket

    ticket.caps = caps
    ticket.multi = len(caps) >= 2
    ticket.primary = caps[0]

    # 主 seq 一定是 primary；后续 cap 若与其同域（或无需串行）则视为副任务。
    primary_cap = caps[0]

    # 为每个 cap 构造一个 task
    for i, cap in enumerate(caps):
        task_args = _args_for(cap, q, slots, history=history)
        # LLM 校验过的槽位只补空位，不覆盖代码抽取结果。
        for k, v in (llm_slots.get(cap) or {}).items():
            task_args.setdefault(k, v)
        task = TriageTask(
            cap_id=cap,
            agent=CAP_AGENT.get(cap, "agent_unknown"),
            goal=_goal_for(cap),
            args=task_args,
            # 本轮问句/上轮帧已解析出的槽位也要算进去，否则路径任务会误判缺起点/终点。
            missing_slots=_slots_ok({**slots, **task_args, "query": q}, cap),
            depends_on=[],
            source="llm" if cap in llm_roles else "rule",
            # 铁律：只有 primary 拥有 primary；其余一律副任务。
            role="primary" if cap == primary_cap else "subquery",
        )
        # 多任务时：后续 task 依赖前一个（串行）；独立任务可并行（depends_on 空）
        if i > 0 and _needs_serial(cap, caps[i - 1]):
            task.depends_on.append(f"task_{i - 1}")
        ticket.tasks.append(task)

    # 计划校验（PENDING / READY）：
    #  - primary：缺槽 → PENDING，唯一允许追问；
    #  - 重要辅助任务（AUX_IMPORTANT_CAPS）：缺槽 → 不执行、不追问，只出降级附注；
    #  - 其余非主任务：缺槽 → 静默丢弃。
    # 副任务永远不打断主任务。
    kept: list[TriageTask] = []
    for idx, task in enumerate(ticket.tasks):
        if idx == 0 or not task.missing_slots:
            task.status = "PENDING" if (idx == 0 and task.missing_slots) else "READY"
            kept.append(task)
            continue
        task.status = "PENDING"
        if task.cap_id in AUX_IMPORTANT_CAPS:
            note = degrade_note_for(task)
            if note not in ticket.degrade_notes and len(ticket.degrade_notes) < 2:
                ticket.degrade_notes.append(note)
            task.dropped_reason = "aux_degraded"
            ticket.dropped.append(task)
        else:
            task.dropped_reason = "dropped_missing_slots"
            ticket.dropped.append(task)
    ticket.tasks = kept

    # 缺槽位：只有主任务缺槽才追问，并持久化原任务帧供下一轮补槽继续
    primary_task = ticket.tasks[0] if ticket.tasks else None
    if primary_task and primary_task.missing_slots:
        from app.graph.task_frame_cap import build_task_frame

        missing = list(primary_task.missing_slots)
        ticket.clarify_slots = {k: None for k in missing}
        # 回显已知信息：用户说过的航线/机场不要再问一遍。
        known_bits = {k: v for k, v in primary_task.args.items() if k != "query" and v not in (None, "", [], {})}
        ticket.clarify = build_slot_clarify(
            ticket.primary, missing, known=known_bits
        )
        subject = next((str(primary_task.args.get(k) or "") for k in ("airport_code", "city", "flight_no", "destination") if primary_task.args.get(k)), "")
        # 帧快照带上已知上下文（航线/机场/城市），续办轮不必再靠 STM 兜底。
        frame_slots = {
            k: slots[k]
            for k in ("origin", "destination", "city", "airport_code", "airport_name", "trip_legs")
            if slots.get(k)
        }
        frame_slots.update(primary_task.args)
        ticket.task_frame = build_task_frame(
            cap_id=ticket.primary,
            subject=subject,
            args={"query": q, "missing_slots": missing},
            slots=frame_slots,
            original_query=q,
            inheritable=True,
        ).to_slot()

    return ticket


def _goal_for(cap: str) -> str:
    goals = {
        "cap_flight_search": "按航线+日期列出航班",
        "cap_flight_status": "查询单班航班动态",
        "cap_flight_focus": "查询焦点航班属性",
        "cap_transfer_risk": "计算中转衔接余量",
        "cap_airport_static": "机场官网静态指引",
        "cap_airport_nearby": "机场周边服务（双源）",
        "cap_travel_guide": "行程/攻略规划",
        "cap_travel_spots": "景点/美食咨询",
        "cap_poi_route": "两点路径（多久/多远/怎么走）",
        "cap_poi_nearby": "城区附近找店",
        "cap_datetime": "日期时间",
        "cap_chat": "闲聊",
        "cap_weather": "天气查询",
    }
    return goals.get(cap, cap)


def _args_for(
    cap: str,
    q: str,
    slots: dict[str, Any],
    *,
    history: list[dict[str, str]] | None = None,
) -> dict[str, Any]:
    # 仅透传已有槽位，不编造
    out: dict[str, Any] = {}
    # 航班号/航线：与规则层同一抽取入口（单一来源）
    flight_ents: dict[str, Any] = {}
    if cap in ("cap_flight_search", "cap_flight_status", "cap_flight_focus"):
        from app.graph.capabilities import extract_flight_entities

        flight_ents = extract_flight_entities(q)
    if cap in ("cap_flight_search", "cap_flight_status", "cap_flight_focus"):
        # 先做上下文归一：STM 的 origin/destination/trip_legs/airport_code → dep/arr，
        # 裸「N号」→ date。否则用户说过的航线会被误判缺槽而追问。
        merged = normalize_flight_slots({**slots, "query": q}, query=q, history=history)
        for k in ("dep", "arr", "date", "flight_no", "flight_focus"):
            if merged.get(k):
                out[k] = merged[k]
        # 航班号：问句里点名的班次直接进槽（「CA4503 …型号是多少」），
        # 否则单班动态会被误判缺槽而追问用户已经给过的航班号。
        if not out.get("flight_no") and flight_ents.get("flight_no"):
            out["flight_no"] = flight_ents["flight_no"]
        # 「A 飞 B」问时长：航线直接从问句抽，日期可缺省（只问时长不需要日期）。
        if cap == "cap_flight_search" and not (out.get("dep") and out.get("arr")):
            if flight_ents.get("dep") and flight_ents.get("arr"):
                out.setdefault("dep", flight_ents["dep"])
                out.setdefault("arr", flight_ents["arr"])
    if cap == "cap_transfer_risk":
        # 中转风险：两段航班号与日期都透传，缺槽追问才能回显已知信息
        for k in ("inbound_flight_no", "outbound_flight_no", "date"):
            if slots.get(k):
                out[k] = slots[k]
    if cap in ("cap_airport_static", "cap_airport_nearby"):
        for k in ("airport_code", "airport_name"):
            if slots.get(k):
                out[k] = slots[k]
        # 槽位没给机场时从问句里认（「双流机场有没有充电的地方」不该再追问哪个机场）。
        # 只在确实提到具体机场时补；泛称「机场」仍让分诊追问。
        if not out.get("airport_code"):
            from app.aviation.service import _match_airport_in_text

            # 机场语境门控：本 cap 已由机场类问句命中，require_cue 防「东郊」这类裸别名。
            named = _match_airport_in_text(q, require_cue=True)
            if named:
                out["airport_code"] = str(named).upper()
    if cap in ("cap_travel_guide", "cap_travel_spots"):
        for k in ("city", "destination", "spot", "origin", "waypoints"):
            if slots.get(k):
                out[k] = slots[k]
        # 16日测试问题：问句里已有城市却因槽位写在不同键而追问
        # （「成都值得去的景点」缺 city、「成都5天怎么安排」缺 destination）。
        # 同一份地名，city 与 destination 互为兜底，不重复追问。
        from app.graph.capabilities import match_known_place

        place = match_known_place(q)
        if place:
            out.setdefault("city", place)
            out.setdefault("destination", place)
    if cap == "cap_poi_route":
        # 起点/终点：槽位优先，缺失时用本轮问句结构解析补上（「从A到B」）
        from app.graph.capabilities import extract_poi_pair

        o, d = extract_poi_pair(q)
        for k, parsed in (("origin_poi", o), ("destination_poi", d)):
            # 本轮问句解析出的 A→B 优先于 STM/挂起帧里的旧起终点：
            # 「浦东机场T2怎么去虹桥机场」不能被上一轮的「双流→天府」覆盖。
            v = parsed or slots.get(k)
            if v:
                out[k] = v
        for k in ("city", "mode"):
            if slots.get(k):
                out[k] = slots[k]
    if cap == "cap_poi_nearby":
        from app.graph.capabilities import extract_nearby_anchor

        anchor = slots.get("nearby_anchor") or extract_nearby_anchor(q)
        if anchor:
            out["nearby_anchor"] = anchor
        for k in ("city", "category"):
            if slots.get(k):
                out[k] = slots[k]
    out["query"] = q
    return out


# --- 分诊 LLM 任务列表：解析 + 代码侧校验 -------------------------------

TASK_ROLES = ("primary", "subquery", "filter", "followup")
MAX_LLM_TASKS = 3


def _cap_scores(
    q: str,
    *,
    slots: dict[str, Any] | None,
    history: list[dict[str, str]] | None,
) -> dict[str, int]:
    """每个 cap 的规则证据分（与 match_capabilities 同一套规则）。"""
    from app.graph.capabilities import capability_scores

    return capability_scores(q, slots=slots, history=history)


def parse_tool_calls(
    tool_calls: list[dict[str, Any]] | None,
    query: str,
    *,
    slots: dict[str, Any] | None = None,
    history: list[dict[str, str]] | None = None,
) -> list[dict[str, Any]]:
    """把分诊「空壳工具」的 tool_calls 解析成意图标记。

    工具只做分类：`function.name` 就是 cap_id，`intent_reason` 只作诊断。
    校验（候选集 / 去重 / 限量）与 JSON 任务列表同一套；不产出任何槽位。
    """
    from app.graph.capabilities import match_capabilities_by_clause

    if not tool_calls:
        return []
    candidate_caps = match_capabilities_by_clause(query, slots=slots, history=history)
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for call in tool_calls:
        if not isinstance(call, dict):
            continue
        fn = call.get("function") if isinstance(call.get("function"), dict) else {}
        cap = str(fn.get("name") or "").strip()
        if not cap or cap in seen or cap not in candidate_caps:
            continue
        reason = ""
        raw_args = fn.get("arguments") or "{}"
        try:
            args = json.loads(raw_args) if isinstance(raw_args, str) else dict(raw_args)
            if isinstance(args, dict):
                reason = str(args.get("intent_reason") or "")
        except (json.JSONDecodeError, TypeError, ValueError):
            reason = ""
        seen.add(cap)
        out.append({"cap_id": cap, "intent_reason": reason})
        if len(out) >= MAX_LLM_TASKS:
            break
    return out


# 次要诉求连接词：代码先定一拨生死（主任务在前，这些词之后的是副任务）。
_SECONDARY_CUE_RE = re.compile(r"(?:顺便|另外|还有|同时|然后再|再帮我|另外再|顺带|一并)")


def _secondary_cut(text: str) -> tuple[str, str]:
    """按连接词切分 (主段, 副段)；没有连接词时副段为空。"""
    m = _SECONDARY_CUE_RE.search(text or "")
    if not m:
        return text or "", ""
    return text[: m.start()], text[m.end():]


def _rule_primary_rank(
    q: str,
    cap: str,
    *,
    slots: dict[str, Any] | None,
    history: list[dict[str, str]] | None,
) -> int:
    """代码侧主次排序：主段命中 > 副段命中；证据分高 > 低。"""
    from app.graph.capabilities import match_capabilities_by_clause

    main_text, second_text = _secondary_cut(q)
    seg = 0
    if match_capabilities_by_clause(main_text, slots=slots, history=history).count(cap):
        seg = 2
    elif second_text and match_capabilities_by_clause(second_text, slots=slots, history=history).count(cap):
        seg = 1
    return seg * 1000 + int(_cap_scores(q, slots=slots, history=history).get(cap, 0))


def lock_single_primary(
    tasks: list[dict[str, Any]],
    q: str,
    *,
    slots: dict[str, Any] | None = None,
    history: list[dict[str, str]] | None = None,
) -> list[dict[str, Any]]:
    """铁律：恰好一个 primary。规则权重最终兜底并锁死结果。"""
    if not tasks:
        return tasks
    ranked = sorted(
        tasks,
        key=lambda t: _rule_primary_rank(q, str(t.get("cap_id") or ""), slots=slots, history=history),
        reverse=True,
    )
    primary_cap = str(ranked[0].get("cap_id") or "")
    for t in tasks:
        t["role"] = "primary" if t.get("cap_id") == primary_cap else "subquery"
    # 主任务排最前，其余保持原有相对次序。
    idx = next(i for i, t in enumerate(tasks) if t.get("cap_id") == primary_cap)
    return [tasks[idx]] + [t for i, t in enumerate(tasks) if i != idx]


def parse_llm_tasks(
    data: dict[str, Any] | None,
    query: str,
    *,
    slots: dict[str, Any] | None = None,
    history: list[dict[str, str]] | None = None,
) -> list[dict[str, Any]]:
    """解析并校验 LLM 输出的 JSON 任务列表（权威来源）；不可用的任务一律丢弃。

    校验：cap_id 必须在本轮候选（能力枚举 ∩ 规则命中）内；
    slots 只用该 cap 的 allowlist；同 cap 去重；最多 MAX_LLM_TASKS 个。
    role 不由模型决定：主次由 `lock_single_primary` 用规则权重锁死。
    """
    from app.graph.capabilities import match_capabilities_by_clause

    raw_tasks = (data or {}).get("tasks")
    if not isinstance(raw_tasks, list):
        return []
    candidate_caps = match_capabilities_by_clause(query, slots=slots, history=history)

    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for raw in raw_tasks:
        if not isinstance(raw, dict):
            continue
        cap = str(raw.get("cap_id") or "").strip()
        if cap not in candidate_caps or cap in seen:
            continue
        allowed = _extractor_slot_allowlist(cap)
        raw_slots = raw.get("slots") if isinstance(raw.get("slots"), dict) else {}
        task_slots = {
            k: v
            for k, v in raw_slots.items()
            if k in allowed and (v is None or isinstance(v, (str, int, float, bool, list, dict)))
        }
        # 槽位值交叉核对：航班号必须真的出现在问句里，防止幻觉。
        if task_slots.get("flight_no"):
            from app.graph.capabilities import extract_flight_no

            real = extract_flight_no(query)
            if not real or str(task_slots["flight_no"]).strip().upper() != real:
                task_slots.pop("flight_no", None)
        seen.add(cap)
        out.append({"cap_id": cap, "role": "subquery", "slots": task_slots})
        if len(out) >= MAX_LLM_TASKS:
            break

    if not out:
        return []
    return lock_single_primary(out, query, slots=slots, history=history)


def _needs_serial(cap: str, prev_cap: str) -> bool:
    """是否必须串行（后一个依赖前一个的结果）。"""
    # 中转风险依赖航班查询 → 串行
    if cap == "cap_transfer_risk":
        return True
    # travel 多任务：行程在前，路径/周边在后（沿用约定顺序）
    if cap in ("cap_poi_route", "cap_poi_nearby") and prev_cap in (
        "cap_travel_guide",
        "cap_travel_spots",
    ):
        return True
    # 航班属性追问依赖焦点航班 → 串行
    if cap == "cap_flight_focus":
        return True
    return False
