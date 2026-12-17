"""ToolBroker: unified retrieval / execution / cache / billing / degrade / breaker.

The Broker is the only execution path for tools. It owns every cross-cutting
concern so individual ToolSpecs stay declarative.

Pipeline stays functional: it selects names + builds a Broker per call scope;
the Broker holds no request-scoped state beyond its own call records.
"""

from __future__ import annotations

import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Sequence

from app.tools.registry import (
    TOOLS,
    ToolContext,
    ToolSpec,
    dispatch as _registry_dispatch,
    ensure_registered,
    openai_tools,
)
from app.core.evidence import (
    CommitLevel,
    EvidenceCard,
    SourceKind,
    SourceRef,
    empty_card,
)

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Cache
# ---------------------------------------------------------------------------


class ToolCache:
    """In-process TTL cache. Optional Redis backend for multi-instance deploys."""

    def __init__(self, *, redis_client: Any | None = None, namespace: str = "toolcache"):
        self._ns = namespace
        self._redis = redis_client
        self._local: dict[str, tuple[float, Any]] = {}
        self._lock = threading.Lock()

    @staticmethod
    def _key(tool_name: str, args: dict[str, Any]) -> str:
        import json

        try:
            blob = json.dumps(args or {}, sort_keys=True, ensure_ascii=False)
        except (TypeError, ValueError):
            blob = repr(sorted((args or {}).items()))
        return f"{tool_name}:{blob}"

    def get(self, tool_name: str, args: dict[str, Any]) -> Any | None:
        key = self._key(tool_name, args)
        if self._redis is not None:
            try:
                raw = self._redis.get(key)
                if raw is None:
                    return None
                return _maybe_json(raw)
            except Exception as exc:  # pragma: no cover - cache must never break a call
                logger.warning("tool cache redis get failed: %s", exc)
        with self._lock:
            item = self._local.get(key)
            if not item:
                return None
            ts, value = item
            if time.time() - ts > 86400:
                self._local.pop(key, None)
                return None
            return value

    def set(self, tool_name: str, args: dict[str, Any], value: Any, ttl_sec: int) -> None:
        key = self._key(tool_name, args)
        if self._redis is not None:
            try:
                self._redis.setex(key, max(1, int(ttl_sec)), _dumps(value))
                return
            except Exception as exc:  # pragma: no cover
                logger.warning("tool cache redis set failed: %s", exc)
        with self._lock:
            self._local[key] = (time.time(), value)

    def invalidate(self, tool_name: str) -> int:
        """Drop all cached entries for one tool (prefix scan)."""
        prefix = f"{tool_name}:"
        removed = 0
        if self._redis is not None:
            try:
                for k in self._redis.scan_iter(match=f"{prefix}*"):
                    self._redis.delete(k)
                    removed += 1
            except Exception as exc:  # pragma: no cover
                logger.warning("tool cache invalidate failed: %s", exc)
        with self._lock:
            for k in [k for k in self._local if k.startswith(prefix)]:
                self._local.pop(k, None)
                removed += 1
        return removed


def _dumps(value: Any) -> str:
    import json

    try:
        return json.dumps(value, ensure_ascii=False, default=str)
    except (TypeError, ValueError):  # pragma: no cover
        return repr(value)


def _maybe_json(raw: Any) -> Any:
    import json

    if isinstance(raw, (bytes, bytearray)):
        raw = raw.decode("utf-8", "replace")
    if not isinstance(raw, str):
        return raw
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return raw


# ---------------------------------------------------------------------------
# Billing
# ---------------------------------------------------------------------------


@dataclass
class BillingRecord:
    tool: str
    cost_units: int
    cached: bool
    degraded: bool
    failed: bool
    latency_ms: float


class ToolBilling:
    """In-memory cost ledger. Quota commit stays in app/quota (LLM tokens)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.records: list[BillingRecord] = []
        self.total_units = 0

    def charge(self, record: BillingRecord) -> None:
        with self._lock:
            self.records.append(record)
            self.total_units += record.cost_units

    def summary(self) -> dict[str, Any]:
        with self._lock:
            by_tool: dict[str, int] = {}
            for r in self.records:
                by_tool[r.tool] = by_tool.get(r.tool, 0) + r.cost_units
            return {
                "calls": len(self.records),
                "total_units": self.total_units,
                "by_tool": by_tool,
            }


# ---------------------------------------------------------------------------
# Circuit breaker
# ---------------------------------------------------------------------------


@dataclass
class BreakerState:
    failures: int = 0
    opened_at: float = 0.0
    is_open: bool = False
    half_open: bool = False


class CircuitBreaker:
    """Per-tool breaker: closed → open (fail threshold) → half-open (cooldown)."""

    def __init__(self) -> None:
        self._states: dict[str, BreakerState] = {}
        self._lock = threading.Lock()

    def state(self, tool: str) -> BreakerState:
        with self._lock:
            return self._states.setdefault(tool, BreakerState())

    def allow(self, tool: str, *, threshold: int, cooldown_sec: float) -> bool:
        with self._lock:
            st = self._states.setdefault(tool, BreakerState())
            if not st.is_open:
                return True
            if time.time() - st.opened_at >= cooldown_sec:
                st.is_open = False
                st.half_open = True
                return True
            return False

    def on_success(self, tool: str) -> None:
        with self._lock:
            st = self._states.setdefault(tool, BreakerState())
            st.failures = 0
            st.is_open = False
            st.half_open = False
            st.opened_at = 0.0

    def on_failure(self, tool: str, *, threshold: int) -> None:
        with self._lock:
            st = self._states.setdefault(tool, BreakerState())
            st.failures += 1
            if st.failures >= max(1, threshold):
                st.is_open = True
                st.half_open = False
                st.opened_at = time.time()

    def snapshot(self) -> dict[str, dict[str, Any]]:
        with self._lock:
            return {
                name: {
                    "failures": st.failures,
                    "is_open": st.is_open,
                    "half_open": st.half_open,
                }
                for name, st in self._states.items()
            }


# ---------------------------------------------------------------------------
# Broker
# ---------------------------------------------------------------------------


@dataclass
class ToolCallRecord:
    name: str
    args: dict[str, Any]
    result: dict[str, Any]
    cached: bool = False
    degraded: bool = False
    failed: bool = False
    latency_ms: float = 0.0
    error: str = ""
    # 统一证据卡片（③ 出参 / ④ 入参 / ⑤ 校验依据）
    card: EvidenceCard | None = None


class ToolBroker:
    """Single execution gateway for all tools.

    Responsibilities: schema lookup, cache, timeout, circuit breaker,
    degradation (fallback / degrade_to), billing, and trace recording.
    """

    def __init__(
        self,
        *,
        ctx: ToolContext | None = None,
        cache: ToolCache | None = None,
        billing: ToolBilling | None = None,
        breaker: CircuitBreaker | None = None,
        specs: dict[str, ToolSpec] | None = None,
    ):
        ensure_registered()
        self.ctx = ctx or ToolContext()
        self.specs = specs if specs is not None else TOOLS
        self.cache = cache if cache is not None else ToolCache()
        self.billing = billing if billing is not None else ToolBilling()
        self.breaker = breaker if breaker is not None else CircuitBreaker()
        self.trace: list[ToolCallRecord] = []
        # 每次调用的墙钟上限（在 spec 自带超时之上再收紧；0 = 只用 spec 超时）
        self.timeout_cap_sec: float = 0.0

    # --- schema side ------------------------------------------------------

    def schemas(self, names: Sequence[str] | None = None) -> list[dict[str, Any]]:
        """OpenAI function schemas for the given (or all) tool names."""
        if names is None:
            return openai_tools()
        return openai_tools(list(names))

    def spec(self, name: str) -> ToolSpec | None:
        return self.specs.get(str(name or ""))

    # --- execution --------------------------------------------------------

    def call(
        self,
        name: str,
        args: dict[str, Any] | None = None,
        *,
        ctx: ToolContext | None = None,
    ) -> dict[str, Any]:
        """Execute one tool with cache / breaker / degrade / billing applied."""
        payload = dict(args or {})
        spec = self.spec(name)
        if spec is None:
            return self._record(
                ToolCallRecord(
                    name=str(name),
                    args=payload,
                    result={"ok": False, "error": f"unknown_tool:{name}"},
                    failed=True,
                    error=f"unknown_tool:{name}",
                )
            )
        if spec.status == "reserved":
            err = f"tool_reserved:{spec.name}"
            return self._record(
                ToolCallRecord(
                    name=spec.name,
                    args=payload,
                    result={"ok": False, "error": err},
                    failed=True,
                    error=err,
                )
            )

        t0 = time.perf_counter()

        # 1) cache
        if spec.cacheable and spec.cache_ttl_sec > 0:
            hit = self.cache.get(spec.name, payload)
            if hit is not None:
                latency = (time.perf_counter() - t0) * 1000.0
                self.billing.charge(
                    BillingRecord(spec.name, 0, True, False, False, latency)
                )
                return self._record(
                    ToolCallRecord(
                        name=spec.name,
                        args=payload,
                        result=hit if isinstance(hit, dict) else {"ok": True, "value": hit},
                        cached=True,
                        latency_ms=latency,
                    )
                )

        # 2) circuit breaker
        if not self.breaker.allow(
            spec.name,
            threshold=spec.breaker_fail_threshold,
            cooldown_sec=spec.breaker_cooldown_sec,
        ):
            err = f"tool_circuit_open:{spec.name}"
            result = self._degrade(spec, payload, None, RuntimeError(err), ctx)
            self.breaker.on_failure(spec.name, threshold=spec.breaker_fail_threshold)
            latency = (time.perf_counter() - t0) * 1000.0
            return self._record(
                ToolCallRecord(
                    name=spec.name,
                    args=payload,
                    result=result,
                    degraded=True,
                    failed=not result.get("ok", False),
                    latency_ms=latency,
                    error=err,
                )
            )

        # 3) execute (timeout + exception guard)
        try:
            result = self._invoke(spec, payload, ctx)
            failed = not bool(result.get("ok", True)) if isinstance(result, dict) else False
        except Exception as exc:  # noqa: BLE001 - broker must never leak
            logger.warning("tool %s raised: %s", spec.name, exc)
            self.breaker.on_failure(spec.name, threshold=spec.breaker_fail_threshold)
            result = self._degrade(spec, payload, None, exc, ctx)
            failed = True
            latency = (time.perf_counter() - t0) * 1000.0
            self.billing.charge(
                BillingRecord(spec.name, spec.cost_units, False, True, True, latency)
            )
            return self._record(
                ToolCallRecord(
                    name=spec.name,
                    args=payload,
                    result=result,
                    degraded=True,
                    failed=failed,
                    latency_ms=latency,
                    error=f"{type(exc).__name__}: {exc}",
                )
            )

        latency = (time.perf_counter() - t0) * 1000.0

        # 4) degrade on soft failure
        degraded = False
        soft_error = bool(result.get("soft_error")) if isinstance(result, dict) else False
        if failed and not soft_error:
            self.breaker.on_failure(spec.name, threshold=spec.breaker_fail_threshold)
            fallback = self._degrade(spec, payload, result, None, ctx)
            if fallback is not result:
                result = fallback
                degraded = True
        elif failed:
            # 业务级错误（参数不合法 / 无权限 / 暂无数据）：不计入熔断，不降级
            # —— 否则连续「暂无数据」会把熔断打开。
            self.breaker.on_success(spec.name)
        else:
            self.breaker.on_success(spec.name)

        # 5) cache write
        if (
            spec.cacheable
            and spec.cache_ttl_sec > 0
            and not degraded
            and not failed
        ):
            try:
                self.cache.set(spec.name, payload, result, spec.cache_ttl_sec)
            except Exception as exc:  # pragma: no cover
                logger.warning("tool cache set failed for %s: %s", spec.name, exc)

        # 6) billing
        self.billing.charge(
            BillingRecord(spec.name, spec.cost_units, False, degraded, failed, latency)
        )

        return self._record(
            ToolCallRecord(
                name=spec.name,
                args=payload,
                result=result,
                degraded=degraded,
                failed=failed,
                latency_ms=latency,
            )
        )

    def _invoke(
        self,
        spec: ToolSpec,
        args: dict[str, Any],
        ctx: ToolContext | None,
    ) -> dict[str, Any]:
        effective_ctx = ctx or self.ctx
        timeout = float(spec.timeout_sec or 0)
        cap = float(getattr(self, "timeout_cap_sec", 0) or 0)
        if cap > 0:
            timeout = min(timeout, cap) if timeout > 0 else cap
        if timeout > 0:
            return _call_with_timeout(spec.handler, args, effective_ctx, timeout)
        return spec.handler(args, effective_ctx)

    def _degrade(
        self,
        spec: ToolSpec,
        args: dict[str, Any],
        result: dict[str, Any] | None,
        exc: BaseException | None,
        ctx: ToolContext | None,
    ) -> dict[str, Any]:
        """降级链：degrade_to 工具 → spec.fallback → 统一错误。"""
        if spec.degrade_to:
            target = self.spec(spec.degrade_to)
            if target is not None and target.status == "ready":
                try:
                    alt = self._invoke(target, args, ctx)
                    if isinstance(alt, dict) and alt.get("ok", False):
                        return {**alt, "degraded_from": spec.name}
                except Exception as exc2:  # noqa: BLE001
                    logger.warning("degrade_to %s failed: %s", target.name, exc2)
        if spec.fallback is not None:
            try:
                fb = spec.fallback(result, exc)
                if isinstance(fb, dict):
                    return fb
            except Exception as exc3:  # noqa: BLE001
                logger.warning("fallback for %s failed: %s", spec.name, exc3)
        if result is not None and isinstance(result, dict):
            return result
        return {"ok": False, "error": f"tool_failed:{spec.name}"}

    def _record(self, record: ToolCallRecord) -> dict[str, Any]:
        if record.card is None:
            record.card = self._build_card(
                self.spec(record.name),
                record.result,
                error=record.error,
            )
        self.trace.append(record)
        return record.result

    # --- 证据卡片（③ 执行层出参）---------------------------------------

    def _build_card(
        self,
        spec: ToolSpec | None,
        result: dict[str, Any] | None,
        *,
        error: str = "",
        tool_name: str = "",
    ) -> EvidenceCard:
        """由 ToolSpec 的自述属性 + 工具返回构造统一证据卡片。

        工具可用 `_evidence` 字段覆盖派生属性（实时源带自己的时间戳）：
            {"_evidence": {"updated_at": "2026-12-03 11:20:00"}}
        """
        name = tool_name or (spec.name if spec else "")
        res = result if isinstance(result, dict) else {}
        failed = bool(error) or (not res.get("ok", True) if res else True)

        source_kind = str(spec.source_kind if spec else "external") or "external"
        commit_level = str(spec.commit_level if spec else "estimated") or "estimated"
        updated_at = (spec.updated_at if spec else None) or ""
        source_name = (spec.source_name if spec else "") or ""

        # 工具自覆盖（实时源时间戳等）
        override = res.get("_evidence")
        if isinstance(override, dict):
            updated_at = str(override.get("updated_at") or updated_at or "")
            source_name = str(override.get("source_name") or source_name or "")
            source_kind = str(override.get("source_kind") or source_kind)
            commit_level = str(override.get("commit_level") or commit_level)
            chunk_id = override.get("chunk_id")
            url = override.get("url")
        else:
            chunk_id = None
            url = None

        src = SourceRef(
            kind=source_kind,  # type: ignore[arg-type]
            name=source_name or name,
            url=url,
            chunk_id=chunk_id,
            updated_at=updated_at or None,
        )
        if failed:
            return EvidenceCard(
                tool=name,
                ok=False,
                data=res if res else None,
                source=src,
                updated_at=updated_at or None,
                commit_level="none",
                error=error or str(res.get("error") or "tool_failed"),
            )
        return EvidenceCard(
            tool=name,
            ok=True,
            data=res,
            source=src,
            updated_at=updated_at or None,
            commit_level=commit_level,  # type: ignore[arg-type]
            error=None,
        )

    def call_card(
        self,
        name: str,
        args: dict[str, Any] | None = None,
        *,
        ctx: ToolContext | None = None,
    ) -> EvidenceCard:
        """执行工具并返回统一证据卡片（下游可只消费 card，不改原有 dict 路径）。"""
        result = self.call(name, args, ctx=ctx)
        for rec in reversed(self.trace):
            if rec.name == str(name or ""):
                if rec.card is None:
                    rec.card = self._build_card(
                        self.spec(name), result, error=rec.error
                    )
                return rec.card
        return self._build_card(self.spec(name), result, tool_name=str(name or ""))

    # --- dispatchers ------------------------------------------------------

    def dispatcher(self, ctx: ToolContext | None = None) -> Callable[[str, dict[str, Any]], dict[str, Any]]:
        """Callback for chat_with_tools; goes through the full broker path."""

        def _dispatch(name: str, args: dict[str, Any]) -> dict[str, Any]:
            return self.call(name, args, ctx=ctx)

        return _dispatch

    # --- observability ---------------------------------------------------

    def billing_summary(self) -> dict[str, Any]:
        return self.billing.summary()

    def breaker_snapshot(self) -> dict[str, dict[str, Any]]:
        return self.breaker.snapshot()

    def trace_rows(self) -> list[dict[str, Any]]:
        return [
            {
                "name": r.name,
                "args": r.args,
                "cached": r.cached,
                "degraded": r.degraded,
                "failed": r.failed,
                "latency_ms": round(r.latency_ms, 2),
                "error": r.error,
                "result": r.result,
                "card": r.card.to_dict() if r.card is not None else None,
            }
            for r in self.trace
        ]


def _call_with_timeout(
    handler: Callable[[dict[str, Any], ToolContext], dict[str, Any]],
    args: dict[str, Any],
    ctx: ToolContext,
    timeout_sec: float,
) -> dict[str, Any]:
    """Run a sync handler with a wall-clock timeout (shared worker pool)."""
    from concurrent.futures import TimeoutError as _FTimeout

    future = _TOOL_POOL.submit(handler, args, ctx)
    try:
        return future.result(timeout=max(0.01, float(timeout_sec)))
    except _FTimeout:
        future.cancel()
        raise TimeoutError(f"tool timeout after {timeout_sec}s") from None


# 共享线程池：每次调用新建 ThreadPoolExecutor 会多一次线程创建/销毁，
# 且超时后线程无法回收。池化后超时只是放弃等待，不影响后续调用。
_TOOL_POOL: ThreadPoolExecutor = ThreadPoolExecutor(max_workers=16, thread_name_prefix="tool")


def build_broker(
    *,
    ctx: ToolContext | None = None,
    redis_client: Any | None = None,
    names: Iterable[str] | None = None,
    timeout_cap_sec: float = 0.0,
) -> ToolBroker:
    """Factory: broker scoped to an optional allowlist of tool names.

    未显式传 redis 时复用进程级 default_broker 的缓存：预取刚算过的
    天气/路线，工具轮再调同参数时直接命中，不再打一次网络。
    """
    ensure_registered()
    specs = TOOLS
    if names is not None:
        specs = {n: TOOLS[n] for n in names if n in TOOLS}
    cache = ToolCache(redis_client=redis_client) if redis_client is not None else default_broker().cache
    broker = ToolBroker(ctx=ctx, cache=cache, specs=specs)
    broker.timeout_cap_sec = max(0.0, float(timeout_cap_sec or 0))
    return broker


_default_broker: ToolBroker | None = None
_default_lock = threading.Lock()


def default_broker(redis_client: Any | None = None) -> ToolBroker:
    """Process-wide broker for Python-direct tool calls.

    直调路径（航空检索、天气预取）复用同一个实例，
    才能共享缓存与熔断状态——否则熔断形同虚设。
    """
    global _default_broker
    with _default_lock:
        if _default_broker is None:
            _default_broker = ToolBroker(
                cache=ToolCache(redis_client=redis_client),
                billing=ToolBilling(),
                breaker=CircuitBreaker(),
            )
        return _default_broker
