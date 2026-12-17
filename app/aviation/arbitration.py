"""④ 汇总层：规则仲裁（Agent 4 双源合并）。

用户框架里的 ④ 汇总层职责是「规则仲裁」——**不让模型选边**。
本模块提供 Agent 4（机场服务 Agent）专用的仲裁规则：

    双源 → ① 按子任务意图分派权威源 → ② 同一子任务内按通用优先级仲裁
         → ③ 产出合并结论 + 冲突标记

核心设计：**子任务意图参与仲裁**。
同一问题拆成若干子任务，不同子任务该信谁不一样：

    - 「规定/规则」子任务（值机截止时间、行李怎么寄）
        → **官网**权威。第三方 POI 的营业时间只是商户自报，不构成规定。
    - 「位置/在哪」子任务（休息区在哪、母婴室位置）
        → **官网**给航站楼内的结构性位置；第三方 POI 给具体点位与距离。
    - 「周边/吃什么」子任务（机场附近吃饭、住宿）
        → **第三方 POI** 权威。官网库不收录周边商户。
    - 「营业/营业中」子任务（这个店开着吗）
        → **官方优先级低**：营业状态是实时可变字段，两边都可能过期，
          统一降级为「以现场为准」，不选边。

仲裁结果不选边时（两侧都说自己但不等价），产出 `conflict` 标记，
由 ⑤ 输出层转成「两处不一致，以现场为准」的措辞。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Literal

from app.core.evidence import EvidenceCard, arbitration_key

# --- 子任务意图 ---------------------------------------------------------

SubtaskIntent = Literal[
    "regulation",   # 规定/规则/截止时间
    "location",     # 位置/在哪/几号门
    "nearby",       # 周边/附近/吃饭/住宿
    "open_status",  # 营业状态/开着吗
    "general",      # 一般咨询
]

# 子任务意图 → 该子任务下「官网 vs 第三方」的权重（越大越优先）
# 这是**规则表**，不是模型判断。改这里等于改产品口径。
INTENT_AUTHORITY: dict[str, dict[str, int]] = {
    "regulation": {"official": 100, "vector": 80, "external": 20},
    "location": {"official": 100, "vector": 80, "external": 60},
    "nearby": {"official": 40, "vector": 40, "external": 100},
    # 营业状态两边都可能过期 → 权重相同，触发「不选边」路径
    "open_status": {"official": 50, "vector": 50, "external": 50},
    "general": {"official": 100, "vector": 80, "external": 60},
}

# 意图识别规则（按优先级从上到下，先命中先算）
_INTENT_RULES: tuple[tuple[SubtaskIntent, re.Pattern[str]], ...] = (
    (
        "open_status",
        re.compile(
            r"(?:开着吗|营业中|还营业|现在营业|是否营业|营业时间|几点关门|打烊|"
            r"开到几点|停止营业|暂停营业|"
            r"开(?:着|门|业)|营业(?:状态|到|至))"
        ),
    ),
    (
        "regulation",
        re.compile(
            r"(?:规定|规则|政策|标准|要求|截止|截载|停止办理|"
            r"值机时间|值机截止|行李怎么|行李能|行李规定|"
            r"托运|安检规定|禁止|携带|不能带|"
            r"几岁|多少周岁|免费吗|收费吗|多少钱)"
        ),
    ),
    (
        "location",
        re.compile(
            r"(?:在哪|在哪里|位置|地点|几号门|几号口|哪层|几层|"
            r"哪个门|哪个口|怎么走|怎么找|分布|在哪层|"
            r"休息区|母婴室|洗手间|厕所|饮水机|插座|充电|行李寄存|手推车)"
        ),
    ),
)

# --- 周边（nearby）判定：空间外部限定词 ---------------------------------
#
# 为什么不能只看品类词：品类词既可能指**航站楼内**设施，也可能指**周边**。
#
#   「浦东机场可以过夜吗」   → 问的是航站楼内能不能过夜（官网 facility 精准命中）
#   「浦东机场附近能过夜吗」 → 问的是周边有没有酒店（第三方 POI 才有答案）
#
# 早期实现把「过夜/酒店/停车/吃饭」直接写进 nearby 的关键词表，
# 于是「可以过夜吗」也被判成 nearby → 走 Agent 4 双源：
#   - 主答变成「周边有哪些酒店」，答非所问；
#   - 官网的正确答案被降级成 400 字背景，排在 POI 段后面；
#   - 承诺档位被迫 T1 → T4（「以官网为准」变成「以现场为准」），
#     对航站楼内设施问题这个措辞是错的。
#
# 修法：**必须有空间外部限定词**才判 nearby（限定词优先于品类词）。
# 纯品类词（如「可以过夜吗」）→ 落回 general/location → 走 Agent 1 纯官网。

# 空间外部限定词：明确指向「机场之外 / 周边」
_OUTSIDE_CUE_RE = re.compile(
    r"(?:附近|周边|周围|旁边|附近儿|这一带|机场外|出机场|出航站楼|"
    r"机场周边|机场附近|周边城市|附近有|周边有|外面)"
)

# 品类词（本身不足以判 nearby —— 只在有空间外部限定词时才生效）
_CATEGORY_CUE_RE = re.compile(
    r"(?:吃饭|吃饭的地方|吃的地方|餐厅|餐饮|小吃|美食|美食店|吃点什么|"
    r"吃的|好吃的|好吃的店|有什么好吃|吃点|"
    r"酒店|住宿|旅馆|民宿|过夜|留宿|过夜的地方|"
    r"停车场|停车|泊车|"
    r"便利店|超市|药店|医院|银行|ATM|取款|购物|购物中心|商场|商圈|逛街|免税|"
    r"咖啡|茶馆|酒吧|景点|公园)"
)

# 明确的「去机场外」交通问句：这类问题问的是**怎么从机场走**，
# 第三方 POI 也有价值（打车/网约车上客点在哪）。
# 只保留「怎么去XX」「坐什么」这类**带方向性**的问法；
# 单独的「打车/公交/地铁」不算（可能是问航站楼内的摆渡，属于 transport）。
_TRANSIT_CUE_RE = re.compile(
    r"(?:怎么去(?:市区|城区|城里| downtown)|"
    r"怎么走|怎么过去|坐什么|怎么坐|搭什么|怎么回市区)"
)


def _has_outside_cue(query: str) -> bool:
    """问句是否含空间外部限定词（附近/周边/机场外…）。"""
    return bool(_OUTSIDE_CUE_RE.search(str(query or "")))


def detect_nearby_intent(query: str) -> bool:
    """问句是否属于「周边」类（该走 Agent 4 双源）。

    判据 = **空间外部限定词** + （品类词 或 接驳词）。

    为什么要求限定词：品类词本身分不清航站楼内/外（见上方注释）。
    只有「附近/周边/机场外/出机场」这类词才能确定圆心在机场之外。

    「浦东机场附近有什么好吃的」→ 限定词「附近」+ 品类词「美食」→ True
    「浦东机场可以过夜吗」      → 无限定词 → False（走 Agent 1）
    """
    q = str(query or "")
    if not q.strip():
        return False
    if not _has_outside_cue(q):
        return False
    if _CATEGORY_CUE_RE.search(q) or _TRANSIT_CUE_RE.search(q):
        return True
    # 口语店名问法（「旁边有没有吃正宗海南鸡饭的店」）：限定词 + 找店 + 吃/店
    return bool(
        re.search(r"(?:有没有|哪有|哪里|哪家|找家|找个)", q)
        and re.search(r"(?:店|吃|饭|餐|小吃|面|粉)", q)
    )


def detect_subtask_intent(query: str) -> SubtaskIntent:
    """识别子任务意图（规则优先，先命中先算）。

    周边类（nearby）单独判定：必须同时满足「空间外部限定词」+「品类/接驳词」，
    否则「可以过夜吗」这类问航站楼内设施的问题会被误判成周边，
    白白降级到 T4 档位并答非所问（详见 `detect_nearby_intent` 注释）。

    与其它意图的优先级：**open_status > nearby > regulation > location**。
    「附近餐厅营业到几点」问的是营业状态（可查双方），不是「周边有什么」，
    所以 open_status 必须在 nearby 之前。
    """
    q = str(query or "")
    if _INTENT_RULES[0][0] == "open_status" and _INTENT_RULES[0][1].search(q):
        return "open_status"
    if detect_nearby_intent(q):
        return "nearby"
    for intent, pat in _INTENT_RULES:
        if intent == "open_status":
            continue
        if pat.search(q):
            return intent
    return "general"


# --- 仲裁 ---------------------------------------------------------------


@dataclass
class ArbitrationResult:
    """仲裁结果。"""

    # 每个子任务的结论（按仲裁优先级排序，第一条为胜出）
    decisions: list[dict[str, Any]] = field(default_factory=list)
    # 存在来源冲突（两侧对同一子任务给出不等价结论）
    conflicts: list[dict[str, Any]] = field(default_factory=list)
    # 综合承诺档位：任一子任务含第三方证据 → 整体按 T4 处理
    commit_tier: str = "T1_static_official"
    flags: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "decisions": list(self.decisions),
            "conflicts": list(self.conflicts),
            "commit_tier": self.commit_tier,
            "flags": list(self.flags),
        }


def _intent_weight(card: EvidenceCard, intent: SubtaskIntent) -> int:
    """该卡片在给定子任务意图下的**意图权重**（只看权威表那一层）。

    这是仲裁的主键：不同意图该信谁不同。
    """
    table = INTENT_AUTHORITY.get(intent, INTENT_AUTHORITY["general"])
    return table.get(card.source.kind, 30)


def _authority_score(card: EvidenceCard, intent: SubtaskIntent) -> int:
    """完整排序分 = 意图权重（主）+ 通用优先级（次）。

    **冲突判定不能用这个值**——通用优先级会打破平局，
    导致「营业状态两边都不选边」的规则失效。冲突只看 _intent_weight。
    """
    return (
        _intent_weight(card, intent) * 1000
        + card.source_priority() * 10
        + card.commit_priority()
    )


def arbitrate(
    cards: list[EvidenceCard],
    *,
    intent: SubtaskIntent = "general",
    subtasks: dict[str, list[EvidenceCard]] | None = None,
) -> ArbitrationResult:
    """④ 规则仲裁。

    - `cards`     : 全部证据卡片（官方 + 第三方）
    - `intent`    : 子任务意图，决定权威源优先级
    - `subtasks`  : 按子任务分组的卡片（可选）。提供时逐组仲裁，
                    各组结论独立；冲突只在同组内判定。

    返回 ArbitrationResult。**不做模型选边**，只按规则排序与标记冲突。
    """
    res = ArbitrationResult()
    groups: dict[str, list[EvidenceCard]] = {}

    if subtasks:
        groups = {k: list(v) for k, v in subtasks.items() if v}
    else:
        groups[intent] = list(cards)

    for subtask, group in groups.items():
        sub_intent = intent
        # 分组名本身可以是更具体的意图
        if subtask in INTENT_AUTHORITY:
            sub_intent = subtask  # type: ignore[assignment]

        ranked = sorted(
            group,
            key=lambda c: (
                -_authority_score(c, sub_intent),
                -arbitration_key(c)[0],
                -arbitration_key(c)[1],
                -arbitration_key(c)[2],
            ),
        )
        usable = [c for c in ranked if c.ok and not c.error]
        if not usable:
            res.decisions.append(
                {
                    "subtask": subtask,
                    "intent": sub_intent,
                    "winner": None,
                    "winner_kind": "",
                    "candidates": [c.tool for c in ranked],
                    "reason": "no_usable_evidence",
                }
            )
            continue

        winner = usable[0]
        runner = usable[1] if len(usable) > 1 else None

        conflict = False
        conflict_reason = ""
        if runner is not None:
            same_kind = runner.source.kind == winner.source.kind
            # 同类来源且数据内容不一致 → 真冲突
            if same_kind and _payloads_differ(winner, runner):
                conflict = True
                conflict_reason = "same_kind_divergent"
            # 不同源、意图权重完全打平（营业状态场景）→ 不选边。
            # 只比意图权重：通用优先级（结构化 > 向量等）只是排序用的次级键，
            # 拿它判平局会让「两边都不选边」的规则永远不触发。
            # 同源同内容不算冲突——本来就一致，无需提醒用户。
            elif (
                not same_kind
                and _intent_weight(winner, sub_intent)
                == _intent_weight(runner, sub_intent)
            ):
                conflict = True
                conflict_reason = "equal_authority"

        decision = {
            "subtask": subtask,
            "intent": sub_intent,
            "winner": winner.tool,
            "winner_kind": winner.source.kind,
            "winner_tier": winner.tier,
            "winner_score": _authority_score(winner, sub_intent),
            "candidates": [c.tool for c in ranked],
            "reason": conflict_reason or "priority_rule",
        }
        res.decisions.append(decision)

        if conflict:
            res.conflicts.append(
                {
                    "subtask": subtask,
                    "intent": sub_intent,
                    "reason": conflict_reason,
                    "a": {"tool": winner.tool, "kind": winner.source.kind},
                    "b": {"tool": runner.tool, "kind": runner.source.kind},
                }
            )
            res.flags.append(f"arbitration_conflict:{subtask}:{conflict_reason}")

        # 承诺档位：有第三方证据参与 → 整体 T4（需标注第三方来源）
        if any(c.source.kind == "external" for c in usable):
            res.commit_tier = "T4_mixed"
        elif winner.tier == "T2_realtime":
            res.commit_tier = "T2_realtime"

    res.flags.append(f"arbitration_intent:{intent}")
    return res


def _payloads_differ(a: EvidenceCard, b: EvidenceCard) -> bool:
    """两张同源卡片的载荷是否实质不同（用于识别真冲突）。"""
    da, db = a.data, b.data
    if da is None or db is None:
        return False
    if isinstance(da, str) and isinstance(db, str):
        return da.strip() != db.strip()
    if isinstance(da, dict) and isinstance(db, dict):
        # 比较 details/location 这类实质字段
        for key in ("markdown", "text", "details", "location", "value"):
            va, vb = da.get(key), db.get(key)
            if va is not None and vb is not None and str(va).strip() != str(vb).strip():
                return True
        return False
    return str(da) != str(db)
