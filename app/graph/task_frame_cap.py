"""可恢复 Pending Task 协议与答前一致性自检。"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any
from uuid import uuid4

PENDING_TASK_STATUSES = frozenset(
    {"PENDING", "SUSPENDED", "READY", "RUNNING", "COMPLETED", "CANCELLED", "EXPIRED"}
)
TERMINAL_TASK_STATUSES = frozenset({"COMPLETED", "CANCELLED", "EXPIRED"})


def required_slots_for(intent: str) -> tuple[str, ...]:
    from app.graph.capabilities import CAP_REQUIRED_SLOTS

    return tuple(CAP_REQUIRED_SLOTS.get(intent, ()))


def calculate_missing_slots(intent: str, slots: dict[str, Any] | None) -> list[str]:
    """按能力定义重新计算缺槽；空字符串与 null 均视为未提供。"""
    values = slots if isinstance(slots, dict) else {}
    missing: list[str] = []
    for key in required_slots_for(intent):
        if key == "date" and intent == "cap_flight_search":
            # 问飞行时长不需要日期（「上海飞北京大概要多久」）。
            from app.graph.capabilities import is_flight_duration_query

            if is_flight_duration_query(str(values.get("query") or "")):
                continue
        if key == "airport_code" and intent == "cap_airport_static":
            # 16日测试问题：安检/携带规定由 GEN 通用规则作答，无机场码不算缺槽。
            from app.graph.capabilities import (
                _is_airport_fact_query,
                _is_security_policy_query,
            )

            _q = str(values.get("query") or "")
            if _is_security_policy_query(_q):
                continue
            # 16日测试问题：机场名片事实（代码/几座机场/对比）同样由机场库作答。
            if _is_airport_fact_query(_q):
                continue
        v = values.get(key)
        if v is None or (isinstance(v, str) and not v.strip()):
            missing.append(key)
    return missing


def infer_domain(intent: str) -> str:
    if intent in {
        "cap_travel_guide",
        "cap_travel_spots",
        "cap_poi_route",
        "cap_poi_nearby",
    }:
        return "travel"
    if intent in {"cap_flight_search", "cap_flight_status", "cap_flight_focus", "cap_transfer_risk", "cap_airport_static", "cap_airport_nearby"}:
        return "aviation"
    return "mixed"


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass
class TaskFrame:
    task_id: str = field(default_factory=lambda: str(uuid4()))
    interrupted_task_id: str | None = None
    domain: str = "mixed"
    intent: str = ""  # 使用 capability registry 的 cap_id
    status: str = "PENDING"
    slots: dict[str, Any] = field(default_factory=dict)
    missing_slots: list[str] = field(default_factory=list)
    context: dict[str, Any] = field(default_factory=dict)
    created_at: str = field(default_factory=_now_iso)
    updated_at: str = field(default_factory=_now_iso)
    ttl: int = 1800  # 秒
    # 兼容旧调用方；新协议以 intent/slots/status 为准。
    cap_id: str = ""
    subject: str = ""
    args: dict[str, Any] = field(default_factory=dict)
    inheritable: bool = True

    def __post_init__(self) -> None:
        if not self.intent:
            self.intent = self.cap_id
        if not self.cap_id:
            self.cap_id = self.intent
        if not self.slots and isinstance(self.args.get("slots"), dict):
            self.slots = dict(self.args["slots"])
        if self.intent and not self.slots and self.args:
            self.slots = {k: v for k, v in self.args.items() if k not in {"query", "missing_slots", "slots"}}
        self.missing_slots = calculate_missing_slots(self.intent, self.slots)
        if self.intent and self.status == "PENDING" and not self.missing_slots:
            self.status = "READY"

    def refresh(self, *, now: str | None = None) -> None:
        self.missing_slots = calculate_missing_slots(self.intent, self.slots)
        if self.status not in TERMINAL_TASK_STATUSES and self.status != "SUSPENDED":
            self.status = "PENDING" if self.missing_slots else "READY"
        self.updated_at = now or _now_iso()

    def is_expired(self, *, now: datetime | None = None) -> bool:
        try:
            created = datetime.fromisoformat(self.updated_at)
            if created.tzinfo is None:
                created = created.replace(tzinfo=timezone.utc)
            return (now or datetime.now(timezone.utc)) > created + timedelta(seconds=max(0, self.ttl))
        except (TypeError, ValueError):
            return False

    def to_slot(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "interrupted_task_id": self.interrupted_task_id,
            "domain": self.domain,
            "intent": self.intent,
            "status": self.status,
            "slots": dict(self.slots),
            "missing_slots": list(self.missing_slots),
            "context": dict(self.context),
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "ttl": self.ttl,
            "cap_id": self.intent,
            "subject": self.subject,
            "args": {**self.args, "slots": dict(self.slots), "missing_slots": list(self.missing_slots)},
            "inheritable": self.inheritable,
        }

    @classmethod
    def from_slot(cls, raw: Any) -> "TaskFrame":
        if not isinstance(raw, dict):
            return cls()
        args = dict(raw.get("args") or {})
        intent = str(raw.get("intent") or raw.get("cap_id") or "")
        slots = raw.get("slots") if isinstance(raw.get("slots"), dict) else args.get("slots", {})
        missing = raw.get("missing_slots")
        if not isinstance(missing, list):
            missing = args.get("missing_slots")
        frame = cls(
            task_id=str(raw.get("task_id") or uuid4()),
            interrupted_task_id=raw.get("interrupted_task_id"),
            domain=str(raw.get("domain") or infer_domain(intent)),
            intent=intent,
            status=str(raw.get("status") or "PENDING"),
            slots=dict(slots or {}),
            missing_slots=list(missing or []),
            context=dict(raw.get("context") or {}),
            created_at=str(raw.get("created_at") or _now_iso()),
            updated_at=str(raw.get("updated_at") or _now_iso()),
            ttl=int(raw.get("ttl") or 1800),
            subject=str(raw.get("subject") or ""),
            args=args,
            inheritable=bool(raw.get("inheritable", True)),
        )
        if frame.status not in PENDING_TASK_STATUSES:
            frame.status = "PENDING"
        return frame

    def ok(self) -> bool:
        return bool(self.intent)


def should_inherit(prev: TaskFrame, cur_cap: str, cur_subject: str) -> bool:
    """兼容旧继承判定；Pending Task 恢复另由 Router 判定。"""
    if not prev.ok() or not prev.inheritable or prev.status in TERMINAL_TASK_STATUSES:
        return False
    if prev.intent != cur_cap:
        return False
    return not (prev.subject and cur_subject and prev.subject != cur_subject)


def build_task_frame(
    cap_id: str,
    subject: str = "",
    args: dict[str, Any] | None = None,
    inheritable: bool = True,
    *,
    slots: dict[str, Any] | None = None,
    original_query: str = "",
    interrupted_task_id: str | None = None,
    ttl: int = 1800,
) -> TaskFrame:
    values = dict(slots or {})
    legacy_args = dict(args or {})
    values.update({k: v for k, v in legacy_args.items() if k not in {"query", "missing_slots", "slots"} and v is not None})
    context = {
        "original_query": original_query or str(legacy_args.get("query") or ""),
        "last_user_input": original_query or str(legacy_args.get("query") or ""),
        "last_route": cap_id,
        "task_version": 1,
    }
    frame = TaskFrame(
        task_id=str(uuid4()), interrupted_task_id=interrupted_task_id,
        domain=infer_domain(cap_id), intent=cap_id, status="PENDING",
        slots=values, context=context, ttl=ttl,
        subject=subject, args=legacy_args, inheritable=inheritable,
    )
    frame.refresh()
    return frame


def answer_consistent_with_cap(answer: str, cap_id: str) -> bool:
    """答前一致性自检：正文是否与 cap_id 匹配。

    规则版：cap 非静态知识时，正文出现实体卡残片（名称/城市/别名）→ 不一致。
    """
    if not answer or not cap_id:
        return True
    a = answer.strip()
    if cap_id not in ("cap_airport_static", "cap_airport_nearby"):
        # 实体卡残片
        if "名称：" in a and "城市：" in a and "别名：" in a:
            return False
    return True
