"""Agent 4 端到端冒烟（容器内跑，有 Qdrant RAG）。

用法：
    docker exec agent22-api python scripts/smoke_airport_service_agent.py
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from app.aviation.airport_service_agent import run_airport_service

sys.stdout.reconfigure(encoding="utf-8")

CASES = [
    ("PVG", "上海浦东国际机场", "浦东机场附近有什么好吃的"),
    ("PVG", "上海浦东国际机场", "浦东机场附近酒店"),
    ("PVG", "上海浦东国际机场", "浦东机场附近停车"),
    ("PVG", "上海浦东国际机场", "浦东机场值机截止时间"),
    ("LJG", "丽江三义国际机场", "丽江机场附近有什么吃的"),
    ("SYX", "三亚凤凰国际机场", "三亚机场附近酒店"),
]


def main() -> None:
    for code, label, q in CASES:
        text, diag = asyncio.run(
            run_airport_service(q, airport_code=code, airport_label=label)
        )
        arb = diag.get("arbitration") or {}
        print("=" * 74)
        print(f"Q: {q}  [{code}]")
        print(f"tier: {arb.get('commit_tier')}  conflicts: {len(arb.get('conflicts') or [])}")
        print(f"flags: {[f for f in (diag.get('flags') or []) if 'official' in f or 'coords' in f or 'external' in f]}")
        print("-" * 74)
        print(text)
        print()


if __name__ == "__main__":
    main()
