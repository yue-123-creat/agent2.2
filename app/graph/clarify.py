"""澄清/兜底话术（分级）。

两套措辞：
  - `clarify_not_understood`：没听懂/歧义/不在能力清单 → 引导用户重输（不装掉线）
  - `clarify_fault`：真故障（网络/工具/LLM 异常）→ 拟人化「途途掉线了」
  - `capability_intro`：能力自述（统一口径，覆盖全部 cap）
"""

from __future__ import annotations

from typing import Any, Literal

DegradeReason = Literal["not_understood", "typo_suspected", "no_data", "fault"]


CLARIFY_NOT_UNDERSTOOD = (
    "这句我没太接住，方便换个说法吗？您可以直接问我："
    "查航班列表、单班航班动态、中转衔接时间、机场值机与设施、行程安排、景点推荐。"
)

CLARIFY_FAULT = "途途这边刚断了一下，您再发一遍我看下？"

# 疑似错别字：有候选但不唯一 → 只反问，不改原文。
CLARIFY_TYPO_SUSPECTED = (
    "您说的是{guess}吗？我不太确定，怕查错地方。"
    "麻烦把名字写准确一点（或直接给我三字码，如 PVG），我马上帮您查。"
)
CLARIFY_TYPO_SUSPECTED_NO_GUESS = (
    "这句里有个地名我拿不准，怕查错地方。"
    "麻烦把机场/城市名写准确一点（机场也可以直接给三字码，如 PVG）。"
)

# 实体已确认、但资料库确实没有 → 与「没听懂」区分开。
CLARIFY_NO_DATA = (
    "这个{subject}的资料库里暂时没有，我不想凭印象编一个给您。"
    "可以换个问法，或者问我别的机场/景点？"
)
CLARIFY_NO_DATA_GENERIC = (
    "这项资料库里暂时没有，我不想凭印象编一个给您。换个问法或换个对象试试？"
)

# 已按纠正后的名字继续检索时，答复开头的回显确认。
TYPO_CONFIRM_PREFIX = "按{name}帮您查："

CAPABILITY_INTRO = (
    "你好呀，我是途途～我可以帮你：\n"
    "• 查航班：按航线列航班（含价格/舒适度）\n"
    "• 查单班：航班动态、延误、登机口、航站楼\n"
    "• 算中转：两段航班衔接是否来得及\n"
    "• 机场指引：值机、安检、设施、交通、政策\n"
    "• 机场周边：餐饮/酒店/停车（双源）\n"
    "• 行程规划：几天怎么玩、景点推荐\n"
    "• 日期/天气：今天明天几号、天气预报\n"
    "直接说目的地或机场名，我就能对上。"
)


def is_fault(exc: Exception | None = None, tags: list[str] | None = None) -> bool:
    """是否真故障（网络/工具/LLM 异常）。"""
    tag_list = list(tags or [])
    if any(t.startswith("llm_unavailable") or t.startswith("airport_tool_") for t in tag_list):
        return True
    if exc is not None:
        return True
    return False


def pick_clarify(
    *,
    fault: bool = False,
    tags: list[str] | None = None,
    exc: Exception | None = None,
) -> str:
    if fault or is_fault(exc, tags):
        return CLARIFY_FAULT
    return CLARIFY_NOT_UNDERSTOOD


def clarify_for_reason(
    reason: DegradeReason,
    *,
    guess: str = "",
    subject: str = "",
) -> str:
    """按降级原因选话术：用户要能分清「没听懂 / 可能打错字 / 没资料 / 故障」。"""
    if reason == "fault":
        return CLARIFY_FAULT
    if reason == "typo_suspected":
        if guess:
            return CLARIFY_TYPO_SUSPECTED.format(guess=guess)
        return CLARIFY_TYPO_SUSPECTED_NO_GUESS
    if reason == "no_data":
        if subject:
            return CLARIFY_NO_DATA.format(subject=subject)
        return CLARIFY_NO_DATA_GENERIC
    return CLARIFY_NOT_UNDERSTOOD


def typo_confirm_prefix(name: str) -> str:
    return TYPO_CONFIRM_PREFIX.format(name=name)


def capability_intro_text() -> str:
    return CAPABILITY_INTRO
