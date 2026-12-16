"""航班舒适度（`flightHappinessIndex`）的**调用限量**。

背景
----
飞常准的 `flightHappinessIndex` 按**航班号 + 日期**查 —— 一次一班。
「明天上海飞成都下午的航班」这种问句可能返回 9 班 → 9 次计费调用。

本模块提供**按会话限量的**调用闸门，与配额服务（`app/quota/`）共用同一套
Redis，key 命名也保持同一风格。

限量口径
--------
    - 每轮最多查 ``flight_comfort_max_per_turn`` 班
    - 每会话每天最多查 ``flight_comfort_max_per_day`` 班
    - 超出 → **不查**（不是报错）：列表里不给舒适度列，其余字段照常

设计取舍
--------
**限的是「班数」而不是「调用次数」**：一次调用 = 一班，两者等价。
但按班数表述更直观 —— 也便于「先按舒适度排序取前 N 班，再查这 N 班」
这个流程复用同一个 N。

**Redis 不可用时一律放行**：舒适度是**增强**不是必需。
如果因为 Redis 挂了就不给舒适度，用户体验反而更差（比多花点钱更糟）。
但要记 flag 便于观测。
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Any

logger = logging.getLogger(__name__)


def _as_str(v: Any) -> str:
    if isinstance(v, bytes):
        return v.decode()
    return str(v)


class ComfortQuota:
    """舒适度查询的 per-session **按天**限量闸门。

    计数是**尝试占用**（先占后查）：查失败也占额度 —— 否则远端持续失败时
    会无限重试，把计费打满。成功的查询会被缓存，缓存命中不占额度。

    为什么不限单轮
    --------------
    一轮可能返回 9 班。用户既然明确问了「舒适度高一点」，就该把这 9 班
    都给出评分 —— 否则表格里出现「3 个有分、6 个是—」，比整列都没有
    更让人困惑（看着像数据本身缺失）。
    飞常准按**调用次数计费**，所以真正需要兜住的是「一天总共调多少次」。

    Redis 三态
    ---------
    - **可用**：计数与缓存在 Redis 里（多实例部署共享同一份额度）。
    - **不可用**（本地没装 redis / 连不上）：退化为**进程内**计数器。
      ⚠️ 不能直接「放行」—— 那等于限量彻底失效（本地开发完全无感，
      上线才发现额度没卡住）。
    - **Redis 故障**（用着用着连不上）：放行 —— 舒适度是**增强**不是必需，
      因为 Redis 挂了就不给舒适度，用户体验反而更差（比多花点钱更糟）。
      这种放行要记 flag 便于观测。
    """

    def __init__(self, client: Any | None, settings: Any):
        self.r = client
        self.settings = settings
        # 无 Redis 时的进程内兜底（key = session_id / flight 缓存项）
        self._local_day: dict[str, int] = {}
        self._local_cache: dict[str, tuple[float, dict[str, Any]]] = {}
        self._lock = threading.Lock()

    # --- key 构造（与 quota 服务同风格） ---

    def _day_key(self, session_id: str) -> str:
        # 日界按应用时区（默认 Asia/Shanghai），与 variflight 全局日限额一致。
        from app.clock import day_key

        return f"comfort:session_day:{session_id}:{day_key()}"

    def _flight_key(self, flight_no: str, date: str) -> str:
        return f"comfort:flight:{flight_no.upper()}:{date}"

    # --- 额度 ---

    def remaining(self, session_id: str) -> int:
        """今天还能查几班（0 = 用尽）。"""
        max_day = int(getattr(self.settings, "flight_comfort_max_per_day", 60))
        if max_day <= 0:
            return 0
        if self.r is None:
            with self._lock:
                used = self._local_day.get(session_id, 0)
            return max(0, max_day - used)
        try:
            used = int(self.r.get(self._day_key(session_id)) or 0)
        except Exception as exc:  # Redis 故障 → 保守：按用尽处理
            logger.info("comfort quota read failed: %s", exc)
            return 0
        return max(0, max_day - used)

    def allow(self, session_id: str, count: int) -> int:
        """申请查 ``count`` 班，返回**实际获准**的班数（可能 < count）。

        获准数 = min(count, 当日剩余)。**不限单轮次数** ——
        一轮里 9 班就查 9 班（用户明确问了舒适度，就该都给）。
        """
        if count <= 0:
            return 0
        max_day = int(getattr(self.settings, "flight_comfort_max_per_day", 60))
        if max_day <= 0:
            return 0

        # ---- 无 Redis → 进程内计数（限量仍然生效） ----
        if self.r is None:
            with self._lock:
                used_day = self._local_day.get(session_id, 0)
                allow = min(count, max(0, max_day - used_day))
                if allow > 0:
                    self._local_day[session_id] = used_day + allow
            return allow

        day_key = self._day_key(session_id)
        try:
            pipe = self.r.pipeline()
            pipe.get(day_key)
            (used_day,) = pipe.execute()
            used_day = int(used_day or 0)
            allow = min(count, max(0, max_day - used_day))
            if allow <= 0:
                return 0
            pipe = self.r.pipeline()
            pipe.incrby(day_key, allow)
            pipe.expire(day_key, 172800)
            pipe.execute()
            return allow
        except Exception as exc:
            # Redis 故障 → 放行（舒适度是增强，不是必需）
            logger.warning("comfort quota reserve failed, allow all: %s", exc)
            return count

    # --- 结果缓存 ---

    def get_cached(self, flight_no: str, date: str) -> dict[str, Any] | None:
        """取缓存的舒适度结果（命中则不占额度、不计费）。"""
        if self.r is None:
            key = f"{flight_no.upper()}:{date}"
            ttl = int(getattr(self.settings, "flight_comfort_cache_ttl_sec", 21600))
            with self._lock:
                item = self._local_cache.get(key)
                if not item:
                    return None
                ts, value = item
                if time.time() - ts > ttl:
                    self._local_cache.pop(key, None)
                    return None
                return value
        try:
            raw = self.r.get(self._flight_key(flight_no, date))
        except Exception as exc:
            logger.info("comfort cache get failed: %s", exc)
            return None
        if not raw:
            return None
        try:
            import json

            return json.loads(_as_str(raw))
        except Exception:
            return None

    def set_cached(self, flight_no: str, date: str, value: dict[str, Any]) -> None:
        ttl = int(getattr(self.settings, "flight_comfort_cache_ttl_sec", 21600))
        if self.r is None:
            with self._lock:
                if len(self._local_cache) > 512:
                    # 简单淘汰：最旧的 1/4
                    for k in list(self._local_cache)[:128]:
                        self._local_cache.pop(k, None)
                self._local_cache[f"{flight_no.upper()}:{date}"] = (time.time(), value)
            return
        try:
            import json

            self.r.setex(self._flight_key(flight_no, date), max(1, ttl), json.dumps(value))
        except Exception as exc:
            logger.info("comfort cache set failed: %s", exc)

    def used_today(self, session_id: str) -> int:
        if self.r is None:
            with self._lock:
                return self._local_day.get(session_id, 0)
        try:
            return int(self.r.get(self._day_key(session_id)) or 0)
        except Exception:
            return 0
