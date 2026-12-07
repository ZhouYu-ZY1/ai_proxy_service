import asyncio
import logging
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime

import httpx
from fastapi import HTTPException, Request
from fastapi.responses import Response

from core.config import IMAGE_REQUEST_TIMEOUT, UPSTREAM_CONNECT_TIMEOUT, UPSTREAM_POOL_TIMEOUT
from core.config_manager import get_active_base_url_and_key, get_active_image_provider_configs, get_request_base_url_and_key
from core.key_rotation import provider_key_rotation
from core.forward.backup import _backup_image_response
from core.forward.http_client import (
    _build_forward_headers,
    _build_target_url,
    _json_bytes,
    _mask_key,
    get_http_client,
    image_semaphore,
)
from core.forward.multipart import _extract_multipart_field, _multipart_boundary, _multipart_with_overrides

logger = logging.getLogger("ai_proxy_service")

IMAGE_TASK_TTL_SECONDS = 600

_image_task_lock = asyncio.Lock()
_image_tasks: dict[str, "ImageTaskState"] = {}


@dataclass
class ImageTaskState:
    task_id: str
    future: asyncio.Future
    created_at: datetime = field(default_factory=datetime.now)
    actual_model: str | None = None


def _consume_future_exception(future: asyncio.Future):
    if future.cancelled():
        return
    try:
        future.exception()
    except Exception:
        pass


def _prune_image_tasks_locked(now: datetime | None = None):
    now = now or datetime.now()
    expired_ids = []
    for task_id, state in list(_image_tasks.items()):
        age_seconds = (now - state.created_at).total_seconds()
        if age_seconds < IMAGE_TASK_TTL_SECONDS:
            continue
        if not state.future.done():
            state.future.add_done_callback(_consume_future_exception)
            state.future.set_exception(HTTPException(status_code=504, detail="Image task expired"))
        expired_ids.append(task_id)

    for task_id in expired_ids:
        _image_tasks.pop(task_id, None)


async def prune_image_tasks():
    async with _image_task_lock:
        _prune_image_tasks_locked()


async def get_existing_image_task(task_id: str) -> ImageTaskState | None:
    async with _image_task_lock:
        _prune_image_tasks_locked()
        return _image_tasks.get(task_id)


async def get_or_create_image_task(task_id: str) -> tuple[ImageTaskState, bool]:
    async with _image_task_lock:
        _prune_image_tasks_locked()
        existing = _image_tasks.get(task_id)
        if existing:
            return existing, False
        loop = asyncio.get_running_loop()
        state = ImageTaskState(task_id=task_id, future=loop.create_future())
        _image_tasks[task_id] = state
        return state, True


def _complete_image_task(state: ImageTaskState, result):
    if not state.future.done():
        state.future.set_result(result)


def _fail_image_task(state: ImageTaskState, exc: Exception):
    if not state.future.done():
        state.future.add_done_callback(_consume_future_exception)
        state.future.set_exception(exc)


async def _image_task_response(request: Request, state: ImageTaskState) -> Response:
    try:
        status_code, content, media_type = await asyncio.shield(state.future)
    finally:
        if state.actual_model is not None:
            request.state.audit_model = state.actual_model
    return Response(content=content, status_code=status_code, media_type=media_type)


def _ensure_task_id(payload: dict) -> str:
    task_id = str(payload.get("task_id") or "").strip()
    if not task_id:
        task_id = str(uuid.uuid4())
        payload["task_id"] = task_id
    return task_id


def _log_background_image_task_result(task: asyncio.Task):
    if task.cancelled():
        return
    try:
        task.result()
    except Exception as exc:
        logger.warning("后台图像分支失败：%s", exc)


# ---------------------------------------------------------------------------
# Shared dual-config retry helper
# ---------------------------------------------------------------------------

async def _try_dual_configs(
    configs: list[dict],
    post_fn: Callable[[dict], Awaitable[httpx.Response]],
    *,
    error_label: str = "image",
) -> Response:
    """Try up to 2 provider configs. Return first success, raise on all failures."""
    errors: list[Exception] = []
    for config in configs[:2]:
        try:
            response = await post_fn(config)
        except httpx.PoolTimeout as exc:
            logger.error("上游 %s 提供商 %s 连接池超时：%s", error_label, config.get("slot"), exc)
            errors.append(HTTPException(status_code=503, detail="Upstream connection pool is busy"))
            continue
        except httpx.TimeoutException as exc:
            logger.error("上游 %s 提供商 %s 请求超时：%s", error_label, config.get("slot"), exc)
            errors.append(HTTPException(status_code=504, detail=f"Upstream timeout: {exc}"))
            continue
        except httpx.RequestError as exc:
            logger.error("上游 %s 提供商 %s 请求失败：%s", error_label, config.get("slot"), exc)
            errors.append(HTTPException(status_code=502, detail=f"Upstream request failed: {exc}"))
            continue
        except Exception as exc:
            logger.error("上游 %s 提供商 %s 失败：%s", error_label, config.get("slot"), exc)
            errors.append(exc)
            continue
        if response.status_code < 400:
            return Response(
                content=response.content,
                status_code=response.status_code,
                media_type=response.headers.get("content-type", "application/json"),
            )
        logger.warning(
            "上游 %s 提供商 %s 返回错误 %s 响应体=%s",
            error_label, config.get("slot"), response.status_code, response.text[:500],
        )
        errors.append(HTTPException(status_code=response.status_code, detail=response.text[:500]))

    exc = errors[-1] if errors else HTTPException(status_code=502, detail=f"All {error_label} providers failed")
    if isinstance(exc, HTTPException):
        raise exc
    raise HTTPException(status_code=502, detail=f"All {error_label} providers failed: {exc}") from exc


# ---------------------------------------------------------------------------
# Single-request helpers
# ---------------------------------------------------------------------------

def _image_payload_for_config(payload: dict, config: dict) -> dict:
    if config.get("model"):
        return {**payload, "model": config["model"]}
    return dict(payload)


async def _post_image_payload(request: Request, payload: dict, path: str, config: dict) -> httpx.Response:
    request.state.audit_model = str(payload.get("model") or "unknown")
    base_url = config["base_url"]
    api_key = provider_key_rotation.select(request, config.get("provider"), config["api_key"])
    target_url = _build_target_url(base_url, path)
    headers = _build_forward_headers(request, api_key)
    logger.info(
        "转发图像请求至 %s，密钥 %s slot=%s 任务ID=%s model=%s",
        base_url,
        _mask_key(api_key), config.get("slot"), payload.get("task_id"), payload.get("model"),
    )
    return await get_http_client().post(
        target_url,
        content=_json_bytes(payload),
        headers=headers,
        timeout=httpx.Timeout(
            IMAGE_REQUEST_TIMEOUT,
            connect=UPSTREAM_CONNECT_TIMEOUT,
            pool=UPSTREAM_POOL_TIMEOUT,
        ),
    )


async def _run_image_generation_branch(request: Request, payload: dict, path: str, config: dict):
    response = await _post_image_payload(request, payload, path, config)
    await _backup_image_response(response, payload)
    return response


async def _post_image_form(body: bytes, content_type: str, payload: dict, path: str, config: dict, *, request: Request | None = None) -> httpx.Response:
    if request is not None:
        request.state.audit_model = str(payload.get("model") or "unknown")
    base_url = config["base_url"]
    api_key = provider_key_rotation.select(request, config.get("provider"), config["api_key"])
    target_url = _build_target_url(base_url, path)
    headers = {"Content-Type": content_type}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    logger.info(
        "转发图像分片请求至 %s，密钥 %s slot=%s 任务ID=%s model=%s",
        base_url,
        _mask_key(api_key), config.get("slot"), payload.get("task_id"), payload.get("model"),
    )
    response = await get_http_client().post(
        target_url,
        content=body,
        headers=headers,
        timeout=httpx.Timeout(
            IMAGE_REQUEST_TIMEOUT,
            connect=UPSTREAM_CONNECT_TIMEOUT,
            pool=UPSTREAM_POOL_TIMEOUT,
        ),
    )
    await _backup_image_response(response, payload)
    return response


# ---------------------------------------------------------------------------
# Dual-config forwarders
# ---------------------------------------------------------------------------

async def _forward_dual_image_normal(
    request: Request,
    payload: dict,
    path: str,
    configs: list[dict],
    *,
    state: ImageTaskState | None = None,
    created: bool = True,
):
    task_id = _ensure_task_id(payload)
    if state is None:
        state, created = await get_or_create_image_task(task_id)
    if not created:
        return await _image_task_response(request, state)

    async def _post(config: dict) -> httpx.Response:
        branch_payload = _image_payload_for_config(payload, config)
        branch_payload["task_id"] = f"{task_id}_{config['slot']}"
        state.actual_model = str(branch_payload.get("model") or "unknown")
        return await _run_image_generation_branch(request, branch_payload, path, config)

    try:
        result = await _try_dual_configs(configs, _post, error_label="image")
    except asyncio.CancelledError:
        _fail_image_task(state, HTTPException(status_code=499, detail="Image request interrupted"))
        raise
    except HTTPException as exc:
        _fail_image_task(state, exc)
        raise
    # 成功时必须 resolve future，否则去重跟随者会一直 await 到 TTL 过期报 504。
    # 跟随者按 (status_code, content, media_type) 三元组解包。
    _complete_image_task(state, (result.status_code, result.body, result.media_type))
    return result


async def forward_image_normal(request: Request, payload: dict, path: str, *, getter=get_active_base_url_and_key):
    configs = get_active_image_provider_configs()
    if len(configs) >= 2:
        task_id = _ensure_task_id(payload)
        state = await get_existing_image_task(task_id)
        if state:
            return await _image_task_response(request, state)
        if image_semaphore.locked():
            logger.warning("图像并发数已达上限")
            raise HTTPException(status_code=429, detail="Image tasks are busy, please retry later")
        state, created = await get_or_create_image_task(task_id)
        if not created:
            return await _image_task_response(request, state)
    else:
        state, created = None, True
        if image_semaphore.locked():
            logger.warning("图像并发数已达上限")
            raise HTTPException(status_code=429, detail="Image tasks are busy, please retry later")
    async with image_semaphore:
        if len(configs) >= 2:
            return await _forward_dual_image_normal(request, payload, path, configs, state=state, created=created)
        if configs:
            config = configs[0]
        else:
            base_url, api_key = get_request_base_url_and_key(request, getter)
            config = {"base_url": base_url, "api_key": api_key, "slot": 1}
        payload = _image_payload_for_config(payload, config)
        try:
            response = await _post_image_payload(request, payload, path, config)
        except httpx.PoolTimeout as exc:
            logger.error("上游连接池超时：%s", exc)
            raise HTTPException(status_code=503, detail="Upstream connection pool is busy") from exc
        except httpx.TimeoutException as exc:
            logger.error("上游图像请求超时：%s", exc)
            raise HTTPException(status_code=504, detail=f"Upstream timeout: {exc}") from exc
        except httpx.RequestError as exc:
            logger.error("上游图像请求失败：%s", exc)
            raise HTTPException(status_code=502, detail=f"Upstream request failed: {exc}") from exc
        await _backup_image_response(response, payload)
        return Response(
            content=response.content,
            status_code=response.status_code,
            media_type=response.headers.get("content-type", "application/json"),
        )


async def _forward_dual_image_form(body: bytes, content_type: str, payload: dict, path: str, configs: list[dict], *, request: Request | None = None):
    base_task_id = _ensure_task_id(payload)
    boundary = _multipart_boundary(content_type)
    if not boundary:
        raise HTTPException(status_code=400, detail="Multipart boundary is required")

    async def _post(config: dict) -> httpx.Response:
        branch_payload = _image_payload_for_config(payload, config)
        branch_payload["task_id"] = f"{base_task_id}_{config['slot']}"
        branch_body = _multipart_with_overrides(body, boundary, {
            "task_id": branch_payload["task_id"],
            "model": branch_payload["model"],
        })
        return await _post_image_form(branch_body, content_type, branch_payload, path, config, request=request)

    return await _try_dual_configs(configs, _post, error_label="image edit")


async def forward_image_form(request: Request, path: str, *, getter=get_active_base_url_and_key):
    if image_semaphore.locked():
        logger.warning("图像并发数已达上限")
        raise HTTPException(status_code=429, detail="Image tasks are busy, please retry later")
    async with image_semaphore:
        content_type = request.headers.get("content-type", "")
        try:
            body = await request.body()
            payload = {
                "model": _extract_multipart_field(body, "model") or "image-edit",
                "task_id": _extract_multipart_field(body, "task_id"),
            }
            configs = get_active_image_provider_configs()
            if len(configs) >= 2:
                return await _forward_dual_image_form(body, content_type, payload, path, configs, request=request)
            if configs:
                config = configs[0]
            else:
                base_url, api_key = get_request_base_url_and_key(request, getter)
                config = {"base_url": base_url, "api_key": api_key, "slot": 1}
            payload = _image_payload_for_config(payload, config)
            if config.get("model"):
                boundary = _multipart_boundary(content_type)
                if not boundary:
                    raise HTTPException(status_code=400, detail="Multipart boundary is required")
                body = _multipart_with_overrides(body, boundary, {"model": payload["model"]})
            response = await _post_image_form(body, content_type, payload, path, config, request=request)
        except httpx.PoolTimeout as exc:
            logger.error("上游连接池超时：%s", exc)
            raise HTTPException(status_code=503, detail="Upstream connection pool is busy") from exc
        except httpx.TimeoutException as exc:
            logger.error("上游分片图像请求超时：%s", exc)
            raise HTTPException(status_code=504, detail=f"Upstream timeout: {exc}") from exc
        except httpx.RequestError as exc:
            logger.error("上游分片图像请求失败：%s", exc)
            raise HTTPException(status_code=502, detail=f"Upstream request failed: {exc}") from exc
        return Response(
            content=response.content,
            status_code=response.status_code,
            media_type=response.headers.get("content-type", "application/json"),
        )
