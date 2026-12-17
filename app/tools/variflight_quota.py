"""飞常准（Variflight）MCP 调用的**全局日限额**。

背景
----
飞常准的 MCP 工具**按调用次数计费**，而且账户余额有限（用完会返回
``HTTP 403 Insufficient balance``）。之前调试时连续调 9 次舒适度就把
余额打空，连 ``by_dep_arr`` 都用不了了 —— 说明必须有硬闸门。

限额口径
--------
**全局**（所有会话共用）**按天**：

    - 每天最多 ``variflight_daily_max_calls`` 次计费调用
    - ⚠️ **不限制单轮次数** —— 一轮里可能返回 9 班航班、逐班查舒适度，
      这些都是用户明确要求的。卡在「每轮 N 次」上会让用户拿到半截结果。
    - 超出 → 工具返回 ``variflight_quota_exhausted``，**不调远端**（省下费用）

余额耗尽
--------
远端真的返回 403 余额不足时，``mark_balance_exhausted()`` 写当天标记，
之后当天所有调用直接短路（不再打远端）。标记按应用时区日界自然过期。
原因码与本地日限额相同（对用户是同一件事），细节在日志里区分。

为什么全局而不是 per-session
-----------------------------
飞常准账户是**一个**，余额也是**一份**。per-session 限额挡不住「100 个
会话各调 1 次」这种把余额打空的情况 —— 必须按**账户**维度算总账。

免费工具豁免
------------
``getTodayDate``（今天日期）不消耗配额 —— 它不查数据，纯本地取当天日期。
否则「今天是几号」这种问句也会占额度。

Redis 三态
----------
- **可用**：计数在 Redis（多实例共享同一份额度）。
- **不可用**（本地没装 redis / 连不上）：退化为**进程内**计数器。
  ⚠️ 不能直接放行 —— 那等于限额失效。
- **Redis 故障**（用着用着连不上）：放行并记 flag —— 远端余额是硬约束，
  但因为本地 Redis 抖动就完全不查数据，用户体验更差。
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Any

logger = logging.getLogger(__name__)

# 不消耗额度的飞常准工具（纯本地/免费）
FREE_TOOLS: frozenset[str] = frozenset(
    {
        "variflight_get_today_date",
    }
)

# 全局限额计数器（进程内兜底）
_local_calls: dict[str, int] = {}
_local_lock = threading.Lock()


def _as_str(v: Any) -> str:
    if isinstance(v, bytes):
        return v.decode()
    return str(v)


def _day_key() -> str:
    # 日界按应用时区（默认 Asia/Shanghai）—— 不能再用 UTC，
    # 否则北京时间 00:00-08:00 的日额度会算到前一天。
    from app.clock import day_key

    return f"variflight:daily_calls:{day_key()}"


def _exhausted_key() -> str:
    """远端余额耗尽标记（按应用时区日界）。"""
    from app.clock import day_key

    return f"variflight:balance_exhausted:{day_key()}"


# 进程内兜底：余额耗尽标记
_local_exhausted: set[str] = set()


def mark_balance_exhausted(client: Any | None = None) -> None:
    """远端账户余额耗尽（403）→ 记当天标记，后续调用直接短路。

    余额是账户级硬约束：当天再打远端只会重复报错，既浪费超时也不会有数据。
    标记按日界自然过期（次日重新试探）。
    """
    key = _exhausted_key()
    if client is None:
        client = _get_client()
    with _local_lock:
        _local_exhausted.add(key)
    if client is None:
        return
    try:
        client.setex(key, 172800, "1")
    except Exception as exc:
        logger.info("variflight exhausted flag set failed: %s", exc)


def balance_exhausted(client: Any | None = None) -> bool:
    """今天是否已判定余额耗尽。

    ``client`` 为 None 时只看进程内标记（不另建 Redis 连接）——
    调用方若已有 client 就传进来，避免 Redis 不可用时重复尝试连接。
    """
    key = _exhausted_key()
    with _local_lock:
        if key in _local_exhausted:
            return True
    if client is None:
        return False
    try:
        return bool(client.get(key))
    except Exception:
        return False


def _get_client() -> Any | None:
    """取 Redis client（不可用返回 None）。"""
    try:
        from app.config import get_settings

        url = str(getattr(get_settings(), "redis_url", "") or "").strip()
        if not url:
            return None
        import redis

        client = redis.Redis.from_url(url, decode_responses=True)
        client.ping()
        return client
    except Exception as exc:
        logger.info("variflight quota redis unavailable: %s", exc)
        return None


def _max_calls() -> int:
    try:
        from app.config import get_settings

        return int(getattr(get_settings(), "variflight_daily_max_calls", 200))
    except Exception:
        return 200


def used_today(client: Any | None = None) -> int:
    """今天已用的计费调用次数。"""
    if client is None:
        with _local_lock:
            return _local_calls.get(_day_key(), 0)
    try:
        return int(client.get(_day_key()) or 0)
    except Exception:
        with _local_lock:
            return _local_calls.get(_day_key(), 0)


def remaining(client: Any | None = None) -> int:
    """今天还能调多少次。"""
    return max(0, _max_calls() - used_today(client))


def allow_call(tool_name: str, client: Any | None = None) -> tuple[bool, str]:
    """申请一次计费调用。返回 (是否放行, 原因)。

    放行时**同时占用**额度（先占后查）—— 失败也占：否则远端持续报错时
    会无限重试，把余额打空。

    余额耗尽（403 标记）与本地日限额返回同一个原因码，上层统一话术；
    细节差异记在日志/观测里。
    """
    if tool_name in FREE_TOOLS:
        return True, ""
    limit = _max_calls()
    if limit <= 0:
        # 限额设为 0 = 完全关闭飞常准调用
        return False, "variflight_quota_exhausted"

    if client is None:
        client = _get_client()

    # 远端余额已耗尽 → 当天直接短路，不再请求远端
    if balance_exhausted(client):
        return False, "variflight_quota_exhausted"

    if client is None:
        # 无 Redis → 进程内计数
        key = _day_key()
        with _local_lock:
            used = _local_calls.get(key, 0)
            if used >= limit:
                return False, "variflight_quota_exhausted"
            _local_calls[key] = used + 1
        return True, ""

    key = _day_key()
    try:
        pipe = client.pipeline()
        pipe.get(key)
        (used,) = pipe.execute()
        used = int(used or 0)
        if used >= limit:
            return False, "variflight_quota_exhausted"
        pipe = client.pipeline()
        pipe.incr(key)
        pipe.expire(key, 172800)
        pipe.execute()
        return True, ""
    except Exception as exc:
        # Redis 故障 → 放行（远端余额是硬约束，但本地 Redis 抖动不该让查不了数据）
        logger.warning("variflight quota check failed, allow: %s", exc)
        return True, "variflight_quota_bypass"


def reset_local() -> None:
    """清掉进程内计数与余额耗尽标记（测试用）。"""
    with _local_lock:
        _local_calls.clear()
        # 16日测试问题：余额耗尽标记也是进程内状态，不一起清会污染后续测试
        # （前一个用例模拟 403 后，后面的用例全被短路成「额度用尽」）。
        _local_exhausted.clear()


def snapshot(client: Any | None = None) -> dict[str, Any]:
    """限额状态快照（供观测/健康检查）。"""
    if client is None:
        client = _get_client()
    used = used_today(client)
    limit = _max_calls()
    from app.clock import day_key

    return {
        "used": used,
        "limit": limit,
        "remaining": max(0, limit - used),
        "day": day_key(),
        "balance_exhausted": balance_exhausted(client),
    }


_ = time  # 保留导入（未来按时间窗分片时用）
