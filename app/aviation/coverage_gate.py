"""机场业务覆盖门控。

判定前提：用户问题里是否明确点名了哪一个机场。
- 强业务（门号/责任/办理/收费等）+ 该场未录入 → 未入库安抚，不编造。
- 软性（累、空档、生活化求助）→ 可按一般经验合理推测建议，并标明非官方。
- soft 且明确出机场生活向 → 可旁路 travel。
"""

from __future__ import annotations

import re
from typing import Literal

from app.memory.context import LATEST_FOCUS_HINT, LATEST_USER_SEP

AviationHardness = Literal["hard", "soft"]

SOOTHE_FOCUS_HINT = (
    "你的首要任务是回答最新提问；"
    "与最新提问矛盾的地点/机场/区域/身体状况/行李约束等历史信息一律作废，禁止复提或拼接到本轮。"
)

# 强业务：必须依赖业务库的精确事实（门号/责任/办理点等）
_HARD_RE = re.compile(
    r"(?:"
    r"几号门|几号口|哪个门|哪个口|哪号门|"
    r"办理|柜台|值机岛|服务台|问讯处|"
    r"代跑腿|代运|行李寄[存送]|行李额|托运规定|"
    r"弄丢|算谁的|责任|赔偿|理赔|"
    r"安检规定|禁运|携带规定|"
    r"贵宾[厅室]怎么办理|休息室怎么办理|"
    r"收费标准|多少钱一[次小时]"
    r")"
)

# 软性：转机空档/情绪陪伴/生活化求助（可合理推测，不依赖精确业务库）
_SOFT_RE = re.compile(
    r"(?:"
    r"转机|中转|空档|几个小时|"
    r"不想睡觉|怎么打发|附近|"
    r"村子|村镇|镇子|小镇|"
    r"小吃|便宜吃|当地吃|"
    r"走路就能|不用打车|步行可达|"
    r"周边逛|附近转转|"
    r"好累|好困|太累|躺一会|睡一会|"
    r"怕错过|怕误机|陪我聊|聊会天|"
    r"能不能|可不可以|有没有办法|怎么办才好"
    r")"
)

# 仅当明确「出机场找地方」时才旁路 travel；楼内疲劳/空档抱怨只安抚
_OUT_OF_AIRPORT_TRAVEL_RE = re.compile(
    r"(?:"
    r"村子|村镇|镇子|小镇|附近(?:有什么|转转|逛)|周边逛|"
    r"怎么打发|找个.{0,8}(?:吃|逛|玩)|"
    r"走路就能|不用打车|步行可达|"
    r"小吃|便宜吃|当地吃|机场附近"
    r")"
)

_AIRPORT_PHRASE_RE = re.compile(
    r"([\u4e00-\u9fff]{2,12}(?:国际)?机场|[A-Za-z]{3}\s*机场)"
)

# 常见机场别名（未必在 KB）；用于「点名了机场但未入库」检测
_WELL_KNOWN_AIRPORT = re.compile(
    r"(?:"
    r"浦东|虹桥|白云|咸阳|首都|大兴|双流|天府|"
    r"萧山|禄口|长水|凤凰|美兰|周水子|遥墙|"
    r"地窝堡|河东|龙嘉|流亭|新郑|天河|黄花"
    r")(?:国际)?机场?"
)


def has_explicit_airport(query: str) -> bool:
    """用户是否明确点名了哪一个机场（全称/别名/IATA 称呼）。"""
    q = query or ""
    return bool(_AIRPORT_PHRASE_RE.search(q) or _WELL_KNOWN_AIRPORT.search(q))


def classify_aviation_hardness(query: str) -> AviationHardness:
    """
    在用户明确点名机场的前提下分流：
    - hard 优先：强业务精确事实 → 未入库则安抚、不编造；
    - soft：生活化/情绪/空档 → 可合理推测建议；
    - 点名了机场但无 soft 线索（设施位置等）→ hard；
    - 未点名机场且无 hard → soft。
    """
    q = query or ""
    hard = bool(_HARD_RE.search(q))
    soft = bool(_SOFT_RE.search(q))
    if hard:
        return "hard"
    if soft:
        return "soft"
    if has_explicit_airport(q):
        return "hard"
    return "soft"


def extract_airport_mention(query: str) -> str:
    """抽出用户点名的机场称呼，供安抚话术使用。"""
    q = (query or "").strip()
    if not q:
        return ""
    # 优先常见机场别名，避免「也不是要在机场」误匹配
    m = _WELL_KNOWN_AIRPORT.search(q)
    if m:
        name = m.group(0).strip()
        return name if name.endswith("机场") else f"{name}机场"
    cands: list[str] = []
    for mm in _AIRPORT_PHRASE_RE.finditer(q):
        name = mm.group(1).strip()
        if any(bad in name for bad in ("不是", "要在", "住那", "那个", "什么")):
            continue
        cands.append(name)
    if not cands:
        return ""
    cands.sort(key=lambda x: (("国际" in x), len(x)), reverse=True)
    return cands[0]


def should_handoff_travel_on_kb_miss(query: str) -> bool:
    """
    soft 且机场未入库时：仅明确出机场生活向才旁路 travel。
    「转机还有几小时、好累」等楼内情绪/空档 → 不 handoff，走共情安抚。
    """
    q = query or ""
    if not _OUT_OF_AIRPORT_TRAVEL_RE.search(q):
        return False
    # 明确楼内设施/睡眠舱等仍留在 aviation 安抚或检索
    if re.search(r"休息区|插座|饮水|按摩椅|睡眠舱|胶囊|贵宾|航站楼内", q):
        return False
    return True


def query_mentions_unresolved_airport(query: str, *, resolved_from_query: bool) -> bool:
    """
    本轮话里明确点了机场，但未能从问句解析出入库 code。
    此时禁止再用 slots/history 里的旧场顶替。
    """
    if resolved_from_query:
        return False
    return has_explicit_airport(query)


# 一城多场/常见场区分词：用于换场检测（与 service._AIRPORT_DISTINGUISHERS 对齐）
_AIRPORT_TOPIC_KEYS = (
    "虹桥",
    "浦东",
    "大兴",
    "首都",
    "白云",
    "咸阳",
    "双流",
    "天府",
    "萧山",
    "禄口",
    "长水",
    "美兰",
    "凤凰",
    "周水子",
    "遥墙",
    "地窝堡",
    "河东",
    "龙嘉",
    "流亭",
    "新郑",
    "天河",
    "黄花",
)


def airport_topic_keys(text: str) -> set[str]:
    """从文本抽出可比对的机场主题键（别名短词）。"""
    t = text or ""
    keys: set[str] = {name for name in _AIRPORT_TOPIC_KEYS if name in t}
    mention = extract_airport_mention(t)
    if mention:
        for name in _AIRPORT_TOPIC_KEYS:
            if name in mention:
                keys.add(name)
    return keys


def airport_topic_switched(
    query: str,
    *,
    summary: str = "",
    history: list[dict[str, str]] | None = None,
) -> bool:
    """
    本轮点名机场，且摘要/近轮出现其它机场 → True（换场/冲突）。
    本轮未点名机场时不判换场（允许续问沿用旧上下文）。
    """
    turn = airport_topic_keys(query)
    if not turn:
        return False
    ctx_parts: list[str] = []
    if (summary or "").strip():
        ctx_parts.append(summary)
    for msg in list(history or []):
        c = str((msg or {}).get("content") or "").strip()
        if c:
            ctx_parts.append(c)
    ctx = airport_topic_keys("\n".join(ctx_parts))
    if not ctx:
        return False
    return bool(ctx - turn)


def prepare_soothe_memory(
    query: str,
    *,
    history: list[dict[str, str]] | None = None,
    summary: str = "",
) -> tuple[list[dict[str, str]], str, bool]:
    """
    安抚用记忆：
    - 本轮明确点名机场 → 不注入近轮全文（避免旧区/旧伤拼进新问）；
    - 摘要若含其它机场 → 作废。
    返回 (history, summary, cleared)。
    """
    hist = list(history or [])
    summ = (summary or "").strip()
    turn = airport_topic_keys(query)
    if not turn:
        return hist, summ, False

    cleared = False
    if summ and (airport_topic_keys(summ) - turn):
        summ = ""
        cleared = True
    # 点名机场的安抚轮：丢掉近轮，切断换场后的约束污染与错误回复回写放大
    if hist:
        hist = []
        cleared = True
    return hist, summ, cleared


def _soothe_history_snippet(history: list[dict[str, str]] | None) -> str:
    bits: list[str] = []
    for msg in list(history or [])[-4:]:
        role = str((msg or {}).get("role") or "").strip() or "user"
        content = str((msg or {}).get("content") or "").strip()
        if not content:
            continue
        bits.append(f"{role}: {content[:160]}")
    return "\n".join(bits) if bits else ""


def build_soothe_user_prompt(
    *,
    query: str,
    airport_label: str = "",
    history: list[dict[str, str]] | None = None,
    stm_summary: str = "",
    hardness: AviationHardness | str = "hard",
) -> tuple[str, bool]:
    """拼装安抚 user 载荷；换场/点名机场时已过滤记忆。返回 (prompt, memory_cleared)。"""
    hist, summ, cleared = prepare_soothe_memory(
        query, history=history, summary=stm_summary
    )
    mode = "soft" if hardness == "soft" else "hard"
    mode_hint = (
        "偏生活化/情绪：可按一般机场经验给稳妥建议，标明非官方。"
        if mode == "soft"
        else "缺可靠细则：别编精确柜台门号责任价格；答不出就自然引导现场工作人员。"
    )
    parts: list[str] = [
        f"用户点名的机场：{airport_label or '（未明确）'}",
        f"写作提示：{mode_hint}",
    ]
    if summ:
        parts.append(f"[会话摘要]\n{summ[:120]}")
    recent = _soothe_history_snippet(hist)
    if recent:
        parts.append(f"[最近对话]\n{recent}")
    parts.append(f"{LATEST_USER_SEP}\n{(query or '').strip()}")
    parts.append(SOOTHE_FOCUS_HINT)
    parts.append(LATEST_FOCUS_HINT)
    parts.append("请用自然口语直接回应用户这一轮，不要念条目。")
    return "\n\n".join(parts), cleared


_LUGGAGE_BIZ_RE = re.compile(r"行李(?:打包|寄存|寄送|托运)|打包服务|寄存服务|存行李")
_SERVICE_BIZ_RE = re.compile(
    r"(?:有没有|是否有|怎么办理|如何办理|代跑腿|代运|弄丢|责任|几号门|办理点|收费|多少钱)"
)
_FACILITY_NAME_RE = re.compile(
    r"(休息区|饮水机|插座|座椅|睡眠舱|胶囊|按摩椅|贵宾室|母婴室|"
    r"洗手间|手推车|充电|淋浴|洗澡)"
)


_ONSITE = "建议您前去联系现场工作人员"
ONSITE_STAFF_CTA = _ONSITE


def is_onsite_staff_filler(answer: str) -> bool:
    """航空支线是否几乎只有「联系现场工作人员」填充句。"""
    a = (answer or "").strip()
    if not a:
        return True
    if a in {_ONSITE, f"{_ONSITE}。", f"{_ONSITE}！"}:
        return True
    compact = re.sub(r"[\s。！？!~～]+", "", a)
    onsite_compact = re.sub(r"[\s。！？!~～]+", "", _ONSITE)
    if compact == onsite_compact:
        return True
    # 去掉 CTA 后所剩无几
    rest = a.replace(_ONSITE, "").replace("现场工作人员", "")
    rest = re.sub(r"[\s。！？!~～、，]+", "", rest)
    return len(rest) < 6 and ("现场工作人员" in a or _ONSITE in a)


def strip_onsite_staff_cta(text: str) -> str:
    """从旅游主答里去掉误拼的航空现场 CTA。"""
    out = (text or "").replace(_ONSITE, "")
    out = re.sub(r"[。！？]*\s*建议您前去联系现场工作人员[。！？]*", "", out)
    out = re.sub(r"\n{3,}", "\n\n", out).strip()
    return out


def soothe_actionable_supplement(
    user_query: str = "",
    *,
    hardness: AviationHardness = "hard",
) -> str:
    """
    未入库/检索空补充句。
    hard：缺可靠依据 → 共情后引导现场工作人员，不编造。
    soft：可给生活化替代方向 + 风险自担提醒。
    """
    q = (user_query or "").strip()
    if hardness == "soft":
        if _LUGGAGE_BIZ_RE.search(q) or re.search(r"行李|寄存|看着|锁厕所", q):
            return (
                "更稳妥的替代一般是正规行李寄存或随身看管；"
                "把行李单独留在卫生间之类做法风险很高，遗失需自行承担责任，"
                f"{_ONSITE}。"
            )
        if re.search(r"累|困|睡|躺|空档|转机", q):
            return (
                "可以优先考虑安静座椅区、付费休息舱/胶囊仓这类替代，"
                f"具体开放与位置{_ONSITE}确认；风险与花费需您自己评估。"
            )
        return f"以上只是一般经验建议，不是该场官方规定，{_ONSITE}。"

    if not q:
        return f"具体规定我这边暂时说不准，{_ONSITE}。"
    if _LUGGAGE_BIZ_RE.search(q):
        return (
            f"不少机场有付费行李打包、寄存可以打听一下，"
            f"替代上也可以优先考虑正规寄存点；{_ONSITE}。"
        )
    fac = _FACILITY_NAME_RE.search(q)
    if fac and not re.search(r"几号门|弄丢|责任|代跑腿", q):
        name = fac.group(1)
        return f"关于具体的{name}，我暂时给不出可靠位置细节，{_ONSITE}。"
    if _SERVICE_BIZ_RE.search(q) or re.search(
        r"服务|怎么办|在哪|哪里|怎么走", q
    ):
        return f"这类具体规定我这边暂时没有可靠说明，不敢跟你瞎编，{_ONSITE}。"
    return f"具体细节我暂时说不准，{_ONSITE}。"


def append_soothe_cta_if_needed(answer: str) -> str:
    """大模型安抚正文后：仅当未提现场工作人员时轻补一句 CTA。"""
    base = (answer or "").strip()
    if not base:
        return f"{_ONSITE}。"
    if _ONSITE in base or "现场工作人员" in base:
        return base
    if base.endswith(("。", "！", "？", "~", "～")):
        return f"{base}{_ONSITE}。"
    return f"{base}。{_ONSITE}。"


def append_soothe_supplement(
    answer: str,
    user_query: str = "",
    *,
    hardness: AviationHardness = "hard",
) -> str:
    """模板兜底后追加补充句（避免重复粘贴）。

    去重只看完整 CTA（_ONSITE）。正文里若只有「现场工作人员确认」这类
    简写，不算已包含 CTA——否则会把敬语的 CTA 吞掉，导致输出缺少
    「建议您前去联系现场工作人员」这一固定引导。
    """
    base = (answer or "").strip()
    tip = soothe_actionable_supplement(user_query, hardness=hardness)
    if not tip:
        return base
    if tip in base or _ONSITE in base:
        return base
    if not base:
        return tip
    return f"{base}{tip}"


def soothe_airport_not_in_kb(
    *,
    airport_label: str = "",
    covered_examples: str = "上海浦东国际机场（PVG）",
    user_query: str = "",
    hardness: AviationHardness | None = None,
) -> str:
    """
    未入库/检索空模板兜底（用户已明确点名机场）。
    - hard：缺可靠依据 → 共情安抚 + 建议您前去联系现场工作人员，不编造。
    - soft：可按一般机场经验合理推测生活化建议，并标明非官方。
    """
    q = (user_query or "").strip()
    label = (airport_label or "").strip() or "机场"
    mode: AviationHardness = hardness or classify_aviation_hardness(q)

    if mode == "soft":
        if re.search(r"休息|插座|饮水|座椅", q):
            body = (
                f"理解您想歇一会的心情。"
                f"我没有{label}官方设施图，按一般机场经验可先找安静座椅区或问工作人员有没有休息舱；"
                f"您方便说下 T1/T2、安检前还是后，我再帮您收窄。"
            )
        elif re.search(r"累|困|睡|躺|空档|转机|陪", q):
            body = (
                f"理解您在{label}又累又怕误机的心情，确实煎熬。"
                f"官方休息点我暂时没有明细，常见做法是先找安静座椅，或打听有没有休息舱/胶囊仓；"
                f"您说下大概在出发层还是到达层，我可以给更贴边的建议。"
            )
        elif re.search(r"行李|寄存|厕所|看着", q):
            body = (
                f"理解您嫌寄存麻烦。"
                f"把行李单独留在卫生间让人看着，我给不出{label}的官方许可或责任划分；"
                f"更稳妥是走正规寄存或自己随身看管——需要的话您说下航站楼，我按常见流程帮您理一下。"
            )
        else:
            body = (
                f"关于{label}我暂时没有官方细则，只能按一般经验给稳妥建议。"
                f"您补一句具体要办的事（值机/安检/找设施）和航站楼，我好给可执行的下一步。"
            )
        return append_soothe_supplement(body, q, hardness="soft")

    if re.search(r"休息|插座|饮水|座椅", q):
        body = (
            f"理解您在{label}找休息区/插座/饮水机的心情。"
            f"我这边还没有够具体的位置图，不敢瞎指门号。"
            f"您方便说下 T1 还是 T2、安检前还是后吗？有了这点我再按静态指引帮您收窄；"
            f"若赶时间也可先问附近工作人员。"
        )
    elif re.search(r"几号门|弄丢|责任|代跑腿|办理", q):
        body = (
            f"办理点和责任归属不能含糊，{label}这些细则我暂时没把握，不敢编门号或责任划分。"
            f"您若能提供业务类型（值机/行李/证件）和航站楼，我先按可核对的静态流程帮您理步骤；"
            f"关键认定仍建议现场工作人员确认。"
        )
    else:
        body = (
            f"关于{label}这一点我暂时说不准，不想含糊应付。"
            f"您补一下具体要办的事和航站楼（T1/T2），我按能核对的静态指引给步骤；"
            f"若涉及实时变更，再请现场工作人员确认。"
        )
    return append_soothe_supplement(body, q, hardness="hard")
