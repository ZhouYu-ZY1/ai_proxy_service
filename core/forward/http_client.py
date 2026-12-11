import asyncio
import codecs
import json
import logging
import math
import time
from urllib.parse import urljoin

import anyio
import httpx
from fastapi import Request
from fastapi.responses import StreamingResponse

from core.config import (
    MAX_CONCURRENT_IMAGE_REQUESTS,
    REQUEST_TIMEOUT,
    UPSTREAM_CONNECT_TIMEOUT,
    UPSTREAM_MAX_CONNECTIONS,
    UPSTREAM_MAX_KEEPALIVE_CONNECTIONS,
    UPSTREAM_POOL_TIMEOUT,
)
from core.token_counter import count_output_tokens, extract_usage_token_counts
from core.usage_stats import record_usage
from core.forward.gemini import build_gemini_url, gemini_output_text, has_gemini_output, is_gemini_path, is_gemini_terminal
from core.forward.proxy_manager import ProxyRoute, wrap_via_url_proxy

logger = logging.getLogger("ai_proxy_service")

BROWSER_USER_AGENT = (
    "Mozilla/5.0 (Windows NT10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/125.0.0.0 Safari/537.36"
)
RETRY_ATTEMPTS = 3


class StreamIdleTimeout(Exception):
    """No effective model output arrived before the idle deadline."""


class StreamOutputDeadline:
    """Keep one output deadline across connection, prefetch, and stream consumption."""

    def __init__(self, seconds: float | None = None):
        self.seconds = _stream_idle_seconds(seconds)
        self.expires_at = time.monotonic() + self.seconds
        self.decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        self.buffer = ""
        self.data_lines = []
        self.finished = False

    def remaining(self) -> float:
        return max(0.0, self.expires_at - time.monotonic())

    def consume(self, chunk: bytes) -> None:
        # Inspect raw SSE before tool deduplication can buffer generated arguments.
        self.buffer += self.decoder.decode(chunk, final=False)
        while "\n" in self.buffer:
            line, self.buffer = self.buffer.split("\n", 1)
            line = line.rstrip("\r")
            if line.startswith("data:"):
                self.data_lines.append(line[5:].lstrip(" "))
            elif not line and self.data_lines:
                payload = "\n".join(self.data_lines)
                data = _decode_sse_data("data: " + payload)
                self.data_lines.clear()
                if payload.strip() == "[DONE]" or (data is not None and data.get("type") in {
                    "message_stop", "response.completed",
                }):
                    self.finished = True
                if data is not None and _has_sse_model_output(data):
                    self.expires_at = time.monotonic() + self.seconds


async def _wait_stream_cleanup(task: asyncio.Task) -> None:
    """Finish owned cleanup despite cancellation, then propagate cancellation."""
    cancelled = None
    with anyio.CancelScope(shield=True):
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError as exc:
                if task.cancelled():
                    raise
                cancelled = exc
        task.result()
    if cancelled is not None:
        raise cancelled


class _UpstreamStreamingResponse(StreamingResponse):
    def __init__(self, content, *, close_upstream, **kwargs):
        super().__init__(content, **kwargs)
        self.close_upstream = close_upstream

    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            async def close_response():
                try:
                    # Sending can fail while the generator is suspended at yield.
                    await self.body_iterator.aclose()
                finally:
                    # Also close if sending headers failed before iteration started.
                    await self.close_upstream()

            await _wait_stream_cleanup(asyncio.create_task(close_response()))


http_client: httpx.AsyncClient
_proxy_clients: dict[str, httpx.AsyncClient] = {}
_client_options: dict = {}
image_semaphore = asyncio.Semaphore(MAX_CONCURRENT_IMAGE_REQUESTS)


def _max_attempts_for_status(status_code: int) -> int:
    if status_code >= 400:
        return RETRY_ATTEMPTS
    return 1


def _should_retry_status(status_code: int, attempt: int) -> bool:
    return attempt < _max_attempts_for_status(status_code)


def _should_retry_exception(attempt: int) -> bool:
    return attempt < RETRY_ATTEMPTS


def _retry_delay_seconds(attempt: int) -> float:
    return min(0.5 * attempt, 2.0)


def get_http_client(route: ProxyRoute | None = None) -> httpx.AsyncClient:
    if route is None or route.proxy_url is None:
        return http_client
    client = _proxy_clients.get(route.key)
    if client is None or client.is_closed:
        client = httpx.AsyncClient(proxy=route.proxy_url, **_client_options)
        _proxy_clients[route.key] = client
    return client


def init_http_client(timeout: int):
    global http_client, _client_options
    _client_options = dict(
        timeout=httpx.Timeout(
            timeout,
            connect=UPSTREAM_CONNECT_TIMEOUT,
            pool=UPSTREAM_POOL_TIMEOUT,
        ),
        limits=httpx.Limits(
            max_connections=UPSTREAM_MAX_CONNECTIONS,
            max_keepalive_connections=UPSTREAM_MAX_KEEPALIVE_CONNECTIONS,
        ),
    )
    http_client = httpx.AsyncClient(**_client_options)


async def close_http_client():
    global http_client, _proxy_clients
    await http_client.aclose()
    for client in _proxy_clients.values():
        await client.aclose()
    _proxy_clients = {}


def _mask_key(key: str) -> str:
    if not key or len(key) < 12:
        return "***"
    return key[:6] + "****" + key[-5:]


def _build_target_url(base_url: str, path: str, route: ProxyRoute | None = None) -> str:
    if is_gemini_path(path):
        return build_gemini_url(base_url, path, route)
    target = urljoin(base_url.rstrip("/") + "/", path.lstrip("/"))
    if route is not None and route.is_url_proxy and route.url_gateway:
        return wrap_via_url_proxy(route.url_gateway, target)
    return target


def _apply_url_proxy_auth(headers: dict, route: ProxyRoute | None = None) -> dict:
    """Attach optional gateway auth for URL proxy routes."""
    if route is None or not route.is_url_proxy or not route.url_auth_token:
        return headers
    header_name = (route.url_auth_header or "x-proxy-key").strip() or "x-proxy-key"
    headers[header_name] = route.url_auth_token
    return headers


def _build_forward_headers(
    request: Request,
    api_key: str,
    is_stream: bool = False,
    route: ProxyRoute | None = None,
    api_type: str | None = None,
) -> dict:
    headers = {key.lower(): value for key, value in request.headers.items()}
    headers_to_remove = ["host", "connection", "content-length", "transfer-encoding"]
    for key in headers_to_remove:
        headers.pop(key, None)
    auth_headers_to_remove = ["authorization", "x-api-key", "x-goog-api-key"]
    for key in auth_headers_to_remove:
        headers.pop(key, None)
    scope = getattr(request, "scope", {})
    gemini = api_type == "gemini" or is_gemini_path(scope.get("path", ""))
    if api_key:
        if gemini:
            headers["x-goog-api-key"] = api_key
        else:
            headers["authorization"] = f"Bearer {api_key}"
            headers["x-api-key"] = api_key
    return _apply_url_proxy_auth(headers, route)


def _json_bytes(data: dict) -> bytes:
    return json.dumps(data, ensure_ascii=False).encode("utf-8")


def _tool_use_fingerprint(name, input_value) -> str:
    return json.dumps(
        [name, input_value], ensure_ascii=False, sort_keys=True, separators=(",", ":"),
    )


def deduplicate_anthropic_tool_uses(content: bytes) -> bytes:
    """单次 Anthropic 非流式响应内，相同工具名和参数只保留首个调用。"""
    try:
        body = json.loads(content)
    except (UnicodeDecodeError, json.JSONDecodeError):
        return content
    blocks = body.get("content") if isinstance(body, dict) else None
    if not isinstance(blocks, list):
        return content
    seen = set()
    filtered = []
    for block in blocks:
        if not isinstance(block, dict) or block.get("type") != "tool_use":
            filtered.append(block)
            continue
        fingerprint = _tool_use_fingerprint(block.get("name"), block.get("input"))
        if fingerprint in seen:
            logger.warning("屏蔽重复 Claude 工具调用：%s", block.get("name"))
            continue
        seen.add(fingerprint)
        filtered.append(block)
    if len(filtered) == len(blocks):
        return content
    body["content"] = filtered
    return _json_bytes(body)


class AnthropicToolUseStreamDeduplicator:
    """按完整 content block 过滤重复工具调用，并保持输出 index 连续。"""

    def __init__(self):
        self.buffer = b""
        self.seen = set()
        self.index_map = {}
        self.next_index = 0
        self.tool_blocks = {}

    @staticmethod
    def _decode_frame(frame: bytes):
        event = ""
        data_lines = []
        for line in frame.decode("utf-8", errors="replace").splitlines():
            if line.startswith("event:"):
                event = line.removeprefix("event:").strip()
            elif line.startswith("data:"):
                data_lines.append(line.removeprefix("data:").strip())
        try:
            return event, json.loads("\n".join(data_lines))
        except (json.JSONDecodeError, TypeError):
            return event, None

    @staticmethod
    def _encode_frame(event: str, data: dict) -> bytes:
        prefix = f"event: {event}\n" if event else ""
        return (prefix + "data: " + json.dumps(data, ensure_ascii=False, separators=(",", ":")) + "\n\n").encode("utf-8")

    def _map_and_encode(self, event: str, data: dict, target_index: int) -> bytes:
        rewritten = dict(data)
        rewritten["index"] = target_index
        return self._encode_frame(event, rewritten)

    def _process_frame(self, frame: bytes) -> list[bytes]:
        event, data = self._decode_frame(frame)
        if not isinstance(data, dict):
            return [frame + b"\n\n"]
        source_index = data.get("index")
        if event == "content_block_start" and isinstance(source_index, int):
            block = data.get("content_block") or {}
            target_index = self.next_index
            self.index_map[source_index] = target_index
            if block.get("type") == "tool_use":
                self.tool_blocks[source_index] = {
                    "frames": [(event, data)], "name": block.get("name"),
                    "input": block.get("input") if block.get("input") else "",
                    "target_index": target_index,
                }
                return []
            self.next_index += 1
            return [self._map_and_encode(event, data, target_index)]
        pending = self.tool_blocks.get(source_index)
        if pending is not None:
            pending["frames"].append((event, data))
            delta = data.get("delta") or {}
            if event == "content_block_delta" and delta.get("type") == "input_json_delta":
                pending["input"] = str(pending["input"]) + delta.get("partial_json", "")
            if event != "content_block_stop":
                return []
            self.tool_blocks.pop(source_index, None)
            input_value = pending["input"]
            if isinstance(input_value, str):
                try:
                    input_value = json.loads(input_value or "{}")
                except json.JSONDecodeError:
                    self.next_index += 1
                    return [self._map_and_encode(e, d, pending["target_index"]) for e, d in pending["frames"]]
            fingerprint = _tool_use_fingerprint(pending["name"], input_value)
            if fingerprint in self.seen:
                logger.warning("屏蔽重复 Claude 流式工具调用：%s", pending["name"])
                self.index_map.pop(source_index, None)
                return []
            self.seen.add(fingerprint)
            self.next_index += 1
            return [self._map_and_encode(e, d, pending["target_index"]) for e, d in pending["frames"]]
        if isinstance(source_index, int) and source_index in self.index_map:
            return [self._map_and_encode(event, data, self.index_map[source_index])]
        return [frame + b"\n\n"]

    def feed(self, chunk: bytes, *, final: bool = False) -> list[bytes]:
        self.buffer += chunk.replace(b"\r\n", b"\n")
        output = []
        while b"\n\n" in self.buffer:
            frame, self.buffer = self.buffer.split(b"\n\n", 1)
            output.extend(self._process_frame(frame))
        if final and self.buffer:
            output.append(self.buffer)
            self.buffer = b""
        if final:
            for pending in self.tool_blocks.values():
                output.extend(self._map_and_encode(e, d, pending["target_index"]) for e, d in pending["frames"])
            self.tool_blocks.clear()
        return output


def _with_stream_usage(payload: dict, path: str) -> dict:
    """Request the terminal usage chunk for streamed Chat Completions."""
    if path != "/v1/chat/completions":
        return payload
    stream_options = payload.get("stream_options")
    stream_options = dict(stream_options) if isinstance(stream_options, dict) else {}
    stream_options["include_usage"] = True
    return {**payload, "stream_options": stream_options}


async def _prefetch_stream_until_output(
    response: httpx.Response,
    request: Request,
    api_type: str,
    input_tokens: int = 0,
    idle_timeout: float | None = None,
    deadline: StreamOutputDeadline | None = None,
):
    """暂存流式元数据，直到检测到首个有效模型输出。"""
    chunks = []
    tracker = StreamAuditTracker(request, api_type, input_tokens)
    deadline = deadline or getattr(response, "_stream_deadline", None) or StreamOutputDeadline(idle_timeout)
    response._stream_deadline = deadline
    stream_iter = getattr(response, "_stream_iter", None)
    if stream_iter is None:
        stream_iter = response.aiter_bytes()
    while True:
        chunk = await _next_stream_chunk(stream_iter, deadline=deadline)
        if chunk is None:
            tracker.finish()
            return chunks, stream_iter, tracker.has_output or tracker.has_terminal_response
        if not chunk:
            continue
        chunks.append(chunk)
        tracker.consume(chunk)
        if tracker.has_output or tracker.has_terminal_response:
            return chunks, stream_iter, True


def _stream_idle_seconds(idle_timeout: float | None = None) -> float:
    """Use the slot timeout, falling back to the default message timeout."""
    try:
        seconds = float(REQUEST_TIMEOUT if idle_timeout is None else idle_timeout)
        return seconds if math.isfinite(seconds) and seconds > 0 else REQUEST_TIMEOUT
    except (TypeError, ValueError):
        return REQUEST_TIMEOUT


async def _next_stream_chunk(
    stream_iter, idle_timeout: float | None = None, *, deadline: StreamOutputDeadline | None = None,
):
    """Read within the remaining output deadline without extending it for heartbeats."""
    try:
        if deadline is not None and deadline.finished:
            return None
        seconds = deadline.remaining() if deadline is not None else _stream_idle_seconds(idle_timeout)
        if seconds <= 0:
            raise StreamIdleTimeout
        with anyio.fail_after(seconds):
            chunk = await stream_iter.__anext__()
        if deadline is not None and chunk:
            deadline.consume(chunk)
        return chunk
    except StopAsyncIteration:
        return None
    except asyncio.TimeoutError as exc:
        raise StreamIdleTimeout from exc


def _stream_end_marker(api_type: str) -> bytes:
    if api_type == "gemini":
        return b""
    if api_type == "anthropic":
        return b'event: message_stop\ndata: {"type":"message_stop"}\n\n'
    return b"data: [DONE]\n\n"


def _log_stream_token_count(request: Request, output_tokens: int) -> None:
    if output_tokens <= 10:
        return
    request_id = getattr(request.state, "audit_request_id", "-")
    logger.info(
        "请求 %s · 流式输出 Token：%d",
        request_id,
        output_tokens,
        extra={
            "stream_progress": True,
            "stream_progress_request_id": request_id,
        },
    )


_RESPONSES_OUTPUT_DELTA_TYPES = {
    "response.output_text.delta",
    "response.function_call_arguments.delta",
    "response.custom_tool_call_input.delta",
    "response.reasoning_summary_text.delta",
    "response.reasoning_text.delta",
    "response.refusal.delta",
    "response.audio_transcript.delta",
    "response.code_interpreter_call_code.delta",
    "response.mcp_call_arguments.delta",
}


def _decode_sse_data(line: str) -> dict | None:
    line = line.strip()
    if not line.startswith("data:"):
        return None
    data_text = line.removeprefix("data:").strip()
    if not data_text or data_text == "[DONE]":
        return None
    try:
        data = json.loads(data_text)
    except json.JSONDecodeError:
        return None
    return data if isinstance(data, dict) else None


def _extract_sse_data_text(data: dict) -> str:
    """Extract generated text, reasoning, and tool arguments for local fallback counts."""

    parts = [gemini_output_text(data)]
    for choice in data.get("choices") or []:
        delta = choice.get("delta") or {}
        content = delta.get("content")
        if isinstance(content, str) and content:
            parts.append(content)
        elif isinstance(content, list):
            parts.extend(
                str(item.get("text") or "")
                for item in content
                if isinstance(item, dict) and item.get("text")
            )
        for key in ("reasoning_content", "reasoning", "refusal"):
            value = delta.get(key)
            if isinstance(value, str) and value:
                parts.append(value)
        function_call = delta.get("function_call")
        if isinstance(function_call, dict):
            parts.extend(str(function_call[key]) for key in ("name", "arguments") if function_call.get(key))
        tool_calls = delta.get("tool_calls") or []
        for tool_call in tool_calls:
            if not isinstance(tool_call, dict):
                continue
            function = tool_call.get("function") or {}
            name = function.get("name")
            arguments = function.get("arguments")
            if name:
                parts.append(str(name))
            if arguments:
                parts.append(str(arguments))

    if data.get("type") == "content_block_start":
        block = data.get("content_block") or {}
        if block.get("type") == "tool_use":
            if block.get("name"):
                parts.append(str(block["name"]))
            if block.get("input"):
                parts.append(json.dumps(block["input"], ensure_ascii=False))

    if data.get("type") == "content_block_delta":
        delta = data.get("delta") or {}
        for key in ("text", "partial_json", "thinking"):
            value = delta.get(key)
            if value:
                parts.append(str(value))

    if data.get("type") in _RESPONSES_OUTPUT_DELTA_TYPES:
        delta = data.get("delta")
        if delta:
            parts.append(str(delta))

    return "".join(parts)


def _extract_sse_text(line: str) -> str:
    data = _decode_sse_data(line)
    if data is None:
        return ""
    return _extract_sse_data_text(data)


def _has_sse_model_output(data: dict) -> bool:
    """Return whether this event carries generated output rather than lifecycle metadata."""
    if has_gemini_output(data):
        return True
    for choice in data.get("choices") or []:
        delta = choice.get("delta") or {}
        if any(isinstance(delta.get(key), str) and delta[key] for key in ("reasoning_content", "reasoning", "refusal")):
            return True
        function_call = delta.get("function_call")
        if isinstance(function_call, dict) and (function_call.get("name") or function_call.get("arguments")):
            return True
        content = delta.get("content")
        if isinstance(content, str) and content:
            return True
        elif isinstance(content, list):
            if any(isinstance(item, dict) and item.get("text") for item in content):
                return True
        if delta.get("tool_calls"):
            for tool_call in delta["tool_calls"]:
                function = tool_call.get("function") if isinstance(tool_call, dict) else None
                if isinstance(function, dict) and (function.get("name") or function.get("arguments")):
                    return True
    if data.get("type") == "content_block_start":
        block = data.get("content_block") or {}
        if block.get("type") == "tool_use" and block.get("name"):
            return True
    if data.get("type") == "content_block_delta":
        delta = data.get("delta") or {}
        if any(delta.get(key) for key in ("text", "partial_json", "thinking")):
            return True
    return data.get("type") in _RESPONSES_OUTPUT_DELTA_TYPES and bool(data.get("delta"))


def _set_audit_token_counts(
    request: Request, input_tokens: int, output_tokens: int, total_tokens: int | None = None,
) -> None:
    input_count = max(int(input_tokens or 0), 0)
    output_count = max(int(output_tokens or 0), 0)
    request.state.audit_input_tokens = input_count
    request.state.audit_output_tokens = output_count
    request.state.audit_total_tokens = (
        max(int(total_tokens), 0) if total_tokens is not None else input_count + output_count
    )
    # Keep the legacy field populated for existing callers and tests.
    request.state.audit_token_count = output_count


class StreamAuditTracker:
    """Track first visible output and local token counts across SSE chunks."""

    def __init__(self, request: Request, api_type: str, input_tokens: int = 0):
        self.request = request
        self.api_type = api_type
        self.input_tokens = input_tokens
        self.output_text = ""
        self.text_buffer = ""
        self.data_lines = []
        self.decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        self.usage_input_tokens = None
        self.usage_output_tokens = None
        self.usage_total_tokens = None
        self.has_output = False
        self.has_terminal_response = False
        request.state.audit_upstream_stream = True
        _set_audit_token_counts(request, input_tokens, 0)

    def _consume_line(self, line: str) -> None:
        data = _decode_sse_data(line)
        if data is None:
            return
        if self.api_type == "gemini" and is_gemini_terminal(data):
            self.has_terminal_response = True
        self.output_text += _extract_sse_data_text(data)
        if _has_sse_model_output(data):
            self.has_output = True
        if (
            getattr(self.request.state, "audit_first_token_latency_ms", None) is None
            and self.has_output
        ):
            self.request.state.audit_first_token_latency_ms = round(
                (time.perf_counter() - self.request.state.audit_started_at) * 1000
            )
        usage_input, usage_output, total_tokens = extract_usage_token_counts(data)
        if usage_input is not None:
            # Anthropic 在 message_start 给出完整入参（含缓存命中），message_delta 可能只回传
            # 未命中缓存的 input_tokens，直接覆盖会把入参统计打回个位数，故取最大值。
            self.usage_input_tokens = max(usage_input, self.usage_input_tokens or 0)
        if total_tokens is not None:
            self.usage_total_tokens = max(total_tokens, self.usage_total_tokens or 0)
        # 开始事件可能携带非零占位用量；实际产出前不采纳，避免空输出重试显示虚假计数。
        if usage_output is not None and (self.has_output or self.api_type == "gemini") and data.get("type") != "message_start":
            self.usage_output_tokens = usage_output

    def _consume_event_line(self, line: str) -> None:
        if self.api_type != "gemini":
            self._consume_line(line)
            return
        line = line.rstrip("\r\n")
        if line.startswith("data:"):
            self.data_lines.append(line[5:].lstrip(" "))
        elif not line and self.data_lines:
            self._consume_line("data: " + "\n".join(self.data_lines))
            self.data_lines.clear()

    def consume(self, chunk: bytes) -> int:
        self.text_buffer += self.decoder.decode(chunk, final=False)
        while "\n" in self.text_buffer:
            line, self.text_buffer = self.text_buffer.split("\n", 1)
            self._consume_event_line(line)
        return self._update_counts()

    def finish(self) -> int:
        self.text_buffer += self.decoder.decode(b"", final=True)
        if self.text_buffer:
            self._consume_event_line(self.text_buffer)
            self.text_buffer = ""
        self._consume_event_line("")
        return self._update_counts()

    def _update_counts(self) -> int:
        input_tokens = self.usage_input_tokens if self.usage_input_tokens is not None else self.input_tokens
        if self.api_type == "gemini" and self.usage_output_tokens is not None:
            output_tokens = self.usage_output_tokens
        elif not self.has_output:
            output_tokens = 0
        elif self.usage_output_tokens is not None and self.usage_output_tokens > 0:
            output_tokens = self.usage_output_tokens
        else:
            # 实际产出后用本地估算更新进度，直到上游返回有效用量。
            output_tokens = count_output_tokens(self.output_text, self.api_type)
        _set_audit_token_counts(self.request, input_tokens, output_tokens, self.usage_total_tokens if self.api_type == "gemini" else None)
        return output_tokens


def stream_generator(
    upstream_cm: httpx.AsyncClient.stream,
    response: httpx.Response,
    upstream_status: int,
    *,
    request: Request,
    api_type: str = "openai",
    input_tokens: int = 0,
    idle_timeout: float | None = None,
) -> StreamingResponse:
    """Create a StreamingResponse that proxies SSE chunks and records usage."""
    deadline = getattr(response, "_stream_deadline", None)
    if deadline is None:
        deadline = StreamOutputDeadline(idle_timeout)
        response._stream_deadline = deadline
        for chunk in getattr(response, "_prefetched_chunks", None) or []:
            deadline.consume(chunk)
    idle_seconds = deadline.seconds
    close_task = None

    async def close_upstream():
        nonlocal close_task
        # The iterator and ASGI response share a single upstream close operation.
        if close_task is None:
            close_task = asyncio.create_task(upstream_cm.__aexit__(None, None, None))
        await _wait_stream_cleanup(close_task)

    async def _generate():
        chunk_count = 0
        last_logged_token_count = -1
        audit_tracker = StreamAuditTracker(request, api_type, input_tokens)
        anthropic_deduplicator = AnthropicToolUseStreamDeduplicator() if api_type == "anthropic" else None

        def consume(chunk: bytes) -> None:
            nonlocal last_logged_token_count
            output_tokens = audit_tracker.consume(chunk)
            if output_tokens != last_logged_token_count:
                _log_stream_token_count(request, output_tokens)
                last_logged_token_count = output_tokens

        async def send_chunk(chunk: bytes):
            nonlocal chunk_count
            forwarded_chunks = anthropic_deduplicator.feed(chunk) if anthropic_deduplicator else [chunk]
            for forwarded in forwarded_chunks:
                if not forwarded:
                    continue
                consume(forwarded)
                chunk_count += 1
                yield forwarded

        try:
            prefetched = getattr(response, "_prefetched_chunks", None) or []
            for chunk in prefetched:
                async for forwarded in send_chunk(chunk):
                    yield forwarded

            stream_iter = getattr(response, "_stream_iter", None)
            if stream_iter is None:
                stream_iter = response.aiter_bytes()
            while True:
                chunk = await _next_stream_chunk(stream_iter, deadline=deadline)
                if chunk is None:
                    break
                async for forwarded in send_chunk(chunk):
                    yield forwarded

            if anthropic_deduplicator:
                for forwarded in anthropic_deduplicator.feed(b"", final=True):
                    consume(forwarded)
                    chunk_count += 1
                    yield forwarded
            output_tokens = audit_tracker.finish()
            actual_input_tokens = request.state.audit_input_tokens
            total_tokens = request.state.audit_total_tokens
            await record_usage(total_tokens)
            logger.info(
                "流式传输完成，分片数=%d input=%d output=%d total=%d",
                chunk_count, actual_input_tokens, output_tokens, total_tokens,
            )
        except asyncio.CancelledError:
            logger.info("流式传输客户端断开，分片数=%d", chunk_count)
            raise
        except (StreamIdleTimeout, httpx.TimeoutException, httpx.RemoteProtocolError, httpx.ReadError) as exc:
            reason = (
                f"Upstream stream timed out after {idle_seconds:g}s without model output"
                if isinstance(exc, (StreamIdleTimeout, httpx.TimeoutException))
                else f"Upstream stream connection interrupted ({type(exc).__name__})"
            )
            request.state.audit_stream_error = reason
            request.state.audit_stream_status = 504 if isinstance(exc, (StreamIdleTimeout, httpx.TimeoutException)) else 502
            logger.warning("请求 %s · %s，已转发%d个分片", getattr(request.state, "audit_request_id", "-"), reason, chunk_count)
            audit_tracker.finish()
            await record_usage(request.state.audit_total_tokens)
            raise
        except Exception as exc:
            logger.exception("流式传输转发失败，已完成%d个分片：%s", chunk_count, exc)
            raise
        finally:
            await close_upstream()

    return _UpstreamStreamingResponse(
        _generate(),
        close_upstream=close_upstream,
        status_code=upstream_status,
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no", "Connection": "keep-alive"},
    )
