"""Compact boundary probe report for variflight tools (via local API)."""

from __future__ import annotations

import json
import urllib.request
from pathlib import Path

BASE = "http://127.0.0.1:8082"


def post(path: str, payload: dict) -> dict:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        BASE + path, data=data, headers={"Content-Type": "application/json"}, method="POST"
    )
    with urllib.request.urlopen(req, timeout=180) as resp:
        return json.loads(resp.read().decode("utf-8"))


def summarize(r: dict) -> str:
    """一行摘要：状态 + 远端业务码 + 数据量。"""
    if r.get("ok"):
        d = r.get("data") or {}
        inner = d.get("data") if isinstance(d, dict) else None
        if isinstance(inner, list):
            n = f"list[{len(inner)}]"
            if inner and isinstance(inner[0], list):
                n = f"segments[{len(inner)}]"
        elif isinstance(inner, dict):
            n = "dict"
        elif isinstance(inner, str):
            n = "text"
        else:
            n = "-"
        return f"OK   code={d.get('code') if isinstance(d, dict) else '-'} data={n}"
    code = r.get("error_code")
    return (
        f"ERR  error={r.get('error')} biz_code={code} "
        f"remote_error={r.get('remote_error')} soft={r.get('soft_error')}"
    )


def main() -> int:
    cases = json.loads(
        (Path(__file__).resolve().parents[1] / "data" / "variflight_probe_cases.json").read_text(
            encoding="utf-8"
        )
    )["cases"]
    out = post("/v1/aviation/variflight/probe", {"cases": cases})

    print(f"configured={out.get('configured')}  cases={len(cases)}")
    print("=" * 110)
    for i, r in enumerate(out.get("results") or []):
        args = json.dumps(r.get("args") or {}, ensure_ascii=False)
        try:
            print(f"[{i:02d}] {r.get('tool'):42} {summarize(r)}")
            print(f"     args={args}")
        except UnicodeEncodeError:
            print(f"[{i:02d}] {r.get('tool'):42} {summarize(r)}".encode("ascii", "replace").decode())
            print(f"     args={args}".encode("ascii", "replace").decode())
    print()
    print("billing:", json.dumps(out.get("billing"), ensure_ascii=False))
    print("breaker:", json.dumps(out.get("breaker"), ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
