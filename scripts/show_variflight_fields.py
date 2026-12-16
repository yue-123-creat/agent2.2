"""Show parsed payload structure for variflight tools (via local API)."""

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
    with urllib.request.urlopen(req, timeout=120) as resp:
        return json.loads(resp.read().decode("utf-8"))


def show_fields(obj: dict, indent: str = "      ") -> None:
    for k, v in obj.items():
        s = v if isinstance(v, str) else json.dumps(v, ensure_ascii=False)
        try:
            print(f"{indent}{k} = {s[:120]}")
        except UnicodeEncodeError:
            print(f"{indent}{k} = {s[:120]}".encode("ascii", "replace").decode())


def main() -> int:
    cases = json.loads(
        (Path(__file__).resolve().parents[1] / "data" / "variflight_probe_cases.json").read_text(
            encoding="utf-8"
        )
    )["cases"]
    out = post("/v1/aviation/variflight/probe", {"cases": cases})

    for r in out.get("results") or []:
        print("=" * 96)
        print(f"{'OK ' if r.get('ok') else 'ERR'} {r.get('tool')}")
        print(f"  args={json.dumps(r.get('args'), ensure_ascii=False)}")
        print(
            f"  error={r.get('error')}  error_code={r.get('error_code')}"
            f"  remote_error={r.get('remote_error')}"
        )
        d = r.get("data")
        if d is None:
            print("  data=None")
            continue
        if not isinstance(d, dict):
            print(f"  data = {json.dumps(d, ensure_ascii=False)[:600]}")
            continue
        print(f"  data.keys={list(d.keys())}")
        inner = d.get("data")
        # list[list[dict]] → 中转分段
        if isinstance(inner, list) and inner and isinstance(inner[0], list):
            print(f"  data.data = list[{len(inner)}] segments; segment[0] len={len(inner[0])}")
            if inner[0] and isinstance(inner[0][0], dict):
                print("  segment[0][0].keys =")
                show_fields(inner[0][0])
        elif isinstance(inner, list) and inner and isinstance(inner[0], dict):
            print(f"  data.data[0].keys ({len(inner)} items) =")
            show_fields(inner[0])
        elif isinstance(inner, dict):
            print("  data.data.keys =")
            show_fields(inner)
        else:
            print(f"  data.data = {json.dumps(inner, ensure_ascii=False)[:800]}")
    print()
    print("billing:", json.dumps(out.get("billing"), ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
