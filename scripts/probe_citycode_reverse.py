"""反推飞常准城市码 —— 阶段 4：逐城市验证「主机场码能否当城市码用」。

判据（关键）
------------
对每个城市 C（主机场码 = c）：

  调用 A：depcity=c, arrcity=SHA
      → 有数据  ⇒ c 是**有效城市码**，且看 FlightDepcode 覆盖了 C 的几个机场
                   （多机场全覆盖 ⇒ 城市口径成立）
      → 无数据  ⇒ 需进一步区分「码无效」还是「当天无直飞」

  调用 B（仅 A 失败时才发）：dep=c, arr=SHA（机场码侧，一定合法）
      → B 有数据 ⇒ 该航线当天有直飞 ⇒ A 无数据是**因为 c 不能当城市码**
      → B 也无数据 ⇒ 当天该航线本就无直飞 ⇒ **无法区分**（需换锚点重试）

锚点用 SHA（上海）：已知是有效城市码，且成都→上海 57 条，锚点侧一定有数。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from app.tools import variflight as vf

DATE = "2026-12-10"

# (城市, 主机场码, 该城市全部机场码)
TARGETS = [
    ("赣州", "KOW", ["KOW", "JRJ"]),
    ("遵义", "ZYI", ["ZYI", "WMT"]),
    ("日喀则", "RKZ", ["RKZ", "DDR"]),
    ("海西", "HXD", ["HXD", "HTT"]),
    ("甘孜", "KGT", ["KGT", "GZG"]),
    ("阿里", "APJ", ["APJ", "NGQ"]),
    ("马祖", "LZN", ["LZN", "MFK"]),
]


def _call(args: dict) -> dict:
    print(f"[CALL] {json.dumps(args, ensure_ascii=False)}", flush=True)
    res = vf.call_remote_tool("searchFlightsByDepArr", args)
    data = res.get("data")
    payload = data.get("data") if isinstance(data, dict) else data
    if isinstance(payload, list):
        dep_c = sorted({str(r.get("FlightDepcode")) for r in payload if isinstance(r, dict) and r.get("FlightDepcode")})
        arr_c = sorted({str(r.get("FlightArrcode")) for r in payload if isinstance(r, dict) and r.get("FlightArrcode")})
        return {"count": len(payload), "dep_airports": dep_c, "arr_airports": arr_c}
    code = payload.get("error_code") if isinstance(payload, dict) else None
    return {"count": 0, "biz_error_code": code}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--max-calls", type=int, default=14)
    args = ap.parse_args()

    used = 0
    results = []

    for name, code, all_aps in TARGETS:
        if used >= args.max_calls:
            break
        used += 1
        a = _call({"date": DATE, "depcity": code, "arrcity": "SHA", "detail": "summary"})
        print(f"  -> {json.dumps(a, ensure_ascii=False)}", flush=True)
        if a["count"]:
            covered = a["dep_airports"]
            missing = [x for x in all_aps if x not in covered]
            results.append({
                "name": name, "code": code, "verdict": "VALID",
                "covered": covered, "missing": missing, "count": a["count"],
            })
            continue
        # A 失败 → 调 B 区分
        if used >= args.max_calls:
            results.append({"name": name, "code": code, "verdict": "UNKNOWN", "covered": [], "missing": [], "count": 0})
            break
        used += 1
        b = _call({"date": DATE, "dep": code, "arr": "SHA", "detail": "summary"})
        print(f"  -> {json.dumps(b, ensure_ascii=False)}", flush=True)
        if b["count"]:
            results.append({
                "name": name, "code": code, "verdict": "NOT_CITY_CODE",
                "covered": b["dep_airports"], "missing": all_aps, "count": b["count"],
                "note": f"机场码侧有 {b['count']} 条，城市码侧无 → 该码不被认作城市码",
            })
        else:
            results.append({
                "name": name, "code": code, "verdict": "INCONCLUSIVE",
                "covered": [], "missing": all_aps, "count": 0,
                "note": "两侧都无数据 → 当天该航线无直飞，无法区分",
            })

    print(f"\n[COST] 调用次数={used}，cost_units≈{used * 3}")
    print("\n===== 结果 =====")
    for r in results:
        print(f"  {r['name']:6s} {r['code']}  {r['verdict']:14s} 覆盖={r['covered']} 缺={r['missing']} 条数={r['count']}")
        if r.get("note"):
            print(f"          └ {r['note']}")


if __name__ == "__main__":
    main()
