"""Dump registry + broker state (run inside container)."""

import sys
from pathlib import Path

# 直接 `python scripts/dump_tool_registry.py` 时 sys.path[0] 是 scripts/，
# 拿不到同级的 app 包；这里补上项目根。
_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from app.tools.broker import default_broker
from app.tools.registry import TOOLS, openai_tools, tool_names

for name, spec in TOOLS.items():
    expose = "LLM" if spec.expose else "int"
    print(
        f"{name:24} {spec.status:8} {expose:3} "
        f"cost={spec.cost_units} cache={spec.cache_ttl_sec if spec.cacheable else '-':>6} "
        f"timeout={spec.timeout_sec} fallback={'Y' if spec.fallback else '-'} "
        f"degrade_to={spec.degrade_to or '-'}"
    )

print()
print("llm schemas =", [t["function"]["name"] for t in openai_tools()])
print("all tools  =", len(TOOLS))

broker = default_broker()
print()
print("--- broker smoke ---")
res = broker.call("get_city_info", {"place": "杭州"})
print("get_city_info ->", res.get("ok"), res.get("region"))
res2 = broker.call("get_city_info", {"place": "杭州"})
print("cached ->", broker.trace[-1].cached)
print("billing ->", broker.billing_summary())
print("breaker ->", broker.breaker_snapshot())
