"""中转衔接风险计算（Agent 3：飞常准 + 官网 + 时间）。

承诺规则（用户框架 ④⑤）：
  余量 = 后段计划起飞 - 前段预计到达 - 航站楼转换缓冲 - 登机口关闭提前量
  - 阈值**官网有则用**，取不到则降级为「无法评估」，**绝不补经验值**。
  - 输出「余量 X 分钟，存在风险，建议联系航司确认」，**不输出「能赶上」**。
  - 行李直挂只做官网规则检索，不做跨航司推断。

三层证据：
  1. 飞常准：前段航班号 → 实际/预计到达；后段航班号 → 计划起飞
  2. 官网库：MTC（最短中转衔接时间）、登机口关闭提前量、行李直挂规则
  3. 时间工具：纯本地计算，无外部依赖
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

# --- 阈值抽取（从官网文本）---------------------------------------------

# MTC：最短中转衔接时间
_MTC_PATTERNS = (
    re.compile(r"最短中转衔接时间\s*[（(]?MTC[）)]?\s*(?:为|是|：|:)?\s*(\d{2,4})\s*分钟"),
    re.compile(r"MTC\s*[（(]?最短中转衔接时间[）)]?\s*(?:为|是|：|:)?\s*(\d{2,4})\s*分钟"),
    re.compile(r"最短中转衔接时间\s*(?:为|是|：|:)?\s*(\d{2,4})\s*分钟"),
)

# 登机口关闭提前量
_GATE_CLOSE_PATTERNS = (
    re.compile(r"登机口[^。；;]{0,12}?于航班起飞前\s*(\d{1,3})\s*分钟(?:关闭|停止)"),
    re.compile(r"登机口[^。；;]{0,12}?起飞前\s*(\d{1,3})\s*分钟(?:关闭|停止)"),
    re.compile(r"登机口(?:关闭|停止)[^。；;]{0,12}?起飞前\s*(\d{1,3})\s*分钟"),
)

# 值机截止（备用阈值信号，用于说明前段可行性）
_CHECKIN_CLOSE_PATTERNS = (
    re.compile(r"值机(?:手续)?[^。；;]{0,12}?起飞前\s*(\d{1,3})\s*分钟(?:停止|截止|办理)"),
    re.compile(r"起飞前\s*(\d{1,3})\s*分钟停止办理乘机手续"),
)

# 舱门关闭（比登机口更严格，可取更保守者）
_CABIN_CLOSE_PATTERNS = (
    re.compile(r"起飞前\s*(\d{1,3})\s*分钟关闭舱门"),
)

# 行李直挂规则
_BAGGAGE_THROUGH_PATTERNS = (
    re.compile(r"行李直挂[^。；;]{0,60}"),
    re.compile(r"行李[^。；;]{0,10}直挂[^。；;]{0,60}"),
)


@dataclass
class OfficialThresholds:
    """从官网库抽到的阈值。取不到的项为 None（表示「官网未公开」）。"""

    mtc_minutes: int | None = None
    gate_close_minutes: int | None = None
    cabin_close_minutes: int | None = None
    checkin_close_minutes: int | None = None
    baggage_through_text: str = ""
    evidence_snippets: list[str] = field(default_factory=list)

    def usable(self) -> bool:
        """至少取到一个可用于判定的阈值。"""
        return self.mtc_minutes is not None or self.gate_close_minutes is not None

    def to_dict(self) -> dict[str, Any]:
        return {
            "mtc_minutes": self.mtc_minutes,
            "gate_close_minutes": self.gate_close_minutes,
            "cabin_close_minutes": self.cabin_close_minutes,
            "checkin_close_minutes": self.checkin_close_minutes,
            "baggage_through_text": self.baggage_through_text,
            "evidence_snippets": list(self.evidence_snippets),
        }


def _clean_snippet(text: str) -> str:
    """清洗官网 markdown 片段：去掉标题行、列表符号、多余空白。

    官网 markdown 会把「### 6. 问询柜台」这类下一节标题粘进 details 文本尾部，
    直接透给用户会很怪。这里按标题/空行截断。
    """
    out_lines: list[str] = []
    for raw in str(text or "").splitlines():
        line = raw.strip()
        if not line:
            break  # 空行即段落边界
        if line.startswith("#"):
            break  # 下一节标题
        line = re.sub(r"^[-*]\s+", "", line)
        line = re.sub(r"^\s*\d+[.、]\s*", "", line)
        out_lines.append(line)
    return " ".join(x for x in out_lines if x).strip()


def extract_official_thresholds(texts: list[str]) -> OfficialThresholds:
    """从官网文本中抽取中转相关阈值。

    多段文本时取**最保守**（最小）的值：余量计算应按最严口径。
    """
    out = OfficialThresholds()
    for raw in texts:
        text = str(raw or "")
        if not text.strip():
            continue

        for pat in _MTC_PATTERNS:
            for m in pat.finditer(text):
                val = int(m.group(1))
                if out.mtc_minutes is None or val < out.mtc_minutes:
                    out.mtc_minutes = val
                out.evidence_snippets.append(_clean_snippet(m.group(0)))

        for pat in _GATE_CLOSE_PATTERNS:
            for m in pat.finditer(text):
                val = int(m.group(1))
                if out.gate_close_minutes is None or val < out.gate_close_minutes:
                    out.gate_close_minutes = val
                out.evidence_snippets.append(_clean_snippet(m.group(0)))

        for pat in _CABIN_CLOSE_PATTERNS:
            for m in pat.finditer(text):
                val = int(m.group(1))
                if out.cabin_close_minutes is None or val < out.cabin_close_minutes:
                    out.cabin_close_minutes = val

        for pat in _CHECKIN_CLOSE_PATTERNS:
            for m in pat.finditer(text):
                val = int(m.group(1))
                if out.checkin_close_minutes is None or val < out.checkin_close_minutes:
                    out.checkin_close_minutes = val

        if not out.baggage_through_text:
            for pat in _BAGGAGE_THROUGH_PATTERNS:
                m = pat.search(text)
                if m:
                    out.baggage_through_text = _clean_snippet(m.group(0))
                    break

    # 去重（保序）
    seen: set[str] = set()
    uniq: list[str] = []
    for s in out.evidence_snippets:
        if s and s not in seen:
            seen.add(s)
            uniq.append(s)
    out.evidence_snippets = uniq[:8]
    return out


# --- 时间解析 -----------------------------------------------------------

_DT_FORMATS = (
    "%Y-%m-%d %H:%M:%S",
    "%Y-%m-%d %H:%M",
    "%Y/%m/%d %H:%M:%S",
    "%Y/%m/%d %H:%M",
)


def parse_flight_time(value: Any) -> datetime | None:
    """解析飞常准时间字段（'2026-12-10 12:00:00' 或 Unix 秒）。"""
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        try:
            if float(value) > 1_000_000_000:
                return datetime.fromtimestamp(float(value))
        except (OverflowError, OSError, ValueError):
            return None
        return None
    text = str(value).strip()
    if not text:
        return None
    for fmt in _DT_FORMATS:
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            continue
    return None


# --- 余量计算 -----------------------------------------------------------


@dataclass
class TransferRiskResult:
    """中转衔接评估结论。

    derivation:
      safe         → 余量充足（仍不建议说「能赶上」）
      risk         → 余量不足或低于官网阈值
      undetermined → 关键证据缺失，无法评估（阈值缺失 / 时间未知）
    """

    derivation: str = "undetermined"
    margin_minutes: int | None = None
    required_minutes: int | None = None
    inbound_arrival: datetime | None = None
    inbound_arrival_basis: str = ""
    outbound_departure: datetime | None = None
    thresholds: OfficialThresholds = field(default_factory=OfficialThresholds)
    missing: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    baggage_through: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "derivation": self.derivation,
            "margin_minutes": self.margin_minutes,
            "required_minutes": self.required_minutes,
            "inbound_arrival": (
                self.inbound_arrival.strftime("%Y-%m-%d %H:%M")
                if self.inbound_arrival
                else None
            ),
            "inbound_arrival_basis": self.inbound_arrival_basis,
            "outbound_departure": (
                self.outbound_departure.strftime("%Y-%m-%d %H:%M")
                if self.outbound_departure
                else None
            ),
            "thresholds": self.thresholds.to_dict(),
            "missing": list(self.missing),
            "notes": list(self.notes),
            "baggage_through": self.baggage_through,
        }


def compute_transfer_risk(
    *,
    inbound_arrival: datetime | None,
    inbound_basis: str,
    outbound_departure: datetime | None,
    thresholds: OfficialThresholds,
    same_terminal: bool | None = None,
) -> TransferRiskResult:
    """计算衔接余量。

    公式（与用户框架一致）：
        余量 = 后段计划起飞 - 前段预计到达 - 航站楼转换缓冲 - 登机口关闭提前量

    - 航站楼转换缓冲：官网有则用；无则 **不补经验值**，降级为 undetermined
      （同航站楼同理——同航站楼不代表零转换成本，仍以官网 MTC 为准）
    - 登机口关闭提前量：官网有则用；无则降级
    - 任一必需阈值缺失 → undetermined（不评估、不编造）
    """
    res = TransferRiskResult()
    res.inbound_arrival = inbound_arrival
    res.inbound_arrival_basis = inbound_basis
    res.outbound_departure = outbound_departure
    res.thresholds = thresholds
    res.baggage_through = thresholds.baggage_through_text

    if inbound_arrival is None:
        res.missing.append("前段航班预计/实际到达时间")
    if outbound_departure is None:
        res.missing.append("后段航班计划起飞时间")

    # 必需阈值：官网 MTC（有则用，作为最低衔接时间要求）
    # 转换缓冲与登机口关闭提前量：官网有则用，无则不补
    gate_close = thresholds.gate_close_minutes
    if gate_close is None:
        res.missing.append("官网未公开登机口关闭提前量")

    if res.missing:
        res.derivation = "undetermined"
        res.notes.append(
            "关键证据或官方阈值缺失，本次不做余量评估（不以经验值替代官方口径）"
        )
        return res

    assert inbound_arrival is not None and outbound_departure is not None

    gross = int((outbound_departure - inbound_arrival).total_seconds() // 60)
    if gross < 0:
        res.derivation = "risk"
        res.margin_minutes = gross
        res.required_minutes = thresholds.mtc_minutes
        res.notes.append("按时间推算后段计划起飞早于前段到达，衔接本身不成立")
        return res

    # 官网阈值口径：
    #   官网 MTC（如 90 分钟）是「最短中转衔接时间」，即所需余量的官方下限
    #   官网登机口关闭提前量（如 15 分钟）是从「登机口关闭」倒推的额外余量需求
    required = thresholds.mtc_minutes
    extra: list[str] = []
    if gate_close is not None:
        extra.append(f"官网登机口关闭提前量 {gate_close} 分钟")
        required_after_gate = gross - gate_close
    else:
        required_after_gate = gross

    # 判定：官网 MTC 为硬门槛；扣登机口关闭提前量后仍需满足
    margin = required_after_gate
    res.margin_minutes = margin
    res.required_minutes = required

    if required is not None:
        if margin < required:
            res.derivation = "risk"
            res.notes.append(
                f"扣除{'、'.join(extra)}后余量 {margin} 分钟，"
                f"低于官网最短中转衔接时间 {required} 分钟"
            )
        else:
            res.derivation = "safe"
            res.notes.append(
                f"扣除{'、'.join(extra)}后余量 {margin} 分钟，"
                f"达到官网最短中转衔接时间 {required} 分钟"
            )
    else:
        # 无官网 MTC：只能给「相对判断」，不给绝对承诺
        res.derivation = "undetermined"
        res.notes.append(
            "官网未公开最短中转衔接时间，无法按官方口径判定是否充足"
        )

    if same_terminal is False:
        res.notes.append("两段航班不在同一航站楼，实际转换成本可能高于官网口径")

    return res


# --- 措辞边界（⑤ 输出层）----------------------------------------------

# 禁止出现的「能赶上」类承诺
_FORBIDDEN_CLAIM_PATTERNS = (
    re.compile(r"能(?:赶上|来得及|接上)"),
    re.compile(r"(?:肯定|一定|保证|没问题)(?:能)?(?:赶上|来得及)"),
    re.compile(r"来得及"),
    re.compile(r"稳稳(?:的)?(?:赶上|接上)"),
)


def contains_forbidden_claim(text: str) -> bool:
    """是否包含「能赶上」类绝对承诺（T3 推演档禁止）。"""
    t = str(text or "")
    return any(p.search(t) for p in _FORBIDDEN_CLAIM_PATTERNS)


def build_transfer_risk_text(
    result: TransferRiskResult,
    *,
    inbound_label: str = "",
    outbound_label: str = "",
    airport_label: str = "",
) -> str:
    """生成 T3 档位的确定性结论文本（不经过模型，避免模型越权承诺）。

    规则：
      - risk         → 「余量 X 分钟，低于官网/航司公开建议阈值，存在风险，建议联系航司确认」
      - safe         → 「按官网口径余量 X 分钟，达到最短中转衔接时间 Y 分钟」+ 仍加建议确认
      - undetermined → 「无法评估」+ 说明缺什么
    """
    thr = result.thresholds
    parts: list[str] = []

    if result.derivation == "undetermined":
        missing = "、".join(result.missing) if result.missing else "关键证据"
        body = (
            f"中转衔接时间我这边没法评估：{missing}。"
            "为避免误导，我不做余量推测。"
        )
        if result.notes:
            body += "".join(result.notes)
        parts.append(body)
        parts.append("建议您直接联系承运航司确认衔接安排。")
        # T3 强制标注：计算依据（此处为「依据缺失」本身）
        parts.append(
            "计算依据：官网未公开对应阈值或航班时间未取到，本次未做余量推算。"
        )
        return "\n\n".join(parts)

    labels: list[str] = []
    if inbound_label:
        labels.append(f"前段 {inbound_label}")
    if outbound_label:
        labels.append(f"后段 {outbound_label}")
    prefix = "（" + "，".join(labels) + "）" if labels else ""

    margin = result.margin_minutes
    required = result.required_minutes
    if result.derivation == "risk":
        # 负余量 = 衔接本身不成立，不能拿 MTC 作比较基准
        if margin is not None and margin < 0:
            parts.append(
                f"{prefix}按航班计划时间推算，两段航班衔接不上："
                f"后段计划起飞早于前段预计到达，差 {abs(margin)} 分钟。"
                "这属于航班时刻本身冲突，建议您尽快联系航司改签或确认。"
            )
        elif required is not None:
            parts.append(
                f"{prefix}衔接余量约 {margin} 分钟，低于官网公开的"
                f"最短中转衔接时间 {required} 分钟，存在风险，建议联系航司确认。"
            )
        else:
            parts.append(
                f"{prefix}衔接余量约 {margin} 分钟，存在风险，建议联系航司确认。"
            )
    else:
        if required is not None:
            parts.append(
                f"{prefix}按官网口径衔接余量约 {margin} 分钟，"
                f"达到最短中转衔接时间 {required} 分钟。"
            )
        else:
            parts.append(f"{prefix}衔接余量约 {margin} 分钟。")

    if result.notes:
        for n in result.notes:
            # 负余量场景首段已完整表述，跳过重复 note
            if not n or n in parts[-1]:
                continue
            if margin is not None and margin < 0 and "衔接不上" in parts[-1]:
                continue
            parts.append(n)

        # 行李直挂：只转述官网规则，不做跨航司推断
        if result.baggage_through:
            parts.append(f"行李直挂（官网规则）：{result.baggage_through}")
    # 阈值来源标注（T3 强制：计算依据）
    src_bits = []
    if thr.mtc_minutes is not None:
        src_bits.append(f"官网最短中转衔接时间 {thr.mtc_minutes} 分钟")
    if thr.gate_close_minutes is not None:
        src_bits.append(f"官网登机口关闭提前量 {thr.gate_close_minutes} 分钟")
    if src_bits:
        label = airport_label or "该机场"
        parts.append(f"计算依据：{label}官网规则（{'、'.join(src_bits)}）。")

    parts.append("余量受实时运行影响，建议联系航司确认最终衔接。")
    return "\n\n".join(parts)
