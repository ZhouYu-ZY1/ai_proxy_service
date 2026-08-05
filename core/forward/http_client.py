import asyncio
import json
import logging
import time
from typing import TYPE_CHECKING
from urllib.parse import urljoin

import httpx
from fastapi import Request

if TYPE_CHECKING:
    from fastapi.responses import StreamingResponse

from core.config import (
    MAX_CONCURRENT_IMAGE_REQUESTS,
    STREAM_IDLE_TIMEOUT_SECONDS,
    UPSTREAM_CONNECT_TIMEOUT,
    UPSTREAM_MAX_CONNECTIONS,
    UPSTREAM_MAX_KEEPALIVE_CONNECTIONS,
    UPSTREAM_POOL_TIMEOUT,
)
from core.token_counter import count_output_tokens
from core.usage_stats import record_usage
from core.forward.proxy_manager import ProxyRoute, wrap_via_url_proxy

logger = logging.getLogger("ai_proxy_service")

BROWSER_USER_AGENT = (
    "Mozilla/5.0 (Windows NT10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/125.0.0.0 Safari/537.36"
)
RETRY_ATTEMPTS = 3


class StreamIdleTimeout(Exception):
    """No upstream stream data arrived before the idle deadline."""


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
) -> dict:
    headers = dict(request.headers)
    headers_to_remove = ["host", "connection", "content-length", "transfer-encoding"]
    for key in headers_to_remove:
        headers.pop(key, None)
    auth_headers_to_remove = ["authorization", "x-api-key"]
    for key in auth_headers_to_remove:
        headers.pop(key, None)
    if api_key:
        headers["authorization"] = f"Bearer {api_key}"
        headers["x-api-key"] = api_key
    return _apply_url_proxy_auth(headers, route)


def _json_bytes(data: dict) -> bytes:
    return json.dumps(data, ensure_ascii=False).encode("utf-8")


async def _next_stream_chunk(stream_iter):
    """Read one upstream chunk, failing when no upstream data arrives in time."""
    try:
        return await asyncio.wait_for(stream_iter.__anext__(), timeout=STREAM_IDLE_TIMEOUT_SECONDS)
    except StopAsyncIteration:
        return None
    except asyncio.TimeoutError as exc:
        raise StreamIdleTimeout from exc


def _stream_end_marker(api_type: str) -> bytes:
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


def _extract_sse_text(line: str) -> str:
    """从 SSE data: 行中提取可计入输出 token 的文本。"""
    line = line.strip()
    if not line.startswith("data:"):
        return ""
    data_text = line.removeprefix("data:").strip()
    if not data_text or data_text == "[DONE]":
        return ""
    try:
        data = json.loads(data_text)
    except json.JSONDecodeError:
        return ""

    parts = []
    for choice in data.get("choices") or []:
        delta = choice.get("delta") or {}
        content = delta.get("content")
        if content:
            parts.append(str(content))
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

    if data.get("type") == "content_block_delta":
        delta = data.get("delta") or {}
        text = delta.get("text")
        if text:
            parts.append(str(text))
        partial_json = delta.get("partial_json")
        if partial_json:
            parts.append(str(partial_json))

    # OpenAI Responses API streams text as response.output_text.delta events.
    if data.get("type") == "response.output_text.delta":
        delta = data.get("delta")
        if delta:
            parts.append(str(delta))

    return "".join(parts)


def _extract_sse_visible_text(line: str) -> str:
    """Return only generated user-visible text, excluding SSE metadata and tool calls."""
    line = line.strip()
    if not line.startswith("data:"):
        return ""
    data_text = line.removeprefix("data:").strip()
    if not data_text or data_text == "[DONE]":
        return ""
    try:
        data = json.loads(data_text)
    except json.JSONDecodeError:
        return ""

    parts = []
    for choice in data.get("choices") or []:
        delta = choice.get("delta") or {}
        content = delta.get("content")
        if isinstance(content, str) and content:
            parts.append(content)
        elif isinstance(content, list):
            parts.extend(str(item.get("text") or "") for item in content if isinstance(item, dict) and item.get("text"))
        # Tool calls are a meaningful first streamed output even before textual content arrives.
        if delta.get("tool_calls"):
            parts.append("[tool_call]")
    if data.get("type") == "content_block_delta":
        text = (data.get("delta") or {}).get("text")
        if text:
            parts.append(str(text))
    if data.get("type") == "response.output_text.delta" and data.get("delta"):
        parts.append(str(data["delta"]))
    return "".join(parts)


def stream_generator(
    upstream_cm: httpx.AsyncClient.stream,
    response: httpx.Response,
    upstream_status: int,
    *,
    request: Request,
    api_type: str = "openai",
    input_tokens: int = 0,
) -> "StreamingResponse":
    """Create a StreamingResponse that proxies SSE chunks and records usage."""
    from fastapi.responses import StreamingResponse

    async def _generate():
        chunk_count = 0
        output_text = ""
        text_buffer = ""
        received_upstream_data = False
        last_logged_token_count = -1

        def consume(chunk: bytes) -> None:
            nonlocal text_buffer, output_text, last_logged_token_count
            text_buffer += chunk.decode("utf-8", errors="ignore")
            lines = text_buffer.splitlines(keepends=True)
            if lines and not lines[-1].endswith(("\n", "\r")):
                text_buffer = lines.pop()
            else:
                text_buffer = ""
            for line in lines:
                output_text += _extract_sse_text(line)
                if (
                    getattr(request.state, "audit_first_token_latency_ms", None) is None
                    and _extract_sse_visible_text(line)
                ):
                    request.state.audit_first_token_latency_ms = round(
                        (time.perf_counter() - request.state.audit_started_at) * 1000
                    )
            output_tokens = count_output_tokens(output_text, api_type)
            request.state.audit_token_count = output_tokens
            if output_tokens != last_logged_token_count:
                _log_stream_token_count(request, output_tokens)
                last_logged_token_count = output_tokens

        async def send_chunk(chunk: bytes):
            nonlocal chunk_count, received_upstream_data
            if chunk:
                received_upstream_data = True
                consume(chunk)
                chunk_count += 1
                return chunk
            return None

        try:
            prefetched = getattr(response, "_prefetched_chunks", None) or []
            for chunk in prefetched:
                forwarded = await send_chunk(chunk)
                if forwarded is not None:
                    yield forwarded

            stream_iter = getattr(response, "_stream_iter", None)
            if stream_iter is None:
                stream_iter = response.aiter_bytes()
            while True:
                try:
                    chunk = await _next_stream_chunk(stream_iter)
                except StreamIdleTimeout:
                    if received_upstream_data:
                        logger.warning("流式传输空闲超过%ds，主动结束，已完成%d个分片", STREAM_IDLE_TIMEOUT_SECONDS, chunk_count)
                        yield _stream_end_marker(api_type)
                        break
                    raise
                if chunk is None:
                    break
                forwarded = await send_chunk(chunk)
                if forwarded is not None:
                    yield forwarded

            if text_buffer:
                output_text += _extract_sse_text(text_buffer)
            output_tokens = count_output_tokens(output_text, api_type)
            request.state.audit_token_count = output_tokens
            total_tokens = input_tokens + output_tokens
            await record_usage(total_tokens)
            logger.info("流式传输完成，分片数=%d input=%d output=%d total=%d", chunk_count, input_tokens, output_tokens, total_tokens)
        except asyncio.CancelledError:
            logger.info("流式传输客户端断开，分片数=%d", chunk_count)
            raise
        except StreamIdleTimeout:
            logger.warning("流式传输在未收到上游数据前空闲超过%ds", STREAM_IDLE_TIMEOUT_SECONDS)
            raise
        except httpx.RemoteProtocolError as exc:
            logger.warning("流式传输中断，已完成%d个分片：%s", chunk_count, exc)
        except httpx.ReadError as exc:
            logger.warning("流式传输读取错误，已完成%d个分片：%s", chunk_count, exc)
        except Exception as exc:
            logger.exception("流式传输转发失败，已完成%d个分片：%s", chunk_count, exc)
            raise
        finally:
            await upstream_cm.__aexit__(None, None, None)

    return StreamingResponse(
        _generate(),
        status_code=upstream_status,
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no", "Connection": "keep-alive"},
    )
