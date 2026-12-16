"""证据契约：统一卡片结构 + 承诺档位。

设计原则（对应五层框架的 ③ 执行层 / ④ 汇总层 / ⑤ 输出层）：

- **工具自述**：来源类型与承诺级别由工具自己声明（ToolSpec.source_kind / commit_level），
  模型不参与判断。模型只决定「用不用」。
- **两个维度**：
  - 时效性：静态（官方文档，按版本） / 动态（实时源，分钟级）
  - 权威性：官方 > 第三方
  两者组合成四个承诺档位（commit_tier）：
    T1 官方静态 → 必须标注「以官网为准」
    T2 实时动态 → 必须标注「数据更新时间」
    T3 计算推演 → 必须标注依据与阈值来源；阈值缺失则降级为「无法评估」
    T4 官方+第三方混合 → 必须标注「第三方数据，营业状态以现场为准」
- **降级而非编造**：任何一环缺证据时产出 error / 降级卡片，绝不补造数字。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal

# --- 来源类型（权威性维度）-------------------------------------------
SourceKind = Literal["official", "vector", "external", "realtime"]

# --- 承诺级别（时效性维度）-------------------------------------------
# committed : 官方/结构化，可直接承诺
# estimated : 第三方或推算，需标注不确定
# realtime  : 实时动态，必须带更新时间
# none      : 无可承诺证据（只能说明边界）
CommitLevel = Literal["committed", "estimated", "realtime", "none"]

# --- 承诺档位（两个维度的组合，决定措辞与标注义务）---------------------
CommitTier = Literal["T1_static_official", "T2_realtime", "T3_derived", "T4_mixed"]

SOURCE_KIND_PRIORITY: dict[str, int] = {
    "official": 40,
    "vector": 30,   # 官方内容的切片表示，低于官方本体
    "external": 20,
    "realtime": 10,
}

_COMMIT_LEVEL_PRIORITY: dict[str, int] = {
    "committed": 3,
    "estimated": 2,
    "realtime": 1,
    "none": 0,
}


@dataclass(frozen=True)
class SourceRef:
    """一条证据的出处。updated_at 为空表示「时效未知」（不可承诺实时）。"""

    kind: SourceKind = "external"
    name: str = ""
    url: str | None = None
    chunk_id: str | None = None
    updated_at: str | None = None
    # 同一 kind 内部区分权威度（如同一机场的 DB 硬事实 vs RAG 切片）
    tier_hint: str = ""

    def is_fresh(self) -> bool:
        """是否有可用时效标记。实时档位缺 updated_at 时不得给出实时承诺。"""
        return bool((self.updated_at or "").strip())


@dataclass
class EvidenceCard:
    """统一结构化卡片：③ 执行层出参 / ④ 汇总层入参 / ⑤ 输出层校验依据。

    data 保持工具原始返回（向后兼容：下游仍按旧 dict 读，不受影响）。
    """

    tool: str = ""
    ok: bool = True
    data: Any = None
    source: SourceRef = field(default_factory=SourceRef)
    updated_at: str | None = None
    commit_level: CommitLevel = "none"
    error: str | None = None
    # 该卡片是否为「多来源合成」的推演结果（如中转余量）
    derived_from: list[str] = field(default_factory=list)
    # 推演结论等级：safe / risk / undetermined
    derivation: str = ""
    notes: list[str] = field(default_factory=list)

    @property
    def tier(self) -> CommitTier:
        """由来源类型与承诺级别推出承诺档位。"""
        if self.commit_level == "realtime":
            return "T2_realtime"
        if self.commit_level == "none":
            return "T1_static_official"  # 无证据时按最保守静态档处理
        if self.derived_from:
            return "T3_derived"
        if self.source.kind == "external":
            return "T4_mixed"
        return "T1_static_official"

    def source_priority(self) -> int:
        return SOURCE_KIND_PRIORITY.get(self.source.kind, 0)

    def commit_priority(self) -> int:
        return _COMMIT_LEVEL_PRIORITY.get(self.commit_level, 0)

    def to_dict(self) -> dict[str, Any]:
        return {
            "tool": self.tool,
            "ok": self.ok,
            "data": self.data,
            "source": {
                "kind": self.source.kind,
                "name": self.source.name,
                "url": self.source.url,
                "chunk_id": self.source.chunk_id,
                "updated_at": self.source.updated_at,
                "tier_hint": self.source.tier_hint,
            },
            "updated_at": self.updated_at,
            "commit_level": self.commit_level,
            "error": self.error,
            "derived_from": list(self.derived_from),
            "derivation": self.derivation,
            "notes": list(self.notes),
            "tier": self.tier,
        }


def empty_card(tool: str, error: str, *, commit_level: CommitLevel = "none") -> EvidenceCard:
    """失败卡片：不编造数据，明确 error。"""
    return EvidenceCard(
        tool=tool,
        ok=False,
        data=None,
        source=SourceRef(),
        commit_level=commit_level,
        error=error,
    )


def _self_updated(card: EvidenceCard) -> str:
    return card.updated_at or card.source.updated_at or ""


def arbitration_key(card: EvidenceCard) -> tuple[int, int, int]:
    """④ 汇总层仲裁排序键（越大越权威）。

    规则对应用户框架：
      - 结构化 > 向量      → source.kind 优先级（official > vector）
      - 官网 > 第三方      → 同上（official > external）
      - 新版本 > 旧版本    → updated_at 越新越优先
      - 承诺级别更高优先   → commit_level 优先级
    均为确定性规则，不让模型选边。
    """
    updated = _self_updated(card)
    return (
        card.source_priority(),
        card.commit_priority(),
        1 if updated else 0,
    )


# --- ⑤ 输出层：承诺档位 → 强制措辞 -------------------------------------


def required_attribution(tier: CommitTier) -> str:
    """该档位强制要求的出处标注（缺失则拦截输出）。

    T1 用「以官网新规为准」—— 与 `output_guard.OFFICIAL_ATTRIBUTION` 同措辞，
    避免收口器补出来的标注和 Agent 自己写的**长得不一样**。
    """
    if tier == "T2_realtime":
        return "数据更新时间"
    if tier == "T3_derived":
        return "计算依据"
    if tier == "T4_mixed":
        return "第三方数据"
    return "以官网新规为准"


def is_tier_claim_allowed(card: EvidenceCard) -> bool:
    """该卡片是否允许进入最终回答。

    - ok=False → 不允许（只有 error 边界话术）
    - commit_level=none → 不允许承诺任何事实
    - T2（实时）缺 updated_at → 不允许（实时无时间戳）
    """
    if not card.ok or card.error:
        return False
    if card.commit_level == "none":
        return False
    if card.tier == "T2_realtime" and not (card.updated_at or card.source.updated_at):
        return False
    return True
