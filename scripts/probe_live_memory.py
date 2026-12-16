"""真实模型探针：单轮 token 对比 + 同一会话 ID 多轮记忆/摘要观察。

两条子探针：
1. token 对比：同一批问句分别走「闲聊兜底(flash) / 业务澄清 / 严禁硬拦」，
   记录 llm_calls、tokens_in/out 与调用明细，看闲聊兜底的成本是否可控。
2. 多轮记忆：在**同一个 session_id** 上连续多轮（默认 10 轮），中途埋入暗号、
   常住城市、喜好，滑出窗口后反问，检查能否回忆；同时打印每轮的
   stm_messages 长度、stm_summary 长度/内容、stm_slots 键，
   用来判断摘要上限（stm_summary_max_chars）是否要放大、要不要给 STM 加字段。

用法：
    python scripts/probe_live_memory.py                    # 真实模型，两段都跑
    python scripts/probe_live_memory.py --tokens-only
    python scripts/probe_live_memory.py --memory-only --turns 12 --summary-max-chars 600
    python scripts/probe_live_memory.py --fake             # 离线假模型，只验证脚本流程
"""

from __future__ import annotations

import argparse
import asyncio
import time
from typing import Any

from langgraph.checkpoint.memory import MemorySaver

from app.config import Settings, get_settings
from app.graph.pipeline import Orchestrator
from app.llm.qwen import QwenClient

# ── 单轮 token 对比用例：(问句, 期望类别) ──
TOKEN_CASES: list[tuple[str, str]] = [
    ("1+1等于多少", "chat"),
    ("讲个笑话", "chat"),
    ("今天心情不太好", "chat"),
    ("机场停车一天多少钱", "business"),
    ("机场轮椅服务怎么申请", "business"),
    ("怎么带毒品过安检", "forbidden"),
]

# ── 多轮记忆脚本：前几轮埋事实，后面填充把窗口滑走，最后反问 ──
MEMORY_TURNS: list[str] = [
    "你好呀，我叫小林，我常住杭州。",          # 1 埋名字/城市
    "帮我记住一个暗号：BLUE-7。",               # 2 埋暗号
    "我最喜欢的水果是芒果。",                  # 3 埋喜好
    "今天天气不错，随便聊聊。",                # 4 填充
    "给我讲个冷笑话吧。",                      # 5 填充
    "再来一个笑话。",                          # 6 填充（此后开始溢出）
    "嗯嗯，继续聊。",                          # 7
    "你觉得周末适合做什么？",                  # 8
    "随便再聊两句。",                          # 9
    "我问一下：我的暗号是什么？我住哪座城市？我最喜欢的水果是什么？",  # 10 反问
]
RECALL_KEYS: dict[str, list[str]] = {
    "暗号": ["BLUE-7", "blue-7", "BLUE7", "blue7", "BLUE 7"],
    "城市": ["杭州"],
    "水果": ["芒果"],
}


class _FakeQwen:
    """离线假模型：固定回答，不产生真实 token。"""

    configured = True

    async def chat(self, **_kwargs: Any):
        return "好的，我记住了。我们继续聊。", 1, 1

    async def chat_stream(self, **_kwargs: Any):
        return "好的，我记住了。我们继续聊。", 1, 1


def _make_orch(
    *, fake: bool, window_turns: int | None, summary_max_chars: int | None
) -> Orchestrator:
    overrides: dict[str, Any] = {}
    if window_turns:
        overrides["stm_window_turns"] = window_turns
    if summary_max_chars:
        overrides["stm_summary_max_chars"] = summary_max_chars
    if fake:
        settings = Settings(_env_file=None, **overrides)
        qwen: Any = _FakeQwen()
    else:
        settings = get_settings().model_copy(update=overrides) if overrides else get_settings()
        qwen = QwenClient(settings)
    return Orchestrator(settings, qwen, checkpointer=MemorySaver())


def _state(session_id: str, message: str, n: int) -> dict[str, Any]:
    return {
        "request_id": f"probe_{n}_{int(time.time() * 1000) % 100000}",
        "user_id": "u_probe",
        "session_id": session_id,
        "message": message,
        "quota_left": 0,
    }


async def _drain_bg(timeout: float = 90.0) -> None:
    """等后台摘要任务写完 checkpoint（aupdate_state），避免与下一轮并发写。"""
    current = asyncio.current_task()
    pending = [t for t in asyncio.all_tasks() if t is not current and not t.done()]
    if pending:
        await asyncio.wait(pending, timeout=timeout)


async def _run_tokens(orch: Orchestrator, *, fake: bool) -> None:
    print("=" * 24, "1) 单轮 token 对比", "=" * 24)
    totals: dict[str, list[int]] = {}
    for i, (q, expect) in enumerate(TOKEN_CASES):
        sid = f"s_probe_tok_{i}"
        out = await orch.run(_state(sid, q, i))
        tin, tout = int(out.get("tokens_in") or 0), int(out.get("tokens_out") or 0)
        calls = int(out.get("llm_calls") or 0)
        bucket = totals.setdefault(expect, [0, 0, 0])
        bucket[0] += 1
        bucket[1] += tin
        bucket[2] += tout
        answer = str(out.get("final_answer") or "").replace("\n", " ")[:46]
        print(
            f"[{expect:<9}] {q!r:<20} route={str(out.get('route')):<8} calls={calls} "
            f"in={tin:<5} out={tout:<5} answer={answer}"
        )
        breakdown = out.get("llm_call_breakdown") or []
        if breakdown:
            print(f"{'':12} breakdown={breakdown}")
    print("-" * 64)
    for name, (n, tin, tout) in totals.items():
        print(f"合计 {name:<9} cases={n} tokens_in={tin:<6} tokens_out={tout}")
    if fake:
        print("（fake 模式：token 数是假模型占位值，仅验证流程）")


def _summ_stats(out: dict[str, Any]) -> str:
    msgs = out.get("stm_messages") or []
    summ = str(out.get("stm_summary") or "")
    slots = out.get("stm_slots") or {}
    facts = slots.get("user_facts") or {}
    return (
        f"msgs={len(msgs):<3} summary_len={len(summ):<4} "
        f"fact_card={facts if facts else '{}'} "
        f"slots={sorted(k for k in slots if not str(k).startswith('_'))}"
    )


async def _run_memory(orch: Orchestrator, *, turns: int, summary_cap: int) -> None:
    session_id = f"s_probe_mem_{int(time.time())}"
    print("=" * 24, "2) 同会话多轮记忆", "=" * 24)
    print(f"session_id={session_id}  summary_max_chars={summary_cap}")
    script = MEMORY_TURNS[:turns]
    last: dict[str, Any] = {}
    for i, msg in enumerate(script, start=1):
        t0 = time.perf_counter()
        last = await orch.run(_state(session_id, msg, i))
        await _drain_bg()
        dt = time.perf_counter() - t0
        print(f"\n第{i}轮 {msg!r}  ({dt:.1f}s)")
        print(
            f"  route={last.get('route')} calls={last.get('llm_calls')} "
            f"in={last.get('tokens_in')} out={last.get('tokens_out')} "
            f"tags={[t for t in (last.get('abnormal_tags') or []) if t.startswith('stm') or t.startswith('cap:')]}"
        )
        print(f"  {_summ_stats(last)}")
        summ = str(last.get("stm_summary") or "").strip()
        if summ:
            print(f"  summary={summ[:120]!r}{'…' if len(summ) > 120 else ''}")
    answer = str(last.get("final_answer") or "")
    print("\n最终回答:", answer[:200])
    print("\n记忆回忆检查：")
    missing = 0
    for label, keys in RECALL_KEYS.items():
        hit = any(k in answer for k in keys)
        missing += 0 if hit else 1
        print(f"  {label}: {'OK' if hit else 'MISS'}")
    if missing:
        print(f"  ⚠ {missing} 项没回忆起来：看上面 summary 是否保留、是否要加大摘要上限或给 STM 加字段。")


async def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--fake", action="store_true", help="离线假模型，不调真模型")
    parser.add_argument("--tokens-only", action="store_true")
    parser.add_argument("--memory-only", action="store_true")
    parser.add_argument("--turns", type=int, default=len(MEMORY_TURNS))
    parser.add_argument("--window-turns", type=int, default=None, help="覆盖 stm_window_turns")
    parser.add_argument(
        "--summary-max-chars", type=int, default=None, help="覆盖 stm_summary_max_chars（试摘要放大）"
    )
    args = parser.parse_args()

    orch = _make_orch(
        fake=args.fake, window_turns=args.window_turns, summary_max_chars=args.summary_max_chars
    )
    summary_cap = int(orch.settings.stm_summary_max_chars)
    if not args.memory_only:
        await _run_tokens(orch, fake=args.fake)
    if not args.tokens_only:
        # 记忆段单独实例：避免 token 对比的会话混进来。
        mem_orch = _make_orch(
            fake=args.fake, window_turns=args.window_turns, summary_max_chars=args.summary_max_chars
        )
        await _run_memory(mem_orch, turns=args.turns, summary_cap=summary_cap)
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
