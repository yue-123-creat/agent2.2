"""会话历史读取：严格限定同一 session_id + 同一 user_id。

隔离原则：
- session_id 与 user_id 必须同时匹配，不能只凭 session_id 读取（防跨用户）；
- 任何 user_id 不匹配都视为「无权访问」，返回空历史而不是泄露其他用户的数据；
- 只读取该会话自身的历史，不跨会话。
"""

from __future__ import annotations

from typing import Any

from app.db import Database


class MessageHistory:
    """按 (session_id, user_id) 读取会话历史，底层是 Postgres。"""

    def __init__(self, db: Database) -> None:
        self.db = db

    def _owned_session(self, session_id: str, user_id: str) -> dict[str, Any] | None:
        """返回会话记录，仅当 session_id 存在且属于该 user_id。"""
        if not session_id or not user_id:
            return None
        sess = self.db.get_session(session_id)
        if not sess:
            return None
        if sess.get("user_id") != user_id:
            # 跨用户访问：一律当作不存在
            return None
        return sess

    def read(
        self,
        session_id: str,
        user_id: str,
        *,
        limit: int | None = None,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        """读取该会话的历史消息（按时间正序）。

        limit/offset 作用于消息列表（先切片再返回），便于分页。
        """
        if self._owned_session(session_id, user_id) is None:
            return []
        rows = self.db.list_messages(session_id, user_id)
        start = max(0, int(offset or 0))
        if limit is None:
            return rows[start:]
        return rows[start : start + max(0, int(limit))]

    def read_stm(
        self,
        session_id: str,
        user_id: str,
        *,
        turns: int | None = None,
    ) -> list[dict[str, str]]:
        """读取 STM 中的最近消息（可只取最近 N 轮）。"""
        if self._owned_session(session_id, user_id) is None:
            return []
        state = self.db.get_stm_state(session_id, user_id)
        messages = list(state.get("messages") or [])
        if turns is not None and turns > 0:
            messages = messages[-turns * 2 :]
        return messages
