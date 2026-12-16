"""机场消歧追问的文案生成（模型润色 + 确定性降级）。

场景
----
「上海机场」是 PVG 和 SHA 的**共同别名**（用户口语都这么说）。
不消歧就是赌一个 —— 用户问「能过夜吗」（只有浦东有睡眠舱），
赌虹桥就答非所问。

所以**要不要追问由代码判定**（`detect_ambiguous_airport`），
本模块只负责**把追问说得像人话**：

    代码判定歧义 → 本模块让模型生成一句自然的口语追问
                 → 模型超时/异常/输出不合规 → 回落确定性模板

关键约束（与 `poi_polish` 同一套思路）：
  1. 模型**只润色文案**，不参与「要不要追问」的判断 ——
     消歧判定是确定性的，不让模型碰。
  2. 追问必须**点名全部候选机场**（用户得知道有哪几个选项）。
  3. 不得承诺任何事实（「都能过夜」「都有地铁」这类是不能说的）。
  4. 失败 → 回落模板，标题结构一致，无认知断裂。
"""

from __future__ import annotations

import asyncio
import re
from typing import Any

# 降级模板（确定性）：与润色版语义一致
CLARIFY_MIN_CHARS = 12
CLARIFY_MAX_CHARS = 160

AMBIGUOUS_SYSTEM = (
    "你是机场服务助手。用户说的机场名称有歧义（同一城市/品牌下有多个机场），"
    "你���要帮他把问题说清楚，问他要哪一个。\n"
    "硬性要求：\n"
    "1. 必须**原样点名**给出的每个机场名称，一个都不能漏、不能改写、不能缩写。\n"
    "2. 只输出**一句**口语化的中文追问，不要客套、不要解释背景、不要复述用户的问题。\n"
    "3. 不得承诺任何事实（不得说「都能过夜」「都有地铁」「都有酒店」这类）。\n"
    "4. 可以暗示两个机场情况不同，但不得断言具体差异。\n"
    "5. 引导用户报机场名或三字码。\n"
    "6. 篇幅 25-70 字。"
)

# 模型输出里必须出现的候选机场名（验收用）
_MD_BULLET_RE = re.compile(r"^\s*[-*+]\s+", re.M)
_MD_HEAD_RE = re.compile(r"^\s*#{1,6}\s+", re.M)
_QUOTED_RE = re.compile(r"[\"“”'‘’《》]")


def build_ambiguous_clarify_prompt(
    *,
    query: str,
    candidates: list[dict[str, str]],
) -> str:
    """喂给模型的数据：用户原问 + 候选机场清单。"""
    names = "、".join(str(c.get("name") or c.get("code") or "") for c in candidates)
    return (
        f"用户的问题：{query}\n"
        f"候选机场：{names}\n\n"
        "请写一句追问，问用户说的是哪一个机场。"
    )


def _clean(text: str) -> str:
    body = str(text or "").strip()
    body = _MD_HEAD_RE.sub("", body)
    body = _MD_BULLET_RE.sub("", body)
    body = _QUOTED_RE.sub("", body)
    lines = [ln.strip() for ln in body.splitlines() if ln.strip()]
    body = "".join(lines) if len(lines) > 1 else (lines[0] if lines else "")
    return body.strip()


def validate_ambiguous_clarify(
    text: str,
    candidates: list[dict[str, str]],
) -> tuple[str, list[str]]:
    """代码验收：返回 (清洗后文案, 违规标签)。

    违规标签：
      ambiguous_clarify_missing_name  漏掉了某个候选机场
      ambiguous_clarify_too_short      太短，不像完整追问
      ambiguous_clarify_empty         空输出
    """
    body = _clean(text)
    if not body:
        return "", ["ambiguous_clarify_empty"]
    # 长度先判（短到连名字都放不下，那是「太短」而不是「漏名字」）
    if len(body) < CLARIFY_MIN_CHARS:
        return "", ["ambiguous_clarify_too_short"]
    # 每个候选机场名都必须出现（用户得知道有哪几个选项）
    for c in candidates:
        name = str(c.get("name") or c.get("code") or "").strip()
        if name and name not in body:
            return "", ["ambiguous_clarify_missing_name"]
    if len(body) > CLARIFY_MAX_CHARS:
        cut = body.rfind("。", 0, CLARIFY_MAX_CHARS)
        body = (body[: cut + 1] if cut > 0 else body[:CLARIFY_MAX_CHARS].rstrip() + "…")
    return body, []


def render_ambiguous_clarify_template(candidates: list[dict[str, str]]) -> str:
    """确定性模板（模型不可用时的降级）。"""
    names = "、".join(str(c.get("name") or c.get("code") or "") for c in candidates)
    if not names:
        return "您说的是哪个机场呢？报个名字（或三字码）我就能给您查准。"
    if len(candidates) <= 1:
        # 单个候选也要点名 —— 用户得知道我们在问哪个机场
        return (
            f"您说的是{names}吗？"
            "报个名字（或三字码）我就能给您查准。"
        )
    return (
        f"您说的是{len(candidates)}个机场里的哪一个呢？"
        f"这几个机场是{names}，"
        "您报一个名字（或三字码）我就能给您查准。"
    )


async def generate_ambiguous_clarify(
    *,
    qwen: Any,
    query: str,
    candidates: list[dict[str, str]],
    timeout_s: float = 3.0,
    max_tokens: int = 200,
    model: str | None = None,
) -> tuple[str, list[str]]:
    """生成机场消歧追问文案。返回 (文案, 标签)。

    **文案一定非空** —— 失败时回落确定性模板。
    """
    if not candidates:
        return "", ["ambiguous_clarify_no_candidates"]
    fallback = render_ambiguous_clarify_template(candidates)

    if qwen is None or not getattr(qwen, "configured", False):
        return fallback, ["ambiguous_clarify_llm_skipped"]

    user = build_ambiguous_clarify_prompt(query=query, candidates=candidates)
    try:
        raw, _tin, _tout = await asyncio.wait_for(
            qwen.chat(
                system=AMBIGUOUS_SYSTEM,
                user=user,
                temperature=0.4,
                max_tokens=max_tokens,
                model=model,
            ),
            timeout=timeout_s,
        )
    except asyncio.TimeoutError:
        return fallback, ["ambiguous_clarify_llm_timeout"]
    except Exception as exc:
        return fallback, [f"ambiguous_clarify_llm_error:{type(exc).__name__}"]

    body, vflags = validate_ambiguous_clarify(str(raw or ""), candidates)
    if vflags or not body:
        return fallback, vflags or ["ambiguous_clarify_invalid"]
    return body, ["ambiguous_clarify_llm"]
