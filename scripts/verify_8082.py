"""agent2.2 (8089) 回归验证脚本。

每次改代码 → 重建容器 → 跑这个脚本，快速确认没有回归。

用法：
    # 本地直跑（不依赖容器）
    $env:PYTHONPATH="."; python scripts/verify_8082.py

    # 打到 8089 容器
    $env:PYTHONPATH="."; python scripts/verify_8082.py --port 8089

覆盖：
    L0 健康检查 / 连通性
    L1 官网静态知识（T1）
    L2 航班动态（T2）
    L3 中转风险（T3）：缺槽位追问 / 阈值评估 / 措辞边界
    L4 证据契约（EvidenceCard 档位、仲裁）
"""

from __future__ import annotations

import argparse
import json
import sys
import urllib.error
import urllib.request

FAILURES: list[str] = []
PASSES: list[str] = []


def _check(label: str, ok: bool, detail: str = "") -> bool:
    if ok:
        PASSES.append(label)
        print(f"  [PASS] {label}" + (f" — {detail}" if detail else ""))
    else:
        FAILURES.append(f"{label}: {detail}")
        print(f"  [FAIL] {label}" + (f" — {detail}" if detail else ""))
    return ok


def chat(message: str, port: int, timeout: float = 90.0) -> dict:
    url = f"http://127.0.0.1:{port}/v1/chat"
    payload = json.dumps({"message": message, "user_token": "uid:verify"}).encode()
    req = urllib.request.Request(
        url, data=payload, headers={"Content-Type": "application/json"}
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode())


def get_json(path: str, port: int, timeout: float = 30.0) -> dict:
    with urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=timeout) as r:
        return json.loads(r.read().decode())


def post_json(path: str, body: dict, port: int, timeout: float = 60.0) -> dict:
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}{path}",
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode())


# --- L0 健康 ------------------------------------------------------------


def l0_health(port: int) -> None:
    print("\n[L0] 健康检查")
    try:
        h = get_json("/health", port)
        _check("health ok", h.get("ok") is True, str(h))
        _check("postgres_saver 连通", h.get("postgres_saver") is True)
        _check("redis 连通", h.get("redis") is True)
        _check("qwen 已配置", h.get("qwen_configured") is True)
    except Exception as exc:
        _check("health 可达", False, f"{type(exc).__name__}: {str(exc)[:150]}")
        return


# --- L1 官网静态知识（T1）------------------------------------------------


def l1_static_kb(port: int) -> None:
    print("\n[L1] 官网静态知识（T1 官方静态）")
    try:
        r = post_json(
            "/v1/aviation/airport-service",
            {"airport_code": "LJG", "category": "checkin", "query": "值机截止时间"},
            port,
        )
        md = str(r.get("markdown") or "")
        _check("机场服务查询成功", r.get("ok") is True)
        _check("命中值机截止规则", "停止办理乘机手续" in md, md[:80])
        _check("含官网口径", "起飞前" in md)
    except Exception as exc:
        _check("airport-service 可用", False, f"{type(exc).__name__}: {str(exc)[:150]}")


# --- L1.5 Agent 1 静态知识 Agent ----------------------------------------


def l15_static_agent(port: int) -> None:
    print("\n[L1.5] Agent 1 静态知识 Agent（② 任务单 / ③ 取证 / ④ 仲裁 / ⑤ 输出）")
    try:
        import subprocess

        code = (
            "import sys;"
            "sys.path.insert(0,'/app');"
            "from app.aviation.airport_static_agent import run_airport_static;"
            # 缺机场 → 追问，不检索
            "t,d=run_airport_static('值机截止时间');"
            "assert '机场' in t, t;"
            "assert d['ticket']['missing_slots'], d;"
            # 官网静态 → T1 + 出处标注
            "t,d=run_airport_static('值机截止时间',airport_code='PVG',"
            "airport_label='上海浦东国际机场',category='checkin');"
            "assert d['commit_tier']=='T1_static_official', d.get('commit_tier');"
            "assert '以官网新规为准' in t, t[-200:];"
            "assert d['cards'], d;"
            "assert d['cards'][0]['source']['kind'] in ('official','vector'), d['cards'][0];"
            "assert '检索模式' not in t, t[:300];"
            "assert '摘录' not in t, t[:300];"
            # 分类推断
            "from app.aviation.airport_static_agent import build_static_ticket as bt;"
            "assert bt('母婴室在哪',airport_code='PVG').categories==['facility'];"
            "assert bt('附近有什么好吃的',airport_code='PVG').categories==['lounge'];"
            "assert bt('机场附近停车',airport_code='PVG').categories==['transport'];"
            "print('OK')"
        )
        res = subprocess.run(
            ["docker", "exec", "agent22-api", "python", "-c", code],
            capture_output=True,
            text=True,
            timeout=120,
        )
        _check(
            "Agent 1 编排契约正确",
            "OK" in (res.stdout or ""),
            (res.stderr or res.stdout or "")[-250:],
        )
    except Exception as exc:
        _check("Agent 1 可验证", False, f"{type(exc).__name__}: {str(exc)[:150]}")

    # 端到端：T1 答案必须带官网出处，且不出现第三方口径
    try:
        r = chat("浦东机场值机截止时间", port)
        ans = str(r.get("answer") or "")
        _check("E2E 静态答案带官网出处", "以官网新规为准" in ans, ans[-160:])
        _check("E2E 静态答案不含第三方口径", "第三方" not in ans, ans[-160:])
    except Exception as exc:
        _check("E2E 静态答案可用", False, f"{type(exc).__name__}: {str(exc)[:150]}")


def l16_service_agent(port: int) -> None:
    print("\n[L1.6] Agent 4 混合服务 Agent（周边 / 营业状态）")
    try:
        import subprocess

        code = (
            "import sys, asyncio;"
            "sys.path.insert(0,'/app');"
            "from app.aviation.airport_service_agent import run_airport_service;"
            # 周边类：官网 + 第三方双源 → T4
            "t,d=asyncio.run(run_airport_service('附近有什么好吃的',airport_code='SYX',"
            "airport_label='三亚凤凰国际机场'));"
            "assert d['arbitration']['commit_tier']=='T4_mixed', d.get('arbitration');"
            "assert '第三方' in t, t[-200:];"
            # 回归：内部小节标题不得漏进用户正文
            "assert '### 摘录' not in t, t[:300];"
            "assert '检索模式' not in t, t[:300];"
            "assert '数据库硬事实' not in t, t[:300];"
            "assert '机场基础信息' not in t, t[:300];"
            "assert '未精准命中' not in t, t[:300];"
            "print('OK')"
        )
        res = subprocess.run(
            ["docker", "exec", "agent22-api", "python", "-c", code],
            capture_output=True,
            text=True,
            timeout=120,
        )
        _check(
            "Agent 4 编排契约正确",
            "OK" in (res.stdout or ""),
            (res.stderr or res.stdout or "")[-250:],
        )
    except Exception as exc:
        _check("Agent 4 可验证", False, f"{type(exc).__name__}: {str(exc)[:150]}")

    # 端到端：T4 答案必须带第三方口径，且不出现内部标题
    try:
        r = chat("三亚机场附近有什么好吃的", port)
        ans = str(r.get("answer") or "")
        _check("E2E T4 答案带第三方口径", "第三方" in ans, ans[-160:])
        _check("E2E T4 答案不含内部标题", "### 摘录" not in ans, ans[:160])
    except Exception as exc:
        _check("E2E T4 答案可用", False, f"{type(exc).__name__}: {str(exc)[:150]}")


# --- L2 航班动态（T2）----------------------------------------------------


def l2_flight_dynamic(port: int) -> None:
    print("\n[L2] 航班动态（T2 实时动态）")
    try:
        r = chat("MU2157 准点吗", port)
        ans = str(r.get("answer") or "")
        _check("路由到 aviation", r.get("route") == "aviation", str(r.get("route")))
        _check("返回航班号", "MU2157" in ans)
        _check("含数据更新时间", "数据更新时间" in ans, ans[:120])
        _check("不含绝对承诺", "保证" not in ans and "一定能" not in ans)
    except Exception as exc:
        _check("航班动态可用", False, f"{type(exc).__name__}: {str(exc)[:150]}")


# --- L3 中转风险（T3）----------------------------------------------------

_FORBIDDEN = ("能赶上", "来得及", "保证能", "肯定能", "稳稳赶上")


def l3_transfer_risk(port: int) -> None:
    print("\n[L3] 中转风险（T3 计算推演）")

    # 3.1 缺槽位 → 追问，不进执行层
    try:
        r = chat("转机时间够吗", port)
        ans = str(r.get("answer") or "")
        _check("缺槽位→追问航班号", "航班号" in ans, ans[:120])
        _check("缺槽位→不出余量数字", "余量约" not in ans)
    except Exception as exc:
        _check("缺槽位追问可用", False, f"{type(exc).__name__}: {str(exc)[:150]}")

    # 3.2 两段航班号齐全 → 给余量 + 风险判断 + 计算依据
    try:
        r = chat("MU2157 转 MU5136 时间够吗", port)
        ans = str(r.get("answer") or "")
        _check("给出衔接判断", "衔接" in ans, ans[:120])
        _check("含计算依据标注", "计算依据" in ans)
        _check("建议联系航司", "航司" in ans)
        for bad in _FORBIDDEN:
            _check(f"不出现「{bad}」", bad not in ans)
    except Exception as exc:
        _check("中转风险评估可用", False, f"{type(exc).__name__}: {str(exc)[:150]}")

    # 3.3 阈值缺失 → 降级为无法评估，不编造
    try:
        r = chat("MU2157 转 MU5136 时间够吗", port)
        ans = str(r.get("answer") or "")
        # 若判定为 undetermined，必须说明缺什么；不能编分钟数
        if "没法评估" in ans or "无法评估" in ans:
            _check("无法评估时说明缺失项", "官网" in ans or "时间" in ans, ans[:120])
        else:
            _check("给出余量结论时带分钟数", "余量约" in ans, ans[:120])
    except Exception as exc:
        _check("降级分支可用", False, f"{type(exc).__name__}: {str(exc)[:150]}")


# --- L4 证据契约 ---------------------------------------------------------


def l4_evidence(port: int) -> None:
    print("\n[L4] 证据契约（档位 / 仲裁）")
    try:
        # 在容器内跑（若可用）
        import subprocess

        code = (
            "from app.core.evidence import EvidenceCard, SourceRef, arbitration_key;"
            "o=EvidenceCard(ok=True,source=SourceRef(kind='official'),commit_level='committed');"
            "v=EvidenceCard(ok=True,source=SourceRef(kind='vector'),commit_level='committed');"
            "t=EvidenceCard(ok=True,source=SourceRef(kind='realtime'),commit_level='realtime',updated_at='x');"
            "d=EvidenceCard(ok=True,source=SourceRef(kind='official'),commit_level='committed',derived_from=['a']);"
            "m=EvidenceCard(ok=True,source=SourceRef(kind='external'),commit_level='estimated');"
            "assert o.tier=='T1_static_official' and t.tier=='T2_realtime' "
            "and d.tier=='T3_derived' and m.tier=='T4_mixed';"
            "assert arbitration_key(o)>arbitration_key(v);"
            "print('OK')"
        )
        res = subprocess.run(
            ["docker", "exec", "agent22-api", "python", "-c", code],
            capture_output=True,
            text=True,
            timeout=60,
        )
        _check(
            "证据档位与仲裁正确",
            "OK" in (res.stdout or ""),
            (res.stderr or res.stdout or "")[-150:],
        )
    except Exception as exc:
        _check("证据契约可验证", False, f"{type(exc).__name__}: {str(exc)[:150]}")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8089)
    args = ap.parse_args()

    print(f"agent2.2 回归验证 → 127.0.0.1:{args.port}")
    l0_health(args.port)
    l1_static_kb(args.port)
    l15_static_agent(args.port)
    l16_service_agent(args.port)
    l2_flight_dynamic(args.port)
    l3_transfer_risk(args.port)
    l4_evidence(args.port)

    print("\n" + "=" * 60)
    print(f"通过 {len(PASSES)}，失败 {len(FAILURES)}")
    if FAILURES:
        print("\n失败明细：")
        for f in FAILURES:
            print(f"  - {f}")
        return 1
    print("全部通过 ✅")
    return 0


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    sys.exit(main())
