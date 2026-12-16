"""端到端冒烟：中转风险 Agent（真实飞常准 + 真实官网库）。

用法：
  python scripts/smoke_transfer_risk.py
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

# 直接运行本脚本时 sys.path[0] 是 scripts/，补上项目根才能 import app.*
_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from app.aviation.task_orchestrator import (
    fetch_official_thresholds,
    run_flight_dynamic,
    run_transfer_risk,
)


def main() -> None:
    print("=== 官网阈值抽取（LJG）===")
    thr, flags = fetch_official_thresholds("LJG", query="中转 登机口关闭")
    print(json.dumps(thr.to_dict(), ensure_ascii=False, indent=2))
    print("flags:", flags)

    print("\n=== 中转风险：只有后段航班号 → 应追问前段 ===")
    text, diag = run_transfer_risk(
        "MU2157 中转时间够吗",
        airport_code="LJG",
        airport_label="丽江",
        outbound_flight_no="MU2157",
        date="2026-12-10",
    )
    print(text)
    print("diag flags:", diag.get("flags"))

    print("\n=== 中转风险：两段航班号齐全（MU2157 → 同日另一班）===")
    text2, diag2 = run_transfer_risk(
        "MU2157 转 MU5136 时间够吗",
        airport_code="LJG",
        airport_label="丽江",
        outbound_flight_no="MU5136",
        inbound_flight_no="MU2157",
        date="2026-12-10",
    )
    print(text2)
    print("diag flags:", diag2.get("flags"))
    print("diag result:", json.dumps(diag2.get("result"), ensure_ascii=False, indent=2))

    print("\n=== 航班动态：MU2157 ===")
    ftext, fdiag = run_flight_dynamic("MU2157 准点吗", date="2026-12-10")
    print(ftext)
    print("diag flags:", fdiag.get("flags"))


if __name__ == "__main__":
    main()
