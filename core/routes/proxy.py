import logging
from functools import wraps

from fastapi import APIRouter, Header, HTTPException, Request

from core.config import REQUEST_TIMEOUT
from core.config_manager import (
    get_active_image_base_url_and_key,
    get_active_openai_provider_configs,
    get_active_anthropic_provider_configs,
    get_active_provider,
    is_message_non_stream_enabled,
)
from core.forward import (
    forward_image_form,
    forward_image_normal,
    forward_message_normal,
    forward_message_stream,
    forward_message_stream_as_normal,
    forward_normal,
    forward_stream,
    verify_anthropic_auth,
    verify_openai_auth,
)
from core.model import prepare_anthropic_body, prepare_openai_body
from core.forward.proxy_manager import ProxyRoute, proxy_manager
from core.token_counter import count_input_tokens
from core.access_keys import models_for_access_key, resolve_provider_configs
from core.forward.auth import set_access_key_audit, verify_general_auth

logger = logging.getLogger("ai_proxy_service")

router = APIRouter()


def _editable_chat(handler):
    """The desktop worker may replace execution; ordinary service calls run directly."""
    @wraps(handler)
    async def run(request: Request, *args, **kwargs):
        control = getattr(request.state, 'desktop_edit', None)
        if control is None:
            return await handler(request, *args, **kwargs)
        return await control.run(lambda current: handler(current, *args, **kwargs), request)
    return run


def _active_provider_stream_config() -> list[dict]:
    provider = get_active_provider()
    if not provider:
        raise HTTPException(status_code=502, detail="No active message provider")
    keys = provider.get("keys", [])
    index = provider.get("active_message_key_index", provider.get("active_key_index", 0))
    entry = keys[index] if 0 <= index < len(keys) else ""
    api_key = entry.get("key", "") if isinstance(entry, dict) else entry
    return [{
        "provider_id": provider["id"], "provider": provider, "base_url": provider.get("base_url", ""),
        "api_key": api_key, "slot": 1, "retry_attempts": provider.get("retry_attempts", 3),
        "timeout_seconds": REQUEST_TIMEOUT,
    }]


async def _forward_chat_with_proxy(request: Request, operation):
    """Run one chat request over each candidate route, preserving route per attempt."""
    last_response = None
    last_error = None
    candidates = proxy_manager.candidates()
    for route in candidates:
        request.state.proxy_route = route
        logger.info("聊天请求线路：%s", route.name)
        try:
            response = await operation()
        except HTTPException as exc:
            last_error = exc
            logger.warning("聊天线路 %s 失败：%s", route.name, exc.detail)
            continue
        if getattr(response, "status_code", 502) < 400:
            return response
        last_response = response
        logger.warning("聊天线路 %s 返回 %s，尝试下一线路", route.name, response.status_code)
    if last_response is not None:
        return last_response
    if last_error is not None:
        raise last_error
    raise HTTPException(status_code=502, detail="No upstream route available")

MODEL_LIST = [
    {"id": "openai-low", "object": "model", "owned_by": "ai-proxy-service"},
    {"id": "openai-medium", "object": "model", "owned_by": "ai-proxy-service"},
    {"id": "openai-high", "object": "model", "owned_by": "ai-proxy-service"},
    {"id": "claude-low", "object": "model", "owned_by": "ai-proxy-service"},
    {"id": "claude-medium", "object": "model", "owned_by": "ai-proxy-service"},
    {"id": "claude-high", "object": "model", "owned_by": "ai-proxy-service"},
]


def _prepare_openai_payloads(body: dict, configs: list[dict]) -> list[dict]:
    payloads = []
    for cfg in configs:
        override_model = cfg.get("model") or None
        provider = cfg.get("provider")
        payload, _ = prepare_openai_body(body, provider=provider, override_model=override_model)
        payloads.append(payload)
    return payloads


def _prepare_anthropic_payloads(body: dict, configs: list[dict]) -> list[dict]:
    payloads = []
    for cfg in configs:
        override_model = cfg.get("model") or None
        provider = cfg.get("provider")
        process_system = cfg.get("process_system_prompt", False)
        payload, _ = prepare_anthropic_body(body, process_system_prompt=process_system, provider=provider, override_model=override_model)
        payloads.append(payload)
    return payloads


def _set_audit_request_metadata(request: Request, body: dict, input_tokens: int) -> None:
    request.state.audit_client_stream = bool(body.get("stream", False))
    request.state.audit_input_tokens = max(int(input_tokens or 0), 0)


def _request_provider_configs(request: Request, access_key: dict | None, protocol: str) -> list[dict]:
    if access_key is not None:
        request.state.audit_access_key_id = access_key["id"]
        request.state.audit_access_key_name = access_key["name"]
        return resolve_provider_configs(access_key, protocol)
    return get_active_anthropic_provider_configs() if protocol == "anthropic" else get_active_openai_provider_configs()


@router.get("/health")
async def health():
    return {"status": "ok"}


@router.get("/v1/models")
async def list_models(authorization: str = Header(default=""), x_api_key: str = Header(default="")):
    access_key = verify_anthropic_auth(x_api_key, authorization)
    return {"object": "list", "data": MODEL_LIST if access_key is None else models_for_access_key(access_key)}


@router.post("/v1/chat/completions")
@_editable_chat
async def chat_completions(request: Request, authorization: str = Header(default="")):
    access_key = verify_openai_auth(authorization)
    set_access_key_audit(request, access_key)
    body = await request.json()
    request.state.audit_model = str(body.get("model") or "unknown")
    api_type = "openai"
    input_tokens = count_input_tokens(body, api_type)
    _set_audit_request_metadata(request, body, input_tokens)
    msg_configs = _request_provider_configs(request, access_key, api_type)
    if msg_configs:
        msg_configs = msg_configs[:2]
        try:
            payloads = _prepare_openai_payloads(body, msg_configs)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        is_stream = body.get("stream", False)
        logger.info(
            "收到 OpenAI 兼容请求（Slot），请求模型 %s -> %s，流式 %s",
            body.get("model"), [payload.get("model") for payload in payloads], is_stream,
        )
        if is_stream:
            return await _forward_chat_with_proxy(request, lambda: forward_message_stream(request, payloads, "/v1/chat/completions", msg_configs, api_type=api_type, input_tokens=input_tokens))
        if not is_message_non_stream_enabled():
            for payload in payloads:
                payload["stream"] = True
            logger.info("客户端非流式请求改走上游流式汇总")
            return await _forward_chat_with_proxy(request, lambda: forward_message_stream_as_normal(request, payloads, "/v1/chat/completions", msg_configs, api_type=api_type, input_tokens=input_tokens))
        return await _forward_chat_with_proxy(request, lambda: forward_message_normal(request, payloads, "/v1/chat/completions", msg_configs, api_type=api_type, input_tokens=input_tokens))
    try:
        payload, target_model = prepare_openai_body(body)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    is_stream = payload.get("stream", False)
    request.state.audit_model = str(target_model or "unknown")
    logger.info("收到 OpenAI 兼容请求，模型 %s -> %s，流式 %s", body.get("model"), target_model, is_stream)
    if is_stream:
        return await _forward_chat_with_proxy(request, lambda: forward_stream(request, payload, "/v1/chat/completions", api_type=api_type, input_tokens=input_tokens))
    if not is_message_non_stream_enabled():
        payload["stream"] = True
        logger.info("客户端非流式请求改走上游流式汇总")
        return await _forward_chat_with_proxy(request, lambda: forward_message_stream_as_normal(
            request, [payload], "/v1/chat/completions", _active_provider_stream_config(),
            api_type=api_type, input_tokens=input_tokens,
        ))
    return await _forward_chat_with_proxy(request, lambda: forward_normal(request, payload, "/v1/chat/completions", api_type=api_type, input_tokens=input_tokens))


@router.post("/v1/responses")
@_editable_chat
async def responses(request: Request, authorization: str = Header(default="")):
    access_key = verify_openai_auth(authorization)
    set_access_key_audit(request, access_key)
    body = await request.json()
    request.state.audit_model = str(body.get("model") or "unknown")
    api_type = "openai"
    input_tokens = count_input_tokens(body, api_type)
    _set_audit_request_metadata(request, body, input_tokens)
    msg_configs = _request_provider_configs(request, access_key, api_type)
    if msg_configs:
        msg_configs = msg_configs[:2]
        try:
            payloads = _prepare_openai_payloads(body, msg_configs)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        is_stream = body.get("stream", False)
        logger.info(
            "收到 OpenAI Responses 请求（Slot），请求模型 %s -> %s，流式 %s",
            body.get("model"), [payload.get("model") for payload in payloads], is_stream,
        )
        if is_stream:
            return await _forward_chat_with_proxy(request, lambda: forward_message_stream(request, payloads, "/v1/responses", msg_configs, api_type=api_type, input_tokens=input_tokens))
        if not is_message_non_stream_enabled():
            for payload in payloads:
                payload["stream"] = True
            logger.info("客户端非流式请求改走上游流式汇总")
            return await _forward_chat_with_proxy(request, lambda: forward_message_stream_as_normal(request, payloads, "/v1/responses", msg_configs, api_type=api_type, input_tokens=input_tokens))
        return await _forward_chat_with_proxy(request, lambda: forward_message_normal(request, payloads, "/v1/responses", msg_configs, api_type=api_type, input_tokens=input_tokens))
    try:
        payload, target_model = prepare_openai_body(body)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    is_stream = payload.get("stream", False)
    request.state.audit_model = str(target_model or "unknown")
    logger.info("收到 OpenAI Responses 请求，模型 %s -> %s，流式 %s", body.get("model"), target_model, is_stream)
    if is_stream:
        return await _forward_chat_with_proxy(request, lambda: forward_stream(request, payload, "/v1/responses", api_type=api_type, input_tokens=input_tokens))
    if not is_message_non_stream_enabled():
        payload["stream"] = True
        logger.info("客户端非流式请求改走上游流式汇总")
        return await _forward_chat_with_proxy(request, lambda: forward_message_stream_as_normal(
            request, [payload], "/v1/responses", _active_provider_stream_config(),
            api_type=api_type, input_tokens=input_tokens,
        ))
    return await _forward_chat_with_proxy(request, lambda: forward_normal(request, payload, "/v1/responses", api_type=api_type, input_tokens=input_tokens))


@router.post("/v1/messages")
@_editable_chat
async def messages(request: Request, x_api_key: str = Header(default=""), authorization: str = Header(default="")):
    access_key = verify_anthropic_auth(x_api_key, authorization)
    set_access_key_audit(request, access_key)
    body = await request.json()
    request.state.audit_model = str(body.get("model") or "unknown")
    api_type = "anthropic"
    input_tokens = count_input_tokens(body, api_type)
    _set_audit_request_metadata(request, body, input_tokens)
    msg_configs = _request_provider_configs(request, access_key, api_type)
    if msg_configs:
        msg_configs = msg_configs[:2]
        try:
            payloads = _prepare_anthropic_payloads(body, msg_configs)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        is_stream = body.get("stream", False)
        logger.info(
            "收到 Anthropic 兼容请求（Slot），请求模型 %s -> %s，流式 %s",
            body.get("model"), [payload.get("model") for payload in payloads], is_stream,
        )
        if is_stream:
            return await _forward_chat_with_proxy(request, lambda: forward_message_stream(request, payloads, "/v1/messages", msg_configs, api_type=api_type, input_tokens=input_tokens))
        if not is_message_non_stream_enabled():
            for payload in payloads:
                payload["stream"] = True
            logger.info("客户端非流式请求改走上游流式汇总")
            return await _forward_chat_with_proxy(request, lambda: forward_message_stream_as_normal(request, payloads, "/v1/messages", msg_configs, api_type=api_type, input_tokens=input_tokens))
        return await _forward_chat_with_proxy(request, lambda: forward_message_normal(request, payloads, "/v1/messages", msg_configs, api_type=api_type, input_tokens=input_tokens))
    provider = get_active_provider()
    process_system = provider.get("process_system_prompt", False) if provider else False
    try:
        payload, target_model = prepare_anthropic_body(body, process_system_prompt=process_system)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    is_stream = payload.get("stream", False)
    request.state.audit_model = str(target_model or "unknown")
    logger.info("收到 Anthropic 兼容请求，模型 %s -> %s，流式 %s", body.get("model"), target_model, is_stream)
    if is_stream:
        return await _forward_chat_with_proxy(request, lambda: forward_stream(request, payload, "/v1/messages", api_type=api_type, input_tokens=input_tokens))
    if not is_message_non_stream_enabled():
        payload["stream"] = True
        logger.info("客户端非流式请求改走上游流式汇总")
        return await _forward_chat_with_proxy(request, lambda: forward_message_stream_as_normal(
            request, [payload], "/v1/messages", _active_provider_stream_config(),
            api_type=api_type, input_tokens=input_tokens,
        ))
    return await _forward_chat_with_proxy(request, lambda: forward_normal(request, payload, "/v1/messages", api_type=api_type, input_tokens=input_tokens))


@router.post("/v1/images/generations")
async def image_generations(request: Request, authorization: str = Header(default="")):
    verify_general_auth(authorization, request=request)
    body = await request.json()
    task_id = body.get("task_id")
    logger.info("收到图像生成请求，任务ID %s", task_id)
    return await forward_image_normal(request, body, "/v1/images/generations",
                                      getter=get_active_image_base_url_and_key)


@router.post("/v1/images/edits")
async def image_edits(request: Request, authorization: str = Header(default="")):
    verify_general_auth(authorization, request=request)
    logger.info("收到图像编辑请求")
    return await forward_image_form(request, "/v1/images/edits",
                                    getter=get_active_image_base_url_and_key)
