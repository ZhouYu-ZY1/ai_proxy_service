import asyncio
import json
import logging
import time
from dataclasses import dataclass

import httpx
from fastapi import HTTPException, Request
from fastapi.responses import Response

from core.config import BLOCKED_KEYWORDS, REQUEST_TIMEOUT, STREAM_IDLE_TIMEOUT_SECONDS
from core.config_manager import is_message_auto_switch_enabled, is_message_concurrent_enabled
from core.key_rotation import provider_key_rotation
from core.forward.http_client import (
    RETRY_ATTEMPTS,
    _build_forward_headers,
    _build_target_url,
    deduplicate_anthropic_tool_uses,
    _json_bytes,
    _mask_key,
    _prefetch_stream_until_output,
    _retry_delay_seconds,
    _set_audit_token_counts,
    _with_stream_usage,
    _wait_stream_cleanup,
    StreamIdleTimeout,
    get_http_client,
    stream_generator,
)
from core.token_counter import resolve_response_token_counts
from core.usage_stats import record_usage
from core.forward.gemini import has_gemini_output, is_gemini_path, resolve_gemini_path, is_gemini_terminal
from core.forward.proxy_manager import ProxyRoute
from core.forward.stream_collect import collect_stream_as_json

logger = logging.getLogger("ai_proxy_service")


# ---------------------------------------------------------------------------
# Result dataclasses
# ---------------------------------------------------------------------------

@dataclass
class NormalResult:
    response: httpx.Response
    blocked: bool
    slot: int
    provider_id: str
    base_url: str
    model: str


@dataclass
class StreamResult:
    upstream_cm: httpx.AsyncClient.stream | None
    response: httpx.Response | None
    status: int
    slot: int
    provider_id: str
    base_url: str
    model: str


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _stream_error_response(result: StreamResult) -> Response:
    if isinstance(result.response, Response):
        return result.response
    if result.response is not None:
        return Response(content=result.response.content, status_code=result.status,
                        media_type=result.response.headers.get("content-type", "application/json"))
    return Response(status_code=result.status or 502, content=b'{"error":{"message":"Stream open failed"}}', media_type="application/json")


def _contains_blocked_keyword(text: str) -> str | None:
    for kw in BLOCKED_KEYWORDS:
        if kw and kw in text:
            return kw
    return None


def _invalid_body_reason(response: httpx.Response) -> str | None:
    """Return why a 2xx upstream body is unusable, or None when it looks valid.

    上游偶发返回 200 但响应体为空/非 JSON，直接透传会让客户端报
    "empty or malformed response"，这里提前识别以便重试或切换服务商。
    """
    body = response.content
    if not body or not body.strip():
        return "响应体为空"
    content_type = response.headers.get("content-type", "")
    if "json" not in content_type.lower():
        return f"响应类型非 JSON（content-type={content_type or '缺失'}）"
    try:
        parsed = json.loads(body)
    except ValueError as exc:
        return f"响应体不是合法 JSON：{exc}"
    if not isinstance(parsed, dict) or not parsed:
        return "响应体 JSON 为空对象"
    return None


def _log_selected_provider(mode: str, stream: bool, config: dict, payload: dict):
    logger.info(
        "最终返回消息服务商：模式=%s，流式=%s，Slot=%s，服务商=%s，Base URL=%s，模型=%s",
        mode, stream, config.get("slot"), config.get("provider_id"),
        config.get("base_url"), _slot_model(payload, config),
    )


def _slot_timeout(config: dict) -> httpx.Timeout:
    """Return the per-message-slot timeout used for one upstream attempt."""
    return httpx.Timeout(config.get("timeout_seconds", REQUEST_TIMEOUT))


def _transport_api_type(path: str, config: dict, api_type: str | None = None) -> str:
    return "gemini" if api_type == "gemini" or is_gemini_path(config.get("request_path") or path) else (api_type or "openai")


def _slot_path(path: str, config: dict, api_type: str | None = None) -> str:
    selected = config.get("request_path") or path
    if _transport_api_type(path, config, api_type) == "gemini":
        return resolve_gemini_path(selected, config.get("model") or "")
    return selected


def _slot_model(payload: dict, config: dict) -> str:
    return str(config.get("model") or payload.get("model") or "")


# ---------------------------------------------------------------------------
# Single-request retry pipeline
# ---------------------------------------------------------------------------

async def _message_single_normal(
    request: Request, payload: dict, path: str, config: dict, route: ProxyRoute | None = None,
) -> NormalResult:
    route = route or getattr(request.state, "proxy_route", None)
    base_url = config["base_url"]
    api_key = provider_key_rotation.select(
        request, config.get("provider"), config["api_key"], pinned=config.get("key_pinned", False),
    )
    api_type = _transport_api_type(path, config)
    path = _slot_path(path, config)
    target_url = _build_target_url(base_url, path, route)
    headers = _build_forward_headers(request, api_key, route=route, api_type=api_type)
    retry_attempts = config.get("retry_attempts", RETRY_ATTEMPTS)
    timeout = _slot_timeout(config)
    logger.info(
        "消息转发至 %s，密钥 %s slot=%s 重试=%d 超时=%ss",
        base_url, _mask_key(api_key), config.get("slot"), retry_attempts,
        config.get("timeout_seconds", REQUEST_TIMEOUT),
    )

    last_response = None
    for attempt in range(1, retry_attempts + 1):
        started_at = time.monotonic()
        try:
            response = await get_http_client(route).post(
                target_url, content=_json_bytes(payload), headers=headers, timeout=timeout,
            )
        except httpx.PoolTimeout as exc:
            if attempt < retry_attempts:
                logger.warning(
                    "消息 slot %s 连接池超时，重试 %d/%d：%s",
                    config.get("slot"), attempt, retry_attempts, exc,
                )
                await asyncio.sleep(_retry_delay_seconds(attempt))
                continue
            raise HTTPException(status_code=503, detail="Upstream connection pool is busy") from exc
        except httpx.TimeoutException as exc:
            if attempt < retry_attempts:
                logger.warning(
                    "消息 slot %s 超时，重试 %d/%d：%s",
                    config.get("slot"), attempt, retry_attempts, exc,
                )
                await asyncio.sleep(_retry_delay_seconds(attempt))
                continue
            raise HTTPException(status_code=504, detail=f"Upstream timeout: {exc}") from exc
        except httpx.RequestError as exc:
            if attempt < retry_attempts:
                logger.warning(
                    "消息 slot %s 请求失败，重试 %d/%d：%s",
                    config.get("slot"), attempt, retry_attempts, exc,
                )
                await asyncio.sleep(_retry_delay_seconds(attempt))
                continue
            raise HTTPException(status_code=502, detail=f"Upstream request failed: {exc}") from exc

        last_response = response
        max_attempts = retry_attempts if response.status_code >= 400 else 1
        if response.status_code >= 400 and attempt < max_attempts:
            logger.warning(
                "消息 slot %s 错误 %s，重试 %d/%d 响应体=%s",
                config.get("slot"), response.status_code, attempt,
                max_attempts, response.text[:500],
            )
            await asyncio.sleep(_retry_delay_seconds(attempt))
            continue

        if response.status_code < 400:
            elapsed = time.monotonic() - started_at
            if elapsed > STREAM_IDLE_TIMEOUT_SECONDS and attempt < retry_attempts:
                logger.warning(
                    "消息 slot %s 非流式耗时 %.1fs 超过 %ds，重试 %d/%d",
                    config.get("slot"), elapsed, STREAM_IDLE_TIMEOUT_SECONDS,
                    attempt, retry_attempts,
                )
                await asyncio.sleep(_retry_delay_seconds(attempt))
                continue

            invalid_reason = _invalid_body_reason(response)
            if not invalid_reason:
                _, output_tokens, _ = resolve_response_token_counts(
                    response.text, api_type,
                )
                terminal = api_type == "gemini" and is_gemini_terminal(response.json())
                native_output = api_type == "gemini" and has_gemini_output(response.json())
                if output_tokens == 0 and not terminal and not native_output:
                    invalid_reason = "output=0"
            if invalid_reason:
                logger.warning(
                    "消息 slot %s 返回 %s 但%s，重试 %d/%d 响应体=%s",
                    config.get("slot"), response.status_code, invalid_reason,
                    attempt, retry_attempts, response.text[:500],
                )
                if attempt < retry_attempts:
                    await asyncio.sleep(_retry_delay_seconds(attempt))
                    continue
                return NormalResult(
                    response=response, blocked=True,
                    slot=config.get("slot", 0), provider_id=config.get("provider_id", ""),
                    base_url=base_url, model=_slot_model(payload, config),
                )

            blocked = _contains_blocked_keyword(response.text[:2000])
            if blocked:
                logger.warning(
                    "消息 slot %s 响应命中屏蔽词「%s」，重试 %d/%d",
                    config.get("slot"), blocked, attempt, retry_attempts,
                )
                if attempt < retry_attempts:
                    await asyncio.sleep(_retry_delay_seconds(attempt))
                    continue
                return NormalResult(
                    response=response, blocked=True,
                    slot=config.get("slot", 0), provider_id=config.get("provider_id", ""),
                    base_url=base_url, model=_slot_model(payload, config),
                )
        break

    return NormalResult(
        response=last_response, blocked=False,
        slot=config.get("slot", 0), provider_id=config.get("provider_id", ""),
        base_url=base_url, model=_slot_model(payload, config),
    )


async def _message_single_normal_result(request, payload, path, config):
    """Wrapper that catches exceptions into a (None, exc, ...) tuple for strategy use."""
    try:
        result = await _message_single_normal(request, payload, path, config)
        if result.response.status_code < 400 and not result.blocked:
            return result, None
        return None, result.response
    except (HTTPException, Exception) as exc:
        return None, exc


async def _message_single_stream_open(
    request: Request, payload: dict, path: str, config: dict, route: ProxyRoute | None = None,
) -> StreamResult:
    api_type = _transport_api_type(path, config)
    path = _slot_path(path, config)
    payload = _with_stream_usage(payload, path)
    route = route or getattr(request.state, "proxy_route", None)
    base_url = config["base_url"]
    api_key = provider_key_rotation.select(
        request, config.get("provider"), config["api_key"], pinned=config.get("key_pinned", False),
    )
    target_url = _build_target_url(base_url, path, route)
    headers = _build_forward_headers(request, api_key, is_stream=True, route=route, api_type=api_type)
    retry_attempts = config.get("retry_attempts", RETRY_ATTEMPTS)
    timeout = _slot_timeout(config)
    logger.info(
        "消息流式转发至 %s，密钥 %s slot=%s 重试=%d 超时=%ss",
        base_url, _mask_key(api_key), config.get("slot"), retry_attempts,
        config.get("timeout_seconds", REQUEST_TIMEOUT),
    )

    default = StreamResult(None, None, 0, config.get("slot", 0), config.get("provider_id", ""), base_url, _slot_model(payload, config))
    last_error_response = None

    for attempt in range(1, retry_attempts + 1):
        upstream_cm = None
        try:
            upstream_cm = get_http_client(route).stream(
                "POST", target_url, content=_json_bytes(payload), headers=headers, timeout=timeout,
            )
            response = await upstream_cm.__aenter__()
        except httpx.PoolTimeout as exc:
            if attempt < retry_attempts:
                logger.warning(
                    "消息流式 slot %s 连接池超时，重试 %d/%d：%s",
                    config.get("slot"), attempt, retry_attempts, exc,
                )
                await asyncio.sleep(_retry_delay_seconds(attempt))
                continue
            raise HTTPException(status_code=503, detail="Upstream connection pool is busy") from exc
        except httpx.TimeoutException as exc:
            if attempt < retry_attempts:
                logger.warning(
                    "消息流式 slot %s 超时，重试 %d/%d：%s",
                    config.get("slot"), attempt, retry_attempts, exc,
                )
                await asyncio.sleep(_retry_delay_seconds(attempt))
                continue
            raise HTTPException(status_code=504, detail=f"Upstream timeout: {exc}") from exc
        except httpx.RequestError as exc:
            if attempt < retry_attempts:
                logger.warning(
                    "消息流式 slot %s 请求失败，重试 %d/%d：%s",
                    config.get("slot"), attempt, retry_attempts, exc,
                )
                await asyncio.sleep(_retry_delay_seconds(attempt))
                continue
            raise HTTPException(status_code=502, detail=f"Upstream request failed: {exc}") from exc

        upstream_status = response.status_code
        if upstream_status >= 400:
            try:
                error_body = await response.aread()
            finally:
                await upstream_cm.__aexit__(None, None, None)
            error_text = error_body.decode("utf-8", errors="replace")
            logger.warning(
                "消息流式 slot %s 错误 %s 响应体=%s",
                config.get("slot"), upstream_status, error_text[:500],
            )
            last_error_response = Response(
                content=error_body, status_code=upstream_status,
                media_type="application/json",
            )
            max_attempts = retry_attempts if upstream_status >= 400 else 1
            if attempt < max_attempts:
                await asyncio.sleep(_retry_delay_seconds(attempt))
                continue
            return StreamResult(None, last_error_response, upstream_status, config.get("slot", 0), config.get("provider_id", ""), base_url, _slot_model(payload, config))

        try:
            first_chunks, stream_iter, has_output = await _prefetch_stream_until_output(
                response, request, api_type,
            )
        except asyncio.CancelledError:
            await upstream_cm.__aexit__(None, None, None)
            raise
        except StreamIdleTimeout:
            await upstream_cm.__aexit__(None, None, None)
            if attempt < retry_attempts:
                logger.warning(
                    "消息流式 slot %s 在 %d 秒内未产生有效输出，重试 %d/%d",
                    config.get("slot"), STREAM_IDLE_TIMEOUT_SECONDS, attempt, retry_attempts,
                )
                await asyncio.sleep(_retry_delay_seconds(attempt))
                continue
            raise HTTPException(
                status_code=504,
                detail=f"Upstream stream produced no output within {STREAM_IDLE_TIMEOUT_SECONDS} seconds",
            )
        except httpx.TimeoutException as exc:
            await upstream_cm.__aexit__(None, None, None)
            if attempt < retry_attempts:
                logger.warning(
                    "消息流式 slot %s 首段超时，重试 %d/%d：%s",
                    config.get("slot"), attempt, retry_attempts, exc,
                )
                await asyncio.sleep(_retry_delay_seconds(attempt))
                continue
            raise HTTPException(status_code=504, detail=f"Upstream timeout: {exc}") from exc
        except httpx.RequestError as exc:
            await upstream_cm.__aexit__(None, None, None)
            if attempt < retry_attempts:
                logger.warning(
                    "消息流式 slot %s 首段读取失败，重试 %d/%d：%s",
                    config.get("slot"), attempt, retry_attempts, exc,
                )
                await asyncio.sleep(_retry_delay_seconds(attempt))
                continue
            raise HTTPException(status_code=502, detail=f"Upstream request failed: {exc}") from exc

        if not has_output:
            await upstream_cm.__aexit__(None, None, None)
            logger.warning(
                "消息流式 slot %s 响应 output=0，重试 %d/%d",
                config.get("slot"), attempt, retry_attempts,
            )
            if attempt < retry_attempts:
                await asyncio.sleep(_retry_delay_seconds(attempt))
                continue
            raise HTTPException(status_code=502, detail="Upstream stream produced no output")

        first_text = b"".join(first_chunks).decode("utf-8", errors="ignore")

        blocked_kw = _contains_blocked_keyword(first_text)
        if blocked_kw:
            logger.warning(
                "消息流式 slot %s 首段命中屏蔽词「%s」，重试 %d/%d",
                config.get("slot"), blocked_kw, attempt, retry_attempts,
            )
            await upstream_cm.__aexit__(None, None, None)
            if attempt < retry_attempts:
                await asyncio.sleep(_retry_delay_seconds(attempt))
                continue
            last_error_response = Response(
                content='{"error":{"status":503,"message":"响应命中屏蔽词"}}'.encode("utf-8"),
                status_code=503, media_type="application/json",
            )
            return StreamResult(None, last_error_response, 503, config.get("slot", 0), config.get("provider_id", ""), base_url, _slot_model(payload, config))

        response._prefetched_chunks = first_chunks
        response._stream_iter = stream_iter
        return StreamResult(upstream_cm, response, upstream_status, config.get("slot", 0), config.get("provider_id", ""), base_url, _slot_model(payload, config))

    return default


# ---------------------------------------------------------------------------
# Strategy: concurrent race
# ---------------------------------------------------------------------------

async def _strategy_concurrent_normal(request, payloads, path, configs):
    """Race first 2 slots, fallback to slot 3 if auto_switch enabled."""
    race_count = min(2, len(configs))
    tasks = [
        asyncio.create_task(_message_single_normal_result(request, payloads[i], path, configs[i]))
        for i in range(race_count)
    ]
    winner = None
    errors = []
    try:
        for coro in asyncio.as_completed(tasks):
            result, err = await coro
            if result is not None:
                winner = result
                break
            errors.append(err)
    finally:
        for t in tasks:
            if not t.done():
                t.cancel()
        cleanup = asyncio.gather(*tasks, return_exceptions=True)
        try:
            await asyncio.shield(cleanup)
        except asyncio.CancelledError:
            await cleanup
            raise

    auto_switch = is_message_auto_switch_enabled()
    if winner is None and auto_switch and len(configs) > 2:
        logger.warning("消息 Slot1/Slot2 并发均失败，切换到 Slot3 备用")
        try:
            result = await _message_single_normal(request, payloads[2], path, configs[2])
            if result.response.status_code < 400 and not result.blocked:
                winner = result
            else:
                errors.append(result.response)
        except HTTPException as exc:
            errors.append(exc)

    if winner is not None:
        request.state.audit_model = winner.model or "unknown"
        _log_selected_provider(
            "并发备用" if winner.slot == 3 else "并发抢跑", False,
            {"slot": winner.slot, "provider_id": winner.provider_id, "base_url": winner.base_url},
            {"model": winner.model},
        )
        return winner.response
    last = errors[-1] if errors else HTTPException(status_code=502, detail="All message providers failed")
    if isinstance(last, HTTPException):
        raise last
    if hasattr(last, "status_code") and hasattr(last, "content"):
        if last.status_code < 400 and _invalid_body_reason(last):
            raise HTTPException(status_code=502, detail="Upstream returned an empty or malformed 200 response")
        return Response(
            content=last.content, status_code=last.status_code,
            media_type=getattr(last, "headers", {}).get("content-type", "application/json"),
        )
    raise HTTPException(status_code=502, detail=f"All message providers failed: {last}")


async def _strategy_sequential_normal(request, payloads, path, configs):
    """Try each slot in order, switch on failure if auto_switch enabled."""
    auto_switch = is_message_auto_switch_enabled()
    for i, config in enumerate(configs):
        try:
            result = await _message_single_normal(request, payloads[i], path, config)
        except HTTPException:
            if auto_switch and i < len(configs) - 1:
                logger.warning("消息 slot %s 失败，切换至备用", config.get("slot"))
                continue
            raise
        if result.response.status_code < 400 and not result.blocked:
            request.state.audit_model = result.model or "unknown"
            _log_selected_provider("顺序主备", False, config, payloads[i])
            return result.response
        if auto_switch and i < len(configs) - 1:
            logger.warning("消息 slot %s 返回 %s，切换至备用", config.get("slot"), result.response.status_code)
            continue
        if result.response.status_code < 400 and _invalid_body_reason(result.response):
            raise HTTPException(status_code=502, detail="Upstream returned an empty or malformed 200 response")
        return Response(
            content=result.response.content, status_code=result.response.status_code,
            media_type=result.response.headers.get("content-type", "application/json"),
        )
    raise HTTPException(status_code=502, detail="All message providers failed")


# ---------------------------------------------------------------------------
# Strategy: concurrent race (stream)
# ---------------------------------------------------------------------------

async def _strategy_concurrent_stream(request, payloads, path, configs, *, api_type: str = "openai", input_tokens: int = 0):
    race_count = min(2, len(configs))
    tasks = [
        asyncio.create_task(_message_single_stream_open(request, payloads[i], path, configs[i]))
        for i in range(race_count)
    ]
    winner_cm = None
    winner_resp = None
    winner_status = 0
    winner_config = None
    winner_payload = None
    errors = []
    completed = False
    try:
        for coro in asyncio.as_completed(tasks):
            try:
                sr = await coro
            except Exception as exc:
                # A failed slot must not cancel other providers still racing.
                # CancelledError remains outside this handler and reaches cleanup.
                errors.append(exc)
                continue
            if sr.upstream_cm is not None and winner_cm is None:
                winner_cm = sr.upstream_cm
                winner_resp = sr.response
                winner_status = sr.status
                winner_config = {"slot": sr.slot, "provider_id": sr.provider_id, "base_url": sr.base_url}
                winner_payload = {"model": sr.model}
            elif sr.upstream_cm is None:
                errors.append(_stream_error_response(sr))
            if winner_cm is not None:
                break
        completed = True
    finally:
        for t in tasks:
            if not t.done():
                t.cancel()
        closed = set()

        async def close_streams():
            results = await asyncio.gather(*tasks, return_exceptions=True)
            for result in results:
                cm = result.upstream_cm if isinstance(result, StreamResult) else None
                if cm is None or (completed and cm is winner_cm) or id(cm) in closed:
                    continue
                closed.add(id(cm))
                try:
                    await cm.__aexit__(None, None, None)
                except Exception:
                    pass

        cleanup = asyncio.create_task(close_streams())
        try:
            await _wait_stream_cleanup(cleanup)
        except asyncio.CancelledError:
            # A winner still belongs to this strategy until cleanup finishes and it returns.
            completed = False
            # Cleanup may already have skipped the winner before cancellation was delivered.
            if winner_cm is not None and id(winner_cm) not in closed:
                await _wait_stream_cleanup(asyncio.create_task(winner_cm.__aexit__(None, None, None)))
            raise

    auto_switch = is_message_auto_switch_enabled()
    if winner_cm is None and auto_switch and len(configs) > 2:
        logger.warning("消息流式 Slot1/Slot2 并发均失败，切换到 Slot3 备用")
        try:
            sr = await _message_single_stream_open(request, payloads[2], path, configs[2])
        except Exception as exc:
            errors.append(exc)
            sr = None
        if sr is not None and sr.upstream_cm is not None:
            winner_cm = sr.upstream_cm
            winner_resp = sr.response
            winner_status = sr.status
            winner_config = {"slot": sr.slot, "provider_id": sr.provider_id, "base_url": sr.base_url}
            winner_payload = {"model": sr.model}
        elif sr is not None:
            errors.append(_stream_error_response(sr))

    if winner_cm is not None:
        request.state.audit_model = str((winner_payload or {}).get("model") or "unknown")
        _log_selected_provider(
            "并发备用" if winner_config and winner_config.get("slot") == 3 else "并发抢跑",
            True, winner_config, winner_payload,
        )
        return stream_generator(winner_cm, winner_resp, winner_status, request=request, api_type=api_type, input_tokens=input_tokens)

    last = next((error for error in reversed(errors) if isinstance(error, Response)),
                errors[-1] if errors else HTTPException(status_code=502, detail="All message providers failed"))
    if isinstance(last, Response):
        return last
    if isinstance(last, HTTPException):
        raise last
    raise HTTPException(status_code=502, detail=f"All message providers failed: {last}")


# ---------------------------------------------------------------------------
# Strategy: sequential (stream)
# ---------------------------------------------------------------------------

async def _strategy_sequential_stream(request, payloads, path, configs, *, api_type: str = "openai", input_tokens: int = 0):
    auto_switch = is_message_auto_switch_enabled()
    for i, config in enumerate(configs):
        try:
            sr = await _message_single_stream_open(request, payloads[i], path, config)
        except HTTPException:
            if auto_switch and i < len(configs) - 1:
                logger.warning("消息流式 slot %s 失败，切换至备用", config.get("slot"))
                continue
            raise
        if sr.upstream_cm is not None:
            request.state.audit_model = sr.model or "unknown"
            _log_selected_provider("顺序主备", True, config, payloads[i])
            return stream_generator(sr.upstream_cm, sr.response, sr.status, request=request, api_type=api_type, input_tokens=input_tokens)
        if auto_switch and i < len(configs) - 1:
            logger.warning("消息流式 slot %s 返回 %s，切换至备用", config.get("slot"), sr.status)
            continue
        return _stream_error_response(sr)
    raise HTTPException(status_code=502, detail="All message providers failed")


# ---------------------------------------------------------------------------
# Public entry points
# ---------------------------------------------------------------------------

async def _record_normal_usage(request: Request, response, *, api_type: str = "openai", input_tokens: int = 0):
    if "application/json" in response.headers.get("content-type", ""):
        body = getattr(response, "body", None)
        if body is None:
            body = getattr(response, "content", b"")
        if isinstance(body, bytes):
            body = body.decode("utf-8", errors="replace")
        actual_input, output_tokens, total_tokens = resolve_response_token_counts(
            body, api_type, input_tokens,
        )
        _set_audit_token_counts(request, actual_input, output_tokens, total_tokens)
        await record_usage(total_tokens)


async def forward_message_normal(request: Request, payloads: list[dict], path: str, configs: list[dict], *, api_type: str = "openai", input_tokens: int = 0):
    request.state.audit_upstream_stream = False
    api_type = _transport_api_type(path, configs[0] if configs else {}, api_type)
    request.state.audit_model = _slot_model(payloads[0] if payloads else {}, configs[0] if configs else {}) or "unknown"
    concurrent = is_message_concurrent_enabled()
    if len(configs) >= 2:
        configs = configs[:3]
        if concurrent:
            response = await _strategy_concurrent_normal(request, payloads, path, configs)
        else:
            response = await _strategy_sequential_normal(request, payloads, path, configs)
        response_content = getattr(response, "content", None)
        if response_content is None:
            response_content = response.body
        if api_type == "anthropic" and response.status_code < 400:
            response_content = deduplicate_anthropic_tool_uses(response_content)
            response = Response(content=response_content, status_code=response.status_code, media_type=response.headers.get("content-type", "application/json"))
        await _record_normal_usage(request, response, api_type=api_type, input_tokens=input_tokens)
        return Response(
            content=response_content, status_code=response.status_code,
            media_type=response.headers.get("content-type", "application/json"),
        )

    result = await _message_single_normal(request, payloads[0], path, configs[0])
    request.state.audit_model = result.model or "unknown"
    response_content = result.response.content
    if api_type == "anthropic" and result.response.status_code < 400:
        response_content = deduplicate_anthropic_tool_uses(response_content)
        usage_response = Response(content=response_content, status_code=result.response.status_code, media_type=result.response.headers.get("content-type", "application/json"))
    else:
        usage_response = result.response
    await _record_normal_usage(request, usage_response, api_type=api_type, input_tokens=input_tokens)
    return Response(
        content=response_content, status_code=result.response.status_code,
        media_type=result.response.headers.get("content-type", "application/json"),
    )


async def forward_message_stream_as_normal(request: Request, payloads: list[dict], path: str, configs: list[dict], *, api_type: str = "openai", input_tokens: int = 0):
    """Use the established streaming upstream path, then return a merged JSON response."""
    api_type = _transport_api_type(path, configs[0] if configs else {}, api_type)
    request.state.audit_upstream_stream = True
    auto_switch = is_message_auto_switch_enabled()
    configs = configs[:3]
    last_error = None
    for i, config in enumerate(configs):
        try:
            sr = await _message_single_stream_open(request, payloads[i], path, config)
            if sr.upstream_cm is None:
                if sr.response is not None:
                    if auto_switch and i < len(configs) - 1:
                        continue
                    return _stream_error_response(sr)
                last_error = HTTPException(status_code=sr.status or 502, detail="Stream open failed")
            else:
                merged = await collect_stream_as_json(
                    sr.upstream_cm, sr.response, api_type=api_type, path=path,
                    request=request, input_tokens=input_tokens,
                )
                response_content = json.dumps(merged, ensure_ascii=False).encode("utf-8")
                if api_type == "anthropic":
                    response_content = deduplicate_anthropic_tool_uses(response_content)
                response = Response(
                    content=response_content,
                    status_code=sr.status, media_type="application/json",
                )
                request.state.audit_model = sr.model or "unknown"
                await _record_normal_usage(request, response, api_type=api_type, input_tokens=input_tokens)
                _log_selected_provider("流式汇总", False, config, payloads[i])
                return response
        except HTTPException as exc:
            last_error = exc
        except Exception as exc:
            logger.exception("消息流式汇总 slot %s 失败", config.get("slot"))
            last_error = HTTPException(status_code=502, detail=f"Upstream stream aggregation failed: {exc}")

        if auto_switch and i < len(configs) - 1:
            logger.warning("消息流式汇总 slot %s 失败，切换至备用", config.get("slot"))
            continue
        break
    if last_error is not None:
        raise last_error
    raise HTTPException(status_code=502, detail="All message providers failed")


async def forward_message_stream(request: Request, payloads: list[dict], path: str, configs: list[dict], *, api_type: str = "openai", input_tokens: int = 0):
    request.state.audit_upstream_stream = True
    api_type = _transport_api_type(path, configs[0] if configs else {}, api_type)
    request.state.audit_model = _slot_model(payloads[0] if payloads else {}, configs[0] if configs else {}) or "unknown"
    concurrent = is_message_concurrent_enabled()
    if len(configs) >= 2:
        configs = configs[:3]
        if concurrent:
            return await _strategy_concurrent_stream(request, payloads, path, configs, api_type=api_type, input_tokens=input_tokens)
        return await _strategy_sequential_stream(request, payloads, path, configs, api_type=api_type, input_tokens=input_tokens)

    sr = await _message_single_stream_open(request, payloads[0], path, configs[0])
    if sr.upstream_cm is not None:
        request.state.audit_model = sr.model or "unknown"
        return stream_generator(sr.upstream_cm, sr.response, sr.status, request=request, api_type=api_type, input_tokens=input_tokens)
    return _stream_error_response(sr)
