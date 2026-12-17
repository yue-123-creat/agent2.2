from __future__ import annotations

import asyncio
import inspect
import json
import re
import threading
import time
from collections.abc import Awaitable, Callable
from typing import Any

import httpx

from app.config import Settings


class QwenError(Exception):
    pass


async def with_soft_deadline(awaitable: Awaitable[Any], seconds: float, *, label: str = "") -> Any:
    """墙钟软截止：超过 seconds 即取消并抛 QwenError（走既有降级分支，不硬等 HTTP 超时）。"""
    if seconds <= 0:
        return await awaitable
    try:
        return await asyncio.wait_for(awaitable, timeout=seconds)
    except TimeoutError as exc:
        raise QwenError(f"soft deadline {seconds:g}s exceeded: {label or 'llm'}") from exc


class ProgressGuard:
    """记录最近一次进展（流式 token）的时间，供进度看门狗判断是否卡住。"""

    __slots__ = ("last", "touched")

    def __init__(self) -> None:
        self.last = time.monotonic()
        self.touched = False

    def touch(self) -> None:
        self.last = time.monotonic()
        self.touched = True

    def wrap(self, cb: Callable[[str], Awaitable[None] | None] | None) -> Callable[[str], Awaitable[None] | None]:
        """包一层回调：每次增量先记进展，再转给原回调（原回调可为空/同步/异步）。"""

        def _inner(delta: str) -> Awaitable[None] | None:
            self.touch()
            return cb(delta) if cb is not None else None

        return _inner


async def with_progress_deadline(
    awaitable: Awaitable[Any],
    *,
    first_seconds: float,
    idle_seconds: float,
    guard: ProgressGuard | None = None,
    total_seconds: float = 0,
    label: str = "",
) -> Any:
    """进度看门狗：首 token 前最多等 first_seconds；开始出字后只要持续有进展就不掐，
    连续 idle_seconds 无新 token 才取消并抛 QwenError。

    - 不设 total_seconds（默认 0）时总时长不受此函数限制（仍受外层 branch timeout）。
    - 非流式调用没有进展信号，等价于 first_seconds 的软截止。
    """
    g = guard or ProgressGuard()
    task = asyncio.ensure_future(awaitable)
    started = time.monotonic()
    try:
        while True:
            now = time.monotonic()
            limit = idle_seconds if g.touched else first_seconds
            if total_seconds > 0:
                left = total_seconds - (now - started)
                if left <= 0:
                    raise QwenError(
                        f"soft deadline {total_seconds:g}s exceeded: {label or 'llm'}"
                    )
                limit = min(limit, left) if limit > 0 else left
            if limit <= 0:
                return await task
            wait = limit - (now - g.last)
            if wait <= 0:
                raise QwenError(
                    f"no progress for {limit:g}s: {label or 'llm'}"
                )
            try:
                return await asyncio.wait_for(asyncio.shield(task), timeout=wait)
            except TimeoutError:
                if task.done():
                    return task.result()
                # 超时后回到循环：若期间有新 token（guard.last 前移）则继续等，
                # 否则下一轮 wait<=0 立即抛错。
    finally:
        if not task.done():
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass


class QwenClient:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.model = settings.qwen_chat_model
        self.base_url = settings.qwen_base_url.rstrip("/")
        self.api_key = settings.dashscope_api_key
        # 共享 AsyncClient：复用 keep-alive 连接，省掉每次往返的 TLS 握手。
        # 绑定创建时的事件循环；换循环（测试里 asyncio.run）时重建。
        self._client: httpx.AsyncClient | None = None
        self._client_loop: asyncio.AbstractEventLoop | None = None
        self._client_lock = threading.Lock()

    def _async_client(self) -> httpx.AsyncClient:
        loop = asyncio.get_running_loop()
        with self._client_lock:
            if (
                self._client is None
                or self._client.is_closed
                or self._client_loop is not loop
            ):
                self._client = httpx.AsyncClient(timeout=self._http_timeout())
                self._client_loop = loop
            return self._client

    async def aclose(self) -> None:
        with self._client_lock:
            client, self._client = self._client, None
            self._client_loop = None
        if client is not None and not client.is_closed:
            await client.aclose()

    @property
    def configured(self) -> bool:
        return bool(self.api_key) and self.api_key != "your_dashscope_api_key_here"

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }

    def _http_timeout(self) -> float:
        # 必须略高于 travel 的 30s 软截止，否则底层先 ReadTimeout、看门狗轮不到触发
        return float(getattr(self.settings, "qwen_http_timeout_sec", 35.0) or 35.0)

    async def _post(self, payload: dict[str, Any]) -> dict[str, Any]:
        if not self.configured:
            raise QwenError("DASHSCOPE_API_KEY not configured")
        url = f"{self.base_url}/chat/completions"
        try:
            resp = await self._async_client().post(url, headers=self._headers(), json=payload)
        except httpx.TimeoutException as exc:
            raise QwenError(f"Qwen timeout: {type(exc).__name__}") from exc
        except httpx.HTTPError as exc:
            raise QwenError(f"Qwen transport error: {type(exc).__name__}: {exc}") from exc
        if resp.status_code >= 400:
            raise QwenError(f"Qwen HTTP {resp.status_code}: {resp.text[:300]}")
        return resp.json()

    async def chat(
        self,
        *,
        system: str,
        user: str,
        temperature: float = 0.2,
        max_tokens: int = 512,
        json_mode: bool = False,
        model: str | None = None,
        tools: list[dict[str, Any]] | None = None,
        tools_out: dict[str, Any] | None = None,
    ) -> tuple[str, int, int]:
        """单轮对话。

        `tools`：可选工具 schema（分诊的「空壳工具」也走这里）。
        `tools_out`：若提供，模型返回的 tool_calls 原始列表写入其 "tool_calls" 键；
        本方法**从不执行**工具、也不回灌 tool 消息（capture-only）。
        """
        messages = [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ]
        payload: dict[str, Any] = {
            "model": (model or self.model).strip() or self.model,
            "messages": messages,
            "temperature": temperature,
            "max_tokens": max_tokens,
        }
        if json_mode:
            payload["response_format"] = {"type": "json_object"}
        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = "auto"

        data = await self._post(payload)
        msg = data["choices"][0]["message"]
        content = msg.get("content") or ""
        if tools_out is not None:
            tools_out["tool_calls"] = list(msg.get("tool_calls") or [])
        usage = data.get("usage") or {}
        return (
            content,
            int(usage.get("prompt_tokens") or 0),
            int(usage.get("completion_tokens") or 0),
        )

    async def chat_stream(
        self,
        *,
        system: str,
        user: str,
        temperature: float = 0.45,
        max_tokens: int = 700,
        on_token: Callable[[str], Awaitable[None] | None] | None = None,
        model: str | None = None,
    ) -> tuple[str, int, int]:
        """流式对话；on_token 收到增量文本（灵犀式边生成边出）。"""
        if not self.configured:
            raise QwenError("DASHSCOPE_API_KEY not configured")
        messages = [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ]
        payload: dict[str, Any] = {
            "model": (model or self.model).strip() or self.model,
            "messages": messages,
            "temperature": temperature,
            "max_tokens": max_tokens,
            "stream": True,
            "stream_options": {"include_usage": True},
        }
        url = f"{self.base_url}/chat/completions"
        parts: list[str] = []
        tokens_in = 0
        tokens_out = 0
        try:
            async with self._async_client().stream("POST", url, headers=self._headers(), json=payload) as resp:
                if resp.status_code >= 400:
                    body = (await resp.aread())[:300].decode("utf-8", errors="replace")
                    raise QwenError(f"Qwen HTTP {resp.status_code}: {body}")
                async for line in resp.aiter_lines():
                    if not line:
                        continue
                    if line.startswith(":"):
                        continue
                    if not line.startswith("data:"):
                        continue
                    data_str = line[5:].strip()
                    if data_str == "[DONE]":
                        break
                    try:
                        chunk = json.loads(data_str)
                    except json.JSONDecodeError:
                        continue
                    usage = chunk.get("usage") or {}
                    if usage:
                        tokens_in = int(usage.get("prompt_tokens") or tokens_in or 0)
                        tokens_out = int(usage.get("completion_tokens") or tokens_out or 0)
                    choices = chunk.get("choices") or []
                    if not choices:
                        continue
                    delta = (choices[0].get("delta") or {}).get("content") or ""
                    if not delta:
                        continue
                    parts.append(delta)
                    if on_token is not None:
                        maybe = on_token(delta)
                        if inspect.isawaitable(maybe):
                            await maybe
        except httpx.TimeoutException as exc:
            raise QwenError(f"Qwen stream timeout: {type(exc).__name__}") from exc
        except httpx.HTTPError as exc:
            raise QwenError(f"Qwen stream transport error: {type(exc).__name__}: {exc}") from exc
        text = "".join(parts).strip()
        if not tokens_out and text:
            tokens_out = max(1, len(text) // 2)
        return text, tokens_in, tokens_out

    async def chat_with_tools(
        self,
        *,
        system: str,
        user: str,
        tools: list[dict[str, Any]],
        tool_dispatcher: Callable[[str, dict[str, Any]], dict[str, Any]],
        temperature: float = 0.2,
        max_tokens: int = 800,
        max_rounds: int = 3,
        final_nudge: str | None = None,
    ) -> tuple[str, int, int, list[dict[str, Any]]]:
        """OpenAI-compatible tool loop. Returns content, tokens_in, tokens_out, tool_trace."""
        messages: list[dict[str, Any]] = [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ]
        tokens_in = 0
        tokens_out = 0
        tool_trace: list[dict[str, Any]] = []

        rounds = max(0, int(max_rounds))
        for i in range(rounds):
            payload: dict[str, Any] = {
                "model": self.model,
                "messages": messages,
                "temperature": temperature,
                "max_tokens": max_tokens,
                "tools": tools,
                "tool_choice": "auto",
            }
            data = await self._post(payload)
            usage = data.get("usage") or {}
            tokens_in += int(usage.get("prompt_tokens") or 0)
            tokens_out += int(usage.get("completion_tokens") or 0)

            msg = data["choices"][0]["message"]
            tool_calls = msg.get("tool_calls") or []
            if not tool_calls:
                return (msg.get("content") or "").strip(), tokens_in, tokens_out, tool_trace

            messages.append(
                {
                    "role": "assistant",
                    "content": msg.get("content"),
                    "tool_calls": tool_calls,
                }
            )

            # 同轮多个 tool_call 并行执行（dispatcher 多为同步 I/O）
            prepared: list[tuple[Any, str, dict[str, Any]]] = []
            for call in tool_calls:
                fn = call.get("function") or {}
                name = str(fn.get("name") or "")
                raw_args = fn.get("arguments") or "{}"
                try:
                    args = json.loads(raw_args) if isinstance(raw_args, str) else dict(raw_args)
                except json.JSONDecodeError:
                    args = {}
                if not isinstance(args, dict):
                    args = {}
                prepared.append((call, name, args))

            async def _run_one(name: str, args: dict[str, Any]) -> dict[str, Any]:
                return await asyncio.to_thread(tool_dispatcher, name, args)

            results = await asyncio.gather(
                *[_run_one(name, args) for _, name, args in prepared],
                return_exceptions=True,
            )
            for (call, name, args), result in zip(prepared, results, strict=False):
                if isinstance(result, BaseException):
                    result = {"ok": False, "error": f"tool_error:{type(result).__name__}:{result}"}
                tool_trace.append({"name": name, "args": args, "result": result})
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": call.get("id") or name,
                        "content": json.dumps(result, ensure_ascii=False),
                    }
                )

            # 最后一轮若仍在调工具：再强制生成一轮纯文本，避免空行程
            if i == rounds - 1:
                break

        messages.append(
            {
                "role": "user",
                "content": (final_nudge or "").strip()
                or "工具结果已齐。请不要再调用工具，直接按系统要求输出最终正文。",
            }
        )
        final_payload: dict[str, Any] = {
            "model": self.model,
            "messages": messages,
            "temperature": temperature,
            "max_tokens": max_tokens,
        }
        data = await self._post(final_payload)
        usage = data.get("usage") or {}
        tokens_in += int(usage.get("prompt_tokens") or 0)
        tokens_out += int(usage.get("completion_tokens") or 0)
        content = (data["choices"][0]["message"].get("content") or "").strip()
        return content, tokens_in, tokens_out, tool_trace


def parse_json_object(text: str) -> dict[str, Any]:
    text = text.strip()
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        match = re.search(r"\{[\s\S]*\}", text)
        if not match:
            raise
        return json.loads(match.group(0))
