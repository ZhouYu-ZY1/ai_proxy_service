"""Gemini native generation and model discovery endpoints."""
import json
from functools import wraps
from urllib.parse import quote, urlencode

import httpx
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import Response

from core.access_keys import models_for_access_key, resolve_provider_configs
from core.config_manager import get_active_gemini_provider_configs, is_message_non_stream_enabled
from core.forward.auth import set_access_key_audit, verify_gemini_auth
from core.forward.gemini import build_gemini_url
from core.forward.http_client import _build_forward_headers, get_http_client
from core.forward.message import forward_message_normal, forward_message_stream, forward_message_stream_as_normal
from core.key_rotation import provider_key_rotation
from core.model import prepare_gemini_body
from core.routes.proxy import _editable_chat, _forward_chat_with_proxy
from core.token_counter import count_input_tokens

router = APIRouter()


def _native_errors(handler):
    @wraps(handler)
    async def run(*args, **kwargs):
        try:
            return await handler(*args, **kwargs)
        except HTTPException as exc:
            status = {400: 'INVALID_ARGUMENT', 401: 'UNAUTHENTICATED', 403: 'PERMISSION_DENIED',
                      404: 'NOT_FOUND', 429: 'RESOURCE_EXHAUSTED', 500: 'INTERNAL',
                      502: 'UNAVAILABLE', 503: 'UNAVAILABLE', 504: 'DEADLINE_EXCEEDED'}.get(
                          exc.status_code, 'UNKNOWN')
            return Response(json.dumps({'error': {'code': exc.status_code, 'status': status,
                                                  'message': str(exc.detail)}}, ensure_ascii=False),
                            status_code=exc.status_code, media_type='application/json', headers=exc.headers)
    return run


def _model_configs(configs: list[dict], model: str, body: dict) -> tuple[list[dict], list[dict]]:
    prepared, payloads = [], []
    for cfg in configs:
        try:
            payload, target = prepare_gemini_body(body, model, provider=cfg.get('provider'),
                                                 override_model=cfg.get('model') or None)
        except ValueError:
            continue
        prepared.append({**cfg, 'model': target})
        payloads.append(payload)
    if not prepared:
        raise HTTPException(status_code=400, detail=f'Gemini 接口不支持模型: {model}')
    return prepared, payloads


def _visible_models(data: dict, allowed: set[str], cfg: dict) -> dict:
    upstream = {str(item.get('name', '')).removeprefix('models/'): item
                for item in data.get('models', []) if isinstance(item, dict)}
    visible = []
    for alias in sorted(allowed):
        try:
            _, target = prepare_gemini_body({}, alias, provider=cfg.get('provider'),
                                            override_model=cfg.get('model') or None)
        except ValueError:
            continue
        target = target.removeprefix('models/')
        if target in upstream:
            visible.append({**upstream[target], 'name': f'models/{alias}'})
    return {**data, 'models': visible}


def _provider_configs(request: Request) -> tuple[dict | None, list[dict]]:
    access_key = verify_gemini_auth(request)
    set_access_key_audit(request, access_key)
    configs = (resolve_provider_configs(access_key, 'gemini') if access_key is not None
               else get_active_gemini_provider_configs())
    if not configs:
        raise HTTPException(status_code=502, detail='No active Gemini provider')
    return access_key, configs[:2]


async def _generate(request: Request, version: str, model: str, streaming: bool):
    _, configs = _provider_configs(request)
    if streaming and request.query_params.get('alt', 'sse') != 'sse':
        raise HTTPException(status_code=400, detail='Gemini streaming supports alt=sse only')
    try:
        body = await request.json()
    except (ValueError, UnicodeDecodeError) as exc:
        raise HTTPException(status_code=400, detail='Request body must be a JSON object') from exc
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail='Request body must be a JSON object')
    request.state.audit_model = model
    request.state.audit_client_stream = streaming
    input_tokens = count_input_tokens(body, 'gemini')
    request.state.audit_input_tokens = input_tokens
    upstream_stream = streaming or not is_message_non_stream_enabled()
    method = 'streamGenerateContent' if upstream_stream else 'generateContent'
    path = f'/{version}/models/{model}:{method}' + ('?alt=sse' if upstream_stream else '')
    prepared, payloads = _model_configs(configs, model, body)
    prepared = [{**cfg, 'request_path': path} for cfg in prepared]
    forward = (forward_message_stream if streaming else
               forward_message_stream_as_normal if upstream_stream else forward_message_normal)
    return await _forward_chat_with_proxy(request, lambda: forward(
        request, payloads, path, prepared, api_type='gemini', input_tokens=input_tokens))


@router.post('/v1beta/models/{model}:generateContent')
@router.post('/v1/models/{model}:generateContent')
@_native_errors
@_editable_chat
async def generate_content(request: Request, model: str):
    version = request.url.path.split('/')[1]
    return await _generate(request, version, model, False)


@router.post('/v1beta/models/{model}:streamGenerateContent')
@router.post('/v1/models/{model}:streamGenerateContent')
@_native_errors
@_editable_chat
async def stream_generate_content(request: Request, model: str):
    version = request.url.path.split('/')[1]
    return await _generate(request, version, model, True)


async def _discover(request: Request, version: str, model: str | None = None):
    access_key, configs = _provider_configs(request)
    allowed = None
    if access_key is not None:
        allowed = {entry['id'].removeprefix('models/')
                   for entry in models_for_access_key(access_key, protocol='gemini')}
        if model is not None and model not in allowed:
            raise HTTPException(status_code=404, detail='Model is unavailable for this Key')
    if model is not None:
        configs, _ = _model_configs(configs, model, {})
    query = urlencode([(name, value) for name, value in request.query_params.multi_items()
                       if name in {'pageSize', 'pageToken'}])

    async def operation():
        last = None
        for cfg in configs:
            target = cfg.get('model') if model is not None else None
            path = f'/{version}/models' + (f'/{quote(target.removeprefix("models/"), safe="-._~")}' if target else '')
            if query:
                path += '?' + query
            route = getattr(request.state, 'proxy_route', None)
            key = provider_key_rotation.select(request, cfg.get('provider'), cfg.get('api_key', ''),
                                               pinned=cfg.get('key_pinned', False))
            headers = _build_forward_headers(request, key, route=route, api_type='gemini')
            try:
                response = await get_http_client(route).get(
                    build_gemini_url(cfg['base_url'], path, route), headers=headers,
                    timeout=cfg.get('timeout_seconds', 300))
            except httpx.TimeoutException as exc:
                last = HTTPException(status_code=504, detail='Gemini model discovery timed out')
                continue
            except httpx.RequestError as exc:
                last = HTTPException(status_code=502, detail='Gemini model discovery failed')
                continue
            if response.status_code >= 400:
                last = Response(response.content, status_code=response.status_code,
                                media_type=response.headers.get('content-type', 'application/json'))
                continue
            try:
                data = response.json()
            except ValueError:
                last = HTTPException(status_code=502, detail='Gemini model discovery returned invalid JSON')
                continue
            if not isinstance(data, dict):
                last = HTTPException(status_code=502, detail='Gemini model discovery returned invalid JSON')
                continue
            if model is None and allowed is not None:
                data = _visible_models(data, allowed, cfg)
            elif model is not None and model != target:
                data['name'] = f'models/{model}'
            return Response(json.dumps(data, ensure_ascii=False), status_code=response.status_code,
                            media_type='application/json')
        if isinstance(last, HTTPException):
            raise last
        if last is not None:
            return last
        raise HTTPException(status_code=502, detail='No Gemini model discovery provider available')

    return await _forward_chat_with_proxy(request, operation)


@router.get('/v1beta/models')
@_native_errors
async def list_models(request: Request):
    return await _discover(request, 'v1beta')


@router.get('/v1beta/models/{model}')
@router.get('/v1/models/{model}')
@_native_errors
async def get_model(request: Request, model: str):
    return await _discover(request, request.url.path.split('/')[1], model)
