"""Mixed：Plan（难例）+ Check + 一次 Merge Compose。"""

from __future__ import annotations

import json
import logging
from collections.abc import Awaitable, Callable
from typing import Any

from app.config import get_settings
from app.graph.mixed_evidence import collect_mixed_evidence_pool
from app.graph.reason_mode import ReasonMode, build_status_hint
from app.graph.reason_policy import answer_model_name, flash_model_name
from app.llm.qwen import QwenClient, QwenError, parse_json_object
from app.models import SubgraphResult
from app.persona_guard import SAFETY_LEGAL_BASELINE
from app.render.markdown_text import markdown_to_plain

logger = logging.getLogger(__name__)

TokenCallback = Callable[[str], Awaitable[None]]
StatusCallback = Callable[[str, str], Awaitable[None]]

PLAN_SYSTEM = """你是出行助手编排器。只输出 JSON，不要回答用户。
为 hard mixed / 多跳任务给出可执行计划。动作白名单：
retrieve_travel, retrieve_aviation, deny_realtime, clarify, merge_compose
输出:
{
  "goal": "...",
  "steps": [{"id":1,"action":"...","args":{},"why":"..."}],
  "merge": "interleave|travel_first|aviation_first",
  "status_hint": "一句极短进展（可选）",
  "stop": "缺 must 则澄清，禁止编造"
}
steps 最多 4 步；禁止发明白名单外动作。"""

CHECK_SYSTEM = """你是出行证据质检员。只输出 JSON。
检查证据池是否覆盖用户最新提问的必须侧面，有无城/机场冲突，should 是否可如实说明。
输出:
{"ok":true,"score":1-10,"gaps":[],"conflicts":[],"revise_instructions":"给合并写作的短指令，可空"}
score<8 时必须给出 revise_instructions。禁止编造新事实。"""

MERGE_SYSTEM = (
    SAFETY_LEGAL_BASELINE
    + """

你是航途小程序出行助手「途途」。本轮是 **mixed 一次成稿**：同时覆盖机场/出发侧与游玩侧（若证据有）。

【首要】
只答「=== 用户最新提问 ===」；历史仅用于指代。

【证据】
- 只用 JSON 证据池；aviation_facts / travel_spots / notes。
- 数据库硬事实优先；无证据不编造门号、票价、航班时刻。
- notes 含 realtime/kb_miss 约束时必须遵守。
- should_miss / 未标注偏好不得说成已满足。

【成稿】
- **一篇连贯口语**，统一语气；禁止「【机场】…【游玩】…」两段客服拼接感。
- 先响应用户主诉求，再自然带上另一侧必要信息。
- 资料不足时说清缺什么 + 可执行下一步。
- 禁止输出内部字段名、chunk_id、RAG、入库等词。"""
)

_ALLOWED_ACTIONS = frozenset(
    {
        "retrieve_travel",
        "retrieve_aviation",
        "deny_realtime",
        "clarify",
        "merge_compose",
    }
)


async def _emit_status(
    on_status: StatusCallback | None,
    phase: str,
    message: str,
) -> None:
    if on_status is None:
        return
    try:
        await on_status(phase, message)
    except Exception as e:
        logger.info("status callback skipped: %s", e)


async def plan_mixed(
    qwen: QwenClient,
    *,
    query: str,
    slots: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], list[str], int, int]:
    flags: list[str] = []
    settings = get_settings()
    payload = {
        "message": query,
        "slots": {
            k: (slots or {}).get(k)
            for k in (
                "origin",
                "waypoints",
                "destination",
                "city",
                "airport_code",
                "airport_name",
                "spot",
                "trip_legs",
            )
            if (slots or {}).get(k)
        },
    }
    try:
        content, pin, pout = await qwen.chat(
            system=PLAN_SYSTEM,
            user=json.dumps(payload, ensure_ascii=False),
            temperature=0.1,
            max_tokens=min(512, int(settings.qwen_ingest_max_tokens) + 128),
            json_mode=True,
            model=flash_model_name(settings),
        )
        data = parse_json_object(content)
        steps = []
        for s in list(data.get("steps") or [])[:4]:
            if not isinstance(s, dict):
                continue
            action = str(s.get("action") or "").strip()
            if action not in _ALLOWED_ACTIONS:
                continue
            steps.append(
                {
                    "id": int(s.get("id") or len(steps) + 1),
                    "action": action,
                    "args": s.get("args") if isinstance(s.get("args"), dict) else {},
                    "why": str(s.get("why") or "")[:120],
                }
            )
        if not steps:
            steps = [
                {"id": 1, "action": "retrieve_aviation", "args": {}, "why": "default"},
                {"id": 2, "action": "retrieve_travel", "args": {}, "why": "default"},
                {"id": 3, "action": "merge_compose", "args": {}, "why": "default"},
            ]
        plan = {
            "goal": str(data.get("goal") or "")[:200],
            "steps": steps,
            "merge": str(data.get("merge") or "interleave"),
            "status_hint": str(data.get("status_hint") or "")[:80],
            "stop": str(data.get("stop") or "")[:160],
        }
        flags.append("mixed_plan_llm")
        return plan, flags, pin, pout
    except (QwenError, json.JSONDecodeError, ValueError, TypeError, KeyError) as e:
        logger.info("mixed plan skipped: %s", e)
        flags.append("mixed_plan_fallback")
        return (
            {
                "goal": "parallel retrieve then merge",
                "steps": [
                    {"id": 1, "action": "retrieve_aviation", "args": {}, "why": "fb"},
                    {"id": 2, "action": "retrieve_travel", "args": {}, "why": "fb"},
                    {"id": 3, "action": "merge_compose", "args": {}, "why": "fb"},
                ],
                "merge": "interleave",
                "status_hint": "",
                "stop": "",
            },
            flags,
            0,
            0,
        )


async def check_mixed_coverage(
    qwen: QwenClient,
    *,
    query: str,
    pool: dict[str, Any],
) -> tuple[dict[str, Any], list[str], int, int]:
    flags: list[str] = []
    settings = get_settings()
    slim = {
        "coverage": pool.get("coverage"),
        "must": pool.get("must"),
        "should": pool.get("should"),
        "travel_n": len(pool.get("travel_spots") or []),
        "aviation_n": len(pool.get("aviation_facts") or []),
        "aviation_mode": (pool.get("aviation_meta") or {}).get("mode"),
        "notes": list(pool.get("notes") or [])[:4],
        "message": query,
    }
    try:
        content, pin, pout = await qwen.chat(
            system=CHECK_SYSTEM,
            user=json.dumps(slim, ensure_ascii=False),
            temperature=0.1,
            max_tokens=320,
            json_mode=True,
            model=flash_model_name(settings),
        )
        data = parse_json_object(content)
        score = int(data.get("score") or 0)
        out = {
            "ok": bool(data.get("ok")) if "ok" in data else score >= 8,
            "score": max(1, min(10, score or 5)),
            "gaps": [str(x) for x in (data.get("gaps") or [])[:4]],
            "conflicts": [str(x) for x in (data.get("conflicts") or [])[:4]],
            "revise_instructions": str(data.get("revise_instructions") or "")[:400],
        }
        flags.append("mixed_check_llm")
        if out["score"] < 8:
            flags.append("mixed_check_low_score")
        return out, flags, pin, pout
    except (QwenError, json.JSONDecodeError, ValueError, TypeError, KeyError) as e:
        logger.info("mixed check skipped: %s", e)
        flags.append("mixed_check_skip")
        cov = pool.get("coverage") if isinstance(pool.get("coverage"), dict) else {}
        # 规则兜底分
        score = 8
        gaps = []
        if not cov.get("travel_ok"):
            gaps.append("travel_empty")
            score -= 2
        if not cov.get("aviation_ok") and cov.get("aviation_mode") not in {
            "deny_realtime",
            "kb_miss",
        }:
            gaps.append("aviation_empty")
            score -= 2
        return (
            {
                "ok": score >= 8,
                "score": max(1, score),
                "gaps": gaps,
                "conflicts": [],
                "revise_instructions": "缺侧请坦诚说明并给可执行下一步，勿编造。"
                if gaps
                else "",
            },
            flags,
            0,
            0,
        )


async def merge_compose_answer(
    qwen: QwenClient,
    *,
    query: str,
    pool: dict[str, Any],
    check: dict[str, Any] | None = None,
    plan: dict[str, Any] | None = None,
    on_token: TokenCallback | None = None,
) -> tuple[str, list[str], int, int]:
    flags: list[str] = ["mixed_merge_compose"]
    settings = get_settings()
    user_obj: dict[str, Any] = {
        "evidence": {
            "travel_spots": pool.get("travel_spots") or [],
            "aviation_facts": pool.get("aviation_facts") or [],
            "notes": pool.get("notes") or [],
            "must": pool.get("must") or {},
            "should": pool.get("should") or [],
            "coverage": pool.get("coverage") or {},
        },
        "merge_style": (plan or {}).get("merge") or "interleave",
    }
    if check and check.get("revise_instructions"):
        user_obj["revise_instructions"] = check.get("revise_instructions")
    if check and int(check.get("score") or 10) < 8:
        user_obj["coverage_warning"] = {
            "score": check.get("score"),
            "gaps": check.get("gaps") or [],
            "conflicts": check.get("conflicts") or [],
        }
    user = (
        json.dumps(user_obj, ensure_ascii=False)
        + "\n\n=== 用户最新提问 ===\n"
        + (query or "").strip()
    )
    max_tok = max(400, int(settings.qwen_travel_reply_max_tokens))
    model = answer_model_name(settings)
    try:
        if on_token is not None:
            text, pin, pout = await qwen.chat_stream(
                system=MERGE_SYSTEM,
                user=user,
                temperature=0.4,
                max_tokens=max_tok,
                model=model,
                on_token=on_token,
            )
            flags.append("mixed_merge_streamed")
        else:
            text, pin, pout = await qwen.chat(
                system=MERGE_SYSTEM,
                user=user,
                temperature=0.4,
                max_tokens=max_tok,
                model=model,
            )
        plain = markdown_to_plain(text) or (text or "").strip()
        return plain, flags, pin, pout
    except QwenError as e:
        logger.info("merge compose failed: %s", e)
        flags.append("mixed_merge_failed")
        # 极简降级：不双写长文，只提示缺模型
        return (
            "这一侧暂时没法完整串起来。你可以再说一下更关心机场指引还是当地怎么玩，我分开帮你查。",
            flags,
            0,
            0,
        )


async def answer_mixed_merge(
    query: str,
    *,
    qwen: QwenClient | None = None,
    slots: dict[str, Any] | None = None,
    history: list[dict[str, str]] | None = None,
    reason_mode: ReasonMode = "fast_mixed",
    on_token: TokenCallback | None = None,
    on_status: StatusCallback | None = None,
) -> tuple[SubgraphResult, list[str], int, int, int]:
    """
    返回 (SubgraphResult, flags, llm_calls_delta, tokens_in, tokens_out)。
    一次 merge compose；hard 时额外 plan + check。
    """
    flags: list[str] = [f"reason_mode:{reason_mode}", "branch_dual_write:0"]
    llm_calls = 0
    tokens_in = 0
    tokens_out = 0
    plan: dict[str, Any] | None = None
    check: dict[str, Any] | None = None

    hint = build_status_hint(
        route="mixed", query=query, slots=slots, reason_mode=reason_mode
    )
    await _emit_status(on_status, "retrieving", hint)
    flags.append("status_early")

    if reason_mode == "plan_exec" and qwen is not None and qwen.configured:
        await _emit_status(on_status, "planning", "正在拆解多步出行计划…")
        plan, pflags, pin, pout = await plan_mixed(qwen, query=query, slots=slots)
        flags.extend(pflags)
        if "mixed_plan_llm" in pflags:
            llm_calls += 1
            tokens_in += pin
            tokens_out += pout
        if plan.get("status_hint"):
            await _emit_status(on_status, "planning", str(plan["status_hint"]))

    pool, eflags = await collect_mixed_evidence_pool(
        query, slots=slots, history=history
    )
    flags.extend(eflags)

    if reason_mode == "plan_exec" and qwen is not None and qwen.configured:
        await _emit_status(on_status, "checking", "正在核对资料是否齐备…")
        check, cflags, pin, pout = await check_mixed_coverage(
            qwen, query=query, pool=pool
        )
        flags.extend(cflags)
        if "mixed_check_llm" in cflags:
            llm_calls += 1
            tokens_in += pin
            tokens_out += pout
    else:
        flags.append("mixed_check_skip")

    await _emit_status(on_status, "answering", "正在整理回答…")
    if qwen is None or not qwen.configured:
        flags.append("llm_unavailable")
        ans = "模型暂不可用，请稍后再试。"
        result = SubgraphResult(
            answer=ans,
            confidence=0.2,
            domain_flags=list(dict.fromkeys(flags)),
            images=[],
        )
        return result, flags, llm_calls, tokens_in, tokens_out

    answer, mflags, pin, pout = await merge_compose_answer(
        qwen,
        query=query,
        pool=pool,
        check=check,
        plan=plan,
        on_token=on_token,
    )
    flags.extend(mflags)
    llm_calls += 1
    tokens_in += pin
    tokens_out += pout

    conf = 0.75
    if check:
        conf = min(0.9, 0.45 + 0.05 * int(check.get("score") or 5))
    result = SubgraphResult(
        answer=answer,
        confidence=conf,
        domain_flags=list(dict.fromkeys(flags)),
        images=[],
        slots_patch={},
    )
    return result, flags, llm_calls, tokens_in, tokens_out
