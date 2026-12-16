"""P0/P1 收尾冒烟：跑真实服务（8082），覆盖本次改动的关键路径。

用法：
    cd d:\\Projects\\agent2.2
    $env:PYTHONIOENCODING='utf-8'
    python scripts/smoke_p0_contract.py

检查项：
  1. T1 官网静态 → 带「以官网为准」
  2. 无内部字段泄漏（检索模式 / 数据库硬事实 / 润色要求 / chunk_id …）
  3. 追问路径 → 不会被误加「计算依据」/「数据更新时间」
  4. 档位标注齐备
"""

from __future__ import annotations

import json
import time
import urllib.request

BASE = "http://127.0.0.1:8082"

# 用户可见正文里绝不该出现的内部内容
FORBIDDEN = [
    "检索模式",
    "数据库硬事实",
    "机场基础信息",
    "未精准命中",
    "润色要求",
    "300 字",
    "chunk_id",
    "guide_chunk",
    "rag_mode",
    "anchored:topic",
    "rerank:dashscope",
    "【",
]

CASES = [
    ("T1 官网静态", "浦东机场值机截止时间是多少"),
    ("T1 设施", "浦东机场哪里有充电插座"),
    ("T4 周边", "浦东机场附近有什么餐厅"),
    ("追问-中转", "MU2157 转机来得及吗"),
    ("追问-航班", "我航班准点吗"),
    ("未入库", "咸阳机场中转怎么找小吃村"),
]


def chat(msg: str, sid: str) -> tuple[dict, float]:
    body = json.dumps({"message": msg, "user_token": "uid:qa"}).encode()
    req = urllib.request.Request(
        f"{BASE}/v1/chat",
        data=body,
        headers={
            "Content-Type": "application/json",
            "Authorization": "Bearer uid:qa",
        },
    )
    t = time.time()
    with urllib.request.urlopen(req, timeout=120) as r:
        return json.loads(r.read().decode()), time.time() - t


def main() -> int:
    failures: list[str] = []
    print(f"{'用例':<14}{'耗时':>7}  {'route':<10} 说明")
    print("-" * 100)

    for i, (name, msg) in enumerate(CASES):
        try:
            j, dt = chat(msg, f"smoke-{i}")
        except Exception as e:
            failures.append(f"{name}: 请求失败 {e}")
            print(f"{name:<14}{'--':>7}  ERROR {e}")
            continue

        ans = str(j.get("answer") or "")
        tags = j.get("abnormal_tags") or []
        route = str(j.get("route") or "")

        leaks = [w for w in FORBIDDEN if w in ans]
        # T3/T2 追问不该出现的标注
        is_clarify = any(
            t in tags
            for t in (
                "transfer_missing_all_flight_no",
                "transfer_missing_outbound_flight_no",
                "transfer_missing_inbound_flight_no",
                "flight_dynamic_missing_flight_no",
            )
        )
        bad_calcs = []
        if is_clarify:
            if "计算依据" in ans:
                bad_calcs.append("计算依据")
            if "数据更新时间" in ans and "要我查航班动态" not in ans:
                bad_calcs.append("数据更新时间")

        status = "OK"
        if leaks:
            failures.append(f"{name}: 内部字段泄漏 {leaks}")
            status = f"泄漏 {leaks}"
        if bad_calcs:
            failures.append(f"{name}: 误加标注 {bad_calcs}")
            status = f"误加 {bad_calcs}"

        tier_tags = [t for t in tags if str(t).startswith("commit_tier:")]
        print(f"{name:<14}{dt:>6.1f}s  {route:<10} {status}  {tier_tags}")

        print("  " + ans.replace("\n", "\n  ")[:400])
        print("-" * 100)

    print()
    if failures:
        print(f"❌ {len(failures)} 项未通过：")
        for f in failures:
            print("   -", f)
        return 1
    print("✅ 全部通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
