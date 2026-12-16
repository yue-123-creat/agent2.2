"""读飞常准远端工具的 inputSchema（tools/list 不计费）。

目的：确认「出发地/到达地」参数到底能不能传中文文字，
还是只认 IATA 三字码。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from app.tools import variflight as vf


def main() -> None:
    tools = vf.list_tools()
    print(f"远端工具数: {len(tools)}")
    for t in tools:
        name = t.get("name")
        schema = t.get("inputSchema") or {}
        props = schema.get("properties") or {}
        desc = (t.get("description") or "").strip()
        print(f"\n===== {name} =====")
        print(f"desc: {desc[:400]}")
        for pname, p in props.items():
            pdesc = str(p.get("description") or "")
            ptype = p.get("type")
            enum = p.get("enum")
            extra = f" enum={enum}" if enum else ""
            print(f"   - {pname} ({ptype}{extra}): {pdesc[:220]}")


if __name__ == "__main__":
    main()
