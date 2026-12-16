"""观测：旧单源路径占比 + verify 触发率 + ⑤契约收口率。

用法：
    cd d:\\Projects\\agent2.2
    $env:PYTHONIOENCODING='utf-8'
    python scripts/observe_p0_paths.py

口径说明：
    分母 = **进入航空分支的请求数**（route=aviation 或含航空意图），
    不是总请求数 —— travel/chat 不走航空分支，用总请求数当分母会让
    占比看起来更低，失去意义。
"""

from __future__ import annotations

import json
import time
import urllib.request
from collections import Counter

BASE = "http://127.0.0.1:8082"

CASES = [
    # T1 官网静态
    "浦东机场值机截止时间",
    "首都机场安检要多久",
    "白云机场贵宾休息室在哪",
    "深圳机场停车怎么收费",
    "昆明机场怎么到市区",
    # T4 周边/营业状态
    "浦东机场附近有什么餐厅",
    "首都机场附近有酒店吗",
    "广州机场附近有便利店吗",
    # 设施
    "浦东机场哪里能充电",
    "首都机场有母婴室吗",
    "深圳机场行李寄存",
    # 实时/推演
    "MU2157 转机来得及吗",
    "CA1501 准点吗",
    # 未入库
    "合肥新桥机场中转怎么吃饭",
    # 软问题
    "第一次坐飞机要注意什么",
]


def chat(msg: str, idx: int) -> dict:
    body = json.dumps({"message": msg, "user_token": "uid:qa"}).encode()
    req = urllib.request.Request(
        f"{BASE}/v1/chat",
        data=body,
        headers={
            "Content-Type": "application/json",
            "Authorization": "Bearer uid:qa",
        },
    )
    with urllib.request.urlopen(req, timeout=120) as r:
        return json.loads(r.read().decode())


def main() -> int:
    rows: list[tuple[str, str, list[str], str]] = []
    print(f"{'问题':<26}{'route':<10}{'ms':>6}  关键 tag")
    print("-" * 104)

    for i, msg in enumerate(CASES):
        try:
            j = chat(msg, i)
        except Exception as e:
            print(f"{msg:<26} ERROR {e}")
            continue
        tags = [str(t) for t in (j.get("abnormal_tags") or [])]
        rows.append((msg, str(j.get("route") or ""), tags, str(j.get("answer") or "")))
        key = [
            t
            for t in tags
            if t.startswith("commit_tier:")
            or t.startswith("aviation_output:")
            or t
            in (
                "legacy_single_source_used",
                "aviation_legacy_deterministic",
                "static_agent_no_evidence_boundary",
                "service_agent_fallback_single_source",
                "static_agent_fallback_single_source",
                "answer_verify_llm",
                "answer_verify_revised",
                "answer_verify_ok",
                "answer_verify_contract_repaired",
                "handoff_travel",
            )
        ]
        print(f"{msg:<26}{str(j.get('route') or ''):<10}{'':>6}  {key}")

    print()
    print("=" * 104)

    # 分母：进入航空分支的请求
    av_rows = [r for r in rows if r[1] == "aviation"]
    total = len(av_rows)
    print(f"总请求数        : {len(rows)}")
    print(f"进入航空分支数  : {total}   ← 观测分母")

    def cnt(flag: str) -> int:
        return sum(1 for r in rows if flag in r[2])

    legacy = cnt("legacy_single_source_used")
    if total:
        print(
            f"旧单源路径      : {legacy}  "
            f"（占航空分支 {legacy / total * 100:.1f}%）"
        )
    print(f"Agent1 边界话术 : {cnt('static_agent_no_evidence_boundary')}")
    print(f"Agent4 单源降级 : {cnt('service_agent_fallback_single_source')}")
    print(f"Agent1 落旧路径 : {cnt('static_agent_fallback_single_source')}")
    print()
    print(f"verify 触发     : {cnt('answer_verify_llm')}")
    print(f"verify 改写     : {cnt('answer_verify_revised')}")
    print(f"verify 契约修复 : {cnt('answer_verify_contract_repaired')}")

    out_tags = Counter()
    for r in rows:
        for t in r[2]:
            if t.startswith("aviation_output:"):
                out_tags[t] += 1
    print()
    print("⑤ 收口器动作：")
    if out_tags:
        for t, c in out_tags.most_common():
            print(f"   {t}: {c}")
    else:
        print("   （无 —— 说明各路径自带标注，收口器无需补）")

    # 内部字段泄漏检查
    print()
    leak_total = 0
    for msg, route, tags, ans in rows:
        bad = [
            w
            for w in ("检索模式", "数据库硬事实", "润色要求", "chunk_id", "【")
            if w in ans
        ]
        if bad:
            leak_total += 1
            print(f"❌ 泄漏 {msg}: {bad}")
    print(f"内部字段泄漏: {leak_total} 例")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
