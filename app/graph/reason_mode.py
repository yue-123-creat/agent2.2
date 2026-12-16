"""全局推理模式门控（agent2.2）。

fast | fast_mixed | plan_exec
"""

from __future__ import annotations

import re
from typing import Any, Literal

from app.graph.reason_policy import is_hard_aviation_query, is_hard_travel_query

ReasonMode = Literal["fast", "fast_mixed", "plan_exec"]

_MULTI_HOP_RE = re.compile(
    r"(?:"
    r"然后|再去|再到|接着|之后|先.+再|从.+到.+再|"
    r"多跳|怎么衔接|转机后|落地后|出机场后|"
    r"那从|那到|那边到"
    r")",
    re.IGNORECASE,
)

_HARD_MIXED_RE = re.compile(
    r"(?:"
    r"但是|不过|冲突|既要|又要|一边|另一边|"
    r"不要|别去|不能|必须|一定要|"
    r"对比|哪个|还是|纠结"
    r")",
    re.IGNORECASE,
)


def is_multi_hop_query(query: str) -> bool:
    q = (query or "").strip()
    if not q:
        return False
    return bool(_MULTI_HOP_RE.search(q))


def is_hard_mixed_query(
    query: str,
    *,
    slots: dict[str, Any] | None = None,
) -> bool:
    """Hard mixed：严格约束/冲突/双边都要可执行，或多跳指代链。"""
    q = (query or "").strip()
    if not q:
        return False
    if is_multi_hop_query(q):
        return True
    if _HARD_MIXED_RE.search(q):
        return True
    if is_hard_travel_query(q, slots=slots) and is_hard_aviation_query(q, slots=slots):
        return True
    s = slots if isinstance(slots, dict) else {}
    # 多段行程腿才升 hard；仅有 origin≠destination 的「飞+玩」仍走 fast_mixed
    if s.get("waypoints") or s.get("trip_legs"):
        return True
    return False


def select_reason_mode(
    route: str,
    query: str,
    *,
    slots: dict[str, Any] | None = None,
    tags: list[str] | None = None,
    clarify_only: bool = False,
) -> ReasonMode:
    r = (route or "chat").strip().lower()
    tag_list = list(tags or [])
    if clarify_only:
        return "fast"
    if any(
        t in tag_list
        for t in (
            "realtime_claim",
            "realtime_deny_llm",
            "trip_slot_clarify",
            "route_low_confidence",
        )
    ):
        return "fast"
    if r == "mixed":
        if is_hard_mixed_query(query, slots=slots):
            return "plan_exec"
        return "fast_mixed"
    if r in {"travel", "aviation"}:
        # 单路暂保持 fast（compose 仍在支线）；多跳 travel 可升 plan_exec 后续扩展
        if r == "travel" and is_multi_hop_query(query) and is_hard_travel_query(
            query, slots=slots
        ):
            return "plan_exec"
        return "fast"
    return "fast"


def build_status_hint(
    *,
    route: str,
    query: str,
    slots: dict[str, Any] | None = None,
    reason_mode: ReasonMode = "fast",
) -> str:
    """极短状态文案（模板，不占 LLM）。"""
    s = slots if isinstance(slots, dict) else {}
    city = str(s.get("destination") or s.get("city") or "").strip()
    airport = str(s.get("airport_name") or s.get("airport_code") or "").strip()
    spot = str(s.get("spot") or "").strip()
    if reason_mode == "plan_exec":
        if city and airport:
            return f"正在梳理从{airport}到{city}的衔接与游玩安排…"
        if city:
            return f"正在拆解关于{city}的多步出行计划…"
        return "正在拆解多步出行计划…"
    if (route or "").lower() == "mixed":
        if city and airport:
            return f"正在并行查询{airport}服务与{city}游玩资料…"
        if city:
            return f"正在查询{city}相关出行与游玩资料…"
        return "正在并行检索机场与游玩资料…"
    if (route or "").lower() == "travel":
        if spot:
            return f"正在查询{spot}相关资料…"
        if city:
            return f"正在查询{city}景点资料…"
        return "正在检索游玩资料…"
    if (route or "").lower() == "aviation":
        if airport:
            return f"正在核对{airport}航站服务…"
        return "正在查询机场服务资料…"
    _ = query
    return "正在检索与生成…"


def mode_flag(mode: ReasonMode) -> str:
    return f"reason_mode:{mode}"
