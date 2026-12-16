"""航空支线包。answer_aviation 懒加载，避免仅测 coverage_gate 时拖入 DB 依赖。"""

from __future__ import annotations

from typing import Any

__all__ = ["answer_aviation"]


def __getattr__(name: str) -> Any:
    if name == "answer_aviation":
        from app.aviation.service import answer_aviation

        return answer_aviation
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
