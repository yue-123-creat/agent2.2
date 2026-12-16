"""探针：验证 city_kb 的 city_code 取值域 —— 机场 IATA 能否当 depcity 用。

关键问题：CAAC 机场码与飞常准城市码是两个取值域。
- 单机场城市：CAAC 城市码 == 机场码（CAAC 城市码就是主机场码）
- 多机场城市：CAAC 城市码 != 任一机场码（北京 BJS vs PEK/PKX）

本探针直接调飞常准，验证：
  1. depcity=XIY（西安机场码）能否查到航班
  2. depcity=SIA（西安城市码）能否查到航班
  3. depcity=PEK（机场码）能否查到航班
  4. depcity=BJS（真正城市码）能否查到航班
  5. depcity=YNZ / YKH（盐城）对比
  6. depcity=HNY / HNZ（衡阳）对比
  7. depcity=XXX（乱码）作为对照组

输出：每个组合的 ok / error_code / 命中条数。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from app.tools import variflight as vf

DATE = "2026-12-10"

CASES: list[tuple[str, dict, str]] = [
    ("searchFlightsByDepArr", {"date": DATE, "depcity": "XIY", "arrcity": "SHA"}, "西安机场码 XIY"),
    ("searchFlightsByDepArr", {"date": DATE, "depcity": "SIA", "arrcity": "SHA"}, "西安城市码 SIA"),
    ("searchFlightsByDepArr", {"date": DATE, "depcity": "PEK", "arrcity": "SHA"}, "北京首都机场码 PEK"),
    ("searchFlightsByDepArr", {"date": DATE, "depcity": "PKX", "arrcity": "SHA"}, "北京大兴机场码 PKX"),
    ("searchFlightsByDepArr", {"date": DATE, "depcity": "BJS", "arrcity": "SHA"}, "北京城市码 BJS"),
    ("searchFlightsByDepArr", {"date": DATE, "depcity": "YNZ", "arrcity": "SHA"}, "盐城机场码 YNZ"),
    ("searchFlightsByDepArr", {"date": DATE, "depcity": "YKH", "arrcity": "SHA"}, "盐城城市码 YKH"),
    ("searchFlightsByDepArr", {"date": DATE, "depcity": "HNY", "arrcity": "SHA"}, "衡阳机场码 HNY"),
    ("searchFlightsByProf", {"date": DATE}, "placeholder"),
]


def count_records(data) -> int:
    if isinstance(data, list):
        return len([x for x in data if isinstance(x, dict)])
    if isinstance(data, dict):
        inner = data.get("data")
        if isinstance(inner, list):
            return len(inner)
        if isinstance(inner, dict):
            inner2 = inner.get("data")
            if isinstance(inner2, list):
                return len(inner2)
    return 0


def main() -> None:
    for remote, args, label in CASES:
        if remote == "searchFlightsByProf":
            continue
        res = vf.call_remote_tool(remote, args)
        data = res.get("data")
        payload = data.get("data") if isinstance(data, dict) else None
        err_code = None
        err_msg = ""
        if isinstance(payload, dict):
            err_code = payload.get("error_code")
            err_msg = str(payload.get("error") or "")[:90]
        n = count_records(data)
        print(
            f"{label:<28} ok={res.get('ok')!s:<6} "
            f"err_code={err_code!s:<5} n={n:<4} {err_msg}"
        )


if __name__ == "__main__":
    main()
