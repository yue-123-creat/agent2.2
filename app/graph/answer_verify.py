"""答前轻量自检：难例才触发，失败则小修或保留原文（agent2.2）。"""

from __future__ import annotations

import json
import logging
from typing import Any

from app.config import get_settings
from app.graph.reason_policy import flash_model_name
from app.llm.qwen import QwenClient, QwenError, parse_json_object

logger = logging.getLogger(__name__)

VERIFY_SYSTEM = """你是出行助手「途途」的答前质检员。只输出 JSON，不要解释。

检查草稿是否：
1) 直接回答用户最新提问（不要重提无关旧题）
2) 未串错城市/机场（与提问或 slots 明显矛盾则 fail）
3) 未编造资料里没有的具体票价/门号/航班时刻
4) 不是空洞套话（只有道歉/找现场工作人员且无任何可用信息）

若基本合格：{"ok":true,"answer":null,"reason":"..."}
若需小修且能在不编造前提下改好：{"ok":false,"answer":"修订后的中文答复","reason":"..."}
若无法可靠修好：{"ok":false,"answer":null,"reason":"..."}  # 调用方保留原稿

修订要求：纯中文口语；禁止输出内部字段名；禁止新增具体数字/门号。"""


async def verify_and_maybe_revise(
    *,
    qwen: QwenClient,
    route: str,
    query: str,
    draft: str,
    slots: dict[str, Any] | None = None,
) -> tuple[str, list[str], int, int]:
    """
    返回 (answer, flags, tokens_in, tokens_out)。
    失败或 ok 时返回原草稿；仅当模型给出非空 answer 时替换。
    """
    flags: list[str] = []
    draft_s = (draft or "").strip()
    if not draft_s or len(draft_s) < 8:
        return draft, flags, 0, 0

    settings = get_settings()
    payload = {
        "route": route,
        "message": query,
        "slots": {
            k: slots.get(k)
            for k in (
                "city",
                "destination",
                "origin",
                "spot",
                "airport_code",
                "airport_name",
            )
            if isinstance(slots, dict) and slots.get(k)
        },
        "draft": draft_s[:1800],
    }
    try:
        content, pin, pout = await qwen.chat(
            system=VERIFY_SYSTEM,
            user=json.dumps(payload, ensure_ascii=False),
            temperature=0.1,
            max_tokens=max(128, min(400, int(settings.qwen_chat_max_tokens))),
            json_mode=True,
            # 质检用 flash：勿再叠 max，否则流式后 done 再卡 10s+
            model=flash_model_name(settings),
        )
        data = parse_json_object(content)
        flags.append("answer_verify_llm")
        if bool(data.get("ok")):
            flags.append("answer_verify_ok")
            return draft_s, flags, pin, pout
        revised = str(data.get("answer") or "").strip()
        if revised and len(revised) >= 8:
            flags.append("answer_verify_revised")
            return revised, flags, pin, pout
        flags.append("answer_verify_keep_draft")
        return draft_s, flags, pin, pout
    except (QwenError, json.JSONDecodeError, ValueError, TypeError, KeyError) as e:
        logger.info("answer verify skipped: %s", e)
        flags.append("answer_verify_skipped")
        return draft_s, flags, 0, 0
