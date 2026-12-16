"""额度用尽的统一文案（用户每日额度 + 飞常准额度共用）。

为什么集中在一处
----------------
「额度用完」会在三处出现：整轮拦截（``app/api/chat_runtime.py`` 429）、
航班查询（``app/tools/variflight_tools.py`` / ``app/aviation/flight_search.py``）、
舒适度（``app/aviation/comfort_quota.py``）。三处各写一句，措辞迟早漂移
（一处说「稍后再试」、一处说「明天再来」），用户会以为是不同的问题。

口径
----
- **日额度**：明确说「今天用完、明天恢复」并给出日期感，不吓人、不报错腔。
- **月额度**：说「下个月」。
- **会话轮次**：不是额度，是会话上限 —— 提示开新对话继续。
- **航班额度**：与日额度同口径（用户拍板），但点明是「航班动态查询」，
  其余话题不受影响。
"""

from __future__ import annotations

# 原因码（与 quota lua / variflight_quota 返回的 code 对齐）
QUOTA_DAILY = "quota_daily"
QUOTA_MONTHLY = "quota_monthly"
QUOTA_SESSION_TURNS = "quota_session_turns"
VARIFLIGHT_QUOTA = "variflight_quota_exhausted"
VARIFLIGHT_BALANCE = "variflight_balance_exhausted"


def chat_exhausted(kind: str) -> str:
    """整轮拦截时的用户话术（kind 取自 QuotaError.kind）。"""
    if kind == QUOTA_MONTHLY:
        return "本月额度已用完，下个月再一起聊天吧 🌙"
    if kind == QUOTA_SESSION_TURNS:
        return "这个会话聊得够多了，开个新对话我们继续吧 💬"
    # 默认按日额度
    return "今日额度已用完，明天再一起聊天吧 🌙"


def flight_exhausted(*, balance: bool = False) -> str:
    """飞常准额度/余额用尽时的话术。

    与日额度同口径（「明天再一起聊」），但点明只影响航班动态查询。
    ``balance`` 为 True 表示远端账户余额真的耗尽（403），否则是本地日限额。
    """
    _ = balance  # 两种原因对用户是同一件事：今天查不了航班动态
    return "今日航班动态查询额度已用完，明天再一起聊吧 ✈️"


def comfort_exhausted() -> str:
    """舒适度额度用尽（只影响舒适度列，不影响航班列表本身）。"""
    return "今天舒适度查询额度已用完，明天再给您补上；您也可以指定某一班，我只查那一班。"
