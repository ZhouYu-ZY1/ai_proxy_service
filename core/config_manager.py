from core.config import REQUEST_TIMEOUT
from core.storage import CONFIG_JSON_PATH, load_config, save_config

CONFIG_DATA_PATH = str(CONFIG_JSON_PATH)


def load_config_data() -> dict:
    return load_config()


def save_config_data(data: dict):
    save_config(data)


def get_model_map(data: dict = None) -> dict:
    if data is None:
        data = load_config_data()
    default = {
        "openai": {"low": "", "medium": "", "high": ""},
        "anthropic": {"low": "", "medium": "", "high": ""},
    }
    return data.get("model_map", default)


def get_provider_model_map(provider_id: str = None) -> dict:
    from core.config import OPENAI_MODEL_MAP, ANTHROPIC_MODEL_MAP

    default = {
        "openai": {
            "low": OPENAI_MODEL_MAP.get("openai-low", ""),
            "medium": OPENAI_MODEL_MAP.get("openai-medium", ""),
            "high": OPENAI_MODEL_MAP.get("openai-high", ""),
        },
        "anthropic": {
            "low": ANTHROPIC_MODEL_MAP.get("claude-low", ""),
            "medium": ANTHROPIC_MODEL_MAP.get("claude-medium", ""),
            "high": ANTHROPIC_MODEL_MAP.get("claude-high", ""),
        },
    }

    data = load_config_data()

    if provider_id:
        provider = get_provider_by_id(provider_id, data)
        if provider and provider.get("model_map"):
            return provider["model_map"]

    global_map = data.get("model_map")
    if global_map:
        return global_map

    return default


def set_provider_model_map(provider_id: str, model_map: dict):
    data = load_config_data()
    for provider in data.get("providers", []):
        if provider["id"] == provider_id:
            provider["model_map"] = model_map
            break
    save_config_data(data)


def save_global_model_map(model_map: dict):
    data = load_config_data()
    data["model_map"] = model_map
    save_config_data(data)


def reset_provider_model_map(provider_id: str):
    data = load_config_data()
    for provider in data.get("providers", []):
        if provider["id"] == provider_id:
            provider.pop("model_map", None)
            break
    save_config_data(data)


def get_provider_by_id(provider_id: str, data: dict = None) -> dict | None:
    if data is None:
        data = load_config_data()
    for provider in data.get("providers", []):
        if provider["id"] == provider_id:
            return provider
    return None


def get_active_provider() -> dict | None:
    data = load_config_data()
    active_id = data.get("active_provider")
    for provider in data.get("providers", []):
        if provider["id"] == active_id:
            return provider
    return None


def get_active_base_url_and_key() -> tuple[str, str]:
    provider = get_active_provider()
    if not provider:
        return "", ""
    base_url = provider["base_url"]
    keys = provider.get("keys", [])
    active_index = provider.get("active_message_key_index", provider.get("active_key_index", 0))
    if 0 <= active_index < len(keys):
        entry = keys[active_index]
        api_key = entry["key"] if isinstance(entry, dict) else entry
    else:
        api_key = ""
    return base_url, api_key


def is_message_concurrent_enabled() -> bool:
    data = load_config_data()
    return bool(data.get("message_concurrent_enabled", False))


def is_message_auto_switch_enabled() -> bool:
    data = load_config_data()
    return bool(data.get("message_auto_switch_enabled", True))


def _build_provider_configs(items: list, data: dict) -> list[dict]:
    configs = []
    for slot, item in enumerate(items or [], start=1):
        provider = get_provider_by_id(item.get("provider_id"), data)
        if not provider:
            continue
        keys = provider.get("keys", [])
        key_index = item.get("key_index", provider.get("active_message_key_index", provider.get("active_key_index", 0)))
        retry_attempts = item.get("retry_attempts", provider.get("retry_attempts", 3))
        timeout_seconds = item.get("timeout_seconds", REQUEST_TIMEOUT)
        try:
            timeout_seconds = max(1, min(int(timeout_seconds), 3600))
        except (TypeError, ValueError):
            timeout_seconds = REQUEST_TIMEOUT
        configs.append({
            "provider_id": provider["id"],
            "provider": provider,
            "base_url": provider.get("base_url", ""),
            "api_key": _key_value(keys, key_index),
            "model": item.get("model", ""),
            "slot": slot,
            "process_system_prompt": provider.get("process_system_prompt", False),
            "retry_attempts": retry_attempts,
            "timeout_seconds": timeout_seconds,
        })
    return configs


def get_active_openai_provider_configs() -> list[dict]:
    data = load_config_data()
    items = data.get("active_openai_providers") or data.get("active_message_providers") or []
    return _build_provider_configs(items, data)


def get_active_anthropic_provider_configs() -> list[dict]:
    data = load_config_data()
    items = data.get("active_anthropic_providers") or data.get("active_message_providers") or []
    return _build_provider_configs(items, data)


def get_active_message_provider_configs() -> list[dict]:
    """已废弃，保留向后兼容。新代码请用 get_active_openai_provider_configs / get_active_anthropic_provider_configs。"""
    data = load_config_data()
    items = (data.get("active_openai_providers") or data.get("active_message_providers") or [])
    return _build_provider_configs(items, data)


def get_active_image_provider() -> dict | None:
    data = load_config_data()
    active_id = data.get("active_image_provider")
    for provider in data.get("providers", []):
        if provider["id"] == active_id:
            return provider
    return None


def _key_value(keys: list, index: int) -> str:
    if 0 <= index < len(keys):
        entry = keys[index]
        return entry["key"] if isinstance(entry, dict) else entry
    return ""


def get_active_image_provider_configs() -> list[dict]:
    data = load_config_data()
    configs = []
    for slot, item in enumerate(data.get("active_image_providers") or [], start=1):
        provider = get_provider_by_id(item.get("provider_id"), data)
        if not provider:
            continue
        keys = provider.get("keys", [])
        key_index = item.get("key_index", provider.get("active_key_index", 0))
        configs.append({
            "provider_id": provider["id"],
            "base_url": provider.get("base_url", ""),
            "api_key": _key_value(keys, key_index),
            "model": item.get("model", ""),
            "slot": slot,
        })
    if configs:
        return configs

    provider = get_active_image_provider()
    if not provider:
        return []
    keys = provider.get("keys", [])
    active_index = provider.get("active_key_index", 0)
    return [{
        "provider_id": provider["id"],
        "base_url": provider.get("base_url", ""),
        "api_key": _key_value(keys, active_index),
        "model": "",
        "slot": 1,
    }]


def get_active_image_base_url_and_key() -> tuple[str, str]:
    configs = get_active_image_provider_configs()
    if not configs:
        return "", ""
    config = configs[0]
    return config["base_url"], config["api_key"]
