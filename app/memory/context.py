"""STM 上下文拼装：滑动窗口 + 滚动摘要注入。"""

from __future__ import annotations

import re
from typing import Any


SUMMARY_SYSTEM = """你是会话记忆压缩器。把旧对话压成一段简短中文摘要，供后续轮次使用。
只保留已确定的客观事实：目的地/景点/机场、出行偏好与约束、关键已确认信息。
用户改口后的地点、机场、区域或身体/行李等约束以最新为准；旧说法必须从摘要删除，禁止新旧并存。
不要保留未决问题、待澄清事项或「是否还需要…」类开放问句；未回答的历史问题直接遗弃，禁止写入摘要，以免后续轮次强行补答。
不要复述闲聊；不要编造；不要列表堆砌。
只输出摘要正文，不要标题或 JSON。"""

# 注入千问时：历史与本轮硬分隔
LATEST_USER_SEP = "=== 用户最新提问 ==="
LATEST_FOCUS_HINT = "你的首要任务是回答最新提问，禁止重提历史已答问题。"
# 系统事实字段的中文标签（注入 prompt 用）
_FACT_LABELS: dict[str, str] = {
    "date_line": "日期（已核对）",
    "city": "城市",
    "airport": "机场",
    "user_profile": "已记住的用户信息",
}


def window_message_limit(turns: int) -> int:
    """N 轮 → 最多 2N 条 message（user+assistant）。"""
    return max(1, int(turns)) * 2


def stm_recent_messages(
    messages: list[dict[str, str]] | None,
    *,
    turns: int,
) -> list[dict[str, str]]:
    msgs = list(messages or [])
    limit = window_message_limit(turns)
    return msgs[-limit:]


def _clip(text: str, max_chars: int) -> str:
    t = (text or "").strip()
    if max_chars > 0 and len(t) > max_chars:
        return t[: max_chars - 1].rstrip() + "…"
    return t


def _clip_head_tail(text: str, max_chars: int, *, head_ratio: float = 0.42) -> str:
    """双端截断：保留开头与结尾，中间用省略标记。

    攻略类回答的开头是总标题/规划语，结尾是最后一天与收尾祝福；
    只留开头会丢掉「第N天」的终态。head_ratio 默认前 42%、后 58%。
    """
    t = (text or "").strip()
    if max_chars <= 0 or len(t) <= max_chars:
        return t
    head = max(1, min(max_chars - 2, int(round(max_chars * head_ratio))))
    tail = max_chars - head - 1  # 1 为省略号
    if tail <= 0:
        return t[: max_chars - 1].rstrip() + "…"
    return f"{t[:head].rstrip()}…{t[-tail:].lstrip()}"


_DAY_LINE_RE = re.compile(r"第\s*\d+\s*天")
_IMG_MD_RE = re.compile(r"!\[([^\]]*)\]\(([^)]+)\)")
# 超过这个行数/字数且含「第N天」结构的助手长文视为逐日攻略，折叠成一行说明
_FOLD_MIN_DAYS = 2
_FOLD_MIN_CHARS = 300


def _fold_long_guide(content: str) -> str | None:
    """长攻略折叠：返回折叠说明，或 None（不是攻略）。

    攻略在历史里只占预算、几乎不会被逐字复用；留下总标题与覆盖的天数区间，
    让模型知道「已经出过这份攻略」，细节由 summary / task_frame 承担。
    """
    t = (content or "").strip()
    if len(t) < _FOLD_MIN_CHARS:
        return None
    days: list[int] = []
    for m in _DAY_LINE_RE.finditer(t):
        try:
            days.append(int(re.sub(r"\s+", "", m.group(0))[1:-1]))
        except ValueError:
            continue
    if not days:
        return None
    first, last = min(days), max(days)
    if last - first + 1 < _FOLD_MIN_DAYS:
        return None
    title = next((ln.strip() for ln in t.splitlines() if ln.strip()), "")
    title = _DAY_LINE_RE.sub("", title).strip(" ：:，,。.-")[:40]
    head = f"[系统已生成长篇攻略，包含第{first}天到第{last}天内容，细节已折叠"
    if title:
        head += f"；标题：{title}"
    return head + "]"


def format_ltm_items(
    ltm: list[dict[str, Any]] | None,
    *,
    max_items: int = 5,
    max_chars: int = 400,
) -> str:
    items = list(ltm or [])[:max_items]
    if not items:
        return ""
    lines: list[str] = []
    used = 0
    for it in items:
        if isinstance(it, dict):
            bit = str(it.get("content") or it.get("text") or it.get("value") or "").strip()
            typ = str(it.get("type") or it.get("key") or "").strip()
            line = f"- {typ}: {bit}" if typ and bit else (bit or str(it))
        else:
            line = str(it)
        line = line.strip()
        if not line:
            continue
        if used + len(line) > max_chars:
            remain = max_chars - used
            if remain > 8:
                lines.append(_clip(line, remain))
            break
        lines.append(line)
        used += len(line) + 1
    return "\n".join(lines)


def format_recent_dialogue(
    messages: list[dict[str, str]] | None,
    *,
    per_msg_chars: int = 600,
    user_only: bool = False,
    fold_guides: bool = True,
) -> str:
    """历史对话注入文本。

    - 助手长答用双端截断（保留开头结构 + 结尾终态），用户短句不浪费预算；
    - 图片 MD 一律清掉（只留景点名）；
    - 逐日攻略整体折叠成一行说明，避免每天的小标题挤占预算。
    """
    lines: list[str] = []
    for m in list(messages or []):
        role = str(m.get("role") or "").strip().lower()
        if user_only and role != "user":
            continue
        content = str(m.get("content") or "").strip()
        if not content:
            continue
        label = "用户" if role == "user" else ("助手" if role == "assistant" else role or "未知")
        if role == "assistant":
            content = _IMG_MD_RE.sub(lambda mm: mm.group(1).strip(), content)
        folded = _fold_long_guide(content) if (fold_guides and role == "assistant") else None
        if folded:
            lines.append(f"{label}：{folded}")
            continue
        lines.append(f"{label}：{_clip_head_tail(content, per_msg_chars)}")
    return "\n".join(lines)


def build_llm_context_payload(
    *,
    message: str,
    summary: str = "",
    recent: list[dict[str, str]] | None = None,
    ltm: list[dict[str, Any]] | None = None,
    slots: dict[str, Any] | None = None,
    facts: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """供 Ingest / Chat 等 JSON user 载荷：LTM + summary + recent + message。"""
    payload: dict[str, Any] = {
        "ltm": list(ltm or []),
        "summary": (summary or "").strip(),
        "recent": list(recent or []),
        "message": message,
    }
    if facts:
        payload["facts"] = dict(facts)
    if slots is not None:
        payload["slots"] = slots
    return payload


def build_llm_context_text(
    *,
    message: str,
    summary: str = "",
    recent: list[dict[str, str]] | None = None,
    ltm: list[dict[str, Any]] | None = None,
    recent_user_only: bool = False,
    facts: dict[str, Any] | None = None,
    fold_guides: bool = True,
) -> str:
    """供 Travel / Aviation 等纯文本 user 前缀。"""
    parts: list[str] = []
    ltm_block = format_ltm_items(ltm)
    if ltm_block:
        parts.append(f"[LTM 偏好]\n{ltm_block}")
    summ = (summary or "").strip()
    if summ:
        parts.append(f"[会话摘要]\n{summ}")
    recent_block = format_recent_dialogue(recent, user_only=recent_user_only, fold_guides=fold_guides)
    if recent_block:
        parts.append(f"[最近对话]\n{recent_block}")
    facts_block = "\n".join(
        f"- {_FACT_LABELS.get(k, k)}: {v}" for k, v in (facts or {}).items() if v not in (None, "", [], {})
    )
    if facts_block:
        parts.append(
            "[系统事实]\n"
            f"{facts_block}\n"
            "（以上由系统核对，必须原样引用；未提供的信息不得自行编造。）"
        )
    # 硬分隔：历史仅供指代；作答必须以分隔符后的最新提问为准
    parts.append(f"{LATEST_USER_SEP}\n{(message or '').strip()}")
    parts.append(LATEST_FOCUS_HINT)
    return "\n\n".join(parts)


def format_messages_for_summary(messages: list[dict[str, str]], *, per_msg_chars: int = 200) -> str:
    # 摘要要读正文事实，折叠攻略会丢景点信息 → 不折叠，仅双端截断。
    return format_recent_dialogue(messages, per_msg_chars=per_msg_chars, fold_guides=False)


def clamp_summary(text: str, max_chars: int) -> str:
    return _clip((text or "").strip(), max_chars if max_chars > 0 else 0)
