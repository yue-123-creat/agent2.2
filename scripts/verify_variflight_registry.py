"""Offline parity check: local ToolSpec vs saved remote MCP schemas."""

from __future__ import annotations

import json
import sys
from pathlib import Path

# 直接运行本脚本时 sys.path[0] 是 scripts/，补上项目根才能 import app.*
_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from app.tools.registry import TOOLS, openai_tools, tool_names
from app.tools.variflight_tools import REMOTE_TO_LOCAL

# 容器内路径 /app/data/... 与本机 <repo>/data/... 都支持
SAVED = Path("/app/data/variflight_mcp_tools.json")
if not SAVED.is_file():
    SAVED = _ROOT / "data" / "variflight_mcp_tools.json"


def main() -> int:
    remote_tools = json.loads(SAVED.read_text(encoding="utf-8"))
    remote = {t["name"]: (t.get("inputSchema") or {}) for t in remote_tools}
    print(f"remote tools from {SAVED.name}: {len(remote)}")
    print()

    ok = True
    for rname, rschema in remote.items():
        lname = REMOTE_TO_LOCAL.get(rname)
        if not lname or lname not in TOOLS:
            print(f"  MISSING local tool for remote {rname}")
            ok = False
            continue
        lspec = TOOLS[lname]
        rprops = set((rschema.get("properties") or {}).keys())
        lprops = set((lspec.parameters.get("properties") or {}).keys())
        rreq = set(rschema.get("required") or [])
        lreq = set(lspec.parameters.get("required") or [])
        if rprops != lprops or rreq != lreq:
            print(f"  MISMATCH {rname} -> {lname}")
            print(f"     props   remote-only={sorted(rprops - lprops)} local-only={sorted(lprops - rprops)}")
            print(f"     required remote={sorted(rreq)} local={sorted(lreq)}")
            ok = False
        else:
            print(f"  OK {rname:32} -> {lname}")
            print(f"     required={sorted(rreq)}  props={sorted(rprops)}")

    # 反向：本地多出来的工具
    for lname in [n for n in tool_names() if n.startswith("variflight_")]:
        if lname not in REMOTE_TO_LOCAL.values():
            print(f"  EXTRA local tool: {lname}")
            ok = False

    print()
    llm = [t["function"]["name"] for t in openai_tools() if t["function"]["name"].startswith("variflight_")]
    print(f"LLM projection count: {len(llm)}")
    print("parity:", "PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
