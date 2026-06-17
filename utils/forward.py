import asyncio
import base64
import json
import logging
import mimetypes
import os
import re
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from urllib.parse import urljoin
from urllib.parse import urlparse

import httpx
from fastapi import Header, HTTPException, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse

from config import (
    BLOCKED_KEYWORDS,
    IMAGE_REQUEST_TIMEOUT,
    MAX_CONCURRENT_IMAGE_REQUESTS,
    PROXY_API_KEY,
    UPSTREAM_CONNECT_TIMEOUT,
    UPSTREAM_MAX_CONNECTIONS,
    UPSTREAM_MAX_KEEPALIVE_CONNECTIONS,
    UPSTREAM_POOL_TIMEOUT,
)
from utils.config_manager import get_active_base_url_and_key, get_active_image_provider_configs, is_message_concurrent_enabled, is_message_auto_switch_enabled
from utils.usage_stats import extract_usage_tokens, record_usage

logger = logging.getLogger("ai_proxy_service")
IMAGE_BACKUP_DIR = Path(__file__).resolve().parents[1] / "ai_image"
BROWSER_USER_AGENT = (
 "Mozilla/5.0 (Windows NT10.0; Win64; x64) "
 "AppleWebKit/537.36 (KHTML, like Gecko) "
 "Chrome/125.0.0.0 Safari/537.36"
)
IMAGE_TASK_TTL_SECONDS = 600
RETRY_ATTEMPTS = 3


def _max_attempts_for_status(status_code: int) -> int:
    if status_code >= 500:
        return RETRY_ATTEMPTS
    return 1


def _should_retry_status(status_code: int, attempt: int) -> bool:
    return attempt < _max_attempts_for_status(status_code)


def _should_retry_exception(attempt: int) -> bool:
    return attempt < RETRY_ATTEMPTS


def _retry_delay_seconds(attempt: int) -> float:
    return min(0.5 * attempt, 2.0)


def verify_openai_auth(authorization: str = Header(default="")):
    if not authorization.startswith("Bearer ") or authorization[7:] != PROXY_API_KEY:
        logger.warning("OpenAI auth failed")
        raise HTTPException(status_code=401, detail="Authorization invalid")


def verify_anthropic_auth(x_api_key: str = Header(default=""), authorization: str = Header(default="")):
    bearer_token = authorization[7:] if authorization.startswith("Bearer ") else ""
    if x_api_key == PROXY_API_KEY or bearer_token == PROXY_API_KEY:
        return
    logger.warning("Anthropic auth failed")
    raise HTTPException(status_code=401, detail="x-api-key or Authorization invalid")


http_client: httpx.AsyncClient
image_semaphore = asyncio.Semaphore(MAX_CONCURRENT_IMAGE_REQUESTS)


@dataclass
class ImageTaskState:
    task_id: str
    future: asyncio.Future
    created_at: datetime = field(default_factory=datetime.now)


_image_task_lock = asyncio.Lock()
_image_tasks: dict[str, ImageTaskState] = {}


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
        logger.warning("Background image branch failed: %s", exc)


def init_http_client(timeout: int):
    global http_client
    http_client = httpx.AsyncClient(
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


async def close_http_client():
    global http_client
    await http_client.aclose()


def _mask_key(key: str) -> str:
    if not key or len(key) < 12:
        return "***"
    return key[:6] + "****" + key[-5:]


def _build_target_url(base_url: str, path: str) -> str:
    return urljoin(base_url.rstrip("/") + "/", path.lstrip("/"))


def _build_forward_headers(request: Request, api_key: str, is_stream: bool = False) -> dict:
    # 复制所有原始请求头
    headers = dict(request.headers)

    # 移除不应该转发的头部（FastAPI/Uvicorn 添加的连接相关头部）
    headers_to_remove = ["host", "connection", "content-length", "transfer-encoding"]
    for key in headers_to_remove:
        headers.pop(key, None)

    # 清除原请求中的所有认证相关头部
    auth_headers_to_remove = ["authorization", "x-api-key"]
    for key in auth_headers_to_remove:
        headers.pop(key, None)

    # 使用配置的 API key
    if api_key:
        headers["authorization"] = f"Bearer {api_key}"
        headers["x-api-key"] = api_key

    return headers


def _json_bytes(data: dict) -> bytes:
    return json.dumps(data, ensure_ascii=False).encode("utf-8")


def _extract_stream_usage_tokens(line: str) -> int:
    line = line.strip()
    if not line.startswith("data:"):
        return 0
    data_text = line.removeprefix("data:").strip()
    if not data_text or data_text == "[DONE]":
        return 0
    try:
        data = json.loads(data_text)
    except json.JSONDecodeError:
        return 0
    return extract_usage_tokens(data)


def _safe_filename_part(value: str, default: str) -> str:
    value = re.sub(r"[^a-zA-Z0-9._-]+", "_", value or "").strip("._-")
    return value[:60] or default


def _extension_from_content_type(content_type: str) -> str:
    content_type = (content_type or "").split(";", 1)[0].strip().lower()
    if content_type == "image/jpeg":
        return ".jpg"
    return mimetypes.guess_extension(content_type) or ".png"


def _extension_from_url(url: str) -> str:
    suffix = Path(urlparse(url).path).suffix.lower()
    if suffix in {".png", ".jpg", ".jpeg", ".webp", ".gif"}:
        return ".jpg" if suffix == ".jpeg" else suffix
    return ".png"


def _multipart_boundary(content_type: str) -> str:
    match = re.search(r'boundary="?([^";]+)"?', content_type or "")
    return match.group(1) if match else ""


async def _write_image_backup(content: bytes, filename: str, target_dir: Path | None = None):
    def write_file():
        directory = target_dir or IMAGE_BACKUP_DIR
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / filename
        path.write_bytes(content)
        return path

    return await asyncio.to_thread(write_file)


def _extract_multipart_field(body: bytes, field_name: str) -> str | None:
    marker = f'name="{field_name}"'.encode("utf-8")
    start = body.find(marker)
    if start < 0:
        logger.info("Multipart field %s not found", field_name)
        return None

    header_end = body.find(b"\r\n\r\n", start)
    separator_len = 4
    if header_end < 0:
        header_end = body.find(b"\n\n", start)
        separator_len = 2
    if header_end < 0:
        logger.info("Multipart field %s header end not found", field_name)
        return None

    value_start = header_end + separator_len
    value_end = body.find(b"\r\n--", value_start)
    if value_end < 0:
        value_end = body.find(b"\n--", value_start)
    if value_end < 0:
        value_end = len(body)

    value = body[value_start:value_end].decode("utf-8", errors="ignore").strip()
    logger.info("Multipart field %s parsed value=%s", field_name, value[:120] if value else None)
    return value or None


def _multipart_with_overrides(body: bytes, boundary: str, values: dict[str, str]) -> bytes:
    result = body
    for field_name, field_value in values.items():
        value_bytes = str(field_value).encode("utf-8")
        marker = f'name="{field_name}"'.encode("utf-8")
        start = result.find(marker)
        if start >= 0:
            header_end = result.find(b"\r\n\r\n", start)
            separator_len = 4
            line_break = b"\r\n"
            if header_end < 0:
                header_end = result.find(b"\n\n", start)
                separator_len = 2
                line_break = b"\n"
            if header_end < 0:
                continue
            value_start = header_end + separator_len
            value_end = result.find(line_break + b"--", value_start)
            if value_end < 0:
                value_end = len(result)
            result = result[:value_start] + value_bytes + result[value_end:]
            continue

        closing = f"--{boundary}--".encode("utf-8")
        insertion = (
            f"--{boundary}\r\n"
            f"Content-Disposition: form-data; name=\"{field_name}\"\r\n\r\n"
            f"{field_value}\r\n"
        ).encode("utf-8")
        close_index = result.rfind(closing)
        if close_index >= 0:
            result = result[:close_index] + insertion + result[close_index:]
    return result


async def _backup_image_response(response: httpx.Response, payload: dict):
    task_id = payload.get("task_id")
    logger.info(
        "Image backup inspect status=%s content_type=%s model=%s task_id=%s",
        response.status_code,
        response.headers.get("content-type", ""),
        payload.get("model"),
        task_id,
    )
    if response.status_code >= 400:
        return
    content_type = response.headers.get("content-type", "")
    if "application/json" not in content_type:
        return
    try:
        data = response.json()
    except ValueError as exc:
        logger.warning("Skip image backup, response is not JSON: %s", exc)
        return

    items = data.get("data") if isinstance(data, dict) else None
    if not isinstance(items, list):
        return

    model = _safe_filename_part(str(payload.get("model", "image")), "image")
    task_id = payload.get("task_id")
    safe_task_id = _safe_filename_part(str(task_id), "") if task_id else ""
    date_dir = IMAGE_BACKUP_DIR / datetime.now().strftime("%Y-%m-%d")
    saved_count = 0
    for index, item in enumerate(items, start=1):
        if not isinstance(item, dict):
            continue
        if safe_task_id:
            stem = f"{safe_task_id}_{index}"
        else:
            timestamp = datetime.now().strftime("%H%M%S_%f")
            stem = f"{timestamp}_{model}_{index}"
        try:
            if item.get("b64_json"):
                raw = item["b64_json"]
                if "," in raw and raw.lstrip().startswith("data:"):
                    raw = raw.split(",", 1)[1]
                image_bytes = base64.b64decode(raw)
                path = await _write_image_backup(image_bytes, f"{stem}.png", date_dir)
            elif item.get("url"):
                image_url = item["url"]
                if image_url.startswith("data:image"):
                    header, raw = image_url.split(",", 1)
                    ext = _extension_from_content_type(header.split(";", 1)[0].removeprefix("data:"))
                    image_bytes = base64.b64decode(raw)
                    path = await _write_image_backup(image_bytes, f"{stem}{ext}", date_dir)
                else:
                    download = await http_client.get(image_url, timeout=httpx.Timeout(60, connect=15, pool=5))
                    download.raise_for_status()
                    ext = _extension_from_content_type(download.headers.get("content-type", ""))
                    if ext == ".png":
                        ext = _extension_from_url(image_url)
                    path = await _write_image_backup(download.content, f"{stem}{ext}", date_dir)
            else:
                continue
            saved_count += 1
            logger.info("Saved image backup: %s", path)
        except Exception as exc:
            logger.warning("Failed to save image backup item %s: %s", index, exc)

    if saved_count:
        logger.info("Image backup completed, saved=%d dir=%s", saved_count, date_dir)


async def forward_normal(request: Request, payload: dict, path: str, *, getter=get_active_base_url_and_key):
    base_url, api_key = getter()
    target_url = _build_target_url(base_url, path)
    headers = _build_forward_headers(request, api_key)
    logger.info("Forward request to %s using key %s", base_url, _mask_key(api_key))
    last_response = None
    for attempt in range(1, RETRY_ATTEMPTS + 1):
        try:
            response = await http_client.post(target_url, content=_json_bytes(payload), headers=headers)
        except httpx.PoolTimeout as exc:
            if _should_retry_exception(attempt):
                logger.warning("Upstream connection pool timeout, retry %d/%d: %s", attempt, RETRY_ATTEMPTS, exc)
                await asyncio.sleep(_retry_delay_seconds(attempt))
                continue
            logger.error("Upstream connection pool timeout: %s", exc)
            raise HTTPException(status_code=503, detail="Upstream connection pool is busy") from exc
        except httpx.TimeoutException as exc:
            if _should_retry_exception(attempt):
                logger.warning("Upstream request timeout, retry %d/%d: %s", attempt, RETRY_ATTEMPTS, exc)
                await asyncio.sleep(_retry_delay_seconds(attempt))
                continue
            logger.error("Upstream request timeout: %s", exc)
            raise HTTPException(status_code=504, detail=f"Upstream timeout: {exc}") from exc
        except httpx.RequestError as exc:
            if _should_retry_exception(attempt):
                logger.warning("Upstream request failed, retry %d/%d: %s", attempt, RETRY_ATTEMPTS, exc)
                await asyncio.sleep(_retry_delay_seconds(attempt))
                continue
            logger.error("Upstream request failed: %s", exc)
            raise HTTPException(status_code=502, detail=f"Upstream request failed: {exc}") from exc
        last_response = response
        if _should_retry_status(response.status_code, attempt):
            logger.warning(
                "Upstream returned retryable error %s, retry %d/%d body=%s",
                response.status_code,
                attempt,
                _max_attempts_for_status(response.status_code),
                response.text[:1000],
            )
            await asyncio.sleep(_retry_delay_seconds(attempt))
            continue
        break
    response = last_response
    if response.status_code < 400:
        tokens = 0
        if "application/json" in response.headers.get("content-type", ""):
            try:
                tokens = extract_usage_tokens(response.json())
            except ValueError:
                tokens = 0
        await record_usage(tokens)
    return Response(
        content=response.content,
        status_code=response.status_code,
        media_type=response.headers.get("content-type", "application/json"),
    )


async def _post_image_payload(request: Request, payload: dict, path: str, config: dict) -> httpx.Response:
    base_url = config["base_url"]
    api_key = config["api_key"]
    target_url = _build_target_url(base_url, path)
    headers = _build_forward_headers(request, api_key)
    logger.info(
        "Forward image request to %s using key %s slot=%s task_id=%s",
        base_url,
        _mask_key(api_key),
        config.get("slot"),
        payload.get("task_id"),
    )
    return await http_client.post(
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
        status_code, content, media_type = await state.future
        return Response(content=content, status_code=status_code, media_type=media_type)

    errors = []
    for config in configs[:2]:
        branch_payload = {**payload}
        branch_payload["task_id"] = f"{task_id}_{config['slot']}"
        if config.get("model"):
            branch_payload["model"] = config["model"]
        try:
            response = await _run_image_generation_branch(request, branch_payload, path, config)
        except httpx.PoolTimeout as exc:
            logger.error("Upstream image provider %s connection pool timeout: %s", config.get("slot"), exc)
            errors.append(HTTPException(status_code=503, detail="Upstream connection pool is busy"))
            continue
        except httpx.TimeoutException as exc:
            logger.error("Upstream image provider %s request timeout: %s", config.get("slot"), exc)
            errors.append(HTTPException(status_code=504, detail=f"Upstream timeout: {exc}"))
            continue
        except httpx.RequestError as exc:
            logger.error("Upstream image provider %s request failed: %s", config.get("slot"), exc)
            errors.append(HTTPException(status_code=502, detail=f"Upstream request failed: {exc}"))
            continue
        except Exception as exc:
            logger.error("Upstream image provider %s failed: %s", config.get("slot"), exc)
            errors.append(exc)
            continue
        if response.status_code < 400:
            result = (response.status_code, response.content, response.headers.get("content-type", "application/json"))
            _complete_image_task(state, result)
            return Response(content=result[1], status_code=result[0], media_type=result[2])
        logger.warning(
            "Upstream image provider %s returned error %s body=%s",
            config.get("slot"),
            response.status_code,
            response.text[:500],
        )
        errors.append(HTTPException(status_code=response.status_code, detail=response.text[:500]))

    exc = errors[-1] if errors else HTTPException(status_code=502, detail="All image providers failed")
    _fail_image_task(state, exc)
    if isinstance(exc, HTTPException):
        raise exc
    raise HTTPException(status_code=502, detail=f"All image providers failed: {exc}") from exc


async def forward_image_normal(request: Request, payload: dict, path: str, *, getter=get_active_base_url_and_key):
    configs = get_active_image_provider_configs()
    if len(configs) >= 2:
        task_id = _ensure_task_id(payload)
        state = await get_existing_image_task(task_id)
        if state:
            status_code, content, media_type = await state.future
            return Response(content=content, status_code=status_code, media_type=media_type)
        if image_semaphore.locked():
            logger.warning("Image concurrency limit reached")
            raise HTTPException(status_code=429, detail="Image tasks are busy, please retry later")
        state, created = await get_or_create_image_task(task_id)
        if not created:
            status_code, content, media_type = await state.future
            return Response(content=content, status_code=status_code, media_type=media_type)
    else:
        state, created = None, True
        if image_semaphore.locked():
            logger.warning("Image concurrency limit reached")
            raise HTTPException(status_code=429, detail="Image tasks are busy, please retry later")
    async with image_semaphore:
        if len(configs) >= 2:
            return await _forward_dual_image_normal(request, payload, path, configs, state=state, created=created)
        base_url, api_key = getter()
        config = {"base_url": base_url, "api_key": api_key, "slot": 1}
        try:
            response = await _post_image_payload(request, payload, path, config)
        except httpx.PoolTimeout as exc:
            logger.error("Upstream connection pool timeout: %s", exc)
            raise HTTPException(status_code=503, detail="Upstream connection pool is busy") from exc
        except httpx.TimeoutException as exc:
            logger.error("Upstream image request timeout: %s", exc)
            raise HTTPException(status_code=504, detail=f"Upstream timeout: {exc}") from exc
        except httpx.RequestError as exc:
            logger.error("Upstream image request failed: %s", exc)
            raise HTTPException(status_code=502, detail=f"Upstream request failed: {exc}") from exc
        await _backup_image_response(response, payload)
        return Response(
            content=response.content,
            status_code=response.status_code,
            media_type=response.headers.get("content-type", "application/json"),
        )


async def forward_form(request: Request, path: str, *, getter=get_active_base_url_and_key):
    base_url, api_key = getter()
    target_url = _build_target_url(base_url, path)
    content_type = request.headers.get("content-type", "")
    headers = {"Content-Type": content_type}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    logger.info("Forward multipart request to %s using key %s", base_url, _mask_key(api_key))
    try:
        body = await request.body()
        response = await http_client.post(target_url, content=body, headers=headers)
    except httpx.PoolTimeout as exc:
        logger.error("Upstream connection pool timeout: %s", exc)
        raise HTTPException(status_code=503, detail="Upstream connection pool is busy") from exc
    except httpx.TimeoutException as exc:
        logger.error("Upstream multipart request timeout: %s", exc)
        raise HTTPException(status_code=504, detail=f"Upstream timeout: {exc}") from exc
    except httpx.RequestError as exc:
        logger.error("Upstream multipart request failed: %s", exc)
        raise HTTPException(status_code=502, detail=f"Upstream request failed: {exc}") from exc
    return Response(
        content=response.content,
        status_code=response.status_code,
        media_type=response.headers.get("content-type", "application/json"),
    )


async def _post_image_form(body: bytes, content_type: str, payload: dict, path: str, config: dict) -> httpx.Response:
    base_url = config["base_url"]
    api_key = config["api_key"]
    target_url = _build_target_url(base_url, path)
    headers = {"Content-Type": content_type}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    logger.info(
        "Forward image multipart request to %s using key %s slot=%s task_id=%s",
        base_url,
        _mask_key(api_key),
        config.get("slot"),
        payload.get("task_id"),
    )
    response = await http_client.post(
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


async def _forward_dual_image_form(body: bytes, content_type: str, payload: dict, path: str, configs: list[dict]):
    base_task_id = _ensure_task_id(payload)
    boundary = _multipart_boundary(content_type)
    if not boundary:
        raise HTTPException(status_code=400, detail="Multipart boundary is required")

    errors = []
    for config in configs[:2]:
        branch_payload = {**payload, "task_id": f"{base_task_id}_{config['slot']}"}
        if config.get("model"):
            branch_payload["model"] = config["model"]
        branch_body = _multipart_with_overrides(body, boundary, {
            "task_id": branch_payload["task_id"],
            "model": branch_payload["model"],
        })
        try:
            response = await _post_image_form(branch_body, content_type, branch_payload, path, config)
        except Exception as exc:
            logger.error("Upstream image edit provider %s failed: %s", config.get("slot"), exc)
            errors.append(exc)
            continue
        if response.status_code < 400:
            return Response(
                content=response.content,
                status_code=response.status_code,
                media_type=response.headers.get("content-type", "application/json"),
            )
        logger.warning(
            "Upstream image edit provider %s returned error %s body=%s",
            config.get("slot"),
            response.status_code,
            response.text[:500],
        )
        errors.append(HTTPException(status_code=response.status_code, detail=response.text[:500]))
    exc = errors[-1] if errors else HTTPException(status_code=502, detail="All image edit providers failed")
    if isinstance(exc, HTTPException):
        raise exc
    raise HTTPException(status_code=502, detail=f"All image edit providers failed: {exc}") from exc


async def forward_image_form(request: Request, path: str, *, getter=get_active_base_url_and_key):
    if image_semaphore.locked():
        logger.warning("Image concurrency limit reached")
        raise HTTPException(status_code=429, detail="Image tasks are busy, please retry later")
    async with image_semaphore:
        content_type = request.headers.get("content-type", "")
        try:
            body = await request.body()
            payload = {
                "model": _extract_multipart_field(body, "model") or "image-edit",
                "task_id": _extract_multipart_field(body, "task_id"),
            }
            logger.info(
                "Forward image multipart payload model=%s task_id=%s body_len=%d",
                payload["model"],
                payload["task_id"],
                len(body),
            )
            configs = get_active_image_provider_configs()
            if len(configs) >= 2:
                return await _forward_dual_image_form(body, content_type, payload, path, configs)
            base_url, api_key = getter()
            config = {"base_url": base_url, "api_key": api_key, "slot": 1}
            response = await _post_image_form(body, content_type, payload, path, config)
        except httpx.PoolTimeout as exc:
            logger.error("Upstream connection pool timeout: %s", exc)
            raise HTTPException(status_code=503, detail="Upstream connection pool is busy") from exc
        except httpx.TimeoutException as exc:
            logger.error("Upstream multipart image request timeout: %s", exc)
            raise HTTPException(status_code=504, detail=f"Upstream timeout: {exc}") from exc
        except httpx.RequestError as exc:
            logger.error("Upstream multipart image request failed: %s", exc)
            raise HTTPException(status_code=502, detail=f"Upstream request failed: {exc}") from exc
        return Response(
            content=response.content,
            status_code=response.status_code,
            media_type=response.headers.get("content-type", "application/json"),
        )


async def forward_stream(request: Request, payload: dict, path: str, *, getter=get_active_base_url_and_key):
    base_url, api_key = getter()
    target_url = _build_target_url(base_url, path)
    headers = _build_forward_headers(request, api_key, is_stream=True)
    logger.info("Forward stream request to %s using key %s", base_url, _mask_key(api_key))

    last_error_response = None
    for attempt in range(1, RETRY_ATTEMPTS + 1):
        upstream_cm = None
        try:
            upstream_cm = http_client.stream("POST", target_url, content=_json_bytes(payload), headers=headers)
            response = await upstream_cm.__aenter__()
        except httpx.PoolTimeout as exc:
            if _should_retry_exception(attempt):
                logger.warning("Upstream stream connection pool timeout, retry %d/%d: %s", attempt, RETRY_ATTEMPTS, exc)
                await asyncio.sleep(_retry_delay_seconds(attempt))
                continue
            logger.error("Upstream connection pool timeout: %s", exc)
            raise HTTPException(status_code=503, detail="Upstream connection pool is busy") from exc
        except httpx.TimeoutException as exc:
            if _should_retry_exception(attempt):
                logger.warning("Upstream stream request timeout, retry %d/%d: %s", attempt, RETRY_ATTEMPTS, exc)
                await asyncio.sleep(_retry_delay_seconds(attempt))
                continue
            logger.error("Upstream stream request timeout: %s", exc)
            raise HTTPException(status_code=504, detail=f"Upstream timeout: {exc}") from exc
        except httpx.RequestError as exc:
            if _should_retry_exception(attempt):
                logger.warning("Upstream stream request failed, retry %d/%d: %s", attempt, RETRY_ATTEMPTS, exc)
                await asyncio.sleep(_retry_delay_seconds(attempt))
                continue
            logger.error("Upstream stream request failed: %s", exc)
            raise HTTPException(status_code=502, detail=f"Upstream request failed: {exc}") from exc

        upstream_status = response.status_code
        upstream_media_type = response.headers.get("content-type", "text/event-stream")
        logger.info("Upstream stream response started, status=%s content-type=%s", upstream_status, upstream_media_type)

        if upstream_status >= 400:
            try:
                error_body = await response.aread()
            finally:
                await upstream_cm.__aexit__(None, None, None)
            error_text = error_body.decode("utf-8", errors="replace")
            logger.warning("Upstream stream returned error %s body=%s", upstream_status, error_text[:1000])
            last_error_response = JSONResponse(
                status_code=upstream_status,
                content={"error": {"status": upstream_status, "message": error_text}},
                media_type="application/json",
            )
            if _should_retry_status(upstream_status, attempt):
                logger.warning(
                    "Upstream stream returned retryable error %s, retry %d/%d",
                    upstream_status,
                    attempt,
                    _max_attempts_for_status(upstream_status),
                )
                await asyncio.sleep(_retry_delay_seconds(attempt))
                continue
            return last_error_response
        break

    async def stream_generator():
        chunk_count = 0
        usage_tokens = 0
        text_buffer = ""
        try:
            async for chunk in response.aiter_bytes():
                yield chunk
                chunk_count += 1
                text_buffer += chunk.decode("utf-8", errors="ignore")
                lines = text_buffer.splitlines(keepends=True)
                if lines and not lines[-1].endswith(("\n", "\r")):
                    text_buffer = lines.pop()
                else:
                    text_buffer = ""
                for line in lines:
                    usage_tokens += _extract_stream_usage_tokens(line)
            if text_buffer:
                usage_tokens += _extract_stream_usage_tokens(text_buffer)
            await record_usage(usage_tokens)
            logger.info("Upstream stream completed, chunks=%d tokens=%d", chunk_count, usage_tokens)
        except asyncio.CancelledError:
            logger.info("Client disconnected, chunks=%d", chunk_count)
            raise
        except httpx.RemoteProtocolError as exc:
            logger.warning("Upstream stream interrupted after %d chunks: %s", chunk_count, exc)
        except httpx.ReadError as exc:
            logger.warning("Upstream read error after %d chunks: %s", chunk_count, exc)
        except Exception as exc:
            logger.exception("Stream forward failed after %d chunks: %s", chunk_count, exc)
            raise
        finally:
            await upstream_cm.__aexit__(None, None, None)

    return StreamingResponse(
        stream_generator(),
        status_code=upstream_status,
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no", "Connection": "keep-alive"},
    )


# ==================== 消息双路转发 ====================


def _contains_blocked_keyword(text: str) -> str | None:
    """检查文本是否包含屏蔽词，返回匹配到的屏蔽词或 None。"""
    for kw in BLOCKED_KEYWORDS:
        if kw and kw in text:
            return kw
    return None


async def _message_single_normal(request: Request, payload: dict, path: str, config: dict):
    """按 config 发送非流式请求，沿用现有重试机制。返回 httpx.Response 或抛 HTTPException。"""
    base_url = config["base_url"]
    api_key = config["api_key"]
    target_url = _build_target_url(base_url, path)
    headers = _build_forward_headers(request, api_key)
    retry_attempts = config.get("retry_attempts", RETRY_ATTEMPTS)
    logger.info("Message forward to %s using key %s slot=%s retry=%d", base_url, _mask_key(api_key), config.get("slot"), retry_attempts)
    last_response = None
    for attempt in range(1, retry_attempts + 1):
        try:
            response = await http_client.post(target_url, content=_json_bytes(payload), headers=headers)
        except httpx.PoolTimeout as exc:
            if attempt < retry_attempts:
                logger.warning("Message slot %s pool timeout, retry %d/%d: %s", config.get("slot"), attempt, retry_attempts, exc)
                await asyncio.sleep(_retry_delay_seconds(attempt))
                continue
            raise HTTPException(status_code=503, detail="Upstream connection pool is busy") from exc
        except httpx.TimeoutException as exc:
            if attempt < retry_attempts:
                logger.warning("Message slot %s timeout, retry %d/%d: %s", config.get("slot"), attempt, retry_attempts, exc)
                await asyncio.sleep(_retry_delay_seconds(attempt))
                continue
            raise HTTPException(status_code=504, detail=f"Upstream timeout: {exc}") from exc
        except httpx.RequestError as exc:
            if attempt < retry_attempts:
                logger.warning("Message slot %s request failed, retry %d/%d: %s", config.get("slot"), attempt, retry_attempts, exc)
                await asyncio.sleep(_retry_delay_seconds(attempt))
                continue
            raise HTTPException(status_code=502, detail=f"Upstream request failed: {exc}") from exc
        last_response = response
        max_attempts_for_status = retry_attempts if response.status_code >= 500 else 1
        if response.status_code >= 400 and attempt < max_attempts_for_status:
            logger.warning(
                "Message slot %s error %s, retry %d/%d body=%s",
                config.get("slot"), response.status_code, attempt,
                max_attempts_for_status, response.text[:500],
            )
            await asyncio.sleep(_retry_delay_seconds(attempt))
            continue
        # 屏蔽词检测：200 响应内容包含屏蔽词视为失败
        if response.status_code < 400:
            blocked = _contains_blocked_keyword(response.text[:2000])
            if blocked:
                logger.warning(
                    "Message slot %s 响应命中屏蔽词「%s」，retry %d/%d",
                    config.get("slot"), blocked, attempt, retry_attempts,
                )
                if attempt < retry_attempts:
                    await asyncio.sleep(_retry_delay_seconds(attempt))
                    continue
                # 最后一次重试仍命中，标记为失败（返回 503 状态码）
                last_response = response
                last_response.__dict__["_blocked"] = True
                break
        break
    return last_response


def _log_selected_message_provider(mode: str, stream: bool, config: dict, payload: dict):
    logger.info(
        "最终返回消息服务商：模式=%s，流式=%s，Slot=%s，服务商=%s，Base URL=%s，模型=%s",
        mode,
        stream,
        config.get("slot"),
        config.get("provider_id"),
        config.get("base_url"),
        payload.get("model"),
    )


async def _message_single_normal_result(request, payload, path, config):
    """包装 _message_single_normal，返回 (response, error, config, payload)。"""
    try:
        resp = await _message_single_normal(request, payload, path, config)
        if resp.status_code < 400 and not getattr(resp, "_blocked", False):
            return resp, None, config, payload
        return None, resp, config, payload
    except (HTTPException, Exception) as exc:
        return None, exc, config, payload


async def forward_message_normal(request: Request, payloads: list[dict], path: str, configs: list[dict]):
    """消息非流式双路转发入口。payloads 和 configs 按 slot 对应。"""
    concurrent = is_message_concurrent_enabled()
    auto_switch = is_message_auto_switch_enabled()

    if concurrent:
        race_count = min(2, len(configs))
        tasks = [
            asyncio.create_task(_message_single_normal_result(request, payloads[i], path, configs[i]))
            for i in range(race_count)
        ]
        done_ok = None
        done_config = None
        done_payload = None
        errors = []
        try:
            for coro in asyncio.as_completed(tasks):
                resp, err, cfg, request_payload = await coro
                if resp is not None:
                    done_ok = resp
                    done_config = cfg
                    done_payload = request_payload
                    break
                errors.append(err)
        finally:
            for t in tasks:
                if not t.done():
                    t.cancel()
            for t in tasks:
                try:
                    await t
                except (asyncio.CancelledError, Exception):
                    pass
        if done_ok is None and auto_switch and len(configs) > 2:
            backup_config = configs[2]
            backup_payload = payloads[2]
            logger.warning("Message Slot1/Slot2 并发均失败，切换到 Slot3 备用")
            try:
                resp = await _message_single_normal(request, backup_payload, path, backup_config)
            except HTTPException as exc:
                errors.append(exc)
            else:
                if resp.status_code < 400 and not getattr(resp, "_blocked", False):
                    done_ok = resp
                    done_config = backup_config
                    done_payload = backup_payload
                else:
                    errors.append(resp)
        if done_ok is not None:
            _log_selected_message_provider("并发备用" if done_config and done_config.get("slot") == 3 else "并发抢跑", False, done_config, done_payload)
            tokens = 0
            if "application/json" in done_ok.headers.get("content-type", ""):
                try:
                    tokens = extract_usage_tokens(done_ok.json())
                except ValueError:
                    tokens = 0
            await record_usage(tokens)
            return Response(content=done_ok.content, status_code=done_ok.status_code,
                            media_type=done_ok.headers.get("content-type", "application/json"))
        last = errors[-1] if errors else HTTPException(status_code=502, detail="All message providers failed")
        if isinstance(last, HTTPException):
            raise last
        if hasattr(last, "status_code") and hasattr(last, "content"):
            return Response(content=last.content, status_code=last.status_code,
                            media_type=getattr(last, "headers", {}).get("content-type", "application/json"))
        raise HTTPException(status_code=502, detail=f"All message providers failed: {last}")
    else:
        # 顺序模式
        for i, config in enumerate(configs):
            try:
                resp = await _message_single_normal(request, payloads[i], path, config)
            except HTTPException:
                if auto_switch and i < len(configs) - 1:
                    logger.warning("Message slot %s failed, switching to backup", config.get("slot"))
                    continue
                raise
            if resp.status_code < 400 and not getattr(resp, "_blocked", False):
                _log_selected_message_provider("顺序主备", False, config, payloads[i])
                tokens = 0
                if "application/json" in resp.headers.get("content-type", ""):
                    try:
                        tokens = extract_usage_tokens(resp.json())
                    except ValueError:
                        tokens = 0
                await record_usage(tokens)
                return Response(content=resp.content, status_code=resp.status_code,
                                media_type=resp.headers.get("content-type", "application/json"))
            if auto_switch and i < len(configs) - 1:
                logger.warning("Message slot %s returned %s, switching to backup", config.get("slot"), resp.status_code)
                continue
            return Response(content=resp.content, status_code=resp.status_code,
                            media_type=resp.headers.get("content-type", "application/json"))
        raise HTTPException(status_code=502, detail="All message providers failed")


async def _message_single_stream_open(request: Request, payload: dict, path: str, config: dict):
    """按 config 建立流式连接，沿用现有重试机制。
    返回 (upstream_cm, response, upstream_status, last_error_response) 或抛 HTTPException。"""
    base_url = config["base_url"]
    api_key = config["api_key"]
    target_url = _build_target_url(base_url, path)
    headers = _build_forward_headers(request, api_key, is_stream=True)
    retry_attempts = config.get("retry_attempts", RETRY_ATTEMPTS)
    logger.info("Message stream to %s using key %s slot=%s retry=%d", base_url, _mask_key(api_key), config.get("slot"), retry_attempts)

    last_error_response = None
    for attempt in range(1, retry_attempts + 1):
        upstream_cm = None
        try:
            upstream_cm = http_client.stream("POST", target_url, content=_json_bytes(payload), headers=headers)
            response = await upstream_cm.__aenter__()
        except httpx.PoolTimeout as exc:
            if attempt < retry_attempts:
                logger.warning("Message stream slot %s pool timeout, retry %d/%d: %s", config.get("slot"), attempt, retry_attempts, exc)
                await asyncio.sleep(_retry_delay_seconds(attempt))
                continue
            raise HTTPException(status_code=503, detail="Upstream connection pool is busy") from exc
        except httpx.TimeoutException as exc:
            if attempt < retry_attempts:
                logger.warning("Message stream slot %s timeout, retry %d/%d: %s", config.get("slot"), attempt, retry_attempts, exc)
                await asyncio.sleep(_retry_delay_seconds(attempt))
                continue
            raise HTTPException(status_code=504, detail=f"Upstream timeout: {exc}") from exc
        except httpx.RequestError as exc:
            if attempt < retry_attempts:
                logger.warning("Message stream slot %s request failed, retry %d/%d: %s", config.get("slot"), attempt, retry_attempts, exc)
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
            logger.warning("Message stream slot %s error %s body=%s", config.get("slot"), upstream_status, error_text[:500])
            last_error_response = JSONResponse(
                status_code=upstream_status,
                content={"error": {"status": upstream_status, "message": error_text}},
                media_type="application/json",
            )
            max_attempts_for_status = retry_attempts if upstream_status >= 500 else 1
            if attempt < max_attempts_for_status:
                await asyncio.sleep(_retry_delay_seconds(attempt))
                continue
            return None, None, upstream_status, last_error_response

        # 流式屏蔽词检测：预读前几个 chunk。
        # httpx 的流只能消费一次，因此保留同一个迭代器给后续响应继续读取。
        first_chunks = []
        first_text = ""
        blocked_kw = None
        stream_iter = response.aiter_bytes()
        try:
            async for chunk in stream_iter:
                first_chunks.append(chunk)
                first_text += chunk.decode("utf-8", errors="ignore")
                # 积累足够文本再检测（至少10字符）
                if len(first_text) >= 10:
                    break
        except Exception:
            pass
        blocked_kw = _contains_blocked_keyword(first_text)
        if blocked_kw:
            logger.warning(
                "Message stream slot %s 首段命中屏蔽词「%s」，retry %d/%d",
                config.get("slot"), blocked_kw, attempt, retry_attempts,
            )
            await upstream_cm.__aexit__(None, None, None)
            if attempt < retry_attempts:
                await asyncio.sleep(_retry_delay_seconds(attempt))
                continue
            last_error_response = JSONResponse(
                status_code=503,
                content={"error": {"status": 503, "message": f"响应命中屏蔽词"}},
                media_type="application/json",
            )
            return None, None, 503, last_error_response

        # 成功建流，包装 response 以包含已预读的 chunks，并继续使用同一个流迭代器
        response._prefetched_chunks = first_chunks
        response._stream_iter = stream_iter
        return upstream_cm, response, upstream_status, None

    return None, None, 0, last_error_response


async def _message_single_stream_open_result(request, payload, path, config):
    """包装 _message_single_stream_open，返回 (upstream_cm, response, status, error_response, exception, config, payload)。"""
    try:
        ucm, resp, status, err_resp = await _message_single_stream_open(request, payload, path, config)
        if ucm is not None:
            return ucm, resp, status, None, None, config, payload
        return None, None, status, err_resp, None, config, payload
    except (HTTPException, Exception) as exc:
        return None, None, 0, None, exc, config, payload


def _make_message_stream_response(upstream_cm, response, upstream_status):
    """从已打开的流创建 StreamingResponse。"""
    async def stream_generator():
        chunk_count = 0
        usage_tokens = 0
        text_buffer = ""
        try:
            # 先发出预读的 chunks（屏蔽词检测已通过）
            prefetched = getattr(response, "_prefetched_chunks", None) or []
            for chunk in prefetched:
                yield chunk
                chunk_count += 1
                text_buffer += chunk.decode("utf-8", errors="ignore")
                lines = text_buffer.splitlines(keepends=True)
                if lines and not lines[-1].endswith(("\n", "\r")):
                    text_buffer = lines.pop()
                else:
                    text_buffer = ""
                for line in lines:
                    usage_tokens += _extract_stream_usage_tokens(line)
            # 继续读取剩余流，必须使用预读阶段保存的同一个迭代器
            stream_iter = getattr(response, "_stream_iter", None)
            if stream_iter is None:
                stream_iter = response.aiter_bytes()
            async for chunk in stream_iter:
                yield chunk
                chunk_count += 1
                text_buffer += chunk.decode("utf-8", errors="ignore")
                lines = text_buffer.splitlines(keepends=True)
                if lines and not lines[-1].endswith(("\n", "\r")):
                    text_buffer = lines.pop()
                else:
                    text_buffer = ""
                for line in lines:
                    usage_tokens += _extract_stream_usage_tokens(line)
            if text_buffer:
                usage_tokens += _extract_stream_usage_tokens(text_buffer)
            await record_usage(usage_tokens)
            logger.info("Message stream completed, chunks=%d tokens=%d", chunk_count, usage_tokens)
        except asyncio.CancelledError:
            logger.info("Message stream client disconnected, chunks=%d", chunk_count)
            raise
        except httpx.RemoteProtocolError as exc:
            logger.warning("Message stream interrupted after %d chunks: %s", chunk_count, exc)
        except httpx.ReadError as exc:
            logger.warning("Message stream read error after %d chunks: %s", chunk_count, exc)
        except Exception as exc:
            logger.exception("Message stream forward failed after %d chunks: %s", chunk_count, exc)
            raise
        finally:
            await upstream_cm.__aexit__(None, None, None)

    return StreamingResponse(
        stream_generator(),
        status_code=upstream_status,
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no", "Connection": "keep-alive"},
    )


async def forward_message_stream(request: Request, payloads: list[dict], path: str, configs: list[dict]):
    """消息流式双路转发入口。"""
    concurrent = is_message_concurrent_enabled()
    auto_switch = is_message_auto_switch_enabled()

    if concurrent:
        race_count = min(2, len(configs))
        tasks = [
            asyncio.create_task(_message_single_stream_open_result(request, payloads[i], path, configs[i]))
            for i in range(race_count)
        ]
        winner_cm = None
        winner_resp = None
        winner_status = 0
        winner_config = None
        winner_payload = None
        errors = []
        to_close = []
        try:
            for coro in asyncio.as_completed(tasks):
                ucm, resp, status, err_resp, exc, cfg, request_payload = await coro
                if ucm is not None and winner_cm is None:
                    winner_cm = ucm
                    winner_resp = resp
                    winner_status = status
                    winner_config = cfg
                    winner_payload = request_payload
                elif ucm is not None:
                    to_close.append(ucm)
                else:
                    errors.append(err_resp or exc)
                if winner_cm is not None:
                    break
        finally:
            for t in tasks:
                if not t.done():
                    t.cancel()
            for t in tasks:
                try:
                    await t
                except (asyncio.CancelledError, Exception):
                    pass
            for cm in to_close:
                try:
                    await cm.__aexit__(None, None, None)
                except Exception:
                    pass

        if winner_cm is None and auto_switch and len(configs) > 2:
            backup_config = configs[2]
            backup_payload = payloads[2]
            logger.warning("Message stream Slot1/Slot2 并发均失败，切换到 Slot3 备用")
            try:
                ucm, resp, status, err_resp = await _message_single_stream_open(request, backup_payload, path, backup_config)
            except HTTPException as exc:
                errors.append(exc)
            else:
                if ucm is not None:
                    winner_cm = ucm
                    winner_resp = resp
                    winner_status = status
                    winner_config = backup_config
                    winner_payload = backup_payload
                else:
                    errors.append(err_resp)

        if winner_cm is not None:
            _log_selected_message_provider("并发备用" if winner_config and winner_config.get("slot") == 3 else "并发抢跑", True, winner_config, winner_payload)
            return _make_message_stream_response(winner_cm, winner_resp, winner_status)

        last = errors[-1] if errors else HTTPException(status_code=502, detail="All message providers failed")
        if isinstance(last, JSONResponse):
            return last
        if isinstance(last, HTTPException):
            raise last
        raise HTTPException(status_code=502, detail=f"All message providers failed: {last}")
    else:
        # 顺序模式
        for i, config in enumerate(configs):
            try:
                ucm, resp, status, err_resp = await _message_single_stream_open(request, payloads[i], path, config)
            except HTTPException:
                if auto_switch and i < len(configs) - 1:
                    logger.warning("Message stream slot %s failed, switching to backup", config.get("slot"))
                    continue
                raise
            if ucm is not None:
                _log_selected_message_provider("顺序主备", True, config, payloads[i])
                return _make_message_stream_response(ucm, resp, status)
            if auto_switch and i < len(configs) - 1:
                logger.warning("Message stream slot %s returned %s, switching to backup", config.get("slot"), status)
                continue
            return err_resp
        raise HTTPException(status_code=502, detail="All message providers failed")
