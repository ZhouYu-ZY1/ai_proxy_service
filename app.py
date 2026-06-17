import logging
import os
from contextlib import asynccontextmanager

import httpx
import uvicorn
from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from config import HOST, PORT, REQUEST_TIMEOUT, OPENAI_MODEL_MAP, ANTHROPIC_MODEL_MAP, PROXY_API_KEY
from utils.forward import (
    close_http_client, forward_image_form, forward_image_normal, forward_normal, forward_stream, init_http_client,
    forward_message_normal, forward_message_stream,
    verify_anthropic_auth, verify_openai_auth, IMAGE_BACKUP_DIR,
)
from utils.config_manager import load_config_data, save_config_data, get_model_map, get_active_provider, get_active_image_base_url_and_key, get_provider_model_map, set_provider_model_map, save_global_model_map, reset_provider_model_map, get_provider_by_id, get_active_message_provider_configs
from utils.model import prepare_anthropic_body, prepare_openai_body
from utils.usage_stats import get_usage_stats

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
logger = logging.getLogger("ai_proxy_service")


# ==================== 生命周期 ====================

@asynccontextmanager
async def lifespan(app: FastAPI):
    init_http_client(REQUEST_TIMEOUT)
    logger.info("AI 代理服务启动：http://%s:%s", HOST, PORT)
    logger.info("配置管理页面：http://%s:%s/admin", HOST, PORT)
    logger.info("支持接口：/v1/chat/completions、/v1/responses、/v1/messages、/v1/images/generations、/v1/images/edits")
    logger.info("对外模型：openai-low/medium/high、claude-low/medium/high")
    yield
    await close_http_client()
    logger.info("AI 代理服务已关闭")


app = FastAPI(lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


# ==================== 模型列表 ====================

MODEL_LIST = [
    {"id": "openai-low", "object": "model", "owned_by": "ai-proxy-service"},
    {"id": "openai-medium", "object": "model", "owned_by": "ai-proxy-service"},
    {"id": "openai-high", "object": "model", "owned_by": "ai-proxy-service"},
    {"id": "claude-low", "object": "model", "owned_by": "ai-proxy-service"},
    {"id": "claude-medium", "object": "model", "owned_by": "ai-proxy-service"},
    {"id": "claude-high", "object": "model", "owned_by": "ai-proxy-service"},
]


# ==================== 代理路由 ====================

@app.get("/health")
async def health():
    return {"status": "ok"}


@app.get("/v1/models")
async def list_models():
    return {"object": "list", "data": MODEL_LIST}


def _prepare_openai_payloads(body: dict, configs: list[dict]) -> list[dict]:
    """为每个消息槽位准备 OpenAI payload。"""
    payloads = []
    for cfg in configs:
        override_model = cfg.get("model") or None
        provider = cfg.get("provider")
        payload, _ = prepare_openai_body(body, provider=provider, override_model=override_model)
        payloads.append(payload)
    return payloads


def _prepare_anthropic_payloads(body: dict, configs: list[dict]) -> list[dict]:
    """为每个消息槽位准备 Anthropic payload。"""
    payloads = []
    for cfg in configs:
        override_model = cfg.get("model") or None
        provider = cfg.get("provider")
        process_system = cfg.get("process_system_prompt", False)
        payload, _ = prepare_anthropic_body(body, process_system_prompt=process_system, provider=provider, override_model=override_model)
        payloads.append(payload)
    return payloads


@app.post("/v1/chat/completions")
async def chat_completions(request: Request, authorization: str = Header(default="")):
    verify_openai_auth(authorization)
    body = await request.json()
    msg_configs = get_active_message_provider_configs()
    if len(msg_configs) >= 2:
        msg_configs = msg_configs[:3]
        try:
            payloads = _prepare_openai_payloads(body, msg_configs)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        is_stream = body.get("stream", False)
        logger.info(
            "收到 OpenAI 兼容请求（多路），请求模型 %s -> Slot1 %s / Slot2 %s / Slot3 %s，流式 %s",
            body.get("model"), payloads[0].get("model"), payloads[1].get("model"),
            payloads[2].get("model") if len(payloads) > 2 else "", is_stream,
        )
        if is_stream:
            return await forward_message_stream(request, payloads, "/v1/chat/completions", msg_configs)
        return await forward_message_normal(request, payloads, "/v1/chat/completions", msg_configs)
    try:
        payload, target_model = prepare_openai_body(body)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    is_stream = payload.get("stream", False)
    logger.info("收到 OpenAI 兼容请求，模型 %s -> %s，流式 %s", body.get("model"), target_model, is_stream)
    if is_stream:
        return await forward_stream(request, payload, "/v1/chat/completions")
    return await forward_normal(request, payload, "/v1/chat/completions")


@app.post("/v1/responses")
async def responses(request: Request, authorization: str = Header(default="")):
    verify_openai_auth(authorization)
    body = await request.json()
    msg_configs = get_active_message_provider_configs()
    if len(msg_configs) >= 2:
        msg_configs = msg_configs[:3]
        try:
            payloads = _prepare_openai_payloads(body, msg_configs)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        is_stream = body.get("stream", False)
        logger.info(
            "收到 OpenAI Responses 请求（多路），请求模型 %s -> Slot1 %s / Slot2 %s / Slot3 %s，流式 %s",
            body.get("model"), payloads[0].get("model"), payloads[1].get("model"),
            payloads[2].get("model") if len(payloads) > 2 else "", is_stream,
        )
        if is_stream:
            return await forward_message_stream(request, payloads, "/v1/responses", msg_configs)
        return await forward_message_normal(request, payloads, "/v1/responses", msg_configs)
    try:
        payload, target_model = prepare_openai_body(body)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    is_stream = payload.get("stream", False)
    logger.info("收到 OpenAI Responses 请求，模型 %s -> %s，流式 %s", body.get("model"), target_model, is_stream)
    if is_stream:
        return await forward_stream(request, payload, "/v1/responses")
    return await forward_normal(request, payload, "/v1/responses")


@app.post("/v1/messages")
async def messages(request: Request, x_api_key: str = Header(default=""), authorization: str = Header(default="")):
    verify_anthropic_auth(x_api_key, authorization)
    body = await request.json()
    msg_configs = get_active_message_provider_configs()
    if len(msg_configs) >= 2:
        msg_configs = msg_configs[:3]
        try:
            payloads = _prepare_anthropic_payloads(body, msg_configs)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        is_stream = body.get("stream", False)
        logger.info(
            "收到 Anthropic 兼容请求（多路），请求模型 %s -> Slot1 %s / Slot2 %s / Slot3 %s，流式 %s",
            body.get("model"), payloads[0].get("model"), payloads[1].get("model"),
            payloads[2].get("model") if len(payloads) > 2 else "", is_stream,
        )
        if is_stream:
            return await forward_message_stream(request, payloads, "/v1/messages", msg_configs)
        return await forward_message_normal(request, payloads, "/v1/messages", msg_configs)
    provider = get_active_provider()
    process_system = provider.get("process_system_prompt", False) if provider else False
    try:
        payload, target_model = prepare_anthropic_body(body, process_system_prompt=process_system)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    is_stream = payload.get("stream", False)
    logger.info("收到 Anthropic 兼容请求，模型 %s -> %s，流式 %s", body.get("model"), target_model, is_stream)
    if is_stream:
        return await forward_stream(request, payload, "/v1/messages")
    return await forward_normal(request, payload, "/v1/messages")

@app.post("/v1/messages/count_tokens")
async def count_tokens(request: Request, x_api_key: str = Header(default=""), authorization: str = Header(default="")):
    verify_anthropic_auth(x_api_key, authorization)
    body = await request.json()
    provider = get_active_provider()
    process_system = provider.get("process_system_prompt", False) if provider else False
    try:
        payload, _ = prepare_anthropic_body(body, process_system_prompt=process_system)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    logger.info("收到 token 计数请求，模型 %s", body.get("model"))
    return await forward_normal(request, payload, "/v1/messages/count_tokens")


@app.post("/v1/images/generations")
async def image_generations(request: Request, authorization: str = Header(default="")):
    verify_openai_auth(authorization)
    body = await request.json()
    model = body.get("model", "unknown")
    task_id = body.get("task_id")  # 客户端传递的 UUID
    logger.info("收到图像生成请求，模型 %s, 任务ID %s", model, task_id)
    return await forward_image_normal(request, body, "/v1/images/generations",
                                      getter=get_active_image_base_url_and_key)


@app.post("/v1/images/edits")
async def image_edits(request: Request, authorization: str = Header(default="")):
    verify_openai_auth(authorization)
    logger.info("收到图像编辑请求")
    return await forward_image_form(request, "/v1/images/edits",
                                    getter=get_active_image_base_url_and_key)


# ==================== 配置管理 API ====================

@app.post("/api/verify-key")
async def verify_key(request: Request):
    body = await request.json()
    key = body.get("key", "")
    if key == PROXY_API_KEY:
        return {"success": True}
    raise HTTPException(status_code=401, detail="Invalid API key")


@app.get("/api/config")
async def get_config():
    return JSONResponse(content=load_config_data())


@app.post("/api/config")
async def update_config(request: Request):
    data = await request.json()
    save_config_data(data)
    logger.info("配置已更新，当前激活: %s", data.get("active_provider"))
    return JSONResponse(content=load_config_data())


@app.get("/api/usage-stats")
async def usage_stats():
    return JSONResponse(content=await get_usage_stats())


@app.get("/api/model-map")
async def get_model_map_api(provider: str = None):
    if provider:
        return JSONResponse(content=get_provider_model_map(provider))
    active = get_active_provider()
    provider_id = active["id"] if active else None
    return JSONResponse(content=get_provider_model_map(provider_id))


@app.post("/api/model-map")
async def update_model_map(request: Request, provider: str = None):
    new_map = await request.json()
    if provider:
        set_provider_model_map(provider, new_map)
        logger.info("提供商 %s 的模型映射已更新: %s", provider, new_map)
        return JSONResponse(content=get_provider_model_map(provider))
    save_global_model_map(new_map)
    logger.info("全局模型映射已更新: %s", new_map)
    return JSONResponse(content=get_model_map())


@app.post("/api/model-map/reset")
async def reset_model_map(provider: str = None):
    from config import OPENAI_MODEL_MAP, ANTHROPIC_MODEL_MAP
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


@app.get("/api/provider-models")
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


# ==================== 管理页面 ====================

STATIC_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "utils", "static")


@app.get("/favicon.ico", include_in_schema=False)
async def favicon():
    return FileResponse(os.path.join(STATIC_DIR, "favicon.ico"), media_type="image/x-icon")


@app.get("/admin")
@app.get("/admin/usage")
@app.get("/admin/chat")
async def admin_page():
    return FileResponse(os.path.join(STATIC_DIR, "index.html"))



app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

@app.get("/v1/images/task/{task_id}")
async def get_image_by_task_id(task_id: str, authorization: str = Header(default="")):
    """根据任务ID查找并返回图片"""
    verify_openai_auth(authorization)

    # 在备份目录中查找包含该 task_id 的文件
    # 目录结构：ai_image/{YYYY-MM-DD}/{task_id}_{index}.png
    import base64
    from datetime import datetime

    if not IMAGE_BACKUP_DIR.exists():
        raise HTTPException(status_code=404, detail="Backup directory not found")

    # 只查找当天的文件
    date_str = datetime.now().strftime("%Y-%m-%d")
    date_dir = IMAGE_BACKUP_DIR / date_str

    if not date_dir.exists():
        raise HTTPException(status_code=404, detail="Image not found for this task_id")

    patterns = [f"{task_id}_*.png", f"{task_id}_1_*.png", f"{task_id}_2_*.png"]
    found_files = []
    for pattern in patterns:
        found_files.extend(date_dir.glob(pattern))

    if not found_files:
        raise HTTPException(status_code=404, detail="Image not found for this task_id")

    file_path = sorted(found_files, key=lambda item: item.stat().st_mtime, reverse=True)[0]
    image_bytes = file_path.read_bytes()

    return JSONResponse(content={
        "task_id": task_id,
        "filename": file_path.name,
        "b64_json": base64.b64encode(image_bytes).decode(),
        "created_at": int(file_path.stat().st_mtime * 1000)
    })


if __name__ == "__main__":
    uvicorn.run("app:app", host=HOST, port=PORT, log_level="info")
