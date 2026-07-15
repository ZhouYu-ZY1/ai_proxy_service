import logging
from datetime import date
from pathlib import Path

import httpx
import time
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse

from core.config import ANTHROPIC_MODEL_MAP, OPENAI_MODEL_MAP, PROXY_API_KEY
from core.config_manager import (
    get_active_provider,
    get_model_map,
    get_provider_by_id,
    get_provider_model_map,
    load_config_data,
    reset_provider_model_map,
    save_config_data,
    save_global_model_map,
    set_provider_model_map,
)
from core.usage_stats import get_usage_stability, get_usage_stats
from core.forward.proxy_manager import (
    DEFAULT_URL_AUTH_HEADER,
    SUPPORTED_PROXY_TYPES,
    normalize_url_gateway,
    proxy_manager,
    proxy_url_from_config,
    wrap_via_url_proxy,
)

logger = logging.getLogger("ai_proxy_service")

STATIC_DIR = Path(__file__).resolve().parent.parent / "static"

router = APIRouter()


@router.post("/api/verify-key")
async def verify_key(request: Request):
    body = await request.json()
    key = body.get("key", "")
    if key == PROXY_API_KEY:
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
    for item in data.get("proxies") or []:
        proxy_type = str(item.get("type") or "").lower()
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
    save_config_data(data)
    proxy_manager.reset()
    logger.info("配置已更新，当前激活: %s", data.get("active_provider"))
    return JSONResponse(content=load_config_data())


@router.get("/api/usage-stats")
async def usage_stats():
    return JSONResponse(content=await get_usage_stats())


@router.get("/api/usage/stability")
async def usage_stability(
    start_date: str | None = None,
    end_date: str | None = None,
    model: str = "all",
    status: str = "all",
    page: int = 1,
):
    try:
        start = date.fromisoformat(start_date) if start_date else date.today()
        end = date.fromisoformat(end_date) if end_date else date.today()
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="start_date and end_date must use YYYY-MM-DD") from exc
    if start > end:
        raise HTTPException(status_code=422, detail="start_date must not be after end_date")
    if (end - start).days > 366:
        raise HTTPException(status_code=422, detail="date range must not exceed 366 days")
    if status not in {"all", "success", "failed"}:
        raise HTTPException(status_code=422, detail="status must be all, success, or failed")
    return JSONResponse(content=await get_usage_stability(start.isoformat(), end.isoformat(), model, status, page))


@router.get("/api/model-map")
async def get_model_map_api(provider: str = None):
    if provider:
        return JSONResponse(content=get_provider_model_map(provider))
    active = get_active_provider()
    provider_id = active["id"] if active else None
    return JSONResponse(content=get_provider_model_map(provider_id))


@router.post("/api/model-map")
async def update_model_map(request: Request, provider: str = None):
    new_map = await request.json()
    if provider:
        set_provider_model_map(provider, new_map)
        logger.info("提供商 %s 的模型映射已更新: %s", provider, new_map)
        return JSONResponse(content=get_provider_model_map(provider))
    save_global_model_map(new_map)
    logger.info("全局模型映射已更新: %s", new_map)
    return JSONResponse(content=get_model_map())


@router.post("/api/model-map/reset")
async def reset_model_map(provider: str = None):
    if provider:
        reset_provider_model_map(provider)
        logger.info("提供商 %s 的模型映射已重置", provider)
        return JSONResponse(content=get_provider_model_map(provider))
    default_map = {
        "openai": {
            tier.replace("openai-", ""): model
            for tier, model in OPENAI_MODEL_MAP.items()
        },
        "anthropic": {
            tier.replace("claude-", ""): model
            for tier, model in ANTHROPIC_MODEL_MAP.items()
        },
    }
    save_global_model_map(default_map)
    logger.info("全局模型映射已重置为默认值: %s", default_map)
    return JSONResponse(content=default_map)


@router.get("/api/provider-models")
async def get_provider_models(provider: str):
    provider_data = get_provider_by_id(provider)
    if not provider_data:
        raise HTTPException(status_code=404, detail=f"Provider '{provider}' not found")

    base_url = provider_data.get("base_url", "").rstrip("/")
    keys = provider_data.get("keys", [])
    active_index = provider_data.get("active_key_index", 0)
    if 0 <= active_index < len(keys):
        entry = keys[active_index]
        api_key = entry["key"] if isinstance(entry, dict) else entry
    else:
        api_key = ""

    if not api_key:
        raise HTTPException(status_code=400, detail="该服务商未配置可用的 API Key")

    url = f"{base_url}/v1/models"
    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.get(url, headers={"Authorization": f"Bearer {api_key}"})
        resp.raise_for_status()
        data = resp.json()
    except httpx.TimeoutException:
        raise HTTPException(status_code=504, detail="请求服务商超时（15s）")
    except httpx.HTTPStatusError as e:
        raise HTTPException(status_code=502, detail=f"服务商返回 {e.response.status_code}：{e.response.text[:300]}")
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"无法连接服务商：{e}")

    openai_models, anthropic_models = [], []
    for m in data.get("data", []):
        model_id = m.get("id", "") if isinstance(m, dict) else str(m)
        if not model_id:
            continue
        if "claude" in model_id.lower():
            anthropic_models.append(model_id)
        else:
            openai_models.append(model_id)

    logger.info("服务商 %s 模型：openai=%d, anthropic=%d", provider, len(openai_models), len(anthropic_models))
    return JSONResponse(content={
        "openai_models": sorted(openai_models),
        "anthropic_models": sorted(anthropic_models),
    })


@router.get("/favicon.ico", include_in_schema=False)
async def favicon():
    return FileResponse(str(STATIC_DIR / "favicon.ico"), media_type="image/x-icon")


@router.get("/admin")
@router.get("/admin/usage")
@router.get("/admin/proxy")
@router.get("/admin/chat")
async def admin_page():
    return FileResponse(str(STATIC_DIR / "index.html"))
