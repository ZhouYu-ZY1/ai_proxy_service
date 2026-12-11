from core.config_manager import get_provider_model_map, get_active_provider


def _resolve_model(request_model, model_map: dict, prefix: str, override_model: str = None):
    if override_model:
        return override_model

    tier = None
    if isinstance(request_model, str) and request_model.startswith(prefix):
        candidate = request_model.removeprefix(prefix)
        if candidate in {"low", "medium", "high"}:
            tier = candidate
    if tier:
        return model_map.get(tier, request_model)

    other = model_map.get("other")
    if isinstance(other, dict) and other.get("mode") == "override":
        target = other.get("model")
        if isinstance(target, str) and target.strip():
            return target.strip()
    return request_model


def prepare_openai_body(body: dict, provider: dict = None, override_model: str = None) -> tuple[dict, str]:
    payload = {**body}
    request_model = payload.get("model")
    provider = provider if provider is not None else get_active_provider()
    provider_id = provider["id"] if provider else None
    model_map = get_provider_model_map(provider_id)
    openai_map = model_map.get("openai", {})
    target_model = _resolve_model(request_model, openai_map, "openai-", override_model)
    if not target_model:
        raise ValueError(f"OpenAI 兼容接口不支持模型: {request_model}")
    payload["model"] = target_model
    return payload, target_model


def prepare_anthropic_body(body: dict, process_system_prompt: bool = False, provider: dict = None, override_model: str = None) -> tuple[dict, str]:
    payload = {**body}
    request_model = payload.get("model")
    provider = provider if provider is not None else get_active_provider()
    provider_id = provider["id"] if provider else None
    model_map = get_provider_model_map(provider_id)
    anthropic_map = model_map.get("anthropic", {})
    target_model = _resolve_model(request_model, anthropic_map, "claude-", override_model)
    if not target_model:
        raise ValueError(f"Anthropic 兼容接口不支持模型: {request_model}")

    if process_system_prompt:
        system_prompt = payload.pop("system", None)
        if system_prompt:
            system_text = _stringify_content(system_prompt)
            system_msg = {"role": "user", "content": f"SYSTEM：\n{system_text}"}
            original_messages = payload.get("messages", [])
            payload["messages"] = [system_msg, *original_messages]

    payload["model"] = target_model
    return payload, target_model


def prepare_gemini_body(
    body: dict,
    request_model: str,
    provider: dict = None,
    override_model: str = None,
) -> tuple[dict, str]:
    """Resolve Gemini's URL model while preserving its native request body."""
    payload = {**body}
    provider = provider if provider is not None else get_active_provider()
    provider_id = provider["id"] if provider else None
    model_map = get_provider_model_map(provider_id)
    target_model = _resolve_model(request_model, model_map.get("gemini", {}), "gemini-", override_model)
    if not target_model:
        raise ValueError(f"Gemini 接口不支持模型: {request_model}")
    return payload, target_model


def _stringify_content(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, dict) and item.get("type") == "text":
                text = item.get("text")
                if text:
                    parts.append(str(text))
            elif isinstance(item, str):
                parts.append(item)
        return "\n".join(parts)
    return str(content)
