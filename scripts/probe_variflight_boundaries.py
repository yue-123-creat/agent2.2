"""Field boundary probe for Variflight MCP tools.

每个参数都试：缺失 / 空 / 格式错 / 越界 / 混用，看服务端如何报错。
需要有效 API Key（VARIFLIGHT_API_KEY）。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

# 直接运行本脚本时 sys.path[0] 是 scripts/，补上项目根才能 import app.*
_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from app.tools import variflight as vf

CASES: list[tuple[str, dict, str]] = [
    # --- getTodayDate: 无参 / 占位参数 ---
    ("getTodayDate", {}, "no args"),
    ("getTodayDate", {"random_string": "x"}, "placeholder provided"),
    # --- searchFlightsByDepArr: required date ---
    ("searchFlightsByDepArr", {}, "missing required date"),
    ("searchFlightsByDepArr", {"date": ""}, "empty date"),
    ("searchFlightsByDepArr", {"date": "not-a-date"}, "malformed date"),
    ("searchFlightsByDepArr", {"date": "2026-13-45"}, "out-of-range date"),
    ("searchFlightsByDepArr", {"date": "2026-12-10"}, "date only, no dep/arr"),
    (
        "searchFlightsByDepArr",
        {"date": "2026-12-10", "depcity": "BJS", "arrcity": "SHA"},
        "city codes",
    ),
    (
        "searchFlightsByDepArr",
        {"date": "2026-12-10", "dep": "PEK", "arr": "SHA"},
        "airport codes",
    ),
    (
        "searchFlightsByDepArr",
        {"date": "2026-12-10", "dep": "PEK", "depcity": "BJS", "arr": "SHA", "arrcity": "SHA"},
        "MIXED city+airport on same side",
    ),
    (
        "searchFlightsByDepArr",
        {"date": "2026-12-10", "depcity": "XX", "arrcity": "SHA"},
        "invalid IATA code",
    ),
    (
        "searchFlightsByDepArr",
        {"date": "2026-12-10", "depcity": "BJS", "arrcity": "SHA", "limit": 2},
        "limit=2",
    ),
    (
        "searchFlightsByDepArr",
        {"date": "2026-12-10", "depcity": "BJS", "arrcity": "SHA", "limit": 0},
        "limit=0 (boundary)",
    ),
    (
        "searchFlightsByDepArr",
        {"date": "2026-12-10", "depcity": "BJS", "arrcity": "SHA", "offset": 0},
        "offset=0 (boundary)",
    ),
    (
        "searchFlightsByDepArr",
        {"date": "2026-12-10", "depcity": "BJS", "arrcity": "SHA", "detail": "summary"},
        "detail=summary",
    ),
    (
        "searchFlightsByDepArr",
        {"date": "2026-12-10", "depcity": "BJS", "arrcity": "SHA", "detail": "bogus"},
        "detail=bogus (enum violation)",
    ),
    (
        "searchFlightsByDepArr",
        {"date": "2026-12-10", "depcity": "BJS", "arrcity": "SHA", "unknown_param": "x"},
        "unknown param",
    ),
    # --- searchFlightsByNumber ---
    ("searchFlightsByNumber", {"date": "2026-12-10"}, "missing fnum"),
    ("searchFlightsByNumber", {"fnum": "MU2157", "date": "2026-12-10"}, "valid"),
    ("searchFlightsByNumber", {"fnum": "2157", "date": "2026-12-10"}, "fnum without airline code"),
    ("searchFlightsByNumber", {"fnum": "", "date": "2026-12-10"}, "empty fnum"),
    # --- getFlightPriceByCities ---
    (
        "getFlightPriceByCities",
        {"dep_city": "BJS", "arr_city": "SHA", "dep_date": "2026-12-10"},
        "valid",
    ),
    ("getFlightPriceByCities", {"dep_city": "BJS", "arr_city": "SHA"}, "missing dep_date"),
    (
        "getFlightPriceByCities",
        {"dep_city": "BJS", "arr_city": "SHA", "dep_date": "2026-12-10", "detail": "full"},
        "extra param not in schema",
    ),
    # --- searchFlightItineraries ---
    (
        "searchFlightItineraries",
        {"depCityCode": "BJS", "arrCityCode": "SHA", "depDate": "2026-12-10"},
        "valid",
    ),
    (
        "searchFlightItineraries",
        {"depCityCode": "BJS", "arrCityCode": "SHA"},
        "missing depDate",
    ),
    # --- getFlightTransferInfo ---
    (
        "getFlightTransferInfo",
        {"depcity": "BJS", "arrcity": "SHA", "depdate": "2026-12-10"},
        "valid",
    ),
    ("getFlightTransferInfo", {"depcity": "BJS", "arrcity": "SHA"}, "missing depdate"),
    # --- flightHappinessIndex ---
    ("flightHappinessIndex", {"fnum": "MU2157", "date": "2026-12-10"}, "valid"),
    ("flightHappinessIndex", {"fnum": "MU2157"}, "missing date"),
    # --- getFutureWeatherByAirport ---
    ("getFutureWeatherByAirport", {"airport": "PEK"}, "valid"),
    ("getFutureWeatherByAirport", {"airport": ""}, "empty airport"),
    ("getFutureWeatherByAirport", {}, "missing airport"),
    # --- getRealtimeLocationByAnum ---
    ("getRealtimeLocationByAnum", {"anum": "B2021"}, "valid"),
    ("getRealtimeLocationByAnum", {"anum": ""}, "empty anum"),
]


def main() -> int:
    print("configured:", vf.configured(), "| url:", vf.mcp_url())
    if not vf.configured():
        print("!! VARIFLIGHT_API_KEY not set — abort")
        return 2

    init = vf.initialize()
    print("initialize:", json.dumps(init, ensure_ascii=False))
    print()

    for i, (name, args, note) in enumerate(CASES):
        res = vf.call_remote_tool(name, args)
        status = "OK " if res.get("ok") else "ERR"
        print(f"[{i:02d}] {status} {name} ({note})")
        print(f"     args={json.dumps(args, ensure_ascii=False)}")
        if not res.get("ok"):
            print(f"     error={res.get('error')}")
        txt = res.get("text")
        if txt:
            print(f"     text={txt[:400]}")
        data = res.get("data")
        if data is not None:
            blob = json.dumps(data, ensure_ascii=False)
            print(f"     data_keys={list(data.keys()) if isinstance(data, dict) else type(data).__name__}")
            print(f"     data={blob[:900]}")
        print()

    return 0


if __name__ == "__main__":
    sys.exit(main())
