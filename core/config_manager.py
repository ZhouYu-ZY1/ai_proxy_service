from core.config import REQUEST_TIMEOUT
from core.key_rotation import provider_key_rotation
from core.storage import CONFIG_JSON_PATH, load_config, save_config

CONFIG_DATA_PATH = str(CONFIG_JSON_PATH)

MODEL_MAP_TYPES = ("openai", "anthropic", "gemini")
OTHER_MODEL_MODES = {"passthrough", "override"}


def load_config_data() -> dict:
    return load_config()


def save_config_data(data: dict):
    save_config(data)
    provider_key_rotation.sync(data.get("providers", []))


def sanitize_archived_provider_references(data: dict) -> dict:
    """Remove archived providers from every active-provider reference."""
    active_ids = {
        provider.get("id")
        for provider in data.get("providers", [])
        if provider.get("id") and not provider.get("archived", False)
    }

    for key in (
        "active_openai_providers",
        "active_anthropic_providers",
        "active_gemini_providers",
        "active_image_providers",
        "active_message_providers",
    ):
        if isinstance(data.get(key), list):
            data[key] = [
                item for item in data[key]
                if isinstance(item, dict) and item.get("provider_id") in active_ids
            ]

    for key in ("active_provider", "active_image_provider"):
        if data.get(key) not in active_ids:
            data[key] = ""
    return data


def _default_gemini_model_map() -> dict:
    from core import config

    initial = getattr(config, "GEMINI_MODEL_MAP", {
        "gemini-low": "gemini-2.5-flash-lite",
        "gemini-medium": "gemini-2.5-flash",
        "gemini-high": "gemini-2.5-pro",
    })
    return {tier: initial.get(f"gemini-{tier}", "") for tier in ("low", "medium", "high")}


def normalize_model_map(model_map: dict | None) -> dict:
    """Return a runtime-safe model map while preserving existing fields."""
    normalized = dict(model_map) if isinstance(model_map, dict) else {}
    for api_type in MODEL_MAP_TYPES:
        raw_section = normalized.get(api_type)
        section = dict(raw_section) if isinstance(raw_section, dict) else {}
        if api_type == "gemini":
            defaults = _default_gemini_model_map() if api_type not in normalized else {}
            for tier in ("low", "medium", "high"):
                section.setdefault(tier, defaults.get(tier, ""))
        raw_other = section.get("other")

        if isinstance(raw_other, dict):
            mode = raw_other.get("mode", "passthrough")
            raw_model = raw_other.get("model", "")
            model = raw_model.strip() if isinstance(raw_model, str) else ""
        else:
            mode = "passthrough"
            model = ""

        if mode not in OTHER_MODEL_MODES or (mode == "override" and not model):
            mode = "passthrough"

        section["other"] = {"mode": mode, "model": model}
        normalized[api_type] = section
    return normalized


def validate_model_map(model_map: dict) -> dict:
    """Validate an admin-submitted model map and return its normalized form."""
    if not isinstance(model_map, dict):
        raise ValueError("模型映射必须是对象")

    for api_type in MODEL_MAP_TYPES:
        section = model_map.get(api_type, {})
        if not isinstance(section, dict):
            raise ValueError(f"{api_type} 模型映射必须是对象")
        other = section.get("other")
        if other is None:
            continue
        if not isinstance(other, dict):
            raise ValueError(f"{api_type} 的其他模型配置必须是对象")

        mode = other.get("mode", "passthrough")
        if mode not in OTHER_MODEL_MODES:
            raise ValueError(f"{api_type} 的其他模型处理方式无效")
        model = other.get("model", "")
        if not isinstance(model, str):
            raise ValueError(f"{api_type} 的指定模型必须是字符串")
        if mode == "override" and not model.strip():
            raise ValueError(f"{api_type} 选择统一使用指定模型时，必须填写目标模型")

    return normalize_model_map(model_map)


def get_model_map(data: dict = None) -> dict:
    if data is None:
        data = load_config_data()
    default = {api_type: {"low": "", "medium": "", "high": ""} for api_type in MODEL_MAP_TYPES if api_type != "gemini"}
    return normalize_model_map(data.get("model_map") or default)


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
        "gemini": _default_gemini_model_map(),
    }

    data = load_config_data()

    if provider_id:
        provider = get_provider_by_id(provider_id, data, include_archived=True)
        if provider and provider.get("model_map"):
            return normalize_model_map(provider["model_map"])

    global_map = data.get("model_map")
    if global_map:
        return normalize_model_map(global_map)

    return normalize_model_map(default)


def set_provider_model_map(provider_id: str, model_map: dict):
    normalized = validate_model_map(model_map)
    data = load_config_data()
    for provider in data.get("providers", []):
        if provider["id"] == provider_id:
            provider["model_map"] = normalized
            break
    else:
        raise KeyError(provider_id)
    save_config_data(data)
    return normalized


def save_global_model_map(model_map: dict):
    normalized = validate_model_map(model_map)
    data = load_config_data()
    data["model_map"] = normalized
    save_config_data(data)
    return normalized


def reset_provider_model_map(provider_id: str):
    data = load_config_data()
    for provider in data.get("providers", []):
        if provider["id"] == provider_id:
            provider.pop("model_map", None)
            break
    save_config_data(data)


def get_provider_by_id(
    provider_id: str,
    data: dict = None,
    *,
    include_archived: bool = False,
) -> dict | None:
    if data is None:
        data = load_config_data()
    for provider in data.get("providers", []):
        if (
            provider["id"] == provider_id
            and (include_archived or not provider.get("archived", False))
        ):
            return provider
    return None


def get_active_provider() -> dict | None:
    data = load_config_data()
    active_id = data.get("active_provider")
    for provider in data.get("providers", []):
        if provider["id"] == active_id and not provider.get("archived", False):
            return provider
    return None


def get_active_base_url_and_key(request=None) -> tuple[str, str]:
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
    return base_url, provider_key_rotation.select(request, provider, api_key)


def is_message_concurrent_enabled() -> bool:
    data = load_config_data()
    return bool(data.get("message_concurrent_enabled", False))


def is_message_auto_switch_enabled() -> bool:
    data = load_config_data()
    return bool(data.get("message_auto_switch_enabled", True))


def is_message_non_stream_enabled() -> bool:
    """Whether client non-stream requests may use the upstream non-stream path."""
    data = load_config_data()
    return bool(data.get("message_non_stream_enabled", True))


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


def get_active_gemini_provider_configs() -> list[dict]:
    data = load_config_data()
    return _build_provider_configs(data.get("active_gemini_providers") or [], data)


def get_active_message_provider_configs() -> list[dict]:
    """已废弃，保留向后兼容。新代码请用 get_active_openai_provider_configs / get_active_anthropic_provider_configs。"""
    data = load_config_data()
    items = (data.get("active_openai_providers") or data.get("active_message_providers") or [])
    return _build_provider_configs(items, data)


def get_active_message_timeout(api_type: str = "openai") -> int:
    """返回该接口当前生效的 slot 超时（秒）。

    取值与网页为该 slot 配置的「超时」一致；未配置 slot 时退回全局默认超时，
    避免各处写死固定秒数。
    """
    getter = {
        "openai": get_active_openai_provider_configs,
        "anthropic": get_active_anthropic_provider_configs,
        "gemini": get_active_gemini_provider_configs,
    }.get(api_type, get_active_openai_provider_configs)
    configs = getter()
    if not configs:
        return REQUEST_TIMEOUT
    try:
        return max(1, int(configs[0].get("timeout_seconds") or REQUEST_TIMEOUT))
    except (TypeError, ValueError):
        return REQUEST_TIMEOUT


def get_active_image_provider() -> dict | None:
    data = load_config_data()
    active_id = data.get("active_image_provider")
    for provider in data.get("providers", []):
        if provider["id"] == active_id and not provider.get("archived", False):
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
            "provider": provider,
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
        "provider": provider,
        "base_url": provider.get("base_url", ""),
        "api_key": _key_value(keys, active_index),
        "model": "",
        "slot": 1,
    }]


def get_active_image_base_url_and_key(request=None) -> tuple[str, str]:
    configs = get_active_image_provider_configs()
    if not configs:
        return "", ""
    config = configs[0]
    return config["base_url"], provider_key_rotation.select(request, config.get("provider"), config["api_key"])


def get_request_base_url_and_key(request, getter) -> tuple[str, str]:
    if getter in (get_active_base_url_and_key, get_active_image_base_url_and_key):
        return getter(request=request)
    return getter()
