"""Variflight (飞常准) aviation MCP client.

Protocol: MCP Streamable HTTP, JSON-RPC 2.0, stateless (no session id needed).
  - initialize  -> handshake, returns protocolVersion
  - tools/list  -> tool catalogue + JSON Schemas
  - tools/call  -> execute one tool; result content[].text holds the payload

Auth: X-API-Key header.
"""

from __future__ import annotations

import json
import logging
import threading
import time
from typing import Any

import httpx

from app.config import get_settings

logger = logging.getLogger(__name__)

MCP_URL = "https://ai.variflight.com/servers/aviation/mcp"
_PROTOCOL_VERSION = "2024-11-05"
_TIMEOUT_SEC = 25.0

_client: httpx.Client | None = None
_client_lock = threading.Lock()

# 运行时可覆盖的 key（测试 / 临时切换用）；常规路径读 Settings(.env)
_API_KEY_OVERRIDE = ""

# 远端工具名 → 本地注册表工具名（保持 snake_case 风格）
REMOTE_TOOL_MAP: dict[str, str] = {
    "searchFlightsByDepArr": "variflight_search_flights_by_dep_arr",
    "searchFlightsByNumber": "variflight_search_flights_by_number",
    "getFlightTransferInfo": "variflight_get_flight_transfer_info",
    "flightHappinessIndex": "variflight_flight_happiness_index",
    "getRealtimeLocationByAnum": "variflight_get_realtime_location_by_anum",
    "getTodayDate": "variflight_get_today_date",
    "getFutureWeatherByAirport": "variflight_get_future_weather_by_airport",
    "searchFlightItineraries": "variflight_search_flight_itineraries",
    "getFlightPriceByCities": "variflight_get_flight_price_by_cities",
}


def set_api_key(key: str) -> None:
    """Override the key at runtime (tests / key rotation)."""
    global _API_KEY_OVERRIDE
    _API_KEY_OVERRIDE = (key or "").strip()
    _reset_client()


def _settings_key() -> str:
    """Key from Settings (.env): VARIFLIGHT_API_KEY."""
    try:
        return str(getattr(get_settings(), "variflight_api_key", "") or "").strip()
    except Exception:  # pragma: no cover - settings load failure must not break tools
        return ""


def api_key() -> str:
    return _API_KEY_OVERRIDE or _settings_key()


def mcp_url() -> str:
    try:
        return str(getattr(get_settings(), "variflight_mcp_url", "") or MCP_URL).strip() or MCP_URL
    except Exception:  # pragma: no cover
        return MCP_URL


def configured() -> bool:
    return bool(api_key())


def _shared_client() -> httpx.Client:
    global _client
    with _client_lock:
        key = api_key()
        if _client is None or _client.is_closed or _client.headers.get("X-API-Key") != key:
            if _client is not None and not _client.is_closed:
                try:
                    _client.close()
                except Exception:  # pragma: no cover
                    pass
            _client = httpx.Client(
                timeout=_TIMEOUT_SEC,
                headers={
                    "X-API-Key": key,
                    "Content-Type": "application/json",
                    "Accept": "application/json, text/event-stream",
                },
            )
        return _client


def _reset_client() -> None:
    """Force client rebuild (after key change)."""
    global _client
    with _client_lock:
        if _client is not None and not _client.is_closed:
            try:
                _client.close()
            except Exception:  # pragma: no cover
                pass
        _client = None


class McpHttpError(RuntimeError):
    """远端 MCP 返回 HTTP 错误（带状态码与响应体片段）。"""

    def __init__(self, status_code: int, body: str = ""):
        self.status_code = status_code
        self.body = (body or "").strip()
        super().__init__(f"mcp_http_{status_code}")

    @property
    def balance_exhausted(self) -> bool:
        """403 且响应体提到余额不足 → 账户余额耗尽（不是鉴权失败）。"""
        if self.status_code != 403:
            return False
        low = self.body.lower()
        return any(
            k in low for k in ("insufficient balance", "balance", "余额", "欠费", "quota")
        )


def _rpc(method: str, params: dict[str, Any] | None = None, rid: int = 1) -> dict[str, Any]:
    """One JSON-RPC round-trip. Raises on transport/HTTP errors."""
    payload: dict[str, Any] = {
        "jsonrpc": "2.0",
        "id": rid,
        "method": method,
        "params": params or {},
    }
    client = _shared_client()
    resp = client.post(mcp_url(), json=payload)
    if resp.status_code >= 400:
        raise McpHttpError(resp.status_code, resp.text[:500])
    try:
        return resp.json()
    except ValueError as exc:
        raise RuntimeError(f"mcp_bad_json:{exc}") from exc


def initialize() -> dict[str, Any]:
    """Handshake. Stateless server: no session id to persist."""
    data = _rpc(
        "initialize",
        {
            "protocolVersion": _PROTOCOL_VERSION,
            "capabilities": {},
            "clientInfo": {"name": "agent2.2", "version": "0.2"},
        },
        rid=1,
    )
    result = data.get("result") or {}
    return {
        "ok": True,
        "protocolVersion": result.get("protocolVersion"),
        "serverInfo": result.get("serverInfo") or {},
    }


def list_tools() -> list[dict[str, Any]]:
    """Remote tool catalogue (raw MCP shape)."""
    data = _rpc("tools/list", {}, rid=2)
    if data.get("error"):
        raise RuntimeError(f"mcp_error:{data.get('error')}")
    return list((data.get("result") or {}).get("tools") or [])


def call_remote_tool(name: str, args: dict[str, Any] | None = None) -> dict[str, Any]:
    """Execute a remote MCP tool.

    Returns:
        {"ok": bool, "error": str|None, "text": str|None,
         "data": parsed|None, "raw": dict}
    """
    if not configured():
        return {
            "ok": False,
            "error": "variflight_not_configured",
            "text": None,
            "data": None,
            "raw": {},
        }
    try:
        data = _rpc("tools/call", {"name": name, "arguments": args or {}}, rid=3)
    except McpHttpError as exc:
        # 403 余额不足 → 明确原因码，上层据此写「当天已耗尽」标记并短路
        if exc.balance_exhausted:
            logger.warning("variflight balance exhausted: %s", exc.body[:200])
            return {
                "ok": False,
                "error": "variflight_balance_exhausted",
                "text": None,
                "data": None,
                "raw": {"status_code": exc.status_code},
            }
        logger.warning("variflight mcp http error: %s", exc)
        return {
            "ok": False,
            "error": f"variflight_call_failed:{type(exc).__name__}:{exc}",
            "text": None,
            "data": None,
            "raw": {"status_code": exc.status_code},
        }
    except Exception as exc:  # noqa: BLE001
        logger.warning("variflight mcp call failed: %s", exc)
        return {
            "ok": False,
            "error": f"variflight_call_failed:{type(exc).__name__}:{exc}",
            "text": None,
            "data": None,
            "raw": {},
        }

    if data.get("error"):
        return {
            "ok": False,
            "error": f"variflight_rpc_error:{json.dumps(data.get('error'), ensure_ascii=False)}",
            "text": None,
            "data": None,
            "raw": data,
        }

    result = data.get("result") or {}
    texts = [c.get("text") for c in (result.get("content") or []) if c.get("text")]
    text = texts[0] if texts else None
    parsed: Any = None
    if text:
        parsed = _parse_payload(text)
    is_error = bool(result.get("isError"))
    return {
        "ok": not is_error,
        "error": ("variflight_tool_error" if is_error else None),
        "text": text,
        "data": parsed,
        "raw": result,
    }


def _parse_payload(text: str) -> Any:
    """远端载荷三种形态：JSON 数组/对象、Python repr、纯文本。

    飞常准实际返回的是 **Python dict repr**（单引号、True/False/None），
    不是 JSON —— 必须用 ast.literal_eval 兜底，否则 data 恒为 null。
    """
    stripped = (text or "").strip()
    if not stripped:
        return None
    # 1) 标准 JSON
    if stripped[0] in "{[":
        try:
            return json.loads(stripped)
        except (TypeError, ValueError):
            pass
    # 2) Python repr（单引号 / True / False / None）
    try:
        import ast

        return ast.literal_eval(stripped)
    except (ValueError, SyntaxError, MemoryError, RecursionError):
        pass
    # 3) 形如 "Flight search results: {...}" —— 截取首个 { 或 [
    for opener in ("{", "["):
        idx = stripped.find(opener)
        if idx == -1:
            continue
        tail = stripped[idx:]
        try:
            import ast

            return ast.literal_eval(tail)
        except (ValueError, SyntaxError, MemoryError, RecursionError):
            try:
                return json.loads(tail)
            except (TypeError, ValueError):
                continue
    # 4) 纯文本（如 "Today's date: 2026-12-03"）
    return {"text": stripped}
