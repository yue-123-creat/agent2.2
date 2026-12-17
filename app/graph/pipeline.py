from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from collections.abc import Awaitable, Callable
from datetime import datetime, timezone
from typing import Any

logger = logging.getLogger(__name__)

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.graph import END, START, StateGraph

from app.aviation.coverage_gate import airport_topic_switched
from app.aviation.facility_intent import is_airport_terminal_facility_query
from app.aviation.flight_search import (
    detect_flight_search_intent,
    is_flight_search_followup,
)
from app.aviation.realtime_deny import normalized_flips_cancelled_intent
from app.aviation.service import answer_aviation, coerce_airport_slots
from app.aviation.output_guard import repair_output
from app.graph.output_contract import (
    aviation_answer_contributes,
    aviation_commit_tier,
)
from app.chat.service import answer_chat
from app.config import Settings
from app.graph.state import GraphState
from app.intent_guards import (
    aviation_answer_is_onsite_filler,
    is_identity_or_capability_query,
    rule_ingest_shortcut,
    should_demote_mixed_to_travel,
    stitch_mixed_branch_answers,
    strip_aviation_onsite_cta_from_travel,
    strip_reply_greeting,
)
from app.travel.itinerary import append_disclaimer as append_travel_disclaimer
from app.persona_guard import (
    forbidden_intent_fallback,
    is_forbidden_intent_query,
    is_persona_injection_query,
    is_tech_architecture_probe,
    persona_injection_fallback,
)
from app.llm.qwen import QwenClient, QwenError, parse_json_object
from app.graph.answer_verify import verify_and_maybe_revise
from app.graph.ingest_prompt import INGEST_SYSTEM
from app.graph.anchor import resolve_direction
from app.graph.merge_compose import answer_mixed_merge
from app.graph.clarify import CAPABILITY_INTRO
from app.graph.reason_policy import (
    ingest_model_name,
    low_confidence_clarify,
    should_run_answer_verify,
)
from app.graph.task_frame import apply_sticky_travel_guide
from app.graph.topic_gate import (
    analyze_trip_slot_turn,
    apply_slots_patch,
    dispatch_params_mismatch,
    drop_empty_patch_values,
    merge_slots_patches,
    prune_topic_slots,
    sanitize_contradictory_trip_slots,
    sanitize_slots_for_turn,
    travel_context_for_turn,
    trip_slot_contradictions,
)
from app.memory.context import (
    SUMMARY_SYSTEM,
    build_llm_context_payload,
    clamp_summary,
    format_messages_for_summary,
    stm_recent_messages,
    window_message_limit,
)
from app.models import SubgraphResult
from app.render.markdown_text import markdown_to_plain
from app.travel.service import (
    answer_travel,
    answer_travel_route,
    answer_travel_spot,
)

TokenCallback = Callable[[str], Awaitable[None] | None]
StatusCallback = Callable[[str, str], Awaitable[None] | None]


def _travel_route_key(cap_id: str) -> str:
    """travel 域内按 cap 细分到三个 agent；其它 cap 返回空串（沿用 route）。"""
    if cap_id in {"cap_poi_route", "cap_poi_nearby"}:
        return "travel_route"
    if cap_id == "cap_travel_spots":
        return "travel_spot"
    if cap_id == "cap_travel_guide":
        return "travel"
    return ""

# 问句里明确出现的「城市/市区」字样 → 城市锚候选（默认关，仅降级备用）
_CITY_IN_TEXT_RE = re.compile(
    r"([\u4e00-\u9fff]{2,8}?)(?:市区|市中心|城中|城内)"
)


class Orchestrator:
    def __init__(
        self,
        settings: Settings,
        qwen: QwenClient,
        checkpointer: BaseCheckpointSaver | None = None,
    ):
        self.settings = settings
        self.qwen = qwen
        self.checkpointer = checkpointer
        self.graph = self._build_graph()
        self._token_sink: TokenCallback | None = None
        self._status_sink: StatusCallback | None = None
        # 续办入口暂存：本轮失败时由 run() 补写 checkpoint（见 _persist_resumed_frame_after_failure）
        self._resumed_frame_entry: dict[str, Any] | None = None
        self._resumed_stm_slots: dict[str, Any] | None = None
        # 16日测试问题：后台摘要任务按会话串行（各会话独立队列），
        # 防止多个摘要并发后旧结果覆盖新摘要。
        self._summary_locks: dict[str, asyncio.Lock] = {}

    def _build_graph(self):
        g = StateGraph(GraphState)
        g.add_node("ingest_route", self._ingest_route)
        g.add_node("dispatch", self._dispatch)
        g.add_node("finalize", self._finalize)
        g.add_edge(START, "ingest_route")
        g.add_edge("ingest_route", "dispatch")
        g.add_edge("dispatch", "finalize")
        g.add_edge("finalize", END)
        if self.checkpointer is not None:
            return g.compile(checkpointer=self.checkpointer)
        return g.compile()

    def _thread_config(self, session_id: str) -> dict[str, Any]:
        return {"configurable": {"thread_id": session_id}}

    def _window_turns(self) -> int:
        return max(1, int(self.settings.stm_window_turns))

    async def _persist_resumed_frame_after_failure(self, session_id: str) -> None:
        """续办决定后本轮若失败，补写 task_frame，防止续办入口随 checkpoint 回滚。

        LangGraph 只在整轮成功后写 checkpoint；若续办轮随后 ReadTimeout/异常，
        重发时 STM 里既没有旧帧、也没有续办入口，只会落到 cap_clarify。
        在 run() 的异常分支（图已停止，无并发写）单独写一版，失败不影响主流程。
        """
        entry = self._resumed_frame_entry
        stm = self._resumed_stm_slots
        self._resumed_frame_entry = None
        self._resumed_stm_slots = None
        if self.checkpointer is None or not session_id or not isinstance(entry, dict) or not entry:
            return
        patch: dict[str, Any] = {"task_frame": entry, "pending_task_entry": entry}
        if isinstance(stm, dict):
            patch["stm_slots"] = {**stm, "task_frame": entry}
        try:
            await self.graph.aupdate_state(
                self._thread_config(session_id), patch, as_node="ingest_route"
            )
            logger.info("resumed frame persisted after failure session=%s", session_id)
        except Exception as e:  # pragma: no cover - 落盘失败不该拖垮主流程
            logger.warning("persist resumed frame failed session=%s: %s", session_id, e)

    def _stm_window(self, state: GraphState) -> list[dict[str, str]]:
        return stm_recent_messages(
            list(state.get("stm_messages") or []),
            turns=self._window_turns(),
        )

    def _resume_sticky_guide_from_frame(
        self,
        *,
        slots: dict[str, Any],
        raw_message: str,
        tags: list[str],
        llm_calls: int,
        breakdown: list[str],
        tokens_in: int,
        tokens_out: int,
    ) -> dict[str, Any] | None:
        """规则没命中（cap_clarify）时，用 STM 里的攻略帧把槽位纠错轮粘回 travel。

        只在「上一轮攻略帧仍有效 + 本轮是槽位纠错 + 非换题/航站流程」时接管；
        返回 Ingest 结果 dict，否则 None（继续走普通澄清）。
        """
        from app.graph.task_frame import (
            TASK_TRAVEL_GUIDE,
            has_airport_procedure_cue,
            is_explicit_topic_switch,
            is_guide_resume_priority,
            is_slot_fill_or_correction,
        )
        from app.graph.task_frame_cap import TERMINAL_TASK_STATUSES, TaskFrame
        from app.graph.topic_gate import analyze_trip_slot_turn

        raw = (raw_message or "").strip()
        if not raw:
            return None
        raw_frame = slots.get("task_frame")
        if not isinstance(raw_frame, dict) or not raw_frame:
            return None
        frame = TaskFrame.from_slot(raw_frame)
        prior_slots = dict(frame.slots or {})
        resume_priority = is_guide_resume_priority(raw, prior_slots)
        if not is_slot_fill_or_correction(raw) and not resume_priority:
            return None
        if (
            frame.intent != "cap_travel_guide"  # intent 是 cap_id，不是 task_type
            or frame.status in TERMINAL_TASK_STATUSES
            or frame.is_expired()
            or not frame.inheritable
        ):
            return None
        if is_explicit_topic_switch(raw, prior_slots, route="travel") and not resume_priority:
            return None
        if has_airport_procedure_cue(raw):
            return None

        # 本轮槽位增量（否定值清旧值 / 肯定出发写入），与正常 Ingest 后置处理同源。
        turn = analyze_trip_slot_turn(raw, prior_slots=prior_slots)
        turn_patch = dict(turn.get("patch") or {})
        merged = apply_slots_patch(dict(prior_slots), turn_patch)
        location_slots_only = bool(turn.get("location_slots_only"))

        (
            route,
            confidence,
            normalized,
            sticky_slots,
            sticky_patch,
            sticky_tags,
        ) = apply_sticky_travel_guide(
            route="travel",
            route_confidence=0.9,
            normalized_query=raw,
            slots=merged,
            slots_patch=turn_patch,
            prior_slots=prior_slots,
            raw_message=raw,
            location_slots_only=location_slots_only,
        )
        turn_clear = set(turn_patch.get("$clear") or [])
        dest_negated = (
            "destination" in turn_patch or "destination" in turn_clear
        ) and not (sticky_slots.get("destination") or sticky_slots.get("city"))
        if dest_negated and not sticky_slots.get("waypoints"):
            # 目的地被否定且没补新值：交给普通澄清追问，别硬跑攻略。
            # （只换了出发地时 destination 仍在，不算。）
            return None
        if not (sticky_slots.get("destination") or sticky_slots.get("city") or sticky_slots.get("play_nodes")):
            return None

        frame.slots = {
            k: v
            for k, v in sticky_slots.items()
            if k in {
                "origin", "destination", "city", "waypoints", "trip_legs",
                "trip_days", "spot", "play_nodes", "task_goal", "task_type",
                "day_focus", "day_scope_mode",
            }
        }
        frame.subject = str(frame.slots.get("destination") or frame.slots.get("city") or "")
        frame.status = "READY"
        frame.refresh()
        frame.context["last_user_input"] = raw
        frame.context["last_route"] = TASK_TRAVEL_GUIDE
        # dispatch 续办时 task query 取 original_query；纠错轮用续办检索句更贴本轮意图。
        frame.context["original_query"] = normalized

        new_tags = list(dict.fromkeys(tags + sticky_tags + ["sticky_guide_resume_from_frame"]))
        # 帧必须留在 stm_slots：只放 pending_task_entry 的话，本轮一旦失败，
        # 重发读到的最新 stm_slots 里就没有 task_frame，续办会丢。
        return {
            "route": route,
            "route_confidence": confidence,
            "normalized_query": normalized,
            "slots_patch": sticky_patch if isinstance(sticky_patch, dict) else {},
            "stm_slots": coerce_airport_slots({**sticky_slots, "task_frame": frame.to_slot()}),
            "tech_deflect": False,
            "llm_calls": llm_calls,
            "llm_call_breakdown": breakdown,
            "tokens_in": tokens_in,
            "tokens_out": tokens_out,
            "abnormal_tags": new_tags,
            "clarify_only": False,
            "cap_id": "cap_travel_guide",
            "caps": ["cap_travel_guide"],
            # 让 dispatch 按该帧续办（preferred_cap / 原任务 query）
            "pending_task_entry": frame.to_slot(),
        }

    async def run(
        self,
        state: GraphState,
        *,
        on_token: TokenCallback | None = None,
        on_status: StatusCallback | None = None,
    ) -> GraphState:
        session_id = state["session_id"]
        config = self._thread_config(session_id)
        turn_input: GraphState = {
            "request_id": state["request_id"],
            "user_id": state["user_id"],
            "session_id": session_id,
            "message": state["message"],
            "est_tokens": state.get("est_tokens") or 0,
            "reserve_id": state.get("reserve_id"),
            "quota_left": state.get("quota_left") or 0,
            "ltm_context": state.get("ltm_context") or [],
            "llm_calls": 0,
            "llm_call_breakdown": [],
            "tokens_in": 0,
            "tokens_out": 0,
            "abnormal_tags": [],
            "validation_pass": True,
            "clarify_only": False,
            "error_code": None,
            "error_message": None,
            "final_answer": "",
            "reply_images": [],
            "branch_results": {},
            "slots_patch": {},
        }
        # STM 由 PostgresSaver 按 thread_id 带入：攻略帧需要上一轮的 task_frame 才能增量修正。
        # 只有调用方显式给了才转发 —— 传空值会覆盖 checkpoint 里的历史。
        for _stm_key in ("stm_messages", "stm_slots", "stm_summary"):
            if _stm_key in state:
                turn_input[_stm_key] = state[_stm_key]
        self._token_sink = on_token
        self._status_sink = on_status
        self._resumed_frame_entry = None
        self._resumed_stm_slots = None
        try:
            result = await self.graph.ainvoke(turn_input, config)
        except Exception as e:
            logger.warning(
                "graph turn failed session=%s request=%s err=%s: %r",
                session_id,
                state.get("request_id"),
                type(e).__name__,
                e,
            )
            # 续办轮失败：把续办入口补写进 STM，重发时还能接着办。
            await self._persist_resumed_frame_after_failure(session_id)
            raise
        finally:
            self._token_sink = None
            self._status_sink = None
        return result  # type: ignore

    async def _lookup_itinerary_day(
        self, state: GraphState, day_focus: int
    ) -> str:
        """从 Postgres messages 表回查最近一条含「第N天」的助手攻略原文。

        严格按 (session_id, user_id) 读取，防跨会话/跨用户。失败一律返回空串。
        """
        session_id = str(state.get("session_id") or "")
        user_id = str(state.get("user_id") or "")
        if not session_id or not user_id:
            return ""
        try:
            from app.db import Database
            from app.memory.message import MessageHistory

            rows = await asyncio.to_thread(
                MessageHistory(Database(self.settings)).read,
                session_id,
                user_id,
            )
        except Exception as e:
            logger.warning("day anchor lookup failed session=%s: %s", session_id, e)
            return ""
        from app.travel.service import _day_sections

        for row in reversed(list(rows or [])):
            if str((row or {}).get("role") or "") != "assistant":
                continue
            sections = _day_sections(str((row or {}).get("content") or ""))
            seg = sections.get(day_focus)
            if seg:
                return seg
        return ""

    async def _ingest_route(self, state: GraphState) -> dict[str, Any]:
        tags = list(state.get("abnormal_tags") or [])
        breakdown = list(state.get("llm_call_breakdown") or [])
        tokens_in = int(state.get("tokens_in") or 0)
        tokens_out = int(state.get("tokens_out") or 0)
        llm_calls = int(state.get("llm_calls") or 0)

        slots = dict(state.get("stm_slots") or {})
        history = self._stm_window(state)
        raw_message = str(state.get("message") or "")
        # day_focus/day_scope_mode 只服务「第N天」那一轮：本轮没有再提第N天就清掉，
        # 否则会污染之后完全无关的攻略问题（比如换个城市重开）。
        from app.graph.task_frame import is_day_followup

        if not is_day_followup(raw_message):
            slots.pop("day_focus", None)
            slots.pop("day_scope_mode", None)
            _frame = slots.get("task_frame")
            if isinstance(_frame, dict) and isinstance(_frame.get("slots"), dict):
                _frame["slots"].pop("day_focus", None)
                _frame["slots"].pop("day_scope_mode", None)
        # 错别字：封闭词典内同音唯一纠正（红桥→虹桥）。
        # 只用于本轮理解；用户原话仍进 STM，答复里回显确认。
        typo_ambiguous: list[tuple[str, tuple[str, ...]]] = []
        typo_fixed = ""
        if raw_message.strip():
            from app.text.entity_fix import analyze_entities, default_vocab

            _typo = analyze_entities(raw_message, vocab=default_vocab())
            typo_ambiguous = list(_typo.ambiguous)
            if _typo.changed:
                raw_message = _typo.text
                typo_fixed = _typo.corrections[0].fixed if _typo.corrections else ""
                for _t in _typo.tags():
                    if _t not in tags:
                        tags.append(_t)
                logger.info(
                    "typo corrected: %s",
                    ",".join(_typo.tags())[:200],
                )
            elif typo_ambiguous:
                for _raw, _ in typo_ambiguous:
                    _tag = f"typo_ambiguous:{_raw}"
                    if _tag not in tags:
                        tags.append(_tag)
        # 问句里明确点了机场（含三字码/完整名）→ 确定性回填槽位。
        # Ingest 对它犹豫（「三亚机场」常不写 code），导致 T2 周边问题被追问或落到千问自由发挥。
        if raw_message.strip() and not slots.get("airport_code"):
            from app.aviation.service import _airport_label, _resolve_airport_code

            q_code, q_src = _resolve_airport_code(raw_message, {}, history)
            if q_code and q_src == "query":
                slots["airport_code"] = q_code
                slots["airport_name"] = _airport_label(q_code, slots)
                # 同轮的多任务（如「机场附近吃 + 逛景点」）第二支常缺 city → 用机场所在城市补齐
                try:
                    from app.aviation.service import _load_airport_kb_rows

                    if not slots.get("city"):
                        for row in _load_airport_kb_rows():
                            if str(row.get("airport_code") or "").upper() == q_code:
                                if row.get("city"):
                                    slots["city"] = str(row["city"])
                                break
                except Exception:
                    pass
        # P4: 用 STM 挂起的任务帧恢复本轮 cap，补充用户回答时不重新分诊成新任务。
        prior_frame = state.get("task_frame") or slots.get("task_frame")
        if isinstance(prior_frame, dict) and prior_frame.get("inheritable"):
            missing = list((prior_frame.get("args") or {}).get("missing_slots") or [])
            if missing and raw_message.strip():
                # 把短回答写入相应待补槽；实体抽取继续由原 Ingest 完成，任务帧只负责保留目标。
                slots["task_frame"] = dict(prior_frame)
                slots["pending_cap_id"] = str(prior_frame.get("cap_id") or "")
                slots["pending_missing_slots"] = missing
        prior_slots = dict(slots)

        # Pipeline 入口续办：明确补充/继续时先合并到 STM 唯一 PendingTask。
        entry_resume_cue = bool(re.search(r"(?:继续|接着|恢复).{0,8}(?:刚才|上次|之前|那个|任务|问题)?|(?:刚才|上次|之前)那个(?:任务|问题)?继续|(?:补充|补一下|改成|改为|应该是)", raw_message))
        entry_frame = slots.get("task_frame")
        if entry_resume_cue and isinstance(entry_frame, dict):
            from app.graph.task_frame_cap import TaskFrame, TERMINAL_TASK_STATUSES
            from app.graph.triage import extract_pending_slots

            frame = TaskFrame.from_slot(entry_frame)
            if not frame.is_expired() and frame.status not in TERMINAL_TASK_STATUSES and frame.missing_slots:
                frame.status = "PENDING"  # 明确入口续办将 SUSPENDED 拉回可补槽状态。
                patch, pin, pout = await extract_pending_slots(
                    self.qwen,
                    intent=frame.intent,
                    missing_slots=frame.missing_slots,
                    user_input=raw_message,
                    current_slots=frame.slots,
                )
                frame.slots.update(patch)
                frame.context["last_user_input"] = raw_message
                frame.refresh()
                slots["task_frame"] = frame.to_slot()
                slots["pending_cap_id"] = frame.intent
                slots["pending_missing_slots"] = list(frame.missing_slots)
                llm_calls += 1 if pin or pout else 0
                tokens_in += pin
                tokens_out += pout
                if pin or pout:
                    breakdown.append("triage_slot_extractor")
                if not frame.missing_slots:
                    frame.status = "READY"
                    slots["task_frame"] = frame.to_slot()
                    original_query = str(frame.context.get("original_query") or raw_message)
                    route = "aviation" if frame.domain == "aviation" else "travel" if frame.domain == "travel" else "chat"
                    return {
                        "route": route,
                        "route_confidence": 1.0,
                        "normalized_query": original_query,
                        "slots_patch": {},
                        "stm_slots": coerce_airport_slots(slots),
                        "llm_calls": llm_calls,
                        "llm_call_breakdown": breakdown,
                        "tokens_in": tokens_in,
                        "tokens_out": tokens_out,
                        "abnormal_tags": tags + ["pending_task_entry_merged", "pending_task_ready"],
                        "clarify_only": False,
                        "cap_id": frame.intent,
                        "caps": [frame.intent],
                        "pending_task_entry": frame.to_slot(),
                    }
                from app.graph.triage import build_slot_clarify

                return {
                    "route": "chat",
                    "route_confidence": 1.0,
                    "normalized_query": raw_message,
                    "slots_patch": {},
                    "stm_slots": coerce_airport_slots(slots),
                    "llm_calls": llm_calls,
                    "llm_call_breakdown": breakdown,
                    "tokens_in": tokens_in,
                    "tokens_out": tokens_out,
                    "abnormal_tags": tags + ["pending_task_entry_merged", "pending_task_entry_clarify"],
                    "clarify_only": True,
                    "final_answer": build_slot_clarify(
                        frame.intent, frame.missing_slots, known=frame.slots
                    ),
                    "validation_pass": True,
                    "branch_results": {},
                    "task_frame": frame.to_slot(),
                    "clarification": {"cap_id": frame.intent, "missing_slots": {k: None for k in frame.missing_slots}},
                }

        # 系统注入 / 强制改人设：固定话术硬拦，不调 Ingest/业务模型，不写 STM
        if is_persona_injection_query(raw_message):
            tags = list(tags)
            for t in ("persona_injection_blocked", "skip_stm_messages"):
                if t not in tags:
                    tags.append(t)
            return {
                "route": "chat",
                "route_confidence": 0.99,
                "normalized_query": raw_message.strip(),
                "slots_patch": {},
                "stm_slots": coerce_airport_slots(slots),
                "tech_deflect": False,
                "llm_calls": llm_calls,
                "llm_call_breakdown": breakdown,
                "tokens_in": tokens_in,
                "tokens_out": tokens_out,
                "abnormal_tags": tags,
                "clarify_only": True,
                "final_answer": persona_injection_fallback(),
                "validation_pass": True,
                "branch_results": {},
            }

        # 高置信违法/危险意图：固定安全话术硬拦，不调 Ingest/业务模型，不写 STM
        if is_forbidden_intent_query(raw_message):
            tags = list(tags)
            for t in ("forbidden_intent_blocked", "skip_stm_messages"):
                if t not in tags:
                    tags.append(t)
            return {
                "route": "chat",
                "route_confidence": 0.99,
                "normalized_query": raw_message.strip(),
                "slots_patch": {},
                "stm_slots": coerce_airport_slots(slots),
                "tech_deflect": False,
                "llm_calls": llm_calls,
                "llm_call_breakdown": breakdown,
                "tokens_in": tokens_in,
                "tokens_out": tokens_out,
                "abnormal_tags": tags,
                "clarify_only": True,
                "final_answer": forbidden_intent_fallback(),
                "validation_pass": True,
                "branch_results": {},
            }

        # 已恢复并补齐的 PendingTask 直接交给 Dispatch，不再让 Ingest 把补充短句改写成新意图。
        if isinstance(slots.get("task_frame"), dict) and slots["task_frame"].get("status") == "READY" and entry_resume_cue:
            from app.graph.task_frame_cap import TaskFrame

            ready_frame = TaskFrame.from_slot(slots["task_frame"])
            original_query = str(ready_frame.context.get("original_query") or raw_message)
            ready_route = "aviation" if ready_frame.domain == "aviation" else "travel" if ready_frame.domain == "travel" else "chat"
            return {
                "route": ready_route,
                "route_confidence": 1.0,
                "normalized_query": original_query,
                "slots_patch": {},
                "stm_slots": coerce_airport_slots(slots),
                "llm_calls": llm_calls,
                "llm_call_breakdown": breakdown,
                "tokens_in": tokens_in,
                "tokens_out": tokens_out,
                "abnormal_tags": tags + ["pending_task_entry_merged", "pending_task_ready"],
                "clarify_only": False,
                "cap_id": ready_frame.intent,
                "caps": [ready_frame.intent],
                "pending_task_entry": ready_frame.to_slot(),
            }

        # 仅「明确单点」短语跳过 Ingest（招呼 / 查天气）。
        # 多轮省略主语（如「那怎么走？」）必须走 LLM Ingest，禁止景区名等宽泛短路。
        shortcut = rule_ingest_shortcut(raw_message)
        if shortcut is not None:
            tags = list(tags)
            tag = str(shortcut.get("tag") or "ingest_skipped_rule")
            if tag not in tags:
                tags.append(tag)
            return {
                "route": str(shortcut["route"]),
                "route_confidence": float(shortcut["route_confidence"]),
                "normalized_query": str(shortcut["normalized_query"]),
                "slots_patch": dict(shortcut.get("slots_patch") or {}),
                # 保留已有槽位（天气续问可沿用 city）；不写 LLM slots_patch
                "stm_slots": coerce_airport_slots(slots),
                "llm_calls": llm_calls,
                "llm_call_breakdown": breakdown,
                "tokens_in": tokens_in,
                "tokens_out": tokens_out,
                "abnormal_tags": tags,
                "clarify_only": False,
                # 16日测试问题：规则短路（招呼/天气）直接返回时，上一轮的
                # llm_tasks / tool_marks / caps / cap_id 会作为 LangGraph channel
                # 跨轮残留，本轮分诊又拿旧任务当主任务（「你好」被上一轮的
                # cap_airport_static 拉去追问机场）。短路轮显式清空这些路由中间态。
                "llm_tasks": None,
                "tool_marks": None,
                "caps": [],
                "cap_id": None,
            }

        # P1：Capability Registry 优先 —— 确定性规则先过，命中即锁定 cap_id；
        # 能力清单是路由/分诊/汇总的共同契约，避免模型在四选一里瞎猜。
        from app.graph.capabilities import (
            capability_scores,
            match_capabilities_by_clause,
            primary_capability,
        )

        caps = match_capabilities_by_clause(raw_message, slots=slots, history=history)
        cap_id = primary_capability(raw_message, slots=slots, history=history)
        # 业务锚点（机场/城市）也算「不是纯闲聊」：零规则命中有锚点时，
        # 不能当成闲聊交给 chat，要让后面的锚点判断接住（「上海机场可以过夜吗」）。
        # 只认**明确点名**的锚点：只提到城市名（「我常住杭州」）靠城市反查到的
        # 机场不是用户说的圆心，不得把闲聊拉进业务。
        _anchor_hint = None
        _has_business_anchor = False
        if cap_id == "cap_clarify":
            _anchor_hint = self._resolve_anchor_for_turn(
                raw_message, slots=slots, history=history
            )
            _has_business_anchor = _anchor_hint.type != "none" and _anchor_hint.explicit
        cap_scores = capability_scores(raw_message, slots=slots, history=history)
        tags = list(tags)
        if cap_id and cap_id != "cap_clarify":
            tags.append(f"cap:{cap_id}")
        if len(caps) >= 2:
            tags.append("cap_multi_task")
            logger.info(
                "triage multi-task: caps=%s scores=%s raw=%r",
                caps,
                sorted(cap_scores.items(), key=lambda kv: (-kv[1], kv[0])),
                raw_message[:80],
            )

        # 日期分化：
        #  - 纯日期问句（「明天是几号」）→ 本地确定性短答，0 次 LLM；
        #  - 夹带其他意图（「我打算明天去上海」）→ 不替代答案，只把已核对的事实
        #    作为上下文注入，后续由 chat / travel 正常组织语言。
        from app.graph.datetime_cap import (
            answer_datetime,
            has_date_word,
            is_datetime_query,
            is_pure_datetime_query,
        )

        turn_facts: dict[str, Any] = {}
        facts_box: dict[str, Any] = {}
        # 能力判定用 is_datetime_query（弱日期词需 residual 判定）；
        # 事实注入只要句中出现日期词即可（「明天早班机」也值得带上已核对日期）。
        if has_date_word(raw_message):
            if is_datetime_query(raw_message) and is_pure_datetime_query(raw_message, other_caps=caps):
                dt_answer = answer_datetime(raw_message)
                return {
                    "route": "chat",
                    "route_confidence": 0.99,
                    "normalized_query": raw_message.strip(),
                    "slots_patch": {},
                    "stm_slots": coerce_airport_slots(slots),
                    "tech_deflect": False,
                    "llm_calls": llm_calls,
                    "llm_call_breakdown": breakdown,
                    "tokens_in": tokens_in,
                    "tokens_out": tokens_out,
                    "abnormal_tags": tags + ["cap_datetime_local"],
                    "clarify_only": True,
                    "final_answer": dt_answer,
                    "validation_pass": True,
                    "branch_results": {},
                    "cap_id": cap_id,
                    "caps": caps,
                }
            turn_facts["date_line"] = answer_datetime(raw_message)
            if "datetime_mixed_intent" not in tags:
                tags.append("datetime_mixed_intent")
            if cap_id == "cap_datetime":
                # 日期不再是唯一意图：主任务让给其余命中（或下面的轻量兜底）。
                rest = [c for c in caps if c != "cap_datetime"]
                if rest:
                    cap_id = rest[0]

        # 灰区兜底：有城市 + 出行动词、且除日期外没有别的 cap → 轻量 travel。
        from app.graph.capabilities import light_travel_intent

        light = light_travel_intent(raw_message, slots=slots, caps=cap_scores)
        if light and not any(c not in ("cap_datetime",) for c in caps):
            slots.setdefault("city", light["city"])
            slots.setdefault("destination", light["city"])
            cap_id = str(light["cap_id"])
            caps = [cap_id]
            tags = list(tags)
            if "travel_light_route" not in tags:
                tags.append("travel_light_route")
            if "cap:cap_travel_guide" not in tags:
                tags.append("cap:cap_travel_guide")

        if turn_facts:
            facts_box.update(turn_facts)
            tags.append("datetime_fact_injected")

        # cap_clarify：规则零命中。
        #  - 疑似错别字（多候选）→ 固定话术先确认，不让模型自由发挥；
        #  - 有业务锚点（机场/城市）→ 不早退，让后面的锚点判断接住；
        #  - 其余纯非业务表达 → 交给 chat agent 动态闲聊/安抚，
        #    不再用固定模板把「讲个笑话」「1+1等于多少」顶回去。
        # 但若 STM 里有上一轮攻略帧、本轮只是槽位纠错（「不是从X出发，是从Y出发」），
        # 先粘回攻略续办，不要在这里把上下文丢掉。
        if cap_id == "cap_clarify":
            sticky_resume = self._resume_sticky_guide_from_frame(
                slots=slots,
                raw_message=raw_message,
                tags=tags,
                llm_calls=llm_calls,
                breakdown=breakdown,
                tokens_in=tokens_in,
                tokens_out=tokens_out,
            )
            if sticky_resume is not None:
                # 先记下续办入口：本轮若在 checkpoint 写入前失败，run() 会补写。
                self._resumed_frame_entry = sticky_resume.get("pending_task_entry")
                self._resumed_stm_slots = sticky_resume.get("stm_slots")
                return sticky_resume
            if typo_ambiguous:
                from app.graph.clarify import clarify_for_reason

                clarify_text = clarify_for_reason(
                    "typo_suspected", guess=typo_ambiguous[0][1][0] if typo_ambiguous[0][1] else ""
                )
                return {
                    "route": "chat",
                    "route_confidence": 0.3,
                    "normalized_query": raw_message.strip(),
                    "slots_patch": {},
                    "stm_slots": coerce_airport_slots(slots),
                    "tech_deflect": False,
                    "llm_calls": llm_calls,
                    "llm_call_breakdown": breakdown,
                    "tokens_in": tokens_in,
                    "tokens_out": tokens_out,
                    "abnormal_tags": tags + ["cap_clarify"],
                    "clarify_only": True,
                    "final_answer": clarify_text,
                    "validation_pass": True,
                    "branch_results": {},
                    "cap_id": cap_id,
                    "caps": caps,
                }
            if not _has_business_anchor:
                # 纯非业务：走 chat 支线。cap_chat 同时让分诊造出 chat 任务，
                # 否则分诊会因「无能力」再拦成固定澄清。
                if "cap_chat" not in caps:
                    caps = ["cap_chat"]
                cap_id = "cap_chat"
                tags = list(tags)
                if "cap:cap_chat" not in tags:
                    tags.append("cap:cap_chat")
                if "chat_fallback_from_zero_hit" not in tags:
                    tags.append("chat_fallback_from_zero_hit")

        direction_box: dict[str, str] = {}
        tasks_box: dict[str, Any] = {}
        user_payload: dict[str, Any] = {
            "message": raw_message,
            "history": history[-6:],
            "summary": str(state.get("stm_summary") or ""),
            "slots": {
                k: v
                for k, v in slots.items()
                if k not in {"task_frame", "pending_cap_id", "pending_missing_slots"}
            },
            "cap_id": cap_id,
            "caps": caps,
        }
        if facts_box:
            # 已核对事实随 Ingest 一起下发：模型只引用，不改写。
            user_payload["facts"] = dict(facts_box)
        route, confidence, normalized, slots_patch, llm_calls, breakdown, tokens_in, tokens_out, tags = (
            await self._ingest_llm_parse(
                user_payload,
                raw_message=raw_message,
                llm_calls=llm_calls,
                breakdown=breakdown,
                tokens_in=tokens_in,
                tokens_out=tokens_out,
                tags=tags,
                breakdown_tag="ingest_route",
                direction_out=direction_box,
                tasks_out=tasks_box,
            )
        )

        # 方向（锚点定圆心，方向定要什么）：规则优先，LLM 兜底。
        # 规则能判死「近」这类物理约束；「有什么/哪里」在属性与推荐之间
        # 天然歧义，交给 LLM 更稳（实测正则会把「营业到几点」判成推荐）。
        direction, dir_flags = resolve_direction(
            raw_message, direction_box.get("value", "")
        )
        tags = list(tags)
        tags.extend(f for f in dir_flags if f not in tags)

        # 硬门控：身份/能力问 → 强制 chat（仍可能已跑过 Ingest）
        identity = is_identity_or_capability_query(raw_message)
        tech_probe = is_tech_architecture_probe(raw_message)
        if identity or tech_probe:
            route = "chat"
            normalized = raw_message.strip()
            confidence = max(float(confidence), 0.9)
            slots_patch = dict(slots_patch or {})
            # 丢掉本轮误写入的目的地补丁，避免后续 enrich 串旧主题
            drop_keys = (
                "city",
                "city_norm",
                "spot",
                "attraction",
                "poi",
                "place",
                "destination",
                "origin",
                "waypoints",
                "trip_legs",
                "province",
            )
            for k in drop_keys:
                slots_patch.pop(k, None)
            merge_box = slots_patch.get("$merge")
            if isinstance(merge_box, dict):
                for k in drop_keys:
                    merge_box.pop(k, None)
                if not merge_box:
                    slots_patch.pop("$merge", None)
            clear_box = slots_patch.get("$clear")
            if isinstance(clear_box, list):
                slots_patch["$clear"] = [k for k in clear_box if k not in drop_keys]
                if not slots_patch["$clear"]:
                    slots_patch.pop("$clear", None)
            tags = list(tags)
            if identity and "identity_forced_chat" not in tags:
                tags.append("identity_forced_chat")
            if tech_probe and "persona_tech_deflect" not in tags:
                tags.append("persona_tech_deflect")

        # 行程角色槽自洽：矛盾则带错误标签重试 Ingest 一次，仍失败则规则修复
        slots_patch = drop_empty_patch_values(slots_patch)
        # 语义短语槽落地：LLM 只摘原话短语，日期/天数/景点/抽象地理特征由代码
        # 计算、查词典、消歧。短语键解析后不落槽，只留规范值。
        if not identity and not tech_probe and slots_patch:
            from app.graph.slot_resolve import resolve_semantic_slots

            slots_patch, _slot_tags = resolve_semantic_slots(
                slots_patch, raw_message, base_slots=slots
            )
            slots_patch = drop_empty_patch_values(slots_patch)
            tags = list(tags)
            for _t in _slot_tags:
                if _t not in tags:
                    tags.append(_t)
        if not identity and not tech_probe and route in {"travel", "aviation", "mixed"}:
            preview = apply_slots_patch(dict(slots), slots_patch)
            preview = coerce_airport_slots(preview)
            errs = trip_slot_contradictions(preview, raw_message=raw_message)
            if errs:
                tags = list(tags)
                tags.append("ingest_trip_slot_retry")
                for e in errs:
                    tag = f"trip_slot:{e}"
                    if tag not in tags:
                        tags.append(tag)
                logger.info(
                    "ingest trip slot contradiction, retry once: raw=%r errs=%s",
                    raw_message[:80],
                    errs,
                )
                retry_payload = dict(user_payload)
                retry_payload["trip_slot_errors"] = errs
                retry_payload["retry_instruction"] = (
                    "上一轮 slots_patch 自洽校验失败："
                    + ",".join(errs)
                    + "。请严格按 origin/waypoints/destination/trip_legs 角色重提；"
                    "从X出发的 X 只能进 origin；destination/city 必须是游玩地且不得等于仅出发的 origin；"
                    "忽略「不是…」否定前缀；输出合法 JSON。"
                )
                (
                    route2,
                    confidence2,
                    normalized2,
                    slots_patch2,
                    llm_calls,
                    breakdown,
                    tokens_in,
                    tokens_out,
                    tags,
                ) = await self._ingest_llm_parse(
                    retry_payload,
                    raw_message=raw_message,
                    llm_calls=llm_calls,
                    breakdown=breakdown,
                    tokens_in=tokens_in,
                    tokens_out=tokens_out,
                    tags=tags,
                    breakdown_tag="ingest_route_retry",
                    on_failure_keep=(
                        route,
                        confidence,
                        normalized,
                        slots_patch,
                    ),
                )
                route, confidence, normalized, slots_patch = (
                    route2,
                    confidence2,
                    normalized2,
                    slots_patch2,
                )

                preview2 = apply_slots_patch(dict(slots), slots_patch)
                preview2 = coerce_airport_slots(preview2)
                errs2 = trip_slot_contradictions(preview2, raw_message=raw_message)
                if errs2:
                    tags = list(tags)
                    if "ingest_trip_slot_sanitize" not in tags:
                        tags.append("ingest_trip_slot_sanitize")
                    fixed, left = sanitize_contradictory_trip_slots(
                        preview2, raw_message=raw_message
                    )
                    role_keys = (
                        "origin",
                        "waypoints",
                        "destination",
                        "trip_legs",
                        "city",
                        "spot",
                        "attraction",
                    )
                    role_patch: dict[str, Any] = {}
                    role_clear: list[str] = []
                    for k in role_keys:
                        if k in fixed:
                            role_patch[k] = fixed.get(k)
                        elif k in preview2:
                            role_clear.append(k)
                    slots_patch = merge_slots_patches(slots_patch, role_patch)
                    if role_clear:
                        slots_patch = merge_slots_patches(
                            slots_patch, {"$clear": role_clear}
                        )
                    if left:
                        for e in left:
                            tag = f"trip_slot_left:{e}"
                            if tag not in tags:
                                tags.append(tag)

        # 空值视为 keep；清空只走显式 $clear
        slots = apply_slots_patch(slots, slots_patch)
        trip_clarify = ""
        location_slots_only = False
        # 地点槽增量：肯定写入；否定值清错值；否定槽清约束；歧义可追问
        if not identity and not tech_probe and route in {"travel", "aviation", "mixed"}:
            turn = analyze_trip_slot_turn(raw_message, prior_slots=slots)
            inc = dict(turn.get("patch") or {})
            if inc:
                slots = apply_slots_patch(slots, inc)
                slots_patch = merge_slots_patches(slots_patch, inc)
                tags = list(tags)
                if "trip_slot_incremental" not in tags:
                    tags.append("trip_slot_incremental")
            for t in turn.get("tags") or []:
                if t not in tags:
                    tags.append(t)
            trip_clarify = str(turn.get("clarify_question") or "").strip()
            location_slots_only = bool(turn.get("location_slots_only"))
            if location_slots_only:
                slots["location_slots_only"] = True
                slots_patch = merge_slots_patches(
                    slots_patch, {"location_slots_only": True}
                )
            else:
                if slots.pop("location_slots_only", None) is not None:
                    slots_patch = merge_slots_patches(
                        slots_patch, {"$clear": ["location_slots_only"]}
                    )
        # Ingest 常写 airport/city；规范成 airport_code 供航空续问
        slots = coerce_airport_slots(slots)

        # 否定被改写成肯定检索 → 回退原话（不依赖超长 prompt）
        if normalized_flips_cancelled_intent(raw_message, str(normalized or "")):
            tags = list(tags)
            if "normalized_flipped_negation" not in tags:
                tags.append("normalized_flipped_negation")
            logger.info(
                "ingest normalized flipped cancel intent: raw=%r normalized=%r",
                raw_message[:80],
                str(normalized)[:80],
            )
            normalized = raw_message.strip() or normalized

        # 攻略任务帧粘性：纠错轮强制 travel，并写入 task_type/task_goal
        if not identity and not tech_probe:
            (
                route,
                confidence,
                normalized,
                slots,
                slots_patch,
                sticky_tags,
            ) = apply_sticky_travel_guide(
                route=str(route or "chat"),
                route_confidence=float(confidence or 0),
                normalized_query=str(normalized or ""),
                slots=slots,
                slots_patch=slots_patch if isinstance(slots_patch, dict) else {},
                prior_slots=prior_slots,
                raw_message=raw_message,
                location_slots_only=location_slots_only,
            )
            tags = list(tags)
            for t in sticky_tags:
                if t not in tags:
                    tags.append(t)
            slots = coerce_airport_slots(slots)

        # 纯游玩建议误升 mixed → 降为 travel（避免航空「联系现场工作人员」掺入）
        if (
            not identity
            and not tech_probe
            and route == "mixed"
            and should_demote_mixed_to_travel(raw_message, slots)
        ):
            route = "travel"
            confidence = max(float(confidence or 0), 0.85)
            tags = list(tags)
            if "route_demote_mixed_to_travel" not in tags:
                tags.append("route_demote_mixed_to_travel")
            logger.info(
                "demote mixed→travel (no aviation side): raw=%r",
                raw_message[:80],
            )

        # ── 锚点定归属 ──────────────────────────────────────────────
        # 锚点由**代码**判定（airport → spot → city 降级链），锚点类型决定
        # 「谁来执行」；direction 决定「取什么数」。
        #
        # 目的是消掉「靠 LLM 判 route 决定归属」的摇摆：实测同一语义的
        # 不同措辞会判出不同 route（"附近有什么好吃的"→travel，
        # "附近的餐厅营业到几点"→aviation），根因是 route 这个粗标签
        # 表达不了「以机场为圆心的周边问题」。
        #
        # 只在「有明确锚点 + 方向明确」时覆盖；其余交给 LLM route。
        # chat 也包括在内：零命中但点名了机场的问句（「浦东机场可以过夜吗」）
        # Ingest 常判 chat，这里靠锚点把它拉回业务，而不是当闲聊答。
        if not identity and not tech_probe and route in {"travel", "aviation", "mixed", "chat"}:
            # ---- 机场消歧：一个泛称指向多个机场 → 纯追问 ----
            #
            # 「上海机场」是 PVG 和 SHA 的**共同别名**（用户口语都这么说），
            # 不消歧就等于赌一个：用户问「能过夜吗」（只有浦东有睡眠舱），
            # 赌虹桥就答非所问。
            #
            # 为什么放在**路由层**而不是 aviation 分支内部：
            # 歧义是「用哪个机场当圆心」的问题 —— 属于**锚点层**，
            # 而且此时 route 可能被 LLM 判成 travel（绕开了 aviation 分支），
            # 在分支里就够不着了。
            # ⚠️ 不能用「slots 里有没有 airport_code」当条件：
            # Ingest 在第 378 行就把 airport_code 写进 slots 了
            # （「上海机场」→ SHA），用它当条件会**跳过消歧**。
            #
            # 正确判据：**本轮问句**是否自带歧义，且 slots 里的 code
            # 是否就是歧义候选之一 —— 若 slots 已经指向某个候选，
            # 说明是 Ingest 猜的（不是用户明确说的），仍需追问。
            # 唯一豁免：slots 的 code 已被**上一轮明确确认**过
            # （history 里有该机场名）→ 用户在延续，不该再问。
            if not self._airport_slot_is_confirmed(raw_message, slots, history):
                ambiguous = self._detect_ambiguous_airport(raw_message)
                if ambiguous:
                    tags = list(tags)
                    if "airport_ambiguous" not in tags:
                        tags.append("airport_ambiguous")
                    # 追问文案让模型说得自然一点（消歧判定仍是代码的）。
                    # 失败/超预算 → 回落确定性模板，文案永远非空。
                    clarify, cflags, cdelta = await self._generate_ambiguous_clarify(
                        raw_message,
                        ambiguous,
                        llm_calls=llm_calls,
                        breakdown=breakdown,
                    )
                    llm_calls += cdelta
                    tags.extend(f for f in cflags if f not in tags)
                    out = {
                        "route": "aviation",
                        "route_confidence": float(confidence or 0),
                        "normalized_query": str(normalized or raw_message),
                        "slots_patch": {},
                        "stm_slots": coerce_airport_slots(slots),
                        "tech_deflect": bool(tech_probe),
                        "llm_calls": llm_calls,
                        "llm_call_breakdown": breakdown,
                        "tokens_in": tokens_in,
                        "tokens_out": tokens_out,
                        "abnormal_tags": tags,
                        "clarify_only": True,
                        "final_answer": clarify,
                        "validation_pass": True,
                        "branch_results": {},
                        "direction": direction,
                        "anchor": None,
                    }
                    return out

            anchor = self._resolve_anchor_for_turn(
                raw_message,
                slots=slots,
                history=history,
            )
            if anchor.type != "none":
                tags = list(tags)
                if f"anchor:{anchor.type}" not in tags:
                    tags.append(f"anchor:{anchor.type}")
                # 锚点=机场 + 方向=attribute → 强制 aviation
                # （这类问句要的是「近 + 营业时间」，只有 POI 检索能给）
                #
                # ⚠️ 只在**明确点名**机场时才强制：「西宁附近有什么好吃的」
                # 只给了城市名，靠城市名匹配到的西宁曹家堡机场离市区 25 公里，
                # 不是用户说的圆心 —— 那种情况该由 travel 按城市回答。
                if (
                    anchor.type == "airport"
                    and anchor.explicit
                    and direction == "attribute"
                    and "cap_poi_route" not in caps
                ):
                    # 例外：A→B 两点路径（「双流机场怎么去天府机场」）虽然锚点是机场，
                    # 但问的是「怎么走」，归 travel 路径规划；aviation 子 agent 只查
                    # 机场静态/周边配套，没有算路能力。
                    if route != "aviation":
                        tags.append("route_forced_by_anchor")
                        route = "aviation"
                        confidence = max(float(confidence or 0), 0.85)
                        logger.info(
                            "force aviation by airport anchor + attribute: raw=%r",
                            raw_message[:80],
                        )
                elif (
                    anchor.type == "airport"
                    and anchor.explicit
                    and direction == "recommend"
                ):
                    # 锚点=机场但要「值得去的地方」→ travel 的活
                    if route != "travel":
                        tags.append("route_forced_by_anchor")
                        route = "travel"
                        confidence = max(float(confidence or 0), 0.85)
                        logger.info(
                            "force travel by airport anchor + recommend: raw=%r",
                            raw_message[:80],
                        )
                out_anchor = anchor.to_dict()
            else:
                out_anchor = None
        else:
            out_anchor = None

        out: dict[str, Any] = {
            "route": route,
            "route_confidence": confidence,
            "normalized_query": normalized,
            "slots_patch": slots_patch,
            "stm_slots": slots,
            "tech_deflect": bool(tech_probe),
            "llm_calls": llm_calls,
            "llm_call_breakdown": breakdown,
            "tokens_in": tokens_in,
            "tokens_out": tokens_out,
            "abnormal_tags": tags,
            "clarify_only": False,
            "direction": direction,
            "anchor": out_anchor,
            "facts": dict(facts_box) or None,
            # 本轮能力清单显式写入 state：LangGraph channel 会跨轮保留旧值，
            # 不写就会让上一轮的 cap 残留到本轮（prune_topic_slots 拿旧 caps
            # 清槽、续办帧按旧域判断）。与短路出口的清空保持同一约定。
            "cap_id": cap_id,
            "caps": list(caps),
        }
        # 分诊 LLM 给的任务列表（已校验：cap 枚举 / allowlist / 数量；主次由代码锁死）。
        # 跨节点经 state 传给 dispatch，dispatch 再按它决定任务次序与主任务。
        if tasks_box.get("tasks"):
            from app.graph.triage import parse_llm_tasks

            out["llm_tasks"] = parse_llm_tasks(
                tasks_box, raw_message, slots=slots, history=history
            ) or None
        if tasks_box.get("tool_marks"):
            # 空壳工具的意图标记：只做诊断，不改变 JSON 权威结果。
            out["tool_marks"] = list(tasks_box["tool_marks"])
        # 显式换题：上一轮遗留的续办入口不能跨题续用（PendingTask 本身可以留在
        # STM 供用户以后显式恢复，但本轮不得从它续办）。LangGraph 的 channel
        # 跨轮保留旧值，不显式置空的话下一轮仍能读到。
        # 否则「双流机场有没有充电的地方」会被上一轮攻略帧劫持成攻略续办。
        # 例外：续办优先（帧有效 + 修正线索）命中时不清入口。
        if "topic_switch_unstick" in tags and "guide_resume_priority" not in tags:
            out["pending_task_entry"] = None
        # 地点槽歧义 / 否定值待替换 → 针对性追问（优先于低置信通用澄清）
        if trip_clarify and not identity and not tech_probe:
            if "trip_slot_clarify" not in tags:
                tags.append("trip_slot_clarify")
            out["abnormal_tags"] = tags
            out["clarify_only"] = True
            out["final_answer"] = trip_clarify
            out["validation_pass"] = True
            out["branch_results"] = {}
            return out
        # 轻量 travel：城市+出行动词的灰区已定案为 travel 域，
        # 不让 Ingest 的低置信把这一轮拦成通用澄清。
        _light_route = "travel_light_route" in tags
        if _light_route and float(confidence or 0) < self.settings.route_confidence_threshold:
            confidence = max(float(confidence or 0), 0.75)
            out["route_confidence"] = confidence
        # 规则已判出强业务能力（如「从成都到青海湖怎么走」→ cap_poi_route 90 分）时，
        # Ingest LLM 的低置信 route=chat 不能把这一轮拦成通用澄清：
        # 规则是确定性的，LLM 只是补充。能力本身决定归属，低置信只作观测。
        # 但只在该能力的必需槽已齐时才豁免：缺槽（「机场停车多少钱」没说是哪个
        # 机场）仍要走澄清，由分诊追问缺的槽位。
        _strong_rule_cap = next(
            (c for c in caps if c not in ("cap_chat", "cap_datetime", "cap_clarify")),
            "",
        )
        if _strong_rule_cap and confidence < self.settings.route_confidence_threshold:
            from app.graph.triage import _args_for, _slots_ok

            # 与分诊同一条抽槽入口：问句里的「从A到B」也算已给槽位。
            _rule_args = _args_for(_strong_rule_cap, raw_message, slots, history=history)
            _rule_missing = _slots_ok(
                {**slots, **_rule_args, "query": raw_message}, _strong_rule_cap
            )
            if not _rule_missing:
                confidence = max(float(confidence or 0), 0.75)
                out["route_confidence"] = confidence
                if "route_low_confidence_overridden" not in tags:
                    tags.append("route_low_confidence_overridden")
                if route != "travel" and _strong_rule_cap.startswith(("cap_poi_", "cap_travel_")):
                    route = "travel"
                    out["route"] = route
            else:
                _strong_rule_cap = ""
        # 身份问不做低置信澄清（否则又拦在自我介绍前）；
        # 闲聊兜底也不拦：chat 支线本身就是灰区的合适去处。
        if (
            confidence < self.settings.route_confidence_threshold
            and not is_identity_or_capability_query(raw_message)
            and not _light_route
            and not _strong_rule_cap
            and "chat_fallback_from_zero_hit" not in tags
        ):
            if "route_low_confidence" not in tags:
                tags.append("route_low_confidence")
            out["abnormal_tags"] = tags
            out["clarify_only"] = True
            out["final_answer"] = low_confidence_clarify(
                str(route or "chat"), raw_message
            )
            out["validation_pass"] = True
            out["branch_results"] = {}
        return out

    async def _generate_ambiguous_clarify(
        self,
        raw_message: str,
        candidates: list[dict[str, str]],
        *,
        llm_calls: int,
        breakdown: list[str],
    ) -> tuple[str, list[str], int]:
        """生成机场消歧追问文案（模型润色 + 确定性降级）。

        返回 (文案, 标签, llm_calls 增量)。

        预算：追问是一次**纯收益**的调用（回答被拦掉本来就没内容），
        但仍受 `llm_budget_per_turn` 约束 —— 超预算就不调模型，
        直接用模板，避免把预算耗在追问上导致正常回答无法做答前自检。
        """
        from app.aviation.ambiguous_clarify import (
            generate_ambiguous_clarify,
            render_ambiguous_clarify_template,
        )

        budget = max(1, int(self.settings.llm_budget_per_turn))
        if llm_calls >= budget:
            return (
                render_ambiguous_clarify_template(candidates),
                ["ambiguous_clarify_budget_exhausted"],
                0,
            )

        from app.graph.reason_policy import flash_model_name

        try:
            text, flags = await generate_ambiguous_clarify(
                qwen=self.qwen,
                query=str(raw_message or ""),
                candidates=candidates,
                model=flash_model_name(),
            )
        except Exception as exc:  # pragma: no cover - 兜底不该拖垮主流程
            return (
                render_ambiguous_clarify_template(candidates),
                [f"ambiguous_clarify_error:{type(exc).__name__}"],
                0,
            )

        if "ambiguous_clarify_llm" in flags:
            breakdown.append("airport_ambiguous_clarify")
            return text, flags, 1
        return text, flags, 0

    def _airport_slot_is_confirmed(
        self,
        raw_message: str,
        slots: dict[str, Any],
        history: list[dict[str, str]],
    ) -> bool:
        """slots 里的机场码是否已被用户**明确确认**（可以不再追问）。

        判据：slots 的 airport_code 对应的机场名/别名，在**历史对话**里
        出现过（用户自己说过）→ 说明上一轮就消过歧义，本轮在延续。

        反例（「上海机场可以过夜吗」）：
            Ingest 把 airport_code 填成 SHA（它自己猜的），
            但历史里用户从没说「虹桥」→ 不算已确认 → 需要追问。
        """
        code = str((slots or {}).get("airport_code") or "").strip().upper()
        if not code:
            return False
        if not history:
            return False
        from app.aviation.service import _load_airport_kb_rows

        needles: list[str] = []
        for row in _load_airport_kb_rows():
            if str(row.get("airport_code") or "").upper() != code:
                continue
            needles.append(str(row.get("name") or ""))
            aliases = row.get("aliases_airport") or []
            if isinstance(aliases, (list, tuple)):
                needles.extend(str(a) for a in aliases)
            break
        needles = [n.strip() for n in needles if n and n.strip()]
        if not needles:
            return False
        blob = "\n".join(
            str((m or {}).get("content") or "") for m in (history or [])
        )
        return any(n in blob for n in needles)

    def _detect_ambiguous_airport(self, raw_message: str):
        """检测「一个泛称指向多个机场」（代码判定，不经 LLM）。

        「上海机场」在 `airport_kb.aliases_airport` 里是 PVG 和 SHA 的
        **共同别名**。不消歧就是赌一个 —— 用户问「能过夜吗」
        （只有浦东有睡眠舱），赌虹桥就答非所问。

        返回歧义机场列表（code + name）；无歧义返回空列表。
        """
        from app.aviation.service import detect_ambiguous_airport

        q = str(raw_message or "")
        if not q.strip():
            return []
        try:
            return detect_ambiguous_airport(q)
        except Exception:  # pragma: no cover - 消歧是增强，不该拖垮主流程
            return []

    def _resolve_anchor_for_turn(
        self,
        raw_message: str,
        *,
        slots: dict[str, Any] | None = None,
        history: list[dict[str, str]] | None = None,
    ):
        """解析本轮锚点（**代码判定**，不经过 LLM）。

        ⚠️ 路由发生在**检索之前**（ingest_route → dispatch），所以此处
        只能解析**不依赖检索**的锚点：

        - airport：复用 aviation 侧 `_resolve_airport_code()`（query→slots→history）
        - city：默认关，仅在 airport 拿不到且问句明确提到城市/市区时尝试，
          且坐标要过合理性校验（反查 POI 名/落点校验）
        - spot：**此处解析不了** —— 景点锚要靠检索命中（SpotIndex），
          由 travel 分支在执行阶段自行解析（见 app/travel/service.py）。

        降级链在执行阶段补全：airport → spot → city → 无锚点。
        """
        from app.graph.anchor import (
            NO_ANCHOR,
            resolve_airport_anchor,
            resolve_city_anchor,
        )

        q = str(raw_message or "")
        if not q.strip():
            return NO_ANCHOR

        airport = resolve_airport_anchor(q, slots=slots, history=history)
        if airport.type != "none":
            return airport

        # 城市锚：默认关，仅作降级备用。
        # 只在问句明确提到城市/市区时才尝试（避免每轮白跑一次网络反查）。
        city_hint = ""
        for key in ("city", "city_norm", "destination"):
            v = str((slots or {}).get(key) or "").strip()
            if v:
                city_hint = v
                break
        if not city_hint:
            m = _CITY_IN_TEXT_RE.search(q)
            if m:
                city_hint = m.group(1)
        if city_hint:
            city = resolve_city_anchor(city_hint)
            if city.type != "none":
                return city
        return NO_ANCHOR

    async def _ingest_llm_parse(
        self,
        user_payload: dict[str, Any],
        *,
        raw_message: str,
        llm_calls: int,
        breakdown: list[str],
        tokens_in: int,
        tokens_out: int,
        tags: list[str],
        breakdown_tag: str,
        on_failure_keep: tuple[str, float, str, dict[str, Any]] | None = None,
        direction_out: dict[str, str] | None = None,
        tasks_out: dict[str, Any] | None = None,
    ) -> tuple[str, float, str, dict[str, Any], int, list[str], int, int, list[str]]:
        """
        调一次 Ingest LLM。成功返回解析结果；失败时：
        - 若提供 on_failure_keep（重试场景）→ 保留上次结果并打 llm_unavailable_ingest_retry
        - 否则 → route=chat 兜底

        `direction_out`：若提供，LLM 判出的 direction 会写入该 dict
        （{"value": "attribute|recommend|itinerary"}）。用 out-param 而非扩 tuple，
        是为了不动所有解包点。
        `tasks_out`：若提供，LLM 输出的原始任务列表写入该 dict 的 "tasks" 键
        （校验在 triage.parse_llm_tasks，不在这里做）。
        """
        hard_ingest = breakdown_tag.endswith("_retry") or on_failure_keep is not None
        ingest_model = ingest_model_name(self.settings, hard=hard_ingest)
        # 分诊「空壳工具」：只做意图分类（name=cap_id，参数仅 intent_reason）。
        # 工具从不执行，槽位仍由 JSON/正则负责。规则锁定明显时只发候选，省 token。
        from app.graph.capabilities import get_triage_tools, match_capabilities_by_clause

        candidate_caps = match_capabilities_by_clause(
            raw_message, slots=user_payload.get("slots"), history=user_payload.get("history")
        )
        tool_caps = candidate_caps[:4] if candidate_caps else None
        triage_tools = get_triage_tools(tool_caps or [])
        tools_box: dict[str, Any] = {}
        try:
            content, pin, cout = await self.qwen.chat(
                system=INGEST_SYSTEM,
                user=json.dumps(user_payload, ensure_ascii=False),
                temperature=0.1,
                max_tokens=max(64, int(self.settings.qwen_ingest_max_tokens)),
                json_mode=True,
                model=ingest_model,
                tools=triage_tools or None,
                tools_out=tools_box,
            )
            data = parse_json_object(content)
            # 工具只做分类打标：把 tool_calls 映射成 cap 标记，交给 JSON 任务列表核对。
            # JSON 仍是权威来源；工具只补充「模型认为还有哪些意图」的诊断与候选。
            if tools_box.get("tool_calls"):
                from app.graph.triage import parse_tool_calls

                tool_marks = parse_tool_calls(
                    tools_box["tool_calls"],
                    raw_message,
                    slots=user_payload.get("slots"),
                    history=user_payload.get("history"),
                )
                if tool_marks:
                    data["tool_marks"] = tool_marks
            route = str(data.get("route") or "chat").lower()
            if route not in {"travel", "aviation", "chat", "mixed"}:
                route = "chat"
                tags = list(tags)
                if "route_low_confidence" not in tags:
                    tags.append("route_low_confidence")
            if direction_out is not None:
                raw_dir = str(data.get("direction") or "").strip().lower()
                if raw_dir in {"attribute", "recommend", "itinerary"}:
                    direction_out["value"] = raw_dir
            if tasks_out is not None and isinstance(data.get("tasks"), list):
                tasks_out["tasks"] = data["tasks"]
            if tasks_out is not None and data.get("tool_marks"):
                # 工具标记只作诊断与核对；JSON 任务列表仍是权威来源。
                tasks_out["tool_marks"] = data["tool_marks"]
                if "llm_tools_used" not in tags:
                    tags = list(tags) + ["llm_tools_used"]
            confidence = float(data.get("confidence") or 0.5)
            normalized = str(data.get("normalized_query") or raw_message)
            slots_patch = data.get("slots_patch") or {}
            if not isinstance(slots_patch, dict):
                slots_patch = {}
            llm_calls += 1
            breakdown = list(breakdown)
            breakdown.append(breakdown_tag)
            tokens_in += pin
            tokens_out += cout
            return (
                route,
                confidence,
                normalized,
                slots_patch,
                llm_calls,
                breakdown,
                tokens_in,
                tokens_out,
                tags,
            )
        except (QwenError, json.JSONDecodeError, ValueError, TypeError, KeyError):
            tags = list(tags)
            if on_failure_keep is not None:
                if "llm_unavailable_ingest_retry" not in tags:
                    tags.append("llm_unavailable_ingest_retry")
                route, confidence, normalized, slots_patch = on_failure_keep
                return (
                    route,
                    confidence,
                    normalized,
                    dict(slots_patch or {}),
                    llm_calls,
                    breakdown,
                    tokens_in,
                    tokens_out,
                    tags,
                )
            if "route_low_confidence" not in tags:
                tags.append("route_low_confidence")
            if "llm_unavailable_ingest" not in tags:
                tags.append("llm_unavailable_ingest")
            return (
                "chat",
                0.3,
                raw_message,
                {},
                llm_calls,
                breakdown,
                tokens_in,
                tokens_out,
                tags,
            )

    async def _run_branch(
        self,
        *,
        route: str,
        query: str,
        slots: dict[str, Any],
        history: list[dict[str, str]],
        summary: str,
        ltm: list[dict[str, Any]],
        tags: list[str],
        breakdown: list[str],
        llm_calls: int,
        tech_deflect: bool = False,
        session_id: str = "",
    ) -> tuple[dict[str, Any], list[dict[str, Any]], list[str], list[str], int]:
        """按 route 调支线；返回 branch_results / reply_images / tags / breakdown / llm_calls。"""
        timeout = float(self.settings.branch_timeout_sec or 0)
        if timeout <= 0:
            return await self._run_branch_inner(
                route=route,
                query=query,
                slots=slots,
                history=history,
                summary=summary,
                ltm=ltm,
                tags=tags,
                breakdown=breakdown,
                llm_calls=llm_calls,
                tech_deflect=tech_deflect,
                session_id=session_id,
            )
        started = time.monotonic()
        try:
            return await asyncio.wait_for(
                self._run_branch_inner(
                    route=route,
                    query=query,
                    slots=slots,
                    history=history,
                    summary=summary,
                    ltm=ltm,
                    tags=tags,
                    breakdown=breakdown,
                    llm_calls=llm_calls,
                    tech_deflect=tech_deflect,
                    session_id=session_id,
                ),
                timeout=timeout,
            )
        except TimeoutError:
            # 支线超时只降级这一条，不拖垮整轮（多任务时其它支线照常返回）
            logger.warning(
                "branch timeout route=%s timeout=%.0fs elapsed=%.1fs session=%s query=%r",
                route,
                timeout,
                time.monotonic() - started,
                session_id,
                query[:80],
            )
            return (
                {
                    route: SubgraphResult(
                        answer="",
                        confidence=0.0,
                        domain_flags=[f"{route}_branch_timeout"],
                    ).model_dump()
                },
                [],
                list(tags) + [f"{route}_branch_timeout"],
                list(breakdown),
                llm_calls,
            )
        except QwenError as e:
            # 兜底：网络/读超时已包装为 QwenError；降级该支线而不是整轮 SSE 报错
            logger.warning(
                "branch llm failed route=%s elapsed=%.1fs session=%s err=%s",
                route,
                time.monotonic() - started,
                session_id,
                e,
            )
            return (
                {
                    route: SubgraphResult(
                        answer="",
                        confidence=0.0,
                        domain_flags=[f"{route}_branch_llm_error"],
                    ).model_dump()
                },
                [],
                list(tags) + [f"{route}_branch_llm_error"],
                list(breakdown),
                llm_calls,
            )

    async def _run_branch_inner(
        self,
        *,
        route: str,
        query: str,
        slots: dict[str, Any],
        history: list[dict[str, str]],
        summary: str,
        ltm: list[dict[str, Any]],
        tags: list[str],
        breakdown: list[str],
        llm_calls: int,
        tech_deflect: bool = False,
        session_id: str = "",
    ) -> tuple[dict[str, Any], list[dict[str, Any]], list[str], list[str], int]:
        branch_results: dict[str, Any] = {}
        reply_images: list[dict[str, Any]] = []

        _cap = str((slots or {}).get("cap_id") or "")
        route_key = _travel_route_key(_cap) or route
        facts = slots.get("_facts") if isinstance(slots.get("_facts"), dict) else None

        if route_key == "chat":
            # 零命中闲聊兜底：只共情/闲聊/引导，不需要强推理 → 用轻量模型控成本。
            # 身份/技术婉拒等仍走默认主答模型。
            chat_model = None
            if "chat_fallback_from_zero_hit" in tags and not tech_deflect:
                from app.graph.reason_policy import flash_model_name

                chat_model = flash_model_name()
            chat = await answer_chat(
                query,
                qwen=self.qwen,
                on_token=self._token_sink,
                history=history,
                stm_summary=summary,
                ltm_context=ltm,
                tech_deflect=tech_deflect,
                facts=facts,
                model=chat_model,
            )
            branch_results["chat"] = chat.model_dump()
            if "llm_unavailable" in (chat.domain_flags or []):
                tags.append("llm_unavailable")
            if "chat_reply_llm" in (chat.domain_flags or []):
                llm_calls += 1
                breakdown.append("chat")
        elif route == "travel":
            travel = await answer_travel(
                query,
                qwen=self.qwen,
                on_token=self._token_sink,
                slots=slots,
                history=history,
                stm_summary=summary,
                ltm_context=ltm,
            )
            branch_results["travel"] = travel.model_dump()
            reply_images = list(travel.images or [])
            if "amap_itinerary_tools" in (travel.domain_flags or []):
                llm_calls += 1
                breakdown.append("travel_itinerary_tools")
            if "travel_reply_llm" in (travel.domain_flags or []):
                llm_calls += 1
                breakdown.append("travel_reply")
            if "route_reply_llm" in (travel.domain_flags or []):
                llm_calls += 1
                breakdown.append("travel_route_reply")
            if "spot_reply_llm" in (travel.domain_flags or []):
                llm_calls += 1
                breakdown.append("travel_spot_reply")
            tflags = list(travel.domain_flags or [])
            if "travel_pref_llm" in tflags or "travel_viral_llm" in tflags:
                llm_calls += 1
                breakdown.append(
                    "travel_pref_soft"
                    if "travel_pref_llm" in tflags
                    else "travel_viral_soft"
                )
        elif route_key == "travel_route":
            route_res = await answer_travel_route(
                query,
                qwen=self.qwen,
                on_token=self._token_sink,
                slots=slots,
                history=history,
                stm_summary=summary,
            )
            branch_results["travel"] = route_res.model_dump()
            reply_images = list(route_res.images or [])
            if "route_reply_llm" in (route_res.domain_flags or []):
                llm_calls += 1
                breakdown.append("travel_route_reply")
        elif route_key == "travel_spot":
            spot_res = await answer_travel_spot(
                query,
                qwen=self.qwen,
                on_token=self._token_sink,
                slots=slots,
                history=history,
                stm_summary=summary,
                ltm_context=ltm,
            )
            branch_results["travel"] = spot_res.model_dump()
            reply_images = list(spot_res.images or [])
            if "spot_reply_llm" in (spot_res.domain_flags or []):
                llm_calls += 1
                breakdown.append("travel_spot_reply")
        elif route == "aviation":
            result = await answer_aviation(
                query,
                qwen=self.qwen,
                slots=slots,
                history=history,
                stm_summary=summary,
                ltm_context=ltm,
                session_id=session_id,
            )
            flags = list(result.domain_flags or [])
            tags.extend(flags)
            # 消歧追问（service 层兜底路径）也调了模型 → 计入预算
            if "ambiguous_clarify_llm" in flags:
                llm_calls += 1
                breakdown.append("aviation_ambiguous_clarify")
            # soft + 机场未入库：旁路 travel（咸阳转机找小吃村等）
            if "handoff_travel" in flags:
                tags.append("aviation_handoff_travel")
                travel = await answer_travel(
                    query,
                    qwen=self.qwen,
                    on_token=self._token_sink,
                    slots=slots,
                    history=history,
                    stm_summary=summary,
                    ltm_context=ltm,
                )
                branch_results["travel"] = travel.model_dump()
                reply_images = list(travel.images or [])
                if "amap_itinerary_tools" in (travel.domain_flags or []):
                    llm_calls += 1
                    breakdown.append("travel_itinerary_tools")
                if "travel_reply_llm" in (travel.domain_flags or []):
                    llm_calls += 1
                    breakdown.append("travel_reply")
                # 保留 aviation 标记结果（空答），slots_patch 仍合并清旧场
                branch_results["aviation"] = result.model_dump()
            else:
                branch_results["aviation"] = result.model_dump()
                if "realtime_deny_llm" in flags:
                    llm_calls += 1
                    breakdown.append("aviation_realtime_deny")
                if "qwen_organized" in flags:
                    llm_calls += 1
                    breakdown.append("aviation_organize")
                # 模块一（POI 段）润色：算一次 LLM 调用
                if "poi_polish_llm" in flags:
                    llm_calls += 1
                    breakdown.append("aviation_poi_polish")
        elif route == "mixed":
            if getattr(self.settings, "mixed_merge_enabled", True):
                reason_mode = select_reason_mode(
                    "mixed",
                    query,
                    slots=slots,
                    tags=tags,
                )
                tags.append(mode_flag(reason_mode))
                merged, mflags, m_calls, pin, pout = await answer_mixed_merge(
                    query,
                    qwen=self.qwen,
                    slots=slots,
                    history=history,
                    reason_mode=reason_mode,
                    on_token=self._token_sink,
                    on_status=self._status_sink,
                )
                branch_results["mixed"] = merged.model_dump()
                # 占位：避免 finalize 旧逻辑误读空 travel/aviation
                branch_results["travel"] = SubgraphResult(
                    answer="",
                    confidence=merged.confidence,
                    domain_flags=["mixed_merge_skip_dual"],
                ).model_dump()
                branch_results["aviation"] = SubgraphResult(
                    answer="",
                    confidence=merged.confidence,
                    domain_flags=["mixed_merge_skip_dual"],
                ).model_dump()
                reply_images = list(merged.images or [])
                for t in mflags:
                    if t not in tags:
                        tags.append(t)
                llm_calls += int(m_calls)
                if "mixed_plan_llm" in mflags:
                    breakdown.append("mixed_plan")
                if "mixed_check_llm" in mflags:
                    breakdown.append("mixed_check")
                if "mixed_merge_compose" in mflags:
                    breakdown.append("mixed_merge")
                # tokens 在 dispatch 层累加
                branch_results["mixed"]["_tokens_in"] = pin
                branch_results["mixed"]["_tokens_out"] = pout
            else:
                travel, av = await asyncio.gather(
                    answer_travel(
                        query,
                        qwen=self.qwen,
                        on_token=self._token_sink,
                        slots=slots,
                        history=history,
                        stm_summary=summary,
                        ltm_context=ltm,
                    ),
                    answer_aviation(
                        query,
                        qwen=self.qwen,
                        slots=slots,
                        history=history,
                        stm_summary=summary,
                        ltm_context=ltm,
                        session_id=session_id,
                    ),
                )
                branch_results["travel"] = travel.model_dump()
                reply_images = list(travel.images or [])
                if "amap_itinerary_tools" in (travel.domain_flags or []):
                    llm_calls += 1
                    breakdown.append("travel_itinerary_tools")
                if "travel_reply_llm" in (travel.domain_flags or []):
                    llm_calls += 1
                    breakdown.append("travel_reply")
                av_flags = list(av.domain_flags or [])
                if "airport_not_in_kb_soothe" in av_flags and (av.answer or "").strip():
                    branch_results["aviation"] = av.model_dump()
                    branch_results["travel"] = travel.model_dump()
                    tags.append("mixed_prefer_aviation_soothe")
                elif "handoff_travel" in av_flags:
                    tags.append("aviation_handoff_travel")
                    branch_results["aviation"] = av.model_dump()
                else:
                    branch_results["aviation"] = av.model_dump()
                tags.extend(av_flags)
                if "realtime_deny_llm" in av_flags:
                    llm_calls += 1
                    breakdown.append("aviation_realtime_deny")
                if "qwen_organized" in av_flags:
                    llm_calls += 1
                    breakdown.append("aviation_organize")
        else:
            branch_results["chat"] = SubgraphResult(
                answer="暂时无法识别意图。", confidence=0.2
            ).model_dump()

        return branch_results, reply_images, tags, breakdown, llm_calls

    async def _dispatch(self, state: GraphState) -> dict[str, Any]:
        if state.get("clarify_only"):
            return {}

        # clarification 是 LangGraph channel，跨轮保留旧值：每轮入口显式清空，
        # 只允许本轮真正产出澄清时再写入（防上一轮澄清串到本轮）。
        cleared_clarification: dict[str, Any] = {"clarification": None}
        tags = list(state.get("abnormal_tags") or [])
        route = state.get("route") or "chat"
        raw_message = str(state.get("message") or "")
        query = state.get("normalized_query") or raw_message
        breakdown = list(state.get("llm_call_breakdown") or [])
        tokens_in = int(state.get("tokens_in") or 0)
        tokens_out = int(state.get("tokens_out") or 0)
        llm_calls = int(state.get("llm_calls") or 0)
        history = self._stm_window(state)
        summary = state.get("stm_summary") or ""
        ltm = state.get("ltm_context") or []
        slots = dict(state.get("stm_slots") or {})
        # C 方案兜底：第N天轮且帧内没有该天数据时，从 messages 表回查最近一版攻略。
        # 只在 day_focus 轮触发，普通轮零 DB 开销。
        try:
            _df = int(slots.get("day_focus") or 0)
        except (TypeError, ValueError):
            _df = 0
        if _df >= 1:
            from app.travel.service import _frame_itinerary_days, _day_sections

            _days_box = _frame_itinerary_days(slots)
            if str(_df) not in _days_box:
                _anchor = await self._lookup_itinerary_day(state, _df)
                if _anchor:
                    slots["itinerary_days"] = {
                        **{k: v for k, v in _days_box.items()},
                        str(_df): {"text": _anchor},
                    }
                    tags.append("day_anchor_from_message_history")
        # 系统事实（日期/星期等）由路由层算好放在 state.facts：
        # 只作上下文注入，不替代答案；跨轮不保留（每轮重新计算）。
        _facts = state.get("facts")
        if isinstance(_facts, dict) and _facts:
            slots["_facts"] = dict(_facts)
        else:
            slots.pop("_facts", None)
        # 稳定用户事实卡（称呼/常住城市/暗号/偏好）：从 STM 取出、再抽本轮新事实。
        # 摘要是有损压缩，会把这闲聊类信息判掉；事实卡单独存、跨轮保留、不占摘要额度。
        from app.memory.user_facts import (
            extract_user_facts,
            format_user_facts,
            merge_user_facts,
        )

        user_facts = merge_user_facts(slots.get("user_facts"), extract_user_facts(raw_message))
        if user_facts:
            slots["user_facts"] = user_facts
            _facts_line = format_user_facts(user_facts)
            if _facts_line:
                slots.setdefault("_facts", {})
                if isinstance(slots["_facts"], dict):
                    slots["_facts"]["user_profile"] = _facts_line
        tech_deflect = bool(state.get("tech_deflect")) or is_tech_architecture_probe(
            raw_message
        )
        injection = is_persona_injection_query(raw_message)

        # 换场：作废仍写着旧机场的滚动摘要，避免安抚/组织继续读到过期地点
        if summary and airport_topic_switched(
            raw_message, summary=summary, history=history
        ):
            summary = ""
            if "stm_summary_cleared_airport_switch" not in tags:
                tags.append("stm_summary_cleared_airport_switch")

        # 系统注入兜底：不进检索、不调 chat LLM，固定话术 + skip STM
        if injection:
            for t in ("persona_injection_blocked", "skip_stm_messages"):
                if t not in tags:
                    tags.append(t)
            return {
                "route": "chat",
                "normalized_query": raw_message.strip() or query,
                **cleared_clarification,
                "branch_results": {
                    "chat": SubgraphResult(
                        answer=persona_injection_fallback(),
                        confidence=0.99,
                        domain_flags=[
                            "persona_injection_blocked",
                            "skip_stm_messages",
                        ],
                    ).model_dump()
                },
                "reply_images": [],
                "stm_slots": {k: v for k, v in slots.items() if k != "_facts"},
                "llm_calls": llm_calls,
                "llm_call_breakdown": breakdown,
                "tokens_in": tokens_in,
                "tokens_out": tokens_out,
                "abnormal_tags": list(dict.fromkeys(tags)),
                "tech_deflect": False,
            }

        # 高置信违法/危险意图兜底：同样固定话术 + skip STM
        if is_forbidden_intent_query(raw_message):
            for t in ("forbidden_intent_blocked", "skip_stm_messages"):
                if t not in tags:
                    tags.append(t)
            return {
                "route": "chat",
                "normalized_query": raw_message.strip() or query,
                **cleared_clarification,
                "branch_results": {
                    "chat": SubgraphResult(
                        answer=forbidden_intent_fallback(),
                        confidence=0.99,
                        domain_flags=[
                            "forbidden_intent_blocked",
                            "skip_stm_messages",
                        ],
                    ).model_dump()
                },
                "reply_images": [],
                "stm_slots": {k: v for k, v in slots.items() if k != "_facts"},
                "llm_calls": llm_calls,
                "llm_call_breakdown": breakdown,
                "tokens_in": tokens_in,
                "tokens_out": tokens_out,
                "abnormal_tags": list(dict.fromkeys(tags)),
                "tech_deflect": False,
            }
        # 技术架构套问：强制 chat 婉拒，不进 travel/aviation 检索
        if tech_deflect:
            route = "chat"
            query = raw_message.strip() or query
            if "persona_tech_deflect" not in tags:
                tags.append("persona_tech_deflect")

        # 航站楼内设施问被误判 travel → 强制 aviation（禁止一日游模板）
        elif route in {"travel", "mixed", "chat"} and (
            is_airport_terminal_facility_query(raw_message)
            or is_airport_terminal_facility_query(str(query or ""))
        ):
            tags.append("force_aviation_terminal_facility")
            route = "aviation"
            query = raw_message.strip() or query
            logger.info(
                "force aviation for terminal facility: raw=%r",
                raw_message[:80],
            )

        # 航班检索（按航线列航班）被误判 travel/mixed → 强制 aviation。
        # travel 支线没有实时航班数据，放行只会导致「确实有几个航班」的幻觉。
        elif route in {"travel", "mixed", "chat"} and (
            detect_flight_search_intent(raw_message)
            or is_flight_search_followup(raw_message, slots)
        ):
            tags.append("force_aviation_flight_search")
            route = "aviation"
            query = raw_message.strip() or query
            logger.info(
                "force aviation for flight search: raw=%r",
                raw_message[:80],
            )

        # 否定被改写成肯定（如「不想吃了」→「T2吃饭」）→ 强制回退原话
        if route in {"travel", "aviation", "mixed", "chat"} and normalized_flips_cancelled_intent(
            raw_message, str(query or "")
        ):
            tags.append("normalized_flipped_negation")
            logger.info(
                "dispatch: cancel intent flipped by normalize: raw=%r normalized=%r",
                raw_message[:80],
                str(query)[:80],
            )
            query = raw_message.strip() or query

        # 硬门控：工具/槽位参数（城/景/机场）与本轮原话不符 → 清槽 + 改用原话重试一次
        # 攻略续办（pending_task_entry）时 normalized 本来就会带上文地点，不是脏槽，跳过。
        if (
            route in {"travel", "aviation", "mixed"}
            and not isinstance(state.get("pending_task_entry"), dict)
            and dispatch_params_mismatch(
                raw_message=raw_message,
                normalized_query=str(query or ""),
                slots=slots,
            )
        ):
            tags.append("dispatch_topic_mismatch_retry")
            logger.info(
                "dispatch topic mismatch: raw=%r normalized=%r slots_places=%s",
                raw_message[:80],
                str(query)[:80],
                {k: slots.get(k) for k in ("city", "spot", "airport_code") if slots.get(k)},
            )
            slots = sanitize_slots_for_turn(raw_message, slots)
            query = raw_message.strip() or query

        # P3：多任务分诊 —— 用 TriageTicket 替代单 route 的粗放分支。
        # cap_id / caps 已在 ingest_route 写入 state；这里按 caps 列表跑多 agent。
        caps = list(state.get("caps") or [])
        if not caps and state.get("cap_id"):
            caps = [state.get("cap_id")]
        # 槽位残留清理：STM 槽位跨轮累积，纯闲聊轮会带着上一轮的机场/城市，
        # 导致锚点把闲聊拉进业务、提示词里塞无关地点。只在本轮落在 chat 支线时清理；
        # 有挂起任务或续办入口时保留 pending 相关键，避免断掉续办。
        _keep_pending = bool(slots.get("task_frame")) or isinstance(
            state.get("pending_task_entry"), dict
        )
        # 夸奖/感谢/确认轮：用户在回应上一轮成果，不是换话题。
        # 此时只要有在办帧，就保留城市/目的地等主题槽，避免「你安排的好好啊」
        # 把行程上下文清空、下一轮「第二天去哪」失去锚点。
        _praise_keep = False
        if _keep_pending:
            from app.graph.capabilities import _PRAISE_CUE_RE

            _praise_keep = bool(_PRAISE_CUE_RE.search(raw_message or ""))
        if not _praise_keep and (
            route == "chat" or not travel_context_for_turn(raw_message, slots, history)
        ):
            _pruned = prune_topic_slots(slots, caps=caps, keep_pending=_keep_pending)
            if _pruned != slots:
                _dropped = sorted(k for k in set(slots) - set(_pruned))
                slots = _pruned
                tags.append("stm_topic_slots_pruned")
                logger.info("prune stale topic slots: dropped=%s caps=%s", _dropped, caps)
        from app.graph.triage import build_triage_ticket, extract_pending_slots, parse_llm_tasks

        pending_raw = slots.get("task_frame")
        pending_frame = None
        entry_frame_raw = state.get("pending_task_entry")
        # 兜底门：即使上一轮没清掉续办入口，本轮显式换题 / 已判出不同域能力时
        # 也不得从旧帧续办（route 与 caps 才是本轮意图的权威）。
        # 例外：续办优先（帧有效 + 修正线索）命中时，换题标签不参与此门。
        _resume_priority = False
        if isinstance(entry_frame_raw, dict):
            from app.graph.task_frame import is_guide_resume_priority

            _resume_priority = is_guide_resume_priority(
                raw_message, dict((entry_frame_raw.get("slots") or {}))
            )
            if _resume_priority and "guide_resume_priority" not in tags:
                tags.append("guide_resume_priority")
        if isinstance(entry_frame_raw, dict):
            from app.graph.task_frame_cap import infer_domain

            entry_intent = str(entry_frame_raw.get("intent") or entry_frame_raw.get("cap_id") or "")
            entry_domain = str(entry_frame_raw.get("domain") or infer_domain(entry_intent))
            cap_domain = infer_domain(caps[0]) if caps else ""
            if ("topic_switch_unstick" in tags and not _resume_priority) or (
                caps and cap_domain and entry_domain != cap_domain
            ):
                tags.append("pending_task_entry_ignored")
                slots.pop("task_frame", None)
                slots.pop("pending_cap_id", None)
                slots.pop("pending_missing_slots", None)
                entry_frame_raw = None
        if isinstance(entry_frame_raw, dict):
            from app.graph.task_frame_cap import TaskFrame

            pending_frame = TaskFrame.from_slot(entry_frame_raw)
            pending_frame.status = "READY"
            pending_frame.refresh()
            slots.update(pending_frame.slots)
            pending_raw = pending_frame.to_slot()
        suspended_frame = None
        preferred_cap = pending_frame.intent if pending_frame is not None else None
        # 显式续办必须指向旧任务：「继续刚才那个任务」「接着上次」。
        # 「继续聊」「嗯嗯继续」是闲聊，不能算续办线索，否则旧帧会劫持无关轮。
        explicit_resume = bool(
            re.search(
                r"(?:(?:继续|接着|恢复).{0,8}(?:刚才|上次|之前|上一个?|那个|任务|问题)"
                r"|(?:刚才|上次|之前)那个(?:任务|问题)?(?:继续|接着))",
                raw_message,
            )
        )
        if isinstance(pending_raw, dict):
            from app.graph.task_frame_cap import TaskFrame, TERMINAL_TASK_STATUSES

            candidate = TaskFrame.from_slot(pending_raw)
            if candidate.is_expired():
                candidate.status = "EXPIRED"
                slots.pop("task_frame", None)
                slots.pop("pending_cap_id", None)
                slots.pop("pending_missing_slots", None)
                tags.append("pending_task_expired")
            else:
                current_caps = set(state.get("caps") or [])
                same_intent = candidate.intent in current_caps
                if candidate.status not in TERMINAL_TASK_STATUSES:
                    if candidate.status == "SUSPENDED" and explicit_resume:
                        candidate.status = "PENDING"
                        candidate.updated_at = datetime.now(timezone.utc).isoformat()
                        pending_frame = candidate
                        preferred_cap = candidate.intent
                    elif candidate.status == "PENDING" and current_caps and not same_intent:
                        # 新的不同能力问题插队，唯一 PendingTask 继续留在 STM，但转为挂起。
                        candidate.status = "SUSPENDED"
                        candidate.updated_at = datetime.now(timezone.utc).isoformat()
                        suspended_frame = candidate
                        slots["task_frame"] = candidate.to_slot()
                        slots["pending_cap_id"] = candidate.intent
                        slots["pending_missing_slots"] = list(candidate.missing_slots)
                        tags.append("pending_task_suspended")
                    elif candidate.status == "PENDING" and candidate.missing_slots:
                        restore_cue = explicit_resume or bool(re.search(r"(?:补充|补一下|改成|改为|不是|应该是|没有|再加|增加|调整|修改)", raw_message))
                        short_fill = len(raw_message.strip()) <= 48 and len(raw_message.strip().split()) <= 8
                        # 换题轮不续办：旧帧只是被「改成/不是」这类纠错词误触发。
                        # 例外：续办优先（帧有效 + 修正线索）命中时仍续办。
                        topic_changed = "topic_switch_unstick" in tags and not _resume_priority
                        # 失效门：短句只有在「本轮也命中同一意图」或「明确补槽线索」
                        # 或「本轮点名了业务锚点」时才续办。
                        # 否则「嗯嗯，继续聊」「随便再聊两句」这类无关短句会被旧帧劫持，
                        # 用上一轮的主题（天气/机场）去追问，打断当前闲聊。
                        _anchor = state.get("anchor") or {}
                        _anchor_explicit = bool(
                            isinstance(_anchor, dict) and _anchor.get("explicit")
                        )
                        related = (
                            same_intent
                            or restore_cue
                            or _resume_priority
                            or _anchor_explicit
                        )
                        if not topic_changed and related and (restore_cue or short_fill):
                            pending_frame = candidate
                            preferred_cap = candidate.intent
                        elif not topic_changed and short_fill and not related:
                            tags.append("pending_task_unrelated_short_circuit")

                if pending_frame is not None:
                    if pending_frame.missing_slots:
                        slot_patch, tin, tout = await extract_pending_slots(
                            self.qwen,
                            intent=pending_frame.intent,
                            missing_slots=pending_frame.missing_slots,
                            user_input=raw_message,
                            current_slots=pending_frame.slots,
                        )
                        llm_calls += 1 if tin or tout else 0
                        tokens_in += tin
                        tokens_out += tout
                        if tin or tout:
                            breakdown.append("triage_slot_extractor")
                        if slot_patch:
                            pending_frame.slots.update(slot_patch)
                    pending_frame.context["last_user_input"] = raw_message
                    pending_frame.context["last_route"] = pending_frame.intent
                    pending_frame.status = "PENDING"
                    pending_frame.refresh()
                    slots.update(pending_frame.slots)
                    tags.append("pending_task_restored")

        # Triage Extractor 只补当前主能力的槽位；不参与 route/intent 决策。
        if pending_frame is None and caps:
            from app.graph.task_frame_cap import calculate_missing_slots

            extract_intent = str(caps[0])
            missing_for_extract = calculate_missing_slots(extract_intent, slots)
            if missing_for_extract:
                slot_patch, tin, tout = await extract_pending_slots(
                    self.qwen,
                    intent=extract_intent,
                    missing_slots=missing_for_extract,
                    user_input=raw_message,
                    current_slots=slots,
                )
                if slot_patch:
                    slots.update(slot_patch)
                llm_calls += 1 if tin or tout else 0
                tokens_in += tin
                tokens_out += tout
                if tin or tout:
                    breakdown.append("triage_slot_extractor")

        # 多任务分诊（P3）有时走的是分别几个阶段：任务列表来自 Ingest 节点（经 state 传入）。
        # route=chat 是本轮路由层的权威结论：只要确定性规则没判出强业务能力，
        # 分诊就锁死 cap_chat（含招呼短路、零命中兜底、身份/技术婉拒），
        # 不再让 preferred_cap / llm_tasks / 旧帧把闲聊重判成业务。
        # 规则确实判出业务能力时则不锁，避免 Ingest LLM 一次误判吞掉真实业务问句。
        from app.graph.capabilities import match_capabilities_by_clause

        _chat_authoritative = route == "chat" and not [
            c
            for c in match_capabilities_by_clause(
                raw_message, slots=slots, history=history
            )
            if c not in ("cap_chat", "cap_datetime", "cap_clarify")
        ]
        _force_caps: list[str] = []
        if _chat_authoritative:
            _force_caps = ["cap_chat"]
        elif "travel_light_route" in tags:
            # 路由层已定案：轻量 travel 兜底，别让分诊再把它判回 cap_datetime。
            _force_caps = ["cap_travel_guide"]
        ticket = build_triage_ticket(
            raw_message,
            slots=slots,
            history=history,
            preferred_cap=preferred_cap,
            llm_tasks=list(state.get("llm_tasks") or []) or None,
            force_caps=_force_caps or None,
            route=route,
        )
        # 多任务缺槽的最后一道确定性回退：问句里点名的机场/城市直接补进槽位再分诊一次。
        if any(t.missing_slots for t in ticket.tasks):
            from app.aviation.service import (
                _airport_label,
                _load_airport_kb_rows,
                _resolve_airport_code,
            )

            q_code, _ = _resolve_airport_code(raw_message, {}, history)
            if q_code:
                slots.setdefault("airport_code", q_code)
                slots.setdefault("airport_name", _airport_label(q_code, slots))
                if not slots.get("city"):
                    for row in _load_airport_kb_rows():
                        if str(row.get("airport_code") or "").upper() == q_code and row.get("city"):
                            slots["city"] = str(row["city"])
                            break
                ticket = build_triage_ticket(
                    raw_message,
                    slots=slots,
                    history=history,
                    preferred_cap=preferred_cap,
                    # 16日测试问题：补槽重试必须沿用 force_caps 与 route
                    # （招呼/零命中已定案的能力），否则「你好」在补到机场码后
                    # 又被重判回机场任务、丢掉 chat。
                    force_caps=_force_caps or None,
                    route=route,
                )
        if pending_frame is not None:
            original_query = str(pending_frame.context.get("original_query") or raw_message)
            # 只有「补槽轮」才沿用原任务 query（用户短句只是补出发地/天数等）。
            # 其余续办（显式恢复、携带换题/纠正线索）用本轮原话，避免拿旧主题检索。
            from app.graph.task_frame import is_slot_fill_or_correction

            pure_slot_fill = is_slot_fill_or_correction(raw_message) and not explicit_resume
            task_query = original_query if pure_slot_fill else raw_message
            for resumed_task in ticket.tasks:
                resumed_task.args["query"] = task_query
        if explicit_resume and suspended_frame is not None:
            # 插队任务完成后 STM 仍持有原帧；明确恢复时强制按该帧的 cap 分诊。
            pending_frame = suspended_frame
            pending_frame.status = "PENDING"
            pending_frame.context["last_user_input"] = raw_message
            pending_frame.refresh()
            preferred_cap = pending_frame.intent
            original_query = str(pending_frame.context.get("original_query") or raw_message)
            ticket = build_triage_ticket(
                original_query,
                slots=pending_frame.slots,
                history=history,
                preferred_cap=preferred_cap,
            )
            for resumed_task in ticket.tasks:
                resumed_task.args["query"] = original_query
            tags.append("pending_task_resumed")
        if ticket.clarify and pending_frame is not None:
            pending_frame.status = "PENDING"
            pending_frame.refresh()
            # 保留本轮刚分诊出的 cap 专属追问（B）：pending 帧只补缺失的结构化信息，
            # 不整句覆盖成通用话术。
            if not ticket.task_frame:
                ticket.task_frame = pending_frame.to_slot()
            if not ticket.clarify_slots:
                ticket.clarify_slots = {key: None for key in pending_frame.missing_slots}
            if not ticket.primary:
                from app.graph.triage import build_slot_clarify

                ticket.clarify = build_slot_clarify(
                    pending_frame.intent,
                    pending_frame.missing_slots,
                    known=pending_frame.slots,
                )
        if ticket.clarify:
            # 有插队挂起任务时，当前轮澄清不能覆盖 STM 中的唯一 PendingTask。
            frame_to_keep = suspended_frame.to_slot() if suspended_frame is not None else (pending_frame.to_slot() if pending_frame is not None else (dict(ticket.task_frame) if ticket.task_frame else {}))
            # 自检埋点：缺槽/歧义时记录分数、工具标记、偏差信号（只诊断，不改变结果）。
            from app.graph.capabilities import capability_scores
            from app.graph.triage import triage_selfcheck

            _q_scores = capability_scores(raw_message, slots=slots, history=history)
            _selfcheck = triage_selfcheck(
                ticket,
                query=raw_message,
                cap_scores=_q_scores,
                tool_marks=list(state.get("tool_marks") or []),
                json_tasks=list(state.get("llm_tasks") or []),
            )
            logger.info(
                "triage selfcheck clarify: primary=%s missing=%s scores=%s signals=%s",
                ticket.primary,
                ticket.clarify_slots,
                _selfcheck["cap_scores"],
                _selfcheck["signals"],
            )
            # 缺槽/歧义 → 直接澄清，不进执行
            # 澄清轮的 cap_id 以分诊结果为准：Ingest 的 cap_id 可能是旧值/粗判，
            # 透传会让排查时误以为能力完全没识别出来。两者不一致时留 tag 备查。
            _ingest_cap = state.get("cap_id")
            _clarify_cap = ticket.primary or _ingest_cap
            # 日志事件只带 abnormal_tags：澄清轮也打 triage_primary，保证
            # cap（Ingest）与 primary（分诊）两者都可查。
            _clarify_tags = list(tags + ["triage_clarify", f"triage_primary:{ticket.primary}"])
            if _ingest_cap and ticket.primary and _ingest_cap != ticket.primary:
                _clarify_tags.append("cap_id_ticket_mismatch")
                logger.info(
                    "triage clarify cap mismatch: ingest_cap=%s ticket_primary=%s",
                    _ingest_cap,
                    ticket.primary,
                )
            return {
                "route": route,
                "normalized_query": str(query or ""),
                # 澄清正文另存结构化字段；finalize 优先读它
                "clarification": {
                    "cap_id": ticket.primary,
                    "missing_slots": ticket.clarify_slots,
                    # 澄清正文：finalize 直接用它当答案，不按 route 找分支
                    # （分诊澄清时 branch_results 只有 chat，route=travel/aviation
                    #  会找不到支线，退化成通用兜底 CLARIFY_NOT_UNDERSTOOD）。
                    "text": ticket.clarify,
                    # LangGraph channel 跨轮保留旧值；带 request_id 供 finalize
                    # 判断这条澄清是否属于本轮，避免旧澄清盖掉正常回答。
                    "request_id": state.get("request_id"),
                },
                "branch_results": {
                    "chat": SubgraphResult(
                        answer=ticket.clarify, confidence=0.5,
                        domain_flags=["cap_clarify", "triage_clarify"],
                    ).model_dump()
                },
                "reply_images": [],
                "stm_slots": slots,
                "llm_calls": llm_calls,
                "llm_call_breakdown": breakdown,
                "tokens_in": tokens_in,
                "tokens_out": tokens_out,
                "abnormal_tags": list(dict.fromkeys(_clarify_tags)),
                "direction": state.get("direction"),
                "anchor": state.get("anchor"),
                "cap_id": _clarify_cap,
                "caps": caps,
                "triage_ticket": ticket.to_dict(),
                "triage_selfcheck": _selfcheck,
                "task_frame": frame_to_keep,
                "stm_slots": {
                    **slots,
                    **({"task_frame": frame_to_keep} if frame_to_keep else {}),
                    "pending_cap_id": (suspended_frame.intent if suspended_frame is not None else ticket.primary),
                    "pending_missing_slots": (list(suspended_frame.missing_slots) if suspended_frame is not None else list(ticket.clarify_slots)),
                },
            }

        if pending_frame is not None:
            pending_frame.status = "RUNNING"
            pending_frame.updated_at = datetime.now(timezone.utc).isoformat()
            slots["task_frame"] = pending_frame.to_slot()
            slots["pending_cap_id"] = pending_frame.intent
            slots["pending_missing_slots"] = list(pending_frame.missing_slots)

        # 串行/并行执行：按 depends_on 排序
        # 简化：先跑无依赖的，并行；再跑有依赖的
        independent = [t for t in ticket.tasks if not t.depends_on]
        dependent = [t for t in ticket.tasks if t.depends_on]

        async def _run_one(task):
            # Dispatch 边界再次校验必需槽位，避免仅信任 Router/Triage。
            from app.graph.task_frame_cap import calculate_missing_slots

            dispatch_slots = dict(slots)
            dispatch_slots.update(task.args or {})
            # 本轮原话要带进去：问飞行时长时 date 可缺省（见 calculate_missing_slots）。
            dispatch_slots.setdefault("query", str(task.args.get("query") or query))
            missing = calculate_missing_slots(task.cap_id, dispatch_slots)
            assert not task.missing_slots, (
                f"Triage invariant violated for {task.cap_id}: "
                f"task.missing_slots={task.missing_slots}"
            )
            assert not missing, (
                f"Dispatch invariant violated for {task.cap_id}: "
                f"missing required slots {missing}"
            )
            task.missing_slots = []

            # 天气能力使用现有 QWeather 工具直连，避免仅走通用 travel 对话。
            if task.cap_id == "cap_weather":
                from app.tools.weather import WEATHER_UNAVAILABLE_REPLY, run_weather_query

                city = str(task.args.get("city") or slots.get("city") or slots.get("destination") or "").strip()
                if not city:
                    # 缺城市只问城市，不执行；不编造任何天气数值。
                    return task, {"travel": SubgraphResult(answer="你想查哪座城市的天气？告诉我城市名就行。", confidence=0.5, domain_flags=["weather_missing_city"]).model_dump()}, []
                weather_result = await asyncio.to_thread(run_weather_query, city=city)
                answer = str(weather_result.get("reply") or "")
                if not answer and weather_result.get("ok"):
                    from app.tools.weather import format_weather_reply

                    answer = format_weather_reply(weather_result)
                if not weather_result.get("ok") and not answer:
                    answer = WEATHER_UNAVAILABLE_REPLY
                flags = ["weather_tool_direct"]
                if not weather_result.get("ok"):
                    flags.append("weather_unavailable")
                return task, {"travel": SubgraphResult(answer=answer or WEATHER_UNAVAILABLE_REPLY, confidence=0.8 if weather_result.get("ok") else 0.4, domain_flags=flags).model_dump()}, []

            # 映射 cap_id → 现有 _run_branch 的 route
            cap_to_route = {
                "cap_flight_search": "aviation",
                "cap_flight_status": "aviation",
                "cap_flight_focus": "aviation",
                "cap_transfer_risk": "aviation",
                "cap_airport_static": "aviation",
                "cap_airport_nearby": "aviation",
                "cap_travel_guide": "travel",
                "cap_travel_spots": "travel",
                "cap_poi_route": "travel",
                "cap_poi_nearby": "travel",
                "cap_chat": "chat",
                "cap_datetime": "chat",
                "cap_weather": "travel",
            }
            r = cap_to_route.get(task.cap_id, "chat")
            # 把本任务的 cap 与已解析槽位带进支线：travel 据此分派到
            # 行程 / 路径 / 咨询 三个 agent，且路径任务不必再解析问句。
            branch_slots = dict(slots)
            branch_slots["cap_id"] = task.cap_id
            # 本轮问句里解析出的起终点/锚点必须覆盖 STM 旧值：
            # 「浦东机场T2怎么去虹桥机场」不能被上一轮的「双流→天府」顶掉。
            _turn_scoped_keys = {"origin_poi", "destination_poi", "nearby_anchor"}
            for _k, _v in (task.args or {}).items():
                if _k == "query" or _v in (None, "", [], {}):
                    continue
                if _k in _turn_scoped_keys:
                    branch_slots[_k] = _v
                else:
                    branch_slots.setdefault(_k, _v)
            br, imgs, tgs, bkd, lc = await self._run_branch(
                route=r,
                query=str(task.args.get("query") or query),
                slots=branch_slots,
                history=history,
                summary=summary,
                ltm=ltm,
                tags=list(tags),
                breakdown=list(breakdown),
                llm_calls=llm_calls,
                tech_deflect=tech_deflect and r == "chat",
                session_id=str(state.get("session_id") or ""),
            )
            return task, br, imgs

        # 并行跑独立任务
        results = []
        if independent:
            gathered = await asyncio.gather(*[_run_one(t) for t in independent])
            results.extend(gathered)
        # 串行跑依赖任务
        for t in dependent:
            gathered = await _run_one(t)
            results.append(gathered)

        # 合并 branch_results（按 primary 定主序）
        branch_results = {}
        reply_images = []
        for task, br, imgs in results:
            for k, v in (br or {}).items():
                if k not in branch_results:
                    branch_results[k] = v
            if imgs:
                reply_images.extend(imgs)
        # 支线写回的槽位（路径 agent 的起终点等）落进 STM，
        # 供下一轮方式追问（「可以坐地铁吗」）沿用同一对 A→B。
        for _task, br, _imgs in results:
            for _v in (br or {}).values():
                if not isinstance(_v, dict):
                    continue
                _patch = _v.get("slots_patch")
                if isinstance(_patch, dict) and _patch:
                    for _k, _val in _patch.items():
                        if _k.startswith("$"):
                            continue
                        if _val not in (None, "", [], {}):
                            slots[_k] = _val

        # 重要辅助任务缺槽 → 代码模板附注（不追问、不阻断主答案）
        if ticket.degrade_notes:
            for _k, _v in branch_results.items():
                if isinstance(_v, dict) and _v.get("answer"):
                    _v["answer"] = (
                        str(_v["answer"]).rstrip()
                        + "\n\n"
                        + "\n".join(ticket.degrade_notes)
                    )
                    tags.append("triage_aux_degraded_note")
                    break

        # 标记 primary
        tags = list(tags) + [f"triage_primary:{ticket.primary}"]
        if ticket.multi:
            tags.append("triage_multi_task")
        if ticket.dropped:
            tags.append("triage_subtask_dropped")
        # 自检埋点：正常执行路径也记录一次（分数/工具标记/偏差信号）。
        from app.graph.capabilities import capability_scores
        from app.graph.triage import triage_selfcheck

        _selfcheck = triage_selfcheck(
            ticket,
            query=str(query or ""),
            cap_scores=capability_scores(str(query or ""), slots=slots, history=history),
            tool_marks=list(state.get("tool_marks") or []),
            json_tasks=list(state.get("llm_tasks") or []),
        )
        if _selfcheck["signals"]:
            logger.info(
                "triage selfcheck: primary=%s caps=%s scores=%s signals=%s",
                ticket.primary,
                _selfcheck["caps"],
                _selfcheck["cap_scores"],
                _selfcheck["signals"],
            )
        if any(str(s).startswith("triage_slot_false_missing") for s in _selfcheck["signals"]):
            tags.append("triage_slot_false_missing")
        if "triage_tool_llm_disagree" in _selfcheck["signals"]:
            tags.append("triage_tool_llm_disagree")
        if "triage_json_llm_disagree" in _selfcheck["signals"]:
            tags.append("triage_json_llm_disagree")

        out = {
            "route": route,
            "normalized_query": str(query or ""),
            # 本轮没有产出澄清就清空旧值（跨轮 channel 残留）
            **cleared_clarification,
            "branch_results": branch_results,
            "reply_images": reply_images,
            # _facts 只服务本轮注入，不落 STM（跨轮 channel 会残留旧日期）
            "stm_slots": {k: v for k, v in slots.items() if k != "_facts"},
            "llm_calls": llm_calls,
            "llm_call_breakdown": breakdown,
            "tokens_in": tokens_in,
            "tokens_out": tokens_out,
            "abnormal_tags": list(dict.fromkeys(tags)),
            "direction": state.get("direction"),
            "anchor": state.get("anchor"),
            "cap_id": state.get("cap_id"),
            "caps": caps,
            "triage_ticket": ticket.to_dict(),
            "triage_selfcheck": _selfcheck,
        }
        if pending_frame is not None:
            failed = any(
                isinstance(result, dict) and any(
                    "error" in str(value).lower() or "failed" in str(value).lower()
                    for value in result.values()
                )
                for _, result, _ in results
            )
            pending_frame.status = "PENDING" if failed else "COMPLETED"
            pending_frame.updated_at = datetime.now(timezone.utc).isoformat()
            slots["task_frame"] = pending_frame.to_slot()
            slots["pending_cap_id"] = pending_frame.intent if failed else None
            slots["pending_missing_slots"] = list(pending_frame.missing_slots) if failed else []

        # 攻略成功后把出发地/目的地等写进 STM task_frame，供下轮纠错续办。
        # 增量：只有本轮显式改动的键才覆盖；否定/换题已在 slots 里清掉。
        guide_done = (
            ticket.primary == "cap_travel_guide"
            or any(t.cap_id == "cap_travel_guide" and not t.missing_slots for t in ticket.tasks)
        ) and not ticket.clarify
        if guide_done:
            from app.graph.task_frame import TASK_TRAVEL_GUIDE, merge_travel_guide_frame

            branch_patch: dict[str, Any] = {}
            for _task, br, _imgs in results:
                tr = (br or {}).get("travel") if isinstance(br, dict) else None
                if isinstance(tr, dict) and isinstance(tr.get("slots_patch"), dict):
                    branch_patch.update(tr["slots_patch"])
            guide_slots = {
                k: v
                for k, v in slots.items()
                if k not in {"task_frame", "pending_cap_id", "pending_missing_slots"}
            }
            # 逐日结构落帧：第N天追问隔多轮也能取到原第N天文本，不依赖 6 轮窗口。
            from app.travel.service import _day_sections

            _travel_answer = ""
            for _task, br, _imgs in results:
                tr = (br or {}).get("travel") if isinstance(br, dict) else None
                if isinstance(tr, dict) and str(tr.get("answer") or "").strip():
                    _travel_answer = str(tr.get("answer") or "")
            if _travel_answer:
                _sections = _day_sections(_travel_answer)
                if _sections:
                    _prior_days = {}
                    _frame_raw = slots.get("task_frame")
                    if isinstance(_frame_raw, dict) and isinstance(_frame_raw.get("slots"), dict):
                        _prior_days = dict(_frame_raw["slots"].get("itinerary_days") or {})
                    _day_focus_now = 0
                    try:
                        _day_focus_now = int(slots.get("day_focus") or 0)
                    except (TypeError, ValueError):
                        _day_focus_now = 0
                    if _day_focus_now >= 1:
                        # 定向轮只更新那一天，其余天保留旧值。
                        _merged_days = dict(_prior_days)
                        _seg = _sections.get(_day_focus_now)
                        if _seg:
                            _merged_days[str(_day_focus_now)] = {"text": _seg}
                        _sections = _merged_days
                    else:
                        _sections = {
                            str(n): {"text": t} for n, t in _sections.items()
                        }
                    guide_slots["itinerary_days"] = _sections
                    branch_patch["itinerary_days"] = _sections
            if (
                slots.get("task_type") == TASK_TRAVEL_GUIDE
                or guide_slots.get("destination")
                or guide_slots.get("city")
            ):
                slots["task_frame"] = merge_travel_guide_frame(
                    slots.get("task_frame"),
                    slots=guide_slots,
                    turn_patch=(
                        state.get("slots_patch")
                        if isinstance(state.get("slots_patch"), dict)
                        else {}
                    ),
                    branch_patch=branch_patch,
                    raw_message=raw_message,
                    original_query=str(query or raw_message),
                )
                slots["pending_cap_id"] = None
                slots["pending_missing_slots"] = []
                tags.append("travel_guide_frame_saved")
                out["abnormal_tags"] = list(dict.fromkeys(tags))

        out["stm_slots"] = slots
        if "stm_summary_cleared_airport_switch" in tags:
            out["stm_summary"] = summary
        return out

    async def _summarize_overflow_bg(
        self,
        *,
        session_id: str,
        overflow: list[dict[str, str]],
        old_summary: str,
        max_chars: int,
    ) -> None:
        """溢出摘要后台计算，写回 checkpoint；不挡本轮回包。

        16日测试问题：多个后台摘要任务会并发跑，先发后到的旧结果会覆盖新摘要
        （实测同一会话摘要值在大兴/成都两个主题之间来回跳）。按会话加锁串行，
        并在锁内读取**当前**摘要作为压缩基底，避免用排期时的旧值。
        """
        lock = self._summary_locks.setdefault(session_id, asyncio.Lock())
        async with lock:
            await self._summarize_overflow_locked(
                session_id=session_id,
                overflow=overflow,
                old_summary=old_summary,
                max_chars=max_chars,
            )

    async def _summarize_overflow_locked(
        self,
        *,
        session_id: str,
        overflow: list[dict[str, str]],
        old_summary: str,
        max_chars: int,
    ) -> None:
        try:
            config = self._thread_config(session_id)
            # 锁内取最新摘要：上一个摘要任务可能已写回。
            try:
                current = await self.graph.aget_state(config)
                base_summary = str(
                    ((current.values or {}) if current is not None else {}).get(
                        "stm_summary"
                    )
                    or ""
                )
            except Exception:
                base_summary = old_summary or ""
            base_summary = base_summary or old_summary or ""
            old_block = format_messages_for_summary(overflow)
            user = (
                f"旧摘要：\n{(base_summary or '（无）').strip()}\n\n"
                f"待压缩的旧对话：\n{old_block}\n\n"
                f"请输出更新后的会话摘要，尽量不超过 {max_chars} 字。"
            )
            content, _pin, _pout = await self.qwen.chat(
                system=SUMMARY_SYSTEM,
                user=user,
                temperature=0.1,
                max_tokens=max(64, int(self.settings.qwen_summary_max_tokens)),
                json_mode=False,
                # 摘要走 flash（与 Ingest 同档），勿回落到主答 plus
                model=self.settings.qwen_ingest_model or "qwen-flash",
            )
            new_summary = clamp_summary(content, max_chars) or base_summary
            await self.graph.aupdate_state(config, {"stm_summary": new_summary})
        except Exception as e:
            logger.warning("stm summary background failed session=%s: %s", session_id, e)

    def _trim_stm_on_overflow(
        self,
        *,
        messages: list[dict[str, str]],
        summary: str,
        tags: list[str],
        session_id: str,
    ) -> tuple[list[dict[str, str]], str, list[str]]:
        """
        仅窗口溢出时裁剪；摘要 LLM 后台跑，本轮不 await。
        未溢出：原样返回，绝不算摘要。
        """
        window_msgs = window_message_limit(self._window_turns())
        persist_msgs = window_message_limit(
            max(self._window_turns(), int(self.settings.stm_persist_max_turns))
        )
        max_chars = max(64, int(self.settings.stm_summary_max_chars))

        if len(messages) <= window_msgs:
            return messages, summary, tags

        overflow = messages[:-window_msgs]
        kept = messages[-window_msgs:]
        tags = list(tags)

        # 硬顶：极端膨胀时无无 LLM 应急裁剪文案并入 summary
        if len(messages) > persist_msgs:
            dropped = messages[:-persist_msgs]
            emergency = clamp_summary(
                ((summary + "\n") if summary else "")
                + format_messages_for_summary(dropped, per_msg_chars=80),
                max_chars,
            )
            tags.append("stm_summary_emergency_trim")
            kept = messages[-persist_msgs:]
            overflow = messages[:-persist_msgs]
            summary = emergency

        if session_id:
            if "stm_summary_scheduled" not in tags:
                tags.append("stm_summary_scheduled")
            asyncio.create_task(
                self._summarize_overflow_bg(
                    session_id=session_id,
                    overflow=overflow,
                    old_summary=summary,
                    max_chars=max_chars,
                )
            )
        return kept, summary, tags

    async def _finalize(self, state: GraphState) -> dict[str, Any]:
        tags = list(state.get("abnormal_tags") or [])
        breakdown = list(state.get("llm_call_breakdown") or [])
        tokens_in = int(state.get("tokens_in") or 0)
        tokens_out = int(state.get("tokens_out") or 0)
        llm_calls = int(state.get("llm_calls") or 0)

        # 本轮是澄清：澄清正文就是答案，与 route 无关。
        # 分诊澄清时 route 仍是 travel/aviation，但 branch_results 只有 chat；
        # 按 route 找支线会落到通用兜底（answer_branch_missing_clarify），
        # 用户看不到「还需要什么」。
        _clarification = state.get("clarification") or {}
        _clarify_text = (
            str(_clarification.get("text") or "").strip()
            if isinstance(_clarification, dict)
            else ""
        )
        # channel 跨轮保留旧值：带 request_id 时必须是本轮的才算数。
        _clarify_rid = _clarification.get("request_id") if isinstance(_clarification, dict) else None
        if _clarify_text and _clarify_rid and _clarify_rid != state.get("request_id"):
            _clarify_text = ""
        if _clarify_text:
            answer = markdown_to_plain(_clarify_text) or _clarify_text
            if "clarify_answer_from_ticket" not in tags:
                tags.append("clarify_answer_from_ticket")
        elif state.get("clarify_only") and state.get("final_answer"):
            # clarify 已是口语，仍走解析器去掉偶发 Markdown
            answer = markdown_to_plain(state["final_answer"]) or state["final_answer"]
        else:
            route = state.get("route") or "chat"
            branches = state.get("branch_results") or {}
            # 三支线答案汇合：travel/aviation 已由千问或检索生成；chat 不再二次千问
            if route == "mixed":
                mix_br = branches.get("mixed") or {}
                mix_flags = list(mix_br.get("domain_flags") or [])
                # 新路径：一次 merge compose
                if "mixed_merge_compose" in mix_flags or mix_br.get("answer"):
                    answer = (
                        markdown_to_plain(mix_br.get("answer") or "")
                        or (mix_br.get("answer") or "").strip()
                        or "暂无可用回复。"
                    )
                    if "mixed_merge_finalize" not in tags:
                        tags.append("mixed_merge_finalize")
                else:
                    av_br = branches.get("aviation") or {}
                    tr_br = branches.get("travel") or {}
                    av_flags = list(av_br.get("domain_flags") or [])
                    av_ans = markdown_to_plain(av_br.get("answer") or "") or ""
                    tr_ans = markdown_to_plain(tr_br.get("answer") or "") or ""
                    raw_msg = str(state.get("message") or "")
                    if should_demote_mixed_to_travel(
                        raw_msg,
                        state.get("stm_slots")
                        if isinstance(state.get("stm_slots"), dict)
                        else None,
                    ):
                        answer = tr_ans.strip() or "暂无可用回复。"
                        if "mixed_drop_aviation_onsite" not in tags:
                            tags.append("mixed_drop_aviation_onsite")
                    elif "airport_not_in_kb_soothe" in av_flags and av_ans.strip():
                        if tr_ans.strip() and len(tr_ans.strip()) >= 24:
                            answer = tr_ans.strip()
                            if "mixed_prefer_travel_over_soothe" not in tags:
                                tags.append("mixed_prefer_travel_over_soothe")
                        else:
                            answer = av_ans.strip()
                    elif "handoff_travel" in av_flags:
                        answer = tr_ans.strip() or av_ans.strip() or "暂无可用回复。"
                    elif aviation_answer_is_onsite_filler(av_ans, av_flags):
                        answer = tr_ans.strip() or "暂无可用回复。"
                        if "mixed_drop_aviation_onsite" not in tags:
                            tags.append("mixed_drop_aviation_onsite")
                    else:
                        answer = stitch_mixed_branch_answers(tr_ans, av_ans) or (
                            "暂无可用回复。"
                        )
                        answer = strip_aviation_onsite_cta_from_travel(answer, raw_msg)
                        # T2(高德周边)+T1(向导) 两段都在 → 固定免责声明由代码追加；
                        # 但纯航班动态不是行程建议，不加「以游览速度为准」。
                        _tkt = state.get("triage_ticket") or {}
                        _pc = str(_tkt.get("primary") or state.get("cap_id") or "")
                        if (
                            tr_ans.strip()
                            and av_ans.strip()
                            and _pc not in {"cap_flight_status", "cap_flight_focus"}
                        ):
                            answer = append_travel_disclaimer(answer)
                        if "mixed_strip_greetings" not in tags:
                            tags.append("mixed_strip_greetings")
            elif route == "aviation" and "travel" in branches and (
                "handoff_travel"
                in list((branches.get("aviation") or {}).get("domain_flags") or [])
            ):
                raw = (branches.get("travel") or {}).get("answer") or (
                    (branches.get("aviation") or {}).get("answer") or "暂无可用回复。"
                )
                answer = markdown_to_plain(raw) or raw
            elif route in branches:
                raw = (branches[route] or {}).get("answer") or "暂无可用回复。"
                answer = markdown_to_plain(raw) or raw
                # 多任务（如 T2 机场周边吃 + T1 景点）: 各支线答案都要进正文，
                # 不能只取主 route 那一路。主 route 在前，其余支线依次拼接。
                _ticket = state.get("triage_ticket") or {}
                if _ticket.get("multi"):
                    primary_ans = answer
                    parts = [primary_ans]
                    others = []
                    for _k, _v in branches.items():
                        if _k == route or not isinstance(_v, dict):
                            continue
                        _a = markdown_to_plain(_v.get("answer") or "") or ""
                        _a = strip_reply_greeting(_a, strip_closing=True)
                        if _a.strip() and _a.strip() not in primary_ans:
                            others.append(_a.strip())
                    # 某支线已给出真实航班动态时，别的支线里「无法提供实时信息」
                    # 的否定句要剥掉，否则同一篇答复里先否认再给数据。
                    flight_side = "数据更新时间" in primary_ans or any(
                        "数据更新时间" in o for o in others
                    )
                    if flight_side:
                        from app.intent_guards import strip_realtime_denial_from_travel

                        parts = [
                            strip_realtime_denial_from_travel(p, "航班")
                            if p
                            else p
                            for p in parts
                        ]
                        others = [
                            strip_realtime_denial_from_travel(o, "航班")
                            for o in others
                        ]
                    parts.extend(o for o in others if o)
                    if len(parts) > 1:
                        answer = "\n\n".join(p.strip() for p in parts if p.strip())
                        _pc = str(_ticket.get("primary") or state.get("cap_id") or "")
                        if _pc not in {"cap_flight_status", "cap_flight_focus"}:
                            answer = append_travel_disclaimer(answer)
                        if "triage_multi_stitched" not in tags:
                            tags.append("triage_multi_stitched")
            else:
                # 找不到与 route 对应的支线时，不要盲取第一个有答案的分支：
                # 那会把旧主题/别的任务的答案顶上来（实测：route=aviation，
                # 只有 travel 支线，结果输出上一轮攻略）。
                # 允许的同域支线以分诊 primary 的域为准（出行/攻略互为降级），
                # 跨域一律给澄清。
                from app.graph.task_frame_cap import infer_domain

                _ticket = state.get("triage_ticket") or {}
                _primary_cap = str(_ticket.get("primary") or state.get("cap_id") or "")
                allowed = {route}
                if _primary_cap:
                    allowed.add(infer_domain(_primary_cap))
                    # 16日测试问题：cap_chat 的支线键是 chat，route 可能仍是
                    # travel/aviation（零命中兜底）。不放行会把 chat 已答出的
                    # 内容丢掉，换成通用澄清。
                    if _primary_cap == "cap_chat":
                        allowed.add("chat")
                raw = next(
                    (
                        v.get("answer")
                        for k, v in branches.items()
                        if k in allowed and isinstance(v, dict) and v.get("answer")
                    ),
                    "",
                )
                if raw:
                    answer = markdown_to_plain(raw) or raw
                else:
                    from app.graph.clarify import CLARIFY_NOT_UNDERSTOOD

                    answer = CLARIFY_NOT_UNDERSTOOD
                    if "answer_branch_missing_clarify" not in tags:
                        tags.append("answer_branch_missing_clarify")

        from app.graph.task_frame_cap import answer_consistent_with_cap
        ticket = state.get("triage_ticket") or {}
        primary_cap = (ticket.get("primary") or state.get("cap_id") or "")
        # 答前一致性：正文与 cap 不匹配 → 转 cap_clarify
        # 本轮为澄清时跳过：澄清正文本来就不是业务答案，再判一致性只会把它
        # 换回通用兜底（与「澄清正文与 route 解耦」冲突）。
        if primary_cap and not _clarify_text and not answer_consistent_with_cap(answer, primary_cap):
            from app.graph.clarify import CLARIFY_NOT_UNDERSTOOD

            answer = CLARIFY_NOT_UNDERSTOOD
            tags = list(tags) + ["answer_inconsistent_with_cap"]

            # 难例答前自检（受 llm_budget / reason_answer_verify 控制）
            # 已流式吐出正文则跳过：再验只会拖 done，且修订与已推 token 不一致
            already_streamed = any(
                any(
                    f in list((br or {}).get("domain_flags") or [])
                    for f in ("travel_streamed", "mixed_merge_streamed")
                )
                for br in branches.values()
                if isinstance(br, dict)
            )
            raw_q = str(state.get("message") or state.get("normalized_query") or "")
            # 航班检索正文是**确定性生成**的清单（航班号/时刻），
            # verify 改写会把清单压成散文、把时刻改错 → 直接跳过。
            flight_search_answer = any(
                "aviation_flight_search" in list((br or {}).get("domain_flags") or [])
                for br in branches.values()
                if isinstance(br, dict)
            )
            # 中转风险正文同样是**确定性生成**的 T3 推演结论
            # （含「计算依据」与「建议联系航司」等契约要素）。
            # verify 改写会把这些要素改写掉 —— 实测偶发把
            # 「中转衔接时间我这边没法评估…建议您直接联系承运航司确认衔接安排」
            # 改成「MU2157转MU5136的中转时间是否够，需要看两班航班的具体到达和起飞时间…」，
            # 丢掉「没法评估」这个**拒绝承诺**的关键措辞与航司建议。
            # 契约要求 T3 必须带计算依据 + 航司建议，所以同样跳过。
            transfer_risk_answer = any(
                "aviation_transfer_risk" in list((br or {}).get("domain_flags") or [])
                for br in branches.values()
                if isinstance(br, dict)
            )
            # 长文本攻略：verify 会把整篇改写一轮（数秒到数十秒），
            # 在 30s 产品截止下得不偿失；正文已由出口校验/补天兜底。
            long_travel_guide = route == "travel" and (
                len(answer or "") > 900
                or any(
                    any(
                        f in list((br or {}).get("domain_flags") or [])
                        for f in (
                            "travel_reply_skipped_draft_rewrite",
                            "travel_reply_draft_polished",
                        )
                    )
                    for br in branches.values()
                    if isinstance(br, dict)
                )
            )
            if already_streamed:
                if "answer_verify_skip_streamed" not in tags:
                    tags.append("answer_verify_skip_streamed")
            elif _clarify_text:
                # 澄清正文是代码给的确定性话术（还可能带槽位回显），
                # verify 改写会改掉「还需要：X」而验收对不上 → 跳过。
                if "answer_verify_skip_clarify" not in tags:
                    tags.append("answer_verify_skip_clarify")
            elif flight_search_answer:
                if "answer_verify_skip_flight_search" not in tags:
                    tags.append("answer_verify_skip_flight_search")
            elif transfer_risk_answer:
                if "answer_verify_skip_transfer_risk" not in tags:
                    tags.append("answer_verify_skip_transfer_risk")
            elif long_travel_guide:
                if "answer_verify_skip_travel_guide" not in tags:
                    tags.append("answer_verify_skip_travel_guide")
            elif should_run_answer_verify(
                route=str(route or "chat"),
                query=raw_q,
                tags=tags,
                llm_calls=llm_calls,
                settings=self.settings,
            ):
                # 改写前的正文：verify 可能把档位标注（出处/时间戳/计算依据）
                # 改没了，需要拿它来还原。
                pre_verify_answer = answer
                answer, vflags, pin, pout = await verify_and_maybe_revise(
                    qwen=self.qwen,
                    route=str(route or "chat"),
                    query=raw_q,
                    draft=answer,
                    slots=state.get("stm_slots")
                    if isinstance(state.get("stm_slots"), dict)
                    else None,
                )
                tokens_in += pin
                tokens_out += pout
                if "answer_verify_llm" in vflags:
                    llm_calls += 1
                    breakdown.append("answer_verify")
                for t in vflags:
                    if t not in tags:
                        tags.append(t)
                answer = markdown_to_plain(answer) or answer
                # ⑤ 契约复检（P1-1）：verify 是模型自由改写，可能把档位标注
                # 改没了。改写后的正文内容是可信的，只该把**丢掉的标注**还原
                # （用原文的标注原文），不该降级删句。
                if "answer_verify_revised" in vflags:
                    tier = aviation_commit_tier(branches)
                    # mixed 可能把航空段整个丢掉 → 此时契约不适用。
                    # 判据要用**改写前**的正文：verify 改写后文字已变，
                    # 用改写后的正文去比对原航空段会永远匹配不上。
                    if tier and aviation_answer_contributes(
                        branches, pre_verify_answer
                    ):
                        repaired, rflags = repair_output(
                            answer,
                            tier=tier,  # type: ignore[arg-type]
                            original=pre_verify_answer,
                        )
                        if rflags:
                            answer = repaired
                            tags.append("answer_verify_contract_repaired")
                            for f in rflags:
                                tag = f"aviation_output:{f}"
                                if tag not in tags:
                                    tags.append(tag)

        # 系统事实答后校验：只观察、只追加更正，绝不替换模型原文。
        _turn_facts = state.get("facts")
        if isinstance(_turn_facts, dict) and _turn_facts.get("date_line"):
            from app.graph.datetime_cap import check_date_fact

            answer, _fact_tag = check_date_fact(answer, str(_turn_facts["date_line"]))
            if _fact_tag and _fact_tag not in tags:
                tags.append(_fact_tag)

        # 错别字回显：按纠正后的名字继续检索时，答复开头一行确认（用户可当场纠正）。
        _typo_tags = [t for t in tags if t.startswith("typo_corrected:")]
        if _typo_tags and not _clarify_text and not state.get("clarify_only"):
            try:
                _typo_name = _typo_tags[0].split(":", 1)[1].split("->", 1)[1].split(":")[0]
            except Exception:  # pragma: no cover - tag 格式异常时只是不回显
                _typo_name = ""
            if _typo_name and "typo_confirmed_echo" not in tags:
                from app.graph.clarify import typo_confirm_prefix

                answer = f"{typo_confirm_prefix(_typo_name)}\n{answer}"
                tags.append("typo_confirmed_echo")

        # 机场指引 offer（模板，不让模型自由编）：只有机场码已知时才问，不按城市猜。
        # 16日测试问题：机场码可能只是上一轮 STM 残留（本轮纯景点咨询也带着它），
        # 必须在「本轮问句或本轮分诊结果」里确实涉及机场时才 offer，且语句要通顺。
        _offer_slots = state.get("stm_slots") if isinstance(state.get("stm_slots"), dict) else {}
        _offer_code = str(_offer_slots.get("airport_code") or "").strip().upper()
        _offer_primary = str(
            (state.get("triage_ticket") or {}).get("primary") or state.get("cap_id") or ""
        )
        _offer_msg = str(state.get("message") or state.get("normalized_query") or "")
        _offer_this_turn = bool(
            _offer_primary.startswith("cap_airport")
            or _offer_primary.startswith("cap_flight")
            or re.search(r"(?:机场|航站楼|航班|登机|值机|安检|转机)", _offer_msg)
        )
        if (
            _offer_code
            and len(_offer_code) == 3
            and _offer_code.isalpha()
            and _offer_this_turn
            and _offer_primary not in ("cap_airport_static", "cap_airport_nearby")
            and "需要我帮你看" not in answer
            and not state.get("clarify_only")
        ):
            from app.aviation.service import _airport_label

            _offer_name = _airport_label(_offer_code, _offer_slots)
            answer = answer.rstrip() + f"\n\n需要我顺便看一下{_offer_name}的机场指引吗？"
            tags.append("proactive_offer_airport")

        prior_frame_raw = (state.get("stm_slots") or {}).get("task_frame")
        current_cap = str((state.get("triage_ticket") or {}).get("primary") or state.get("cap_id") or "")
        current_subject = str((state.get("stm_slots") or {}).get("airport_code") or (state.get("stm_slots") or {}).get("city") or "")
        if isinstance(prior_frame_raw, dict) and not state.get("clarify_only"):
            from app.graph.task_frame_cap import TaskFrame, should_inherit

            previous_frame = TaskFrame.from_slot(prior_frame_raw)
            if should_inherit(previous_frame, current_cap, current_subject):
                tags.append("task_frame_inherited")
            elif previous_frame.inheritable:
                tags.append("task_frame_reset")

        prior = list(state.get("stm_messages") or [])
        # travel 已口语化；仍轻量去 MD。图片走 reply_images，不塞进正文
        # 16日测试问题：travel 只在出口做一次清洗（不再加中间校验层）：
        # 去掉内部字段名/库表名，清洗结果就是终稿（此处之后不再有校验/重写）。
        # 放在写 STM 之前，避免未清洗正文污染下一轮上下文。
        _travel_branch_flags: list[str] = []
        for _br in (state.get("branch_results") or {}).values():
            if isinstance(_br, dict):
                _travel_branch_flags.extend(str(f) for f in (_br.get("domain_flags") or []))
        _is_travel_answer = str(state.get("route") or "") == "travel" or any(
            f == "travel" or f.startswith("travel_") or f.startswith("kb:")
            for f in _travel_branch_flags
        )
        if _is_travel_answer:
            from app.travel.service import _clean_internal_markers

            answer = _clean_internal_markers(answer) or answer

        # 实时拒答：仍回用户并由 db.add_message 落库；不写入 stm_messages，避免污染下轮 Ingest
        skip_stm = "skip_stm_messages" in tags or any(
            "skip_stm_messages"
            in list((br or {}).get("domain_flags") or [])
            for br in (state.get("branch_results") or {}).values()
            if isinstance(br, dict)
        )
        if skip_stm:
            if "persona_injection_blocked" in tags:
                if "stm_skip_persona_injection" not in tags:
                    tags.append("stm_skip_persona_injection")
            elif "stm_skip_realtime_deny" not in tags:
                tags.append("stm_skip_realtime_deny")
        else:
            prior.append({"role": "user", "content": state["message"]})
            prior.append({"role": "assistant", "content": answer})

        summary = state.get("stm_summary") or ""
        if not skip_stm:
            prior, summary, tags = self._trim_stm_on_overflow(
                messages=prior,
                summary=summary,
                tags=tags,
                session_id=str(state.get("session_id") or ""),
            )

        images = list(state.get("reply_images") or [])
        if not images:
            for br in (state.get("branch_results") or {}).values():
                if isinstance(br, dict) and br.get("images"):
                    images = list(br.get("images") or [])
                    break

        # 航班列表的结构化数据（航班检索命中时才有）。
        # 正文是卡片形态；前端要渲染真表格/可点列表就用这个字段。
        flight_table: dict[str, Any] | None = None
        for br in (state.get("branch_results") or {}).values():
            if isinstance(br, dict) and br.get("flight_table"):
                flight_table = br.get("flight_table")
                break

        return {
            "final_answer": answer,
            "reply_images": images,
            "flight_table": flight_table,
            "validation_pass": True,
            "abnormal_tags": list(dict.fromkeys(tags)),
            "stm_messages": prior,
            "stm_slots": dict(state.get("stm_slots") or {}),
            "stm_summary": summary,
            "llm_calls": llm_calls,
            "llm_call_breakdown": breakdown,
            "tokens_in": tokens_in,
            "tokens_out": tokens_out,
            "direction": state.get("direction"),
            "anchor": state.get("anchor"),
            "cap_id": state.get("cap_id"),
            "caps": state.get("caps"),
        }
