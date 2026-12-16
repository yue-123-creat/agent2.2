"""Global tool registry + stateless dispatch.

One dictionary (TOOLS) for every callable tool: external / retrieval / system.
Handlers are pure w.r.t. the registry — per-call state lives only in ToolContext.

Cross-cutting concerns (cache / billing / degrade / breaker) live in ToolBroker,
which wraps this registry; the registry itself stays a plain schema table.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Literal, Mapping, Sequence

ToolStatus = Literal["ready", "reserved"]
ToolHandler = Callable[[dict[str, Any], "ToolContext"], dict[str, Any]]
ToolFallback = Callable[[dict[str, Any] | None, BaseException | None], dict[str, Any]]


@dataclass(frozen=True)
class SpotIndex:
    """Immutable spot_id → card lookup for amap_* tools (not the tool Registry)."""

    by_id: Mapping[str, dict[str, Any]] = field(default_factory=dict)

    @classmethod
    def from_spots(cls, spots: list[dict[str, Any]]) -> SpotIndex:
        by_id = {str(s.get("id")).strip(): s for s in spots if s.get("id")}
        return cls(by_id=by_id)

    def get(self, spot_id: str) -> dict[str, Any] | None:
        return self.by_id.get(str(spot_id or "").strip())


@dataclass(frozen=True)
class ToolContext:
    """Per-dispatch context. Never stored on TOOLS / ToolSpec."""

    spots: SpotIndex | None = None


@dataclass(frozen=True)
class ToolSpec:
    """Unified description of one tool.

    name / description / parameters are the LLM-facing trio; the rest are
    broker policies (cache / cost / timeout / breaker / degradation).

    source_kind / commit_level 是**工具自述的证据属性**（不参与模型判断）：
      - source_kind  : official | vector | external | realtime
      - commit_level : committed | estimated | realtime | none
    Broker 在调用边界据此生成 EvidenceCard（app/core/evidence.py）。
    """

    name: str
    description: str
    parameters: dict[str, Any]
    handler: ToolHandler
    tags: frozenset[str] = field(default_factory=frozenset)
    status: ToolStatus = "ready"

    # --- 证据属性（工具自述；Broker 据此包卡片） ---
    # 来源类型：official=官方/结构化，vector=向量切片，external=第三方，realtime=实时源
    source_kind: str = "external"
    # 承诺级别：committed / estimated / realtime / none
    commit_level: str = "estimated"
    # 证据时效：可随返回变化（如实时源的时间戳），默认取工具声明
    updated_at: str | None = None
    # 证据出处名（写进 SourceRef.name）
    source_name: str = ""

    # --- broker policies (all optional; broker supplies defaults) ---
    # 计费：cost_units per call (0 = free)
    cost_units: int = 0
    # 缓存：TTL 秒；0 = 不缓存
    cache_ttl_sec: int = 0
    # 只读且可缓存（幂等）才允许命中缓存
    cacheable: bool = False
    # 单次执行超时（秒）；0 = 不限
    timeout_sec: float = 0.0
    # 熔断：连续失败多少次后打开
    breaker_fail_threshold: int = 5
    # 熔断：打开后多久进入半开
    breaker_cooldown_sec: float = 30.0
    # 降级：失败/超时时返回的兜底结果
    fallback: ToolFallback | None = None
    # 降级：失败时改调另一个工具（tool name）
    degrade_to: str | None = None
    # 是否暴露给 LLM（内部直调工具可置 False）
    expose: bool = True

    def openai_schema(self) -> dict[str, Any]:
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.parameters,
            },
        }


# Single source of truth — populated by register() at import time.
TOOLS: dict[str, ToolSpec] = {}

_LOADED = False


def register(spec: ToolSpec) -> ToolSpec:
    """Insert into TOOLS. Duplicate names are hard errors."""
    if not spec.name or not str(spec.name).strip():
        raise ValueError("tool name required")
    name = str(spec.name).strip()
    if name in TOOLS:
        raise ValueError(f"duplicate tool registration: {name}")
    frozen = ToolSpec(
        name=name,
        description=spec.description,
        parameters=spec.parameters,
        handler=spec.handler,
        tags=frozenset(spec.tags),
        status=spec.status,
        source_kind=spec.source_kind,
        commit_level=spec.commit_level,
        updated_at=spec.updated_at,
        source_name=spec.source_name,
        cost_units=spec.cost_units,
        cache_ttl_sec=spec.cache_ttl_sec,
        cacheable=spec.cacheable,
        timeout_sec=spec.timeout_sec,
        breaker_fail_threshold=spec.breaker_fail_threshold,
        breaker_cooldown_sec=spec.breaker_cooldown_sec,
        fallback=spec.fallback,
        degrade_to=spec.degrade_to,
        expose=spec.expose,
    )
    TOOLS[name] = frozen
    return frozen


def _reserved_handler(name: str) -> ToolHandler:
    def _handler(_args: dict[str, Any], _ctx: ToolContext) -> dict[str, Any]:
        return {"ok": False, "error": f"tool_reserved:{name}"}

    return _handler


def reserve(
    *,
    name: str,
    description: str,
    parameters: dict[str, Any],
    tags: Iterable[str] = (),
) -> ToolSpec:
    """Register a retrieval/system slot that is not wired yet."""
    return register(
        ToolSpec(
            name=name,
            description=description,
            parameters=parameters,
            handler=_reserved_handler(name),
            tags=frozenset(tags) | frozenset({"reserved"}),
            status="reserved",
        )
    )


def ensure_registered() -> None:
    """Import tool modules so side-effect registrations populate TOOLS."""
    global _LOADED
    if _LOADED:
        return
    # Submodule imports (not `from app.tools import X`) avoid re-entering package __init__.
    import app.tools.amap  # noqa: F401
    import app.tools.airport_service  # noqa: F401
    import app.tools.city_info  # noqa: F401
    import app.tools.datetime_tools  # noqa: F401
    import app.tools.reserved  # noqa: F401
    import app.tools.variflight_tools  # noqa: F401
    import app.tools.weather  # noqa: F401

    _LOADED = True


def openai_tools(
    names: Sequence[str] | None = None,
    *,
    tags: Iterable[str] | None = None,
    include_reserved: bool = False,
) -> list[dict[str, Any]]:
    """Project TOOLS → OpenAI function-calling schemas (order preserved)."""
    ensure_registered()
    tag_set = frozenset(tags) if tags is not None else None
    if names is not None:
        specs: list[ToolSpec] = []
        for n in names:
            spec = TOOLS.get(str(n))
            if spec is None:
                raise KeyError(f"unknown tool: {n}")
            specs.append(spec)
    else:
        specs = list(TOOLS.values())

    out: list[dict[str, Any]] = []
    explicit = names is not None
    for spec in specs:
        if spec.status == "reserved" and not include_reserved:
            continue
        if not spec.expose and not explicit:
            continue
        if tag_set is not None and not (spec.tags & tag_set):
            continue
        out.append(spec.openai_schema())
    return out


def dispatch(
    name: str,
    args: dict[str, Any] | None = None,
    ctx: ToolContext | None = None,
) -> dict[str, Any]:
    """Stateless router: look up TOOLS[name] and call handler(args, ctx)."""
    ensure_registered()
    spec = TOOLS.get(str(name or ""))
    if spec is None:
        return {"ok": False, "error": f"unknown_tool:{name}"}
    if spec.status == "reserved":
        return {"ok": False, "error": f"tool_reserved:{spec.name}"}
    payload = args if isinstance(args, dict) else {}
    return spec.handler(payload, ctx or ToolContext())


def dispatcher_for(ctx: ToolContext) -> Callable[[str, dict[str, Any]], dict[str, Any]]:
    """Closure over an immutable ctx for chat_with_tools; does not mutate TOOLS."""

    def _dispatch(name: str, args: dict[str, Any]) -> dict[str, Any]:
        return dispatch(name, args, ctx)

    return _dispatch


def tool_names(*, tags: Iterable[str] | None = None, include_reserved: bool = False) -> list[str]:
    ensure_registered()
    tag_set = frozenset(tags) if tags is not None else None
    names: list[str] = []
    for name, spec in TOOLS.items():
        if spec.status == "reserved" and not include_reserved:
            continue
        if tag_set is not None and not (spec.tags & tag_set):
            continue
        names.append(name)
    return names
