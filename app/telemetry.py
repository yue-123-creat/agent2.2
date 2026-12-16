from __future__ import annotations

import json
from pathlib import Path
from typing import Any


class Telemetry:
    """本地 JSONL 遥测日志（按天分文件）。

    ⚠️ 日志文件名按**应用时区**（默认 Asia/Shanghai）切分，而不是 UTC ——
    否则北京时间凌晨的日志会落到前一天的文件里，排查问题时很别扭。
    """

    def __init__(self, data_dir: str):
        self.dir = Path(data_dir) / "logs"
        self.dir.mkdir(parents=True, exist_ok=True)

    def emit(self, event: dict[str, Any]) -> None:
        from app.clock import day_key, now

        n = now()
        path = self.dir / f"{day_key('%Y-%m-%d')}.jsonl"
        event = {"ts": n.isoformat(), **event}
        with path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(event, ensure_ascii=False) + "\n")

    def tail(self, n: int = 50) -> list[dict[str, Any]]:
        from app.clock import day_key

        path = self.dir / f"{day_key('%Y-%m-%d')}.jsonl"
        if not path.exists():
            return []
        lines = path.read_text(encoding="utf-8").splitlines()
        out = []
        for line in lines[-n:]:
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError:
                continue
        return out
