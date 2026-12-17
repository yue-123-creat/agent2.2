"""会话任务帧：多轮纠错时粘住真实意图（攻略/行程），避免误升 mixed/aviation。"""

from __future__ import annotations

import re
from typing import Any

from app.aviation.coverage_gate import has_explicit_airport
from app.graph.topic_gate import (
    PATCH_CLEAR_KEY,
    apply_slots_patch,
    finalize_patch,
    merge_slots_patches,
)

TASK_TRAVEL_GUIDE = "travel_guide"
TASK_TRAVEL_SPOT = "travel_spot"
TASK_AVIATION = "aviation_terminal"
TASK_CHAT = "chat"
TASK_MIXED = "mixed_trip"

_GUIDE_SEED_RE = re.compile(
    r"(?:攻略|行程|路线|安排|规划|计划|怎么玩|自由行|"
    r"一日游|两日游|三日游|多日游|\d+\s*日游|"
    r"(?:两|三|四|五|几)天.{0,6}(?:游|玩|行程|攻略|计划))",
    re.IGNORECASE,
)

# 出发/天数/人数等槽位纠错或补槽（非换题）
_SLOT_FILL_OR_CORR_RE = re.compile(
    r"(?:"
    r"不是(?:从)?\s*[\u4e00-\u9fffA-Za-z]{2,12}\s*出发|"
    r"从(?:国内|国外|内地|境外)?\s*[\u4e00-\u9fffA-Za-z]{2,12}\s*出发|"
    r"改成|改为|换成|不要从|别从|"
    r"[\u4e00-\u9fff]{2,12}\s*飞\s*[\u4e00-\u9fff]{2,12}|"
    r"再(?:到|至)\s*[\u4e00-\u9fff]{2,12}|"
    r"(?:改|变成|换成)\s*\d+\s*日|"
    r"不是\s*\d+\s*日"
    r")"
)

# 攻略帧 READY 时，本轮带修正/补充线索 → 续办优先于澄清（不要求用户重复目的地）
_GUIDE_RESUME_CUE_RE = re.compile(
    r"(?:没有|没|未)(?:安排|包含|规划|写到|写|去到|排在)|"
    r"再加|增加|加上|补充|调整|修改|改一下|改改|重排|重新安排|"
    r"漏了|少了一天|少了.{0,3}天|"
    r"不是.{0,12}而是|应该是"
)

# 「第N天/第N日」指向已生成攻略里的某一天：复述或局部重排，而不是新任务。
_DAY_REF_CUE_RE = re.compile(r"第\s*[一二三四五六七八九十两\d]+\s*[天日]")
# 第N天 + 这些词 = 局部重排；否则只是复述/追问。
_DAY_REWORK_CUE_RE = re.compile(
    r"(?:重新规划|重新安排|重新排|重排|重做|改成|改为|换成|换一下|换个|调整|修改|"
    r"不要|去掉|删除|取消|增加|加上|补充|再安排)"
)

# 显式换题话术
_TOPIC_SWITCH_CUE_RE = re.compile(
    r"(?:换个地方|换个目的地|换个城市|换条线路|先不聊这个|不聊这个了|"
    r"问点别的|另外想去|改去(?!掉)|改成去|不玩这个了|别去那儿了|"
    r"换个目的地吧|不去了[，,].{0,8}去)"
)

# 同目的地换玩法 / 重排节点（软退粘）
_PLAY_STYLE_RESET_RE = re.compile(
    r"(?:换个玩法|换种玩法|换个排法|换个更(?:轻松|紧凑|慢|悠闲)|"
    r"重新安排|重新规划|重新排|重做一版|重排(?:一下|一版|行程)?|"
    r"别按这个顺序|景点都换|换一批景点|不要这些景点|玩法换一下)"
)

_NEW_DEST_GUIDE_RE = re.compile(
    r"(?:去|到|玩|游)\s*[\u4e00-\u9fffA-Za-z]{2,12}|"
    r"[\u4e00-\u9fffA-Za-z]{2,12}\s*(?:怎么玩|自由行|一日游|多日游|\d+\s*日游|攻略|行程)"
)

_AIRPORT_PROC_CUE_RE = re.compile(
    r"(?:航站楼|值机|安检|登机|乘机|出发层|到达层|T\s*[12]|候机|"
    r"几号门|柜台|机场怎么走|机场怎么去)"
)

# mixed 需要的「出发侧交通/航空」线索；纯玩建议不应因此升 mixed
_MIXED_TRANSPORT_CUE_RE = re.compile(
    r"(?:"
    r"从\s*(?:国内|国外|内地|境外)?\s*[\u4e00-\u9fffA-Za-z]{2,12}\s*出发|"
    r"[\u4e00-\u9fffA-Za-z]{2,12}\s*飞\s*[\u4e00-\u9fffA-Za-z]{2,12}|"
    r"航班|值机|登机|乘机|航站楼|机票|登机牌|"
    r"机场(?:里|内|怎么|如何|在哪|值机|安检)?"
    r")"
)

_TOPIC_HARD_RESET_KEYS = (
    "task_type",
    "task_goal",
    "trip_days",
    "destination",
    "city",
    "waypoints",
    "trip_legs",
    "origin",
    "play_nodes",
    "location_slots_only",
    "spot",
    "attraction",
)

_DEPART_CITY_RE = re.compile(
    r"从\s*(?:国内|国外|内地|境外)?\s*([\u4e00-\u9fffA-Za-z]{2,12})\s*出发"
)
_VAGUE = frozenset({"国内", "国外", "本地", "外地", "中国", "境外", "内地"})


def _field_corroborated(
    key: str,
    old: Any,
    raw_message: str,
    normalized_query: str = "",
) -> bool:
    """换题判定时，旧帧字段是否有本轮原话/规范化句佐证。

    有佐证 → 保留旧值；无佐证 → 显式 clear。
    显式换题话术（换个地方/改去…）出现时不采信 normalized_query：
    它是模型改写句，可能把旧主题原样带进来。
    """
    raw = raw_message or ""
    text = raw
    norm = normalized_query or ""
    if norm and not _TOPIC_SWITCH_CUE_RE.search(raw):
        text = f"{raw} {norm}"

    def hits(x: Any) -> bool:
        s = str(x or "").strip()
        if not s:
            return False
        if s in text:
            return True
        return any(
            _place_overlaps(s, tok)
            for tok in re.findall(r"[\u4e00-\u9fffA-Za-z]{2,16}", text)
        )

    if key == "trip_legs" and isinstance(old, (list, tuple)):
        return any(
            isinstance(leg, dict) and (hits(leg.get("from")) or hits(leg.get("to")))
            for leg in old
        )
    if isinstance(old, (list, tuple)):
        return any(hits(x) for x in old)
    return hits(old)


def is_slot_fill_or_correction(raw_message: str) -> bool:
    q = (raw_message or "").strip()
    if not q:
        return False
    return bool(_SLOT_FILL_OR_CORR_RE.search(q))


def is_play_style_reset(raw_message: str) -> bool:
    """同城/同任务下重排玩法：清 play_nodes，不整帧换题。"""
    return bool(_PLAY_STYLE_RESET_RE.search(raw_message or ""))


def has_airport_procedure_cue(raw_message: str) -> bool:
    return bool(_AIRPORT_PROC_CUE_RE.search(raw_message or ""))


def has_mixed_transport_cue(raw_message: str) -> bool:
    """本轮是否具备 mixed 所需的出发侧交通/航空线索。"""
    raw = raw_message or ""
    if has_airport_procedure_cue(raw) or has_explicit_airport(raw):
        return True
    return bool(_MIXED_TRANSPORT_CUE_RE.search(raw))


def should_demote_mixed_to_travel(
    raw_message: str,
    slots: dict[str, Any] | None = None,
) -> bool:
    """
    纯目的地游玩/建议被误标 mixed 时降回 travel。
    有出发飞/机场/航站线索或机场槽则不降。

    ⚠️ **本函数不是流水线在用的那个**。`app/graph/pipeline.py` 导入的是
    `app.intent_guards.should_demote_mixed_to_travel`（同名不同实现）。
    改判定逻辑请改 intent_guards 那份，否则改不动线上行为。
    """
    raw = (raw_message or "").strip()
    if not raw:
        return False
    if has_mixed_transport_cue(raw):
        return False
    s = slots if isinstance(slots, dict) else {}
    if str(s.get("airport_code") or "").strip() or str(s.get("airport_name") or "").strip():
        return False
    origin = str(s.get("origin") or "").strip()
    # 槽里已有出发地且问句像联程续写时保留 mixed（短追问）
    if origin and re.search(r"(?:飞|出发|转机|经停|到)", raw):
        return False
    return True


def _place_overlaps(a: str, b: str) -> bool:
    a = (a or "").strip()
    b = (b or "").strip()
    if not a or not b:
        return False
    return a == b or a in b or b in a


def is_explicit_topic_switch(
    raw_message: str,
    prior_slots: dict[str, Any] | None,
    *,
    route: str = "",
) -> bool:
    """
    显式换题：新主题锚点或域切换，应退掉 travel_guide 粘性与旧帧槽。
    纯出发/天数纠错不视为换题。
    """
    raw = (raw_message or "").strip()
    if not raw:
        return False
    prior = prior_slots or {}
    if not prior_task_type(prior) and not (
        prior.get("destination") or prior.get("city") or prior.get("play_nodes")
    ):
        return False

    if _TOPIC_SWITCH_CUE_RE.search(raw):
        return True
    if has_airport_procedure_cue(raw) or has_explicit_airport(raw):
        return True
    if route == "chat":
        return True

    # 纯地点槽纠错（无换题话术）→ 不换题
    if is_slot_fill_or_correction(raw) and not _NEW_DEST_GUIDE_RE.search(raw):
        return False
    if is_slot_fill_or_correction(raw) and not _GUIDE_SEED_RE.search(raw):
        # 「从上海出发到胡志明到芽庄」含到X，但是续写旧线；用锚点重叠再判
        pass

    from app.graph.topic_gate import places_from_text, play_cities_from_slots

    turn_places = places_from_text(raw)
    # 抽不出有效地点 → 默认不换题（宁可续办错，不要清帧错）。
    # 假地点（整句残片）已在 places_from_text 里被词典校验过滤。
    if not turn_places:
        return False
    # 旧主题锚点：游玩城 + 目的/主城/出发地 + 路点 + 游玩节点。
    # 只比游玩城不够：帧里 city/play_nodes 可能带着用户正在说的地方
    # （s_ed22 #6：destination=九寨沟、city=川西，用户说的是川西）。
    anchors = play_cities_from_slots(prior)
    for k in ("destination", "city", "origin"):
        v = str(prior.get(k) or "").strip()
        if v and v not in anchors:
            anchors.append(v)
    for k in ("waypoints", "play_nodes"):
        v = prior.get(k)
        if isinstance(v, (list, tuple)):
            for x in v:
                p = str(x or "").strip()
                if p and p not in anchors:
                    anchors.append(p)
    if not anchors:
        return False
    # 本轮点名地点与旧主题锚点有重叠 → 是续办/纠错，不是换题
    if any(_place_overlaps(p, c) for p in turn_places for c in anchors):
        return False
    origin = str(prior.get("origin") or "").strip()
    # 只点了旧出发地也不算换题
    if origin and all(_place_overlaps(p, origin) for p in turn_places):
        return False
    if _GUIDE_SEED_RE.search(raw) or _NEW_DEST_GUIDE_RE.search(raw):
        return True
    return False


def topic_switch_reset_patch(
    *,
    keep: dict[str, Any] | None = None,
    clear_airport: bool = False,
) -> dict[str, Any]:
    """硬退粘：清空任务帧与旧游玩/地点槽；keep 为本轮已抽出的新值。

    不再写 None：保留键走 set，需要清空的键进显式 ``$clear``。
    """
    keep = {k: v for k, v in dict(keep or {}).items() if not _is_empty_value(v)}
    clear = [k for k in _TOPIC_HARD_RESET_KEYS if k not in keep]
    if clear_airport:
        clear.extend(k for k in ("airport_code", "airport_name", "airport", "iata", "code") if k not in keep)
    patch: dict[str, Any] = dict(keep)
    if clear:
        patch["$clear"] = clear
    return patch


def play_style_reset_patch() -> dict[str, Any]:
    """软退粘：只丢游玩节点序列与 location_only 标记。"""
    return {"$clear": ["play_nodes", "location_slots_only"]}


def _is_empty_value(v: Any) -> bool:
    return v is None or v == "" or v == [] or v == {}


def is_trip_origin_not_terminal_depart(query: str) -> bool:
    """旅游出发纠错 / 联程飞，且无航站流程线索 → 勿走「国内出发乘机」航空答。"""
    q = query or ""
    # 16日测试问题：「充电宝能带上飞机吗」里的「带上…飞机」不是航段纠错，
    # 安检/携带规定必须留在航空域（否则会被 travel 接走）。
    from app.graph.capabilities import _is_security_policy_query

    if _is_security_policy_query(q):
        return False
    if has_airport_procedure_cue(q) or has_explicit_airport(q):
        return False
    if is_slot_fill_or_correction(q):
        return True
    # 「从国内出发」短句（无「不是」）
    return bool(
        re.search(
            r"从(?:国内|国外|内地|境外)\s*[\u4e00-\u9fffA-Za-z]{0,12}\s*出发",
            q,
        )
    )


def extract_affirmative_origin_city(raw_message: str) -> str:
    """从「从国内上海出发 / 从上海出发」抽具体城；模糊词返回空。"""
    t = re.sub(r"不是(?:从)?\s*[\u4e00-\u9fffA-Za-z]{2,12}\s*出发", " ", raw_message or "")
    matches = list(_DEPART_CITY_RE.finditer(t))
    if not matches:
        m_fly = re.search(
            r"(?:是|从)?\s*([\u4e00-\u9fffA-Za-z]{2,12})\s*飞\s*",
            t,
        )
        if m_fly:
            cand = m_fly.group(1)
            return "" if cand in _VAGUE else cand
        return ""
    cand = matches[-1].group(1).strip()
    return "" if cand in _VAGUE else cand


def prior_task_type(slots: dict[str, Any] | None) -> str:
    return str((slots or {}).get("task_type") or "").strip()


def prior_task_goal(slots: dict[str, Any] | None) -> str:
    return str((slots or {}).get("task_goal") or "").strip()


def is_day_followup(raw_message: str) -> bool:
    """「第三日去哪里」这类指向已生成攻略某一天的追问。"""
    return bool(_DAY_REF_CUE_RE.search(raw_message or ""))


def day_focus_from(raw_message: str) -> int | None:
    from app.travel.query_intent import parse_day_reference

    return parse_day_reference(raw_message or "")


def day_scope_mode(raw_message: str) -> str:
    """第N天轮次的作答范围：ask=复述该天；rework=重排该天（整份重出）。"""
    raw = raw_message or ""
    if not is_day_followup(raw):
        return ""
    return "rework" if _DAY_REWORK_CUE_RE.search(raw) else "ask"


def is_guide_resume_priority(
    raw_message: str,
    prior_slots: dict[str, Any] | None,
) -> bool:
    """攻略帧有效且本轮带修正线索 → 续办优先于澄清。

    命中时：
      - 继承帧内 destination/city，不要求用户重复目的地；
      - 不因换题判定清空帧槽位与 pending_task_entry。
    显式换题话术、航站流程/机场线索仍优先走换题或航空。
    """
    raw = (raw_message or "").strip()
    prior = dict(prior_slots or {})
    frame = prior.get("task_frame")
    if not isinstance(frame, dict) and "intent" in prior and isinstance(prior.get("slots"), dict):
        # 直接传入帧本身（{intent,status,slots}）时也支持
        frame = prior
    if isinstance(frame, dict):
        # 帧内槽位作为扁平槽位的兜底（Ingest 前后扁平槽可能已被清）
        for k, v in dict(frame.get("slots") or {}).items():
            prior.setdefault(k, v)
    if not raw:
        return False
    if not (
        prior.get("destination") or prior.get("city") or prior.get("play_nodes")
    ):
        return False
    if not (_GUIDE_RESUME_CUE_RE.search(raw) or is_day_followup(raw)):
        return False
    if has_airport_procedure_cue(raw) or has_explicit_airport(raw):
        return False
    if _TOPIC_SWITCH_CUE_RE.search(raw):
        return False
    return True


def should_sticky_travel_guide(
    *,
    prior_slots: dict[str, Any] | None,
    raw_message: str,
    route: str,
) -> bool:
    """
    上文已是攻略任务，本轮只是出发/槽位纠错，且无航站流程线索 → 粘住 travel。
    显式换题时不粘；换玩法仍可粘（同目的地，仅清节点）。
    续办优先（帧有效 + 修正线索）压过换题判定。
    """
    if prior_task_type(prior_slots) != TASK_TRAVEL_GUIDE:
        return False
    if has_airport_procedure_cue(raw_message) or has_explicit_airport(raw_message):
        return False
    # chat 身份问不粘
    if route == "chat":
        return False
    if is_guide_resume_priority(raw_message, prior_slots):
        return True
    if is_explicit_topic_switch(raw_message, prior_slots, route=route):
        return False
    if not is_slot_fill_or_correction(raw_message) and not is_play_style_reset(raw_message):
        return False
    return True


def _trip_days_from_slots_or_text(
    slots: dict[str, Any] | None,
    *texts: str,
) -> int:
    """本轮文本显式天数优先于继承槽位（「东京大版7日游」不能被旧 trip_days=5 压住）。"""
    from app.travel.query_intent import parse_trip_days

    raw_days = (slots or {}).get("trip_days")
    try:
        n = int(raw_days) if raw_days is not None else 0
    except (TypeError, ValueError):
        n = 0
    for t in texts:
        d = parse_trip_days(t or "")
        if d is not None and d >= 2:
            return min(d, 10)
    if n >= 2:
        return min(n, 10)
    return 0


def continue_guide_normalized(
    *,
    raw_message: str,
    prior_slots: dict[str, Any] | None,
    origin_city: str = "",
    location_slots_only: bool = False,
) -> str:
    """纠错轮检索句：地点槽-only 时保留游玩节点序列，只改交通向表述。"""
    goal = prior_task_goal(prior_slots)
    dest = str((prior_slots or {}).get("destination") or (prior_slots or {}).get("city") or "").strip()
    origin = (origin_city or extract_affirmative_origin_city(raw_message) or "").strip()
    # 本轮文本显式给了天数（如「7日游」）时，续办句也按新天数，别回带旧 goal 的 5 天。
    days = _trip_days_from_slots_or_text(prior_slots, raw_message)
    m_goal_days = re.search(r"\d+\s*日", goal or "")
    goal_days = int(re.sub(r"\D", "", m_goal_days.group(0))) if m_goal_days else 0
    if days >= 2 and goal_days >= 2 and days != goal_days:
        goal = re.sub(r"\d+\s*日(?:游)?", f"{days}日游", goal, count=1)
    play_nodes = (prior_slots or {}).get("play_nodes")
    node_bits = ""
    if isinstance(play_nodes, list) and play_nodes:
        node_bits = "、".join(str(x).strip() for x in play_nodes if str(x).strip())[:80]
    bits: list[str] = []
    if origin:
        bits.append(f"从{origin}出发")
    if location_slots_only:
        if goal:
            bits.append(f"沿用原{goal}游玩节点顺序")
        elif dest:
            bits.append(f"沿用原{dest}游玩节点顺序")
        else:
            bits.append("沿用上文游玩节点顺序")
        if node_bits:
            bits.append(f"游玩节点序列保持为{node_bits}")
        bits.append("仅更新出发/交通衔接，勿重排或替换游玩景点顺序")
        if days >= 2:
            bits.append(f"仍完整输出{days}日逐日行程（第1天到第{days}天）")
        else:
            bits.append("仍完整输出逐日行程")
        return "，".join(bits)
    # 第N天追问：「第三日去哪里」要复述那天，不是重新规划整份；只有带重排词才整份重出。
    day_ref = day_focus_from(raw_message)
    if day_ref is not None and is_day_followup(raw_message):
        mode = day_scope_mode(raw_message)
        play_nodes = (prior_slots or {}).get("play_nodes")
        node_bits = ""
        if isinstance(play_nodes, list) and play_nodes:
            node_bits = "、".join(str(x).strip() for x in play_nodes if str(x).strip())[:80]
        bits = [f"用户问的是已给攻略的第{day_ref}天"]
        if node_bits:
            bits.append(f"已知游玩节点序列为{node_bits}")
        if mode == "rework":
            bits.append(f"请整份重出{dest or ''}攻略，只重排第{day_ref}天的游玩节点与时段安排，其余天保持原样")
        else:
            bits.append(f"请只复述并细化第{day_ref}天的行程（上午/下午/晚上与实用提示），不要整份重排，也不要改变总天数")
        return "，".join(b for b in bits if b)
    if goal:
        bits.append(f"重新规划{goal}")
    elif dest:
        bits.append(f"重新规划{dest}行程攻略")
    else:
        bits.append("按上文目的地重新规划旅游攻略")
    if days >= 2:
        bits.append(f"请完整输出{days}日逐日行程（第1天到第{days}天，勿省略中间天）")
    else:
        bits.append("请完整输出逐日行程攻略（勿只改出发段或两三段概括）")
    return "，".join(bits)


def infer_task_type(
    *,
    route: str,
    raw_message: str,
    normalized_query: str = "",
    prior_slots: dict[str, Any] | None = None,
    sticky_guide: bool = False,
) -> str:
    if sticky_guide:
        return TASK_TRAVEL_GUIDE
    if route == "chat":
        return TASK_CHAT
    if route == "aviation":
        return TASK_AVIATION
    # 地点清单推荐：不升 travel_guide，避免与攻略模板互抢
    from app.travel.query_intent import is_explicit_guide_query, is_spot_list_query

    if route in {"travel", "mixed"} and is_spot_list_query(raw_message):
        if not is_explicit_guide_query(raw_message):
            return TASK_TRAVEL_SPOT
    blob = f"{raw_message or ''} {normalized_query or ''}"
    if route in {"travel", "mixed"} and (
        _GUIDE_SEED_RE.search(blob) or prior_task_type(prior_slots) == TASK_TRAVEL_GUIDE
    ):
        # 纠错轮无攻略词但上文是 guide → 仍记 guide
        if _GUIDE_SEED_RE.search(blob) or is_slot_fill_or_correction(raw_message):
            return TASK_TRAVEL_GUIDE
        if prior_task_type(prior_slots) == TASK_TRAVEL_GUIDE:
            return TASK_TRAVEL_GUIDE
    if route == "mixed":
        return TASK_MIXED
    if route == "travel":
        return TASK_TRAVEL_SPOT
    return prior_task_type(prior_slots) or TASK_TRAVEL_SPOT


def infer_task_goal(
    *,
    raw_message: str,
    normalized_query: str,
    prior_slots: dict[str, Any] | None,
    task_type: str,
    sticky_guide: bool,
) -> str:
    if sticky_guide:
        prior_goal = prior_task_goal(prior_slots)
        # 本轮点了新天数（「7日游」）时以本轮为准，别把旧 goal 的 5 天带回来。
        new_days = _trip_days_from_slots_or_text(None, raw_message, normalized_query)
        if new_days >= 2 and _trip_days_from_slots_or_text(None, prior_goal) not in (0, new_days):
            return (normalized_query or raw_message or "").strip()[:80]
        return prior_goal or (normalized_query or raw_message or "").strip()[:80]
    if task_type != TASK_TRAVEL_GUIDE:
        # 换题非攻略：可清空
        if task_type in {TASK_AVIATION, TASK_CHAT}:
            return ""
        return prior_task_goal(prior_slots) if is_slot_fill_or_correction(raw_message) else ""
    if _GUIDE_SEED_RE.search(raw_message or "") or _GUIDE_SEED_RE.search(normalized_query or ""):
        # 新开攻略：优先本轮
        text = (normalized_query or raw_message or "").strip()
        return text[:80]
    return prior_task_goal(prior_slots) or (normalized_query or raw_message or "").strip()[:80]


def apply_sticky_travel_guide(
    *,
    route: str,
    route_confidence: float,
    normalized_query: str,
    slots: dict[str, Any],
    slots_patch: dict[str, Any] | None,
    prior_slots: dict[str, Any] | None,
    raw_message: str,
    location_slots_only: bool = False,
) -> tuple[str, float, str, dict[str, Any], dict[str, Any], list[str]]:
    """
    纠错轮粘住 travel。返回
    (route, confidence, normalized, slots, slots_patch, tags).
    location_slots_only：只换地点槽时保留游玩节点序列。
    """
    tags: list[str] = []
    resume_priority = is_guide_resume_priority(raw_message, prior_slots)
    topic_switch = is_explicit_topic_switch(
        raw_message, prior_slots, route=route
    )
    # 续办优先：帧有效 + 修正线索 → 不按换题处理，继承帧内目的地。
    if topic_switch and resume_priority:
        topic_switch = False
        tags.append("guide_resume_priority")
    play_reset = is_play_style_reset(raw_message)
    # 第N天轮次：重排只限那一天，不能整帧清节点（其余天要保留）。
    if is_day_followup(raw_message):
        play_reset = False
    sticky = should_sticky_travel_guide(
        prior_slots=prior_slots, raw_message=raw_message, route=route
    )
    patch = dict(slots_patch or {})
    out_slots = dict(slots or {})
    origin = extract_affirmative_origin_city(raw_message)
    loc_only = bool(location_slots_only or out_slots.get("location_slots_only"))
    if play_reset or topic_switch:
        loc_only = False

    if topic_switch:
        tags.append("topic_switch_unstick")
        # 佐证保留：被本轮 patch / 原话 / normalized 佐证的字段保留，
        # 其余显式 clear。避免「换个问法就把目的地冲掉」。
        keep: dict[str, Any] = {}
        for k in (
            "origin",
            "destination",
            "city",
            "waypoints",
            "trip_legs",
            "spot",
            "attraction",
            "task_type",
            "task_goal",
            "trip_days",
            "airport_code",
            "airport_name",
        ):
            v = patch.get(k)
            if not _is_empty_value(v):
                keep[k] = v
                continue
            old = (prior_slots or {}).get(k)
            if _is_empty_value(old):
                continue
            if _field_corroborated(k, old, raw_message, normalized_query):
                keep[k] = old
        if origin and "origin" not in keep:
            keep["origin"] = origin
        reset = topic_switch_reset_patch(
            keep=keep,
            clear_airport=not has_explicit_airport(raw_message),
        )
        patch.update(reset)
        out_slots = apply_slots_patch(out_slots, reset)

    if play_reset and not topic_switch:
        tags.append("play_style_reset")
        reset = play_style_reset_patch()
        patch.update(reset)
        out_slots = apply_slots_patch(out_slots, reset)

    if sticky:
        tags.append("route_sticky_travel_guide")
        route = "travel"
        route_confidence = max(float(route_confidence or 0), 0.9)
        normalized_query = continue_guide_normalized(
            raw_message=raw_message,
            prior_slots=prior_slots,
            origin_city=origin,
            location_slots_only=loc_only and not play_reset,
        )
        if loc_only and not play_reset:
            tags.append("sticky_location_slots_only")
        # 非点名机场时清掉误写的机场槽，避免 dispatch 进 aviation 语义
        if not has_explicit_airport(raw_message):
            airport_keys = [
                k
                for k in ("airport_code", "airport_name", "airport", "iata", "code")
                if k in out_slots or k in patch
            ]
            if airport_keys:
                patch = merge_slots_patches(patch, {"$clear": airport_keys})
            for k in airport_keys:
                out_slots.pop(k, None)
        if origin:
            patch["origin"] = origin
            out_slots["origin"] = origin
        # 保留上文游玩地、天数；换玩法时不保留 play_nodes
        keep_keys = ["destination", "city", "waypoints", "trip_legs", "trip_days"]
        if not play_reset:
            keep_keys.append("play_nodes")
        for k in keep_keys:
            if not out_slots.get(k) and (prior_slots or {}).get(k):
                out_slots[k] = (prior_slots or {}).get(k)
                if k not in patch:
                    patch[k] = out_slots[k]

    task_type = infer_task_type(
        route=route,
        raw_message=raw_message,
        normalized_query=normalized_query,
        prior_slots=prior_slots,
        sticky_guide=sticky,
    )
    task_goal = infer_task_goal(
        raw_message=raw_message,
        normalized_query=normalized_query,
        prior_slots=prior_slots,
        task_type=task_type,
        sticky_guide=sticky,
    )
    out_slots["task_type"] = task_type
    patch["task_type"] = task_type
    if task_goal:
        out_slots["task_goal"] = task_goal
        patch["task_goal"] = task_goal
    elif task_type in {TASK_AVIATION, TASK_CHAT}:
        out_slots.pop("task_goal", None)
        patch = merge_slots_patches(patch, {"$clear": ["task_goal"]})

    # 攻略任务写入/保留 trip_days，供 travel 收尾强制逐日版式。
    # 第N天轮次是定向操作：总天数一律沿用旧帧，禁止把「第三天」当成「总共3天」。
    day_ref = day_focus_from(raw_message)
    if task_type == TASK_TRAVEL_GUIDE and day_ref is not None:
        prior_days = int((prior_slots or {}).get("trip_days") or 0)
        if prior_days >= 2:
            out_slots["trip_days"] = prior_days
            patch["trip_days"] = prior_days
        out_slots["day_focus"] = day_ref
        out_slots["day_scope_mode"] = day_scope_mode(raw_message)
        patch["day_focus"] = day_ref
        patch["day_scope_mode"] = out_slots["day_scope_mode"]
    elif task_type == TASK_TRAVEL_GUIDE:
        days = _trip_days_from_slots_or_text(
            out_slots, task_goal, normalized_query, raw_message
        )
        if days >= 2:
            out_slots["trip_days"] = days
            patch["trip_days"] = days
        if "day_focus" in out_slots:
            out_slots.pop("day_focus", None)
            patch = merge_slots_patches(patch, {PATCH_CLEAR_KEY: ["day_focus", "day_scope_mode"]})

    return route, route_confidence, normalized_query, out_slots, patch, tags


# 攻略任务帧要记住的地点/玩法键；只有本轮显式改动（turn/branch patch）才覆盖旧值。
_TRAVEL_FRAME_KEYS = (
    "origin",
    "destination",
    "city",
    "waypoints",
    "trip_legs",
    "trip_days",
    "spot",
    "play_nodes",
    "task_goal",
    "task_type",
    "day_focus",
    "day_scope_mode",
    "itinerary_days",
)


def _empty_slot_value(v: Any) -> bool:
    return v is None or v == "" or v == [] or v == {}


def merge_travel_guide_frame(
    prior_frame: dict[str, Any] | None,
    *,
    slots: dict[str, Any] | None,
    turn_patch: dict[str, Any] | None = None,
    branch_patch: dict[str, Any] | None = None,
    raw_message: str = "",
    original_query: str = "",
) -> dict[str, Any]:
    """攻略生成成功后更新 STM task_frame（增量）。

    规则：
      - 只有本轮显式写入的键（Ingest slots_patch / 支线 slots_patch）才覆盖旧帧；
        否定句已在 `slots` 里被清掉 → 帧里对应键也删除。
      - 未被本轮触碰的键一律保留旧值，避免「换个问法就把目的地冲掉」。
      - 攻略正文抽出的 play_nodes 由支线 patch 提供，优先于帧里的旧节点序列。
    """
    from app.graph.task_frame_cap import TaskFrame

    merged_slots = dict(slots or {})
    patch_raw: dict[str, Any] = {}
    for src in (turn_patch or {}, branch_patch or {}):
        if isinstance(src, dict):
            # 内部来源仍可能用 None 表示清空：在边界处收口成显式 $clear
            patch_raw = merge_slots_patches(patch_raw, finalize_patch(src))
    patch = patch_raw
    clear_keys = set(patch.get(PATCH_CLEAR_KEY) or [])

    prior = (
        TaskFrame.from_slot(prior_frame)
        if isinstance(prior_frame, dict) and prior_frame
        else None
    )
    frame_slots: dict[str, Any] = dict(prior.slots) if prior else {}

    for key in _TRAVEL_FRAME_KEYS:
        if key == "play_nodes" and not _empty_slot_value((branch_patch or {}).get(key)):
            # 本轮攻略正文抽出的新节点序列最准
            frame_slots[key] = list((branch_patch or {})[key])
            continue
        if key in clear_keys:
            frame_slots.pop(key, None)
            continue
        if key in patch:
            val = merged_slots.get(key)
            if _empty_slot_value(val):
                frame_slots.pop(key, None)
            else:
                frame_slots[key] = val
        elif key not in frame_slots:
            val = merged_slots.get(key)
            if not _empty_slot_value(val):
                frame_slots[key] = val

    frame = prior or TaskFrame(intent="cap_travel_guide")
    frame.intent = "cap_travel_guide"
    frame.cap_id = "cap_travel_guide"
    frame.domain = "travel"
    frame.slots = frame_slots
    frame.subject = str(frame_slots.get("destination") or frame_slots.get("city") or "")
    frame.status = "PENDING"
    frame.refresh()  # destination 被否定且未补新值 → PENDING，等下一轮补槽

    ctx = dict(frame.context)
    correction = is_slot_fill_or_correction(raw_message)
    if not correction or not ctx.get("original_query"):
        ctx["original_query"] = (original_query or raw_message or "").strip() or ctx.get("original_query", "")
    ctx["last_user_input"] = raw_message
    ctx["last_route"] = "cap_travel_guide"
    frame.context = ctx
    return frame.to_slot()
