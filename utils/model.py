from utils.config_manager import get_provider_model_map, get_active_provider


def prepare_openai_body(body: dict, provider: dict = None, override_model: str = None) -> tuple[dict, str]:
    payload = {**body}
    request_model = payload.get("model")
    provider = provider if provider is not None else get_active_provider()
    provider_id = provider["id"] if provider else None
    model_map = get_provider_model_map(provider_id)
    openai_map = model_map.get("openai", {})
    level = request_model.replace("openai-", "") if request_model and request_model.startswith("openai-") else None
    target_model = override_model or (openai_map.get(level, request_model) if level else request_model)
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
    level = request_model.replace("claude-", "") if request_model and request_model.startswith("claude-") else None
    target_model = override_model or (anthropic_map.get(level, request_model) if level else request_model)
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
