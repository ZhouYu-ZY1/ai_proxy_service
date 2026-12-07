import asyncio
import logging
import time

import httpx
from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse, Response

from core.config import STREAM_IDLE_TIMEOUT_SECONDS
from core.config_manager import get_active_base_url_and_key, get_request_base_url_and_key
from core.forward.http_client import (
    RETRY_ATTEMPTS,
    _apply_url_proxy_auth,
    _build_forward_headers,
    _build_target_url,
    deduplicate_anthropic_tool_uses,
    _json_bytes,
    _mask_key,
    _max_attempts_for_status,
    _prefetch_stream_until_output,
    _retry_delay_seconds,
    _set_audit_token_counts,
    _should_retry_exception,
    _should_retry_status,
    _with_stream_usage,
    StreamIdleTimeout,
    get_http_client,
    stream_generator,
)
from core.token_counter import resolve_response_token_counts
from core.usage_stats import record_usage
from core.forward.proxy_manager import ProxyRoute

logger = logging.getLogger("ai_proxy_service")


async def forward_normal(request: Request, payload: dict, path: str, *, api_type: str = "openai", input_tokens: int = 0, getter=get_active_base_url_and_key, route: ProxyRoute | None = None):
    request.state.audit_upstream_stream = False
    route = route or getattr(request.state, "proxy_route", None)
    base_url, api_key = get_request_base_url_and_key(request, getter)
    target_url = _build_target_url(base_url, path, route)
    headers = _build_forward_headers(request, api_key, route=route)
    logger.info("转发请求至 %s，密钥 %s", base_url, _mask_key(api_key))
    last_response = None
    for attempt in range(1, RETRY_ATTEMPTS + 1):
        started_at = time.monotonic()
        try:
            response = await get_http_client(route).post(target_url, content=_json_bytes(payload), headers=headers)
        except httpx.PoolTimeout as exc:
            if _should_retry_exception(attempt):
                logger.warning("上游连接池超时，重试 %d/%d：%s", attempt, RETRY_ATTEMPTS, exc)
                await asyncio.sleep(_retry_delay_seconds(attempt))
                continue
            logger.error("上游连接池超时：%s", exc)
            raise HTTPException(status_code=503, detail="Upstream connection pool is busy") from exc
        except httpx.TimeoutException as exc:
            if _should_retry_exception(attempt):
                logger.warning("上游请求超时，重试 %d/%d：%s", attempt, RETRY_ATTEMPTS, exc)
                await asyncio.sleep(_retry_delay_seconds(attempt))
                continue
            logger.error("上游请求超时：%s", exc)
            raise HTTPException(status_code=504, detail=f"Upstream timeout: {exc}") from exc
        except httpx.RequestError as exc:
            if _should_retry_exception(attempt):
                logger.warning("上游请求失败，重试 %d/%d：%s", attempt, RETRY_ATTEMPTS, exc)
                await asyncio.sleep(_retry_delay_seconds(attempt))
                continue
            logger.error("上游请求失败：%s", exc)
            raise HTTPException(status_code=502, detail=f"Upstream request failed: {exc}") from exc
        last_response = response
        if _should_retry_status(response.status_code, attempt):
            logger.warning(
                "上游返回可重试错误 %s，重试 %d/%d 响应体=%s",
                response.status_code,
                attempt,
                _max_attempts_for_status(response.status_code),
                response.text[:1000],
            )
            await asyncio.sleep(_retry_delay_seconds(attempt))
            continue
        elapsed = time.monotonic() - started_at
        if response.status_code < 400 and elapsed > STREAM_IDLE_TIMEOUT_SECONDS and attempt < RETRY_ATTEMPTS:
            logger.warning(
                "上游非流式耗时 %.1fs 超过 %ds，重试 %d/%d",
                elapsed, STREAM_IDLE_TIMEOUT_SECONDS, attempt, RETRY_ATTEMPTS,
            )
            await asyncio.sleep(_retry_delay_seconds(attempt))
            continue
        if response.status_code < 400:
            response_content = response.content
            if api_type == "anthropic":
                response_content = deduplicate_anthropic_tool_uses(response_content)
            actual_input, output_tokens, total_tokens = resolve_response_token_counts(
                response_content.decode("utf-8", errors="replace"), api_type, input_tokens,
            )
            if output_tokens == 0:
                logger.warning("上游非流式响应 output=0，重试 %d/%d", attempt, RETRY_ATTEMPTS)
                if attempt < RETRY_ATTEMPTS:
                    await asyncio.sleep(_retry_delay_seconds(attempt))
                    continue
                raise HTTPException(status_code=502, detail="Upstream response produced no output")
            _set_audit_token_counts(request, actual_input, output_tokens, total_tokens)
        break
    response = last_response
    response_content = response.content
    if response.status_code < 400 and api_type == "anthropic":
        response_content = deduplicate_anthropic_tool_uses(response_content)
    if response.status_code < 400:
        await record_usage(request.state.audit_total_tokens)
    return Response(
        content=response_content,
        status_code=response.status_code,
        media_type=response.headers.get("content-type", "application/json"),
    )


async def forward_form(request: Request, path: str, *, getter=get_active_base_url_and_key, route: ProxyRoute | None = None):
    route = route or getattr(request.state, "proxy_route", None)
    base_url, api_key = get_request_base_url_and_key(request, getter)
    target_url = _build_target_url(base_url, path, route)
    content_type = request.headers.get("content-type", "")
    headers = {"Content-Type": content_type}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    headers = _apply_url_proxy_auth(headers, route)
    logger.info("转发分片请求至 %s，密钥 %s", base_url, _mask_key(api_key))
    try:
        body = await request.body()
        response = await get_http_client(route).post(target_url, content=body, headers=headers)
    except httpx.PoolTimeout as exc:
        logger.error("上游连接池超时：%s", exc)
        raise HTTPException(status_code=503, detail="Upstream connection pool is busy") from exc
    except httpx.TimeoutException as exc:
        logger.error("上游分片请求超时：%s", exc)
        raise HTTPException(status_code=504, detail=f"Upstream timeout: {exc}") from exc
    except httpx.RequestError as exc:
        logger.error("上游分片请求失败：%s", exc)
        raise HTTPException(status_code=502, detail=f"Upstream request failed: {exc}") from exc
    return Response(
        content=response.content,
        status_code=response.status_code,
        media_type=response.headers.get("content-type", "application/json"),
    )


async def forward_stream(request: Request, payload: dict, path: str, *, api_type: str = "openai", input_tokens: int = 0, getter=get_active_base_url_and_key, route: ProxyRoute | None = None):
    request.state.audit_upstream_stream = True
    payload = _with_stream_usage(payload, path)
    route = route or getattr(request.state, "proxy_route", None)
    base_url, api_key = get_request_base_url_and_key(request, getter)
    target_url = _build_target_url(base_url, path, route)
    headers = _build_forward_headers(request, api_key, is_stream=True, route=route)
    logger.info("转发流式请求至 %s，密钥 %s", base_url, _mask_key(api_key))

    last_error_response = None
    for attempt in range(1, RETRY_ATTEMPTS + 1):
        upstream_cm = None
        try:
            upstream_cm = get_http_client(route).stream("POST", target_url, content=_json_bytes(payload), headers=headers)
            response = await upstream_cm.__aenter__()
        except httpx.PoolTimeout as exc:
            if _should_retry_exception(attempt):
                logger.warning("上游流式连接池超时，重试 %d/%d：%s", attempt, RETRY_ATTEMPTS, exc)
                await asyncio.sleep(_retry_delay_seconds(attempt))
                continue
            logger.error("上游连接池超时：%s", exc)
            raise HTTPException(status_code=503, detail="Upstream connection pool is busy") from exc
        except httpx.TimeoutException as exc:
            if _should_retry_exception(attempt):
                logger.warning("上游流式请求超时，重试 %d/%d：%s", attempt, RETRY_ATTEMPTS, exc)
                await asyncio.sleep(_retry_delay_seconds(attempt))
                continue
            logger.error("上游流式请求超时：%s", exc)
            raise HTTPException(status_code=504, detail=f"Upstream timeout: {exc}") from exc
        except httpx.RequestError as exc:
            if _should_retry_exception(attempt):
                logger.warning("上游流式请求失败，重试 %d/%d：%s", attempt, RETRY_ATTEMPTS, exc)
                await asyncio.sleep(_retry_delay_seconds(attempt))
                continue
            logger.error("上游流式请求失败：%s", exc)
            raise HTTPException(status_code=502, detail=f"Upstream request failed: {exc}") from exc

        upstream_status = response.status_code
        upstream_media_type = response.headers.get("content-type", "text/event-stream")
        logger.info("上游流式响应已开始，状态=%s 内容类型=%s", upstream_status, upstream_media_type)

        if upstream_status >= 400:
            try:
                error_body = await response.aread()
            finally:
                await upstream_cm.__aexit__(None, None, None)
            error_text = error_body.decode("utf-8", errors="replace")
            logger.warning("上游流式返回错误 %s 响应体=%s", upstream_status, error_text[:1000])
            last_error_response = JSONResponse(
                status_code=upstream_status,
                content={"error": {"status": upstream_status, "message": error_text}},
                media_type="application/json",
            )
            if _should_retry_status(upstream_status, attempt):
                logger.warning(
                    "上游流式返回可重试错误 %s，重试 %d/%d",
                    upstream_status,
                    attempt,
                    _max_attempts_for_status(upstream_status),
                )
                await asyncio.sleep(_retry_delay_seconds(attempt))
                continue
            return last_error_response

        try:
            prefetched, stream_iter, has_output = await _prefetch_stream_until_output(
                response, request, api_type, input_tokens,
            )
        except asyncio.CancelledError:
            await upstream_cm.__aexit__(None, None, None)
            raise
        except (StreamIdleTimeout, httpx.TimeoutException, httpx.RequestError) as exc:
            await upstream_cm.__aexit__(None, None, None)
            if attempt < RETRY_ATTEMPTS:
                logger.warning("上游流式首个有效输出前失败，重试 %d/%d：%s", attempt, RETRY_ATTEMPTS, exc)
                await asyncio.sleep(_retry_delay_seconds(attempt))
                continue
            raise HTTPException(status_code=504, detail=f"Upstream stream failed before output: {exc}") from exc
        if not has_output:
            await upstream_cm.__aexit__(None, None, None)
            logger.warning("上游流式响应 output=0，重试 %d/%d", attempt, RETRY_ATTEMPTS)
            if attempt < RETRY_ATTEMPTS:
                await asyncio.sleep(_retry_delay_seconds(attempt))
                continue
            raise HTTPException(status_code=502, detail="Upstream stream produced no output")
        response._prefetched_chunks = prefetched
        response._stream_iter = stream_iter
        break

    return stream_generator(upstream_cm, response, upstream_status, request=request, api_type=api_type, input_tokens=input_tokens)
