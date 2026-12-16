"""检索候选轻量 LLM 重排（agent2.2）：不依赖本地 bge-reranker。"""

from __future__ import annotations

import json
import logging
import re
from typing import Any, Sequence

from app.config import Settings, get_settings
from app.graph.reason_policy import flash_model_name
from app.llm.qwen import QwenClient, QwenError, parse_json_object

logger = logging.getLogger(__name__)

RERANK_SYSTEM = """你是检索重排器。根据用户问题，从候选中选出最相关的若干条。
只输出 JSON：{"order":[候选编号,...]}，编号为输入的 index（从 0 起），按相关度从高到低，最多 keep 个。
不要解释，不要编造候选外内容。
若 user JSON 含 preferences：硬约束（如城市）不符则靠后；软标签为加分项，命中越多越好，未全部命中不要直接淘汰。"""


def _snippet(text: str, n: int = 180) -> str:
    t = re.sub(r"\s+", " ", (text or "").strip())
    return t[:n]


async def llm_rerank_texts(
    *,
    qwen: QwenClient,
    query: str,
    candidates: Sequence[dict[str, Any]],
    keep: int = 5,
    settings: Settings | None = None,
    preferences: str = "",
) -> list[dict[str, Any]]:
    """
    candidates: [{"text": str, ...任意透传字段}]
    返回按新顺序截断后的候选；失败则原序截断。
    """
    s = settings or get_settings()
    if not s.rag_llm_rerank_enabled:
        return list(candidates)[:keep]
    items = [c for c in candidates if str(c.get("text") or "").strip()]
    if len(items) <= 1:
        return items[:keep]
    max_c = max(2, int(s.rag_llm_rerank_max_candidates))
    clipped = items[:max_c]
    keep_n = max(1, min(int(keep), len(clipped)))
    payload: dict[str, Any] = {
        "query": (query or "").strip()[:240],
        "keep": keep_n,
        "candidates": [
            {
                "index": i,
                "text": _snippet(str(c.get("text") or "")),
                "city": str(c.get("city") or "")[:40],
                "spot_name": str(c.get("spot_name") or c.get("title") or "")[:40],
            }
            for i, c in enumerate(clipped)
        ],
    }
    pref = (preferences or "").strip()
    if pref:
        payload["preferences"] = pref[:400]
    try:
        content, _pin, _pout = await qwen.chat(
            system=RERANK_SYSTEM,
            user=json.dumps(payload, ensure_ascii=False),
            temperature=0.0,
            max_tokens=120,
            json_mode=True,
            # 重排属检索辅助，用 flash
            model=flash_model_name(s),
        )
        data = parse_json_object(content)
        order = data.get("order")
        if not isinstance(order, list):
            return clipped[:keep_n]
        seen: set[int] = set()
        ranked: list[dict[str, Any]] = []
        for raw in order:
            try:
                idx = int(raw)
            except (TypeError, ValueError):
                continue
            if idx < 0 or idx >= len(clipped) or idx in seen:
                continue
            seen.add(idx)
            ranked.append(clipped[idx])
            if len(ranked) >= keep_n:
                break
        if len(ranked) < keep_n:
            for i, c in enumerate(clipped):
                if i not in seen:
                    ranked.append(c)
                if len(ranked) >= keep_n:
                    break
        return ranked
    except (QwenError, json.JSONDecodeError, ValueError, TypeError, KeyError) as e:
        logger.info("llm rerank fallback to original order: %s", e)
        return clipped[:keep_n]
