import hmac
import logging
from datetime import date, datetime, time as datetime_time, timedelta, timezone
from pathlib import Path
from urllib.parse import quote

import httpx
import time
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse

from core.access_keys import find_provider_key
from core.config import ANTHROPIC_MODEL_MAP, OPENAI_MODEL_MAP, PROXY_API_KEY
from core.config_manager import (
    get_active_provider,
    get_model_map,
    get_provider_by_id,
    get_provider_model_map,
    load_config_data,
    reset_provider_model_map,
    sanitize_archived_provider_references,
    save_config_data,
    save_global_model_map,
    set_provider_model_map,
)
from core.usage_stats import get_usage_keys, get_usage_stability, get_usage_stats
from core.forward.auth import verify_admin_api
from core.forward.gemini import build_gemini_url
from core.routes.access_keys import router as access_keys_router
from core.forward.proxy_manager import (
    DEFAULT_URL_AUTH_HEADER,
    DIRECT_ROUTE_ID,
    DIRECT_ROUTE_TYPE,
    SUPPORTED_PROXY_TYPES,
    normalize_url_gateway,
    proxy_manager,
    proxy_url_from_config,
    with_default_direct_route,
    wrap_via_url_proxy,
)

logger = logging.getLogger("ai_proxy_service")

STATIC_DIR = Path(__file__).resolve().parent.parent / "static"

router = APIRouter(dependencies=[Depends(verify_admin_api)])
router.include_router(access_keys_router)


@router.post("/api/verify-key")
async def verify_key(request: Request):
    body = await request.json()
    key = body.get("key", "")
    if isinstance(key, str) and key and PROXY_API_KEY and hmac.compare_digest(key.encode(), PROXY_API_KEY.encode()):
        return {"success": True}
    raise HTTPException(status_code=401, detail="Invalid API key")


@router.get("/api/config")
async def get_config():
    return JSONResponse(content=load_config_data())


def _proxy_test_failure(proxy_label: str, started: float, exc: Exception, *, unexpected: bool = False):
    elapsed = round((time.perf_counter() - started) * 1000)
    if unexpected:
        detail = f"{type(exc).__name__}: {str(exc).strip() or '未知错误'}"
        logger.exception("代理连通性测试出现未处理异常：%s，耗时=%dms", proxy_label, elapsed)
    else:
        error_type = type(exc).__name__
        error_message = str(exc).strip()
        detail = f"{error_type}: {error_message}" if error_message else error_type
        logger.warning("代理连通性测试失败：%s，耗时=%dms，异常=%s", proxy_label, elapsed, repr(exc))
    return JSONResponse(
        status_code=200,
        content={"ok": False, "latency_ms": elapsed, "message": detail[:300]},
    )


def _proxy_test_success(proxy_label: str, started: float, response: httpx.Response):
    elapsed = round((time.perf_counter() - started) * 1000)
    body_preview = response.text[:300].replace("\n", " ").replace("\r", " ")
    logger.info(
        "代理连通性测试完成：%s，状态=%d，耗时=%dms，响应=%s",
        proxy_label, response.status_code, elapsed, body_preview or "<empty>",
    )
    return {
        "ok": response.status_code < 500,
        "status_code": response.status_code,
        "latency_ms": elapsed,
        "message": f"HTTP {response.status_code}" if response.status_code < 500 else "代理返回服务端错误",
    }


@router.post("/api/proxies/test")
async def test_proxy(request: Request):
    item = await request.json()
    proxy_type = str(item.get("type") or "").lower()
    if proxy_type not in SUPPORTED_PROXY_TYPES:
        raise HTTPException(status_code=400, detail="Unsupported proxy type")

    if proxy_type == "url":
        gateway = normalize_url_gateway(str(item.get("server") or ""))
        if not gateway:
            raise HTTPException(status_code=400, detail="URL gateway must be absolute http(s) URL")
        proxy_label = f"url://{gateway}"
        test_url = wrap_via_url_proxy(gateway, "https://www.baidu.com")
        headers = {}
        token = str(item.get("password") or "").strip()
        if token:
            header_name = str(item.get("username") or "").strip() or DEFAULT_URL_AUTH_HEADER
            headers[header_name] = token
        logger.info("开始测试 URL 代理连通性：%s -> %s", proxy_label, test_url)
        started = time.perf_counter()
        try:
            async with httpx.AsyncClient(
                timeout=httpx.Timeout(12, connect=8),
                trust_env=False,
            ) as client:
                response = await client.get(test_url, headers=headers)
        except httpx.HTTPError as exc:
            return _proxy_test_failure(proxy_label, started, exc)
        except Exception as exc:
            return _proxy_test_failure(proxy_label, started, exc, unexpected=True)
        return _proxy_test_success(proxy_label, started, response)

    try:
        port = int(item.get("port"))
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=400, detail="Proxy port is invalid") from exc
    if not str(item.get("server") or "").strip() or not 1 <= port <= 65535:
        raise HTTPException(status_code=400, detail="Proxy server or port is invalid")
    proxy_label = f"{proxy_type}://{str(item.get('server') or '').strip()}:{port}"
    logger.info("开始测试代理连通性：%s", proxy_label)
    started = time.perf_counter()
    try:
        async with httpx.AsyncClient(
            proxy=proxy_url_from_config({**item, "port": port}),
            timeout=httpx.Timeout(12, connect=8),
            trust_env=False,
        ) as client:
            response = await client.get("https://www.baidu.com")
    except httpx.HTTPError as exc:
        return _proxy_test_failure(proxy_label, started, exc)
    except Exception as exc:
        return _proxy_test_failure(proxy_label, started, exc, unexpected=True)
    return _proxy_test_success(proxy_label, started, response)


@router.post("/api/config")
async def update_config(request: Request):
    data = await request.json()
    for provider in data.get("providers", []):
        if not isinstance(provider.get("key_rotation_enabled", False), bool):
            raise HTTPException(status_code=400, detail="服务商轮换 API Key 开关必须是布尔值")
    raw_routes = data.get("proxies")
    if raw_routes is not None and not isinstance(raw_routes, list):
        raise HTTPException(status_code=400, detail="Proxy routes must be a list")
    routes = with_default_direct_route(raw_routes)
    direct_count = 0
    enabled_count = 0
    for item in routes:
        if not isinstance(item, dict):
            raise HTTPException(status_code=400, detail="Proxy route must be an object")
        proxy_type = str(item.get("type") or "").lower()
        enabled = item.get("enabled", True)
        if not isinstance(enabled, bool):
            raise HTTPException(status_code=400, detail="Proxy route enabled state must be boolean")
        item["enabled"] = enabled
        if enabled:
            enabled_count += 1
        if proxy_type == DIRECT_ROUTE_TYPE:
            direct_count += 1
            item.clear()
            item.update({
                "id": DIRECT_ROUTE_ID,
                "name": "直连",
                "type": DIRECT_ROUTE_TYPE,
                "enabled": enabled,
            })
            continue
        if proxy_type not in SUPPORTED_PROXY_TYPES:
            raise HTTPException(status_code=400, detail="Unsupported proxy type")
        if not str(item.get("server") or "").strip():
            raise HTTPException(status_code=400, detail="Proxy server is required")
        if proxy_type == "url":
            gateway = normalize_url_gateway(str(item.get("server") or ""))
            if not gateway:
                raise HTTPException(status_code=400, detail="URL gateway must be absolute http(s) URL")
            item["server"] = gateway
            item["port"] = 0
            item["username"] = str(item.get("username") or "").strip() or DEFAULT_URL_AUTH_HEADER
            item["password"] = str(item.get("password") or "")
            continue
        try:
            port = int(item.get("port"))
        except (TypeError, ValueError) as exc:
            raise HTTPException(status_code=400, detail="Proxy port is invalid") from exc
        if not 1 <= port <= 65535:
            raise HTTPException(status_code=400, detail="Proxy port is invalid")
        item["port"] = port
    if direct_count != 1:
        raise HTTPException(status_code=400, detail="Exactly one direct route is required")
    if enabled_count == 0:
        raise HTTPException(status_code=400, detail="At least one route must be enabled")
    data["proxies"] = routes
    sanitize_archived_provider_references(data)
    save_config_data(data)
    proxy_manager.reset()
    logger.info("配置已更新，当前激活: %s", data.get("active_provider"))
    return JSONResponse(content=load_config_data())


@router.get("/api/usage-stats")
async def usage_stats(access_key_id: str = "all", timezone_offset_minutes: int = 0):
    if not -840 <= timezone_offset_minutes <= 840:
        raise HTTPException(status_code=422, detail="timezone_offset_minutes must be between -840 and 840")
    return JSONResponse(content=await get_usage_stats(access_key_id, timezone_offset_minutes))


@router.get("/api/usage/keys")
async def usage_keys():
    return {"items": await get_usage_keys()}


@router.get("/api/usage/stability")
async def usage_stability(
    start_date: str | None = None,
    end_date: str | None = None,
    model: str = "all",
    status: str = "all",
    page: int = 1,
    timezone_offset_minutes: int = 0,
    access_key_id: str = "all",
):
    try:
        start = date.fromisoformat(start_date) if start_date else None
        end = date.fromisoformat(end_date) if end_date else date.today()
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="start_date and end_date must use YYYY-MM-DD") from exc
    if start and start > end:
        raise HTTPException(status_code=422, detail="start_date must not be after end_date")
    if start and (end - start).days > 366:
        raise HTTPException(status_code=422, detail="date range must not exceed 366 days")
    if not -840 <= timezone_offset_minutes <= 840:
        raise HTTPException(status_code=422, detail="timezone_offset_minutes must be between -840 and 840")
    if status not in {"all", "success", "failed"}:
        raise HTTPException(status_code=422, detail="status must be all, success, or failed")
    client_timezone = timezone(timedelta(minutes=timezone_offset_minutes))
    start_time = (
        datetime.combine(start, datetime_time.min, tzinfo=client_timezone).astimezone(timezone.utc).isoformat()
        if start else None
    )
    end_time = datetime.combine(
        end + timedelta(days=1), datetime_time.min, tzinfo=client_timezone,
    ).astimezone(timezone.utc).isoformat()
    return JSONResponse(content=await get_usage_stability(start_time, end_time, model, status, page, access_key_id=access_key_id))


@router.get("/api/model-map")
async def get_model_map_api(provider: str = None, scope: str = None):
    if scope == "global":
        return JSONResponse(content=get_model_map())
    if provider:
        return JSONResponse(content=get_provider_model_map(provider))
    active = get_active_provider()
    provider_id = active["id"] if active else None
    return JSONResponse(content=get_provider_model_map(provider_id))


@router.post("/api/model-map")
async def update_model_map(request: Request, provider: str = None):
    new_map = await request.json()
    try:
        if provider:
            saved_map = set_provider_model_map(provider, new_map)
            logger.info("提供商 %s 的模型映射已更新: %s", provider, saved_map)
            return JSONResponse(content=saved_map)
        saved_map = save_global_model_map(new_map)
        logger.info("全局模型映射已更新: %s", saved_map)
        return JSONResponse(content=saved_map)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=f"Provider '{provider}' not found") from exc


@router.post("/api/model-map/reset")
async def reset_model_map(provider: str = None):
    if provider:
        reset_provider_model_map(provider)
        logger.info("提供商 %s 的模型映射已重置", provider)
        return JSONResponse(content=get_provider_model_map(provider))
    from core import config

    gemini_defaults = getattr(config, "GEMINI_MODEL_MAP", {
        "gemini-low": "gemini-2.5-flash-lite",
        "gemini-medium": "gemini-2.5-flash",
        "gemini-high": "gemini-2.5-pro",
    })
    default_map = {
        "gemini": {tier: gemini_defaults.get(f"gemini-{tier}", "") for tier in ("low", "medium", "high")},
        "openai": {
            tier.replace("openai-", ""): model
            for tier, model in OPENAI_MODEL_MAP.items()
        },
        "anthropic": {
            tier.replace("claude-", ""): model
            for tier, model in ANTHROPIC_MODEL_MAP.items()
        },
    }
    saved_map = save_global_model_map(default_map)
    logger.info("全局模型映射已重置为默认值: %s", saved_map)
    return JSONResponse(content=saved_map)


def _provider_active_key(provider_data: dict) -> str:
    keys = provider_data.get("keys", [])
    active_index = provider_data.get("active_key_index", 0)
    if 0 <= active_index < len(keys):
        entry = keys[active_index]
        return entry["key"] if isinstance(entry, dict) else entry
    return ""


def _provider_credentials(
    *,
    provider_id: str = "",
    provider_key_id: str = "",
    base_url: str = "",
    api_key: str = "",
) -> tuple[str, str, str]:
    if provider_id:
        provider_data = get_provider_by_id(provider_id, include_archived=True)
        if not provider_data:
            raise HTTPException(status_code=404, detail=f"Provider '{provider_id}' not found")
        base_url = str(provider_data.get("base_url") or "")
        if provider_key_id:
            api_key = find_provider_key(provider_data, provider_key_id)
            if not api_key:
                raise HTTPException(status_code=400, detail="指定的服务商 Key 已失效，请重新选择")
        else:
            api_key = _provider_active_key(provider_data)
        provider_label = provider_id
    else:
        base_url = str(base_url or "")
        provider_label = "未保存服务商"

    base_url = base_url.strip().rstrip("/")
    api_key = str(api_key or "").strip()
    try:
        parsed_url = httpx.URL(base_url)
    except Exception as exc:
        raise HTTPException(status_code=400, detail="Base URL 格式无效") from exc
    if parsed_url.scheme not in ("http", "https") or not parsed_url.host:
        raise HTTPException(status_code=400, detail="Base URL 必须是有效的 HTTP(S) 地址")

    if not api_key:
        raise HTTPException(status_code=400, detail="该服务商未配置可用的 API Key")

    return base_url, api_key, provider_label


async def _fetch_provider_models(base_url: str, api_key: str, provider_label: str) -> dict:
    models = {"openai_models": [], "anthropic_models": [], "gemini_models": []}
    failures = []
    succeeded = False
    async with httpx.AsyncClient(timeout=15.0) as client:
        try:
            resp = await client.get(f"{base_url}/v1/models", headers={"Authorization": f"Bearer {api_key}"})
            resp.raise_for_status()
            data = resp.json()
            for entry in data.get("data", []):
                model_id = entry.get("id", "") if isinstance(entry, dict) else str(entry)
                if model_id:
                    kind = "anthropic_models" if "claude" in model_id.lower() else "openai_models"
                    models[kind].append(model_id)
            succeeded = True
        except Exception as exc:
            failures.append(exc)

        try:
            url = build_gemini_url(base_url, "/v1beta/models")
            page_token = ""
            seen_tokens = set()
            native_models = set()
            while True:
                params = {"pageToken": page_token} if page_token else {}
                resp = await client.get(url, headers={"x-goog-api-key": api_key}, params=params)
                resp.raise_for_status()
                data = resp.json()
                for entry in data.get("models", []):
                    if not isinstance(entry, dict) or "generateContent" not in (entry.get("supportedGenerationMethods") or []):
                        continue
                    name = str(entry.get("name") or "").removeprefix("models/")
                    if name:
                        native_models.add(name)
                page_token = str(data.get("nextPageToken") or "")
                if not page_token:
                    break
                if page_token in seen_tokens:
                    raise ValueError("服务商重复返回模型分页标记")
                seen_tokens.add(page_token)
            models["gemini_models"] = sorted(native_models)
            succeeded = True
        except Exception as exc:
            failures.append(exc)

    if not succeeded:
        timeout = next((exc for exc in failures if isinstance(exc, httpx.TimeoutException)), None)
        status_error = next((exc for exc in failures if isinstance(exc, httpx.HTTPStatusError)), None)
        if timeout and not status_error:
            raise HTTPException(status_code=504, detail="请求服务商超时（15s）")
        if status_error:
            raise HTTPException(status_code=502, detail=f"服务商返回 {status_error.response.status_code}：{status_error.response.text[:300]}")
        raise HTTPException(status_code=502, detail=f"无法连接服务商：{failures[0]}")

    for kind in models:
        models[kind] = sorted(set(models[kind]))
    logger.info("服务商 %s 模型：openai=%d, anthropic=%d, gemini=%d", provider_label,
                len(models["openai_models"]), len(models["anthropic_models"]), len(models["gemini_models"]))
    return models


@router.get("/api/provider-models")
async def get_provider_models(provider: str, provider_key_id: str = ""):
    base_url, api_key, provider_label = _provider_credentials(provider_id=provider, provider_key_id=provider_key_id)
    return JSONResponse(content=await _fetch_provider_models(base_url, api_key, provider_label))


@router.post("/api/provider-models/discover")
async def discover_provider_models(request: Request):
    body = await request.json()
    base_url, api_key, provider_label = _provider_credentials(
        provider_id=str(body.get("provider") or "").strip(),
        base_url=body.get("base_url", ""),
        api_key=body.get("api_key", ""),
    )
    return JSONResponse(content=await _fetch_provider_models(base_url, api_key, provider_label))


MODEL_TEST_TIMEOUT = 60.0
MODEL_TEST_PROMPT = "hi"
OPENAI_TEST_ENDPOINTS = {"/v1/chat/completions", "/v1/responses"}


def _model_test_payload(api_type: str, endpoint: str, model: str) -> dict:
    if api_type == "gemini":
        return {
            "contents": [{"role": "user", "parts": [{"text": MODEL_TEST_PROMPT}]}],
            "generationConfig": {"maxOutputTokens": 16},
        }
    if api_type == "anthropic":
        return {
            "model": model,
            "max_tokens": 16,
            "messages": [{"role": "user", "content": MODEL_TEST_PROMPT}],
        }
    if endpoint == "/v1/responses":
        return {"model": model, "input": MODEL_TEST_PROMPT, "max_output_tokens": 16}
    return {
        "model": model,
        "max_tokens": 16,
        "messages": [{"role": "user", "content": MODEL_TEST_PROMPT}],
    }


def _model_test_headers(api_type: str, api_key: str) -> dict:
    if api_type == "gemini":
        return {"content-type": "application/json", "x-goog-api-key": api_key}
    if api_type == "anthropic":
        return {
            "content-type": "application/json",
            "x-api-key": api_key,
            "authorization": f"Bearer {api_key}",
            "anthropic-version": "2023-06-01",
        }
    return {"content-type": "application/json", "authorization": f"Bearer {api_key}"}


def _model_test_error_message(resp: httpx.Response) -> str:
    """Extract a short readable error message from an upstream failure response."""
    try:
        data = resp.json()
    except ValueError:
        return resp.text[:200].strip() or f"HTTP {resp.status_code}"
    error = data.get("error") if isinstance(data, dict) else None
    if isinstance(error, dict):
        message = error.get("message") or error.get("type")
        if message:
            return str(message)[:200]
    if isinstance(data, dict) and data.get("message"):
        return str(data["message"])[:200]
    return str(data)[:200]


@router.post("/api/provider-models/test")
async def test_provider_model(request: Request):
    body = await request.json()
    provider_id = str(body.get("provider") or "").strip()
    model = str(body.get("model") or "").strip()
    api_type = str(body.get("api_type") or "openai").strip().lower()
    endpoint = str(body.get("endpoint") or "").strip()

    if not model:
        raise HTTPException(status_code=400, detail="model 不能为空")
    if api_type not in ("openai", "anthropic", "gemini"):
        raise HTTPException(status_code=400, detail="api_type must be openai, anthropic or gemini")
    if api_type == "gemini":
        model = model.removeprefix("models/")
        if not model:
            raise HTTPException(status_code=400, detail="model 不能为空")
        endpoint = f"/v1beta/models/{quote(model, safe='-._~')}:generateContent"
    elif api_type == "anthropic":
        endpoint = "/v1/messages"
    elif endpoint not in OPENAI_TEST_ENDPOINTS:
        endpoint = "/v1/chat/completions"

    base_url, api_key, provider_label = _provider_credentials(
        provider_id=provider_id,
        base_url=body.get("base_url", ""),
        api_key=body.get("api_key", ""),
    )
    url = build_gemini_url(base_url, endpoint) if api_type == "gemini" else base_url + endpoint
    payload = _model_test_payload(api_type, endpoint, model)
    headers = _model_test_headers(api_type, api_key)

    logger.info("开始测试服务商模型：%s / %s -> %s", provider_label, model, url)
    started = time.perf_counter()
    try:
        async with httpx.AsyncClient(timeout=MODEL_TEST_TIMEOUT) as client:
            resp = await client.post(url, json=payload, headers=headers)
            # 部分推理模型不接受 max_tokens，改用 max_completion_tokens 重试一次。
            if api_type == "openai" and resp.status_code >= 400 and "max_tokens" in resp.text and "max_completion_tokens" in resp.text:
                retry_payload = {k: v for k, v in payload.items() if k != "max_tokens"}
                retry_payload["max_completion_tokens"] = 16
                resp = await client.post(url, json=retry_payload, headers=headers)
    except httpx.TimeoutException:
        elapsed = round((time.perf_counter() - started) * 1000)
        logger.warning("模型测试超时：%s / %s，耗时=%dms", provider_label, model, elapsed)
        return JSONResponse(content={"ok": False, "latency_ms": elapsed, "message": f"请求超时（{int(MODEL_TEST_TIMEOUT)}s）"})
    except Exception as exc:
        elapsed = round((time.perf_counter() - started) * 1000)
        logger.warning("模型测试失败：%s / %s，异常=%s", provider_label, model, repr(exc))
        return JSONResponse(content={"ok": False, "latency_ms": elapsed, "message": f"无法连接服务商：{exc}"[:200]})

    elapsed = round((time.perf_counter() - started) * 1000)
    if resp.status_code >= 400:
        message = _model_test_error_message(resp)
        logger.warning("模型测试返回 %d：%s / %s，耗时=%dms，%s", resp.status_code, provider_label, model, elapsed, message)
        return JSONResponse(content={
            "ok": False,
            "status_code": resp.status_code,
            "latency_ms": elapsed,
            "message": f"HTTP {resp.status_code}：{message}",
        })

    logger.info("模型测试成功：%s / %s，耗时=%dms", provider_label, model, elapsed)
    return JSONResponse(content={
        "ok": True,
        "status_code": resp.status_code,
        "latency_ms": elapsed,
        "message": f"可用（{elapsed}ms）",
    })


@router.get("/favicon.ico", include_in_schema=False)
async def favicon():
    return FileResponse(str(STATIC_DIR / "favicon.ico"), media_type="image/x-icon")


@router.get("/admin")
@router.get("/admin/usage")
@router.get("/admin/proxy")
@router.get("/admin/chat")
@router.get("/admin/keys")
async def admin_page():
    return FileResponse(str(STATIC_DIR / "index.html"))
