"""Dedicated client credentials and request-local provider selection."""

import hashlib
import hmac
import secrets
import sqlite3
import uuid
from datetime import datetime, timezone

from fastapi import HTTPException
from cryptography.fernet import InvalidToken

from core import storage
from core.access_key_secrets import decrypt_access_key, encrypt_access_key
from core.config import REQUEST_TIMEOUT
from core.config_manager import MODEL_MAP_TYPES, _build_provider_configs, get_provider_by_id, get_provider_model_map, load_config_data

PROTOCOLS = MODEL_MAP_TYPES
MODEL_PREFIXES = {"openai": "openai", "anthropic": "claude", "gemini": "gemini"}


def hash_key(key: str) -> str:
    return hashlib.sha256(key.encode("utf-8")).hexdigest()


def find_provider_key(provider: dict | None, key_id: str) -> str | None:
    """Resolve a stable reference without relying on the provider's key order."""
    for entry in (provider or {}).get("keys", []):
        value = entry.get("key") if isinstance(entry, dict) else entry
        if isinstance(value, str) and value.strip() and hash_key(value) == key_id:
            return value
    return None


def provider_key_options(provider: dict) -> list[dict]:
    options = {}
    for index, entry in enumerate(provider.get("keys", [])):
        value = entry.get("key") if isinstance(entry, dict) else entry
        if not isinstance(value, str) or not value.strip():
            continue
        key_id = hash_key(value)
        options.setdefault(key_id, {
            "id": key_id,
            "label": str(entry.get("remark") or f"Key {index + 1}") if isinstance(entry, dict) else f"Key {index + 1}",
            "masked_key": f"****{value[-4:]}" if len(value) >= 8 else "********",
        })
    return list(options.values())


def authenticate_key(key: str, general_key: str) -> dict | None:
    if not key:
        raise HTTPException(status_code=401, detail="Authorization invalid")
    if general_key and hmac.compare_digest(key.encode(), general_key.encode()):
        return None
    item = storage.find_access_key(key_hash=hash_key(key))
    if item is None or not item["enabled"]:
        raise HTTPException(status_code=401, detail="Authorization invalid")
    return item


def _validate_slots(raw, protocol: str, data: dict, existing: list) -> list[dict]:
    if not isinstance(raw, list) or len(raw) > 2:
        raise HTTPException(status_code=422, detail=f"{protocol} 必须是最多两个主备槽位的数组")
    slots = []
    for item in raw:
        if not isinstance(item, dict):
            raise HTTPException(status_code=422, detail="服务商槽位必须是对象")
        provider_id = item.get("provider_id")
        provider = get_provider_by_id(provider_id, data)
        # Keep broken references visible and editable after provider archival/deletion.
        if not isinstance(provider_id, str) or not provider_id or (
            not provider and not any(slot.get("provider_id") == provider_id for slot in existing)
        ):
            raise HTTPException(status_code=422, detail="请选择有效且未归档的服务商")
        mode = item.get("model_mode", "provider")
        model = item.get("model", "")
        if mode not in ("provider", "fixed") or not isinstance(model, str) or len(model) > 200:
            raise HTTPException(status_code=422, detail="模型配置无效")
        if mode == "fixed" and not model.strip():
            raise HTTPException(status_code=422, detail="固定模型模式必须填写目标模型")
        slot = {"provider_id": provider_id, "model_mode": mode, "model": model.strip() if mode == "fixed" else ""}
        provider_key_id = item.get("provider_key_id")
        if provider_key_id is not None and (not isinstance(provider_key_id, str) or len(provider_key_id) > 64):
            raise HTTPException(status_code=422, detail="服务商 Key 配置无效")
        if provider_key_id:
            if not find_provider_key(provider, provider_key_id) and not any(
                old.get("provider_id") == provider_id and old.get("provider_key_id") == provider_key_id
                for old in existing
            ):
                raise HTTPException(status_code=422, detail="请选择该服务商的有效 Key")
            slot["provider_key_id"] = provider_key_id
        for field, default, maximum in (("retry_attempts", 3, 10), ("timeout_seconds", REQUEST_TIMEOUT, 3600)):
            value = item.get(field, default)
            if type(value) is not int or not 1 <= value <= maximum:
                raise HTTPException(status_code=422, detail=f"{field} 必须是 1 到 {maximum} 的整数")
            slot[field] = value
        slots.append(slot)
    return slots


def public_access_key(item: dict, data: dict | None = None) -> dict:
    result = {field: item[field] for field in (
        "id", "name", "enabled", "masked_key", "created_at", "updated_at",
    )}
    result.update({protocol: item.get(protocol, []) for protocol in PROTOCOLS})
    result["can_copy"] = bool(item.get("encrypted_key"))
    if data is None:
        data = load_config_data()
    result["invalid_providers"] = list(dict.fromkeys(
        slot["provider_id"] for protocol in PROTOCOLS for slot in item.get(protocol, [])
        if not get_provider_by_id(slot["provider_id"], data)
    ))
    result["invalid_provider_keys"] = list(dict.fromkeys(
        slot["provider_id"] for protocol in PROTOCOLS for slot in item.get(protocol, [])
        if slot.get("provider_key_id") and not find_provider_key(
            get_provider_by_id(slot["provider_id"], data), slot["provider_key_id"],
        )
    ))
    return result


def read_access_key_secret(key_id: str) -> str:
    item = storage.find_access_key(key_id=key_id)
    if item is None:
        raise HTTPException(status_code=404, detail="Key 配置不存在")
    if not item.get("encrypted_key"):
        raise HTTPException(status_code=409, detail="此 Key 使用旧版单向存储，尚未补录原值，无法复制")
    try:
        value = decrypt_access_key(item["encrypted_key"])
        if not hmac.compare_digest(hash_key(value), item["key_hash"]):
            raise InvalidToken
        return value
    except (InvalidToken, OSError, ValueError):
        raise HTTPException(status_code=503, detail="无法读取 Key，请检查或恢复 data/access_keys.key 加密文件") from None


def write_access_key(payload, general_key: str, key_id: str | None = None) -> dict:
    if not isinstance(payload, dict):
        raise HTTPException(status_code=422, detail="Key 配置必须是对象")
    old = storage.find_access_key(key_id=key_id) if key_id else None
    if key_id and old is None:
        raise HTTPException(status_code=404, detail="Key 配置不存在")
    data = load_config_data()
    name = payload.get("name", (old or {}).get("name", ""))
    enabled = payload.get("enabled", (old or {}).get("enabled", True))
    if not isinstance(name, str) or not name.strip() or len(name.strip()) > 80:
        raise HTTPException(status_code=422, detail="名称不能为空，且最多 80 个字符")
    if type(enabled) is not bool:
        raise HTTPException(status_code=422, detail="启用状态必须是布尔值")
    item = dict(old or {})
    for protocol in PROTOCOLS:
        existing = (old or {}).get(protocol, [])
        item[protocol] = _validate_slots(payload.get(protocol, existing), protocol, data, existing)
    raw_key = payload.get("key", "")
    if not isinstance(raw_key, str) or len(raw_key) > 512:
        raise HTTPException(status_code=422, detail="Key 必须是最多 512 个字符的字符串")
    raw_key = raw_key.strip()
    if old is None and not raw_key:
        raw_key = f"sk-agent-{secrets.token_urlsafe(32)}"
    if raw_key:
        if old is not None and not hmac.compare_digest(hash_key(raw_key), old["key_hash"]):
            raise HTTPException(status_code=409, detail="Key 创建后不可修改；名称、服务商和模型等配置仍可编辑")
        if general_key and hmac.compare_digest(raw_key.encode(), general_key.encode()):
            raise HTTPException(status_code=409, detail="专用 Key 不能与通用 Key 重复")
        item["key_hash"] = hash_key(raw_key)
        item["masked_key"] = f"****{raw_key[-4:]}" if len(raw_key) >= 8 else "********"
        try:
            item["encrypted_key"] = encrypt_access_key(raw_key)
        except (OSError, ValueError):
            raise HTTPException(status_code=503, detail="无法保存 Key，请检查或恢复 data/access_keys.key 加密文件") from None
    now = datetime.now(timezone.utc).isoformat()
    item.update(id=key_id or uuid.uuid4().hex, name=name.strip(), enabled=enabled,
                created_at=(old or {}).get("created_at", now), updated_at=now)
    try:
        if not storage.save_access_key(item, create=old is None):
            raise HTTPException(status_code=404, detail="Key 配置不存在")
    except sqlite3.IntegrityError as exc:
        raise HTTPException(status_code=409, detail="此 Key 已存在") from exc
    result = public_access_key(item, data)
    if raw_key and old is None:
        result["key"] = raw_key
    return result


def resolve_provider_configs(access_key: dict, protocol: str) -> list[dict]:
    slots = access_key.get(protocol, []) if protocol in PROTOCOLS else []
    if not slots:
        raise HTTPException(status_code=403, detail="此 Key 未配置该协议")
    data = load_config_data()
    usable = []
    for slot in slots:
        provider = get_provider_by_id(slot["provider_id"], data)
        keys = [(entry.get("key") if isinstance(entry, dict) else entry)
                for entry in (provider or {}).get("keys", [])]
        if slot.get("provider_key_id") and not find_provider_key(provider, slot["provider_key_id"]):
            continue
        if provider and provider.get("base_url") and any(isinstance(key, str) and key.strip() for key in keys):
            usable.append({**slot, "model": slot["model"] if slot["model_mode"] == "fixed" else ""})
    configs = []
    for config, slot in zip(_build_provider_configs(usable, data), usable):
        if slot.get("provider_key_id"):
            config["api_key"] = find_provider_key(config["provider"], slot["provider_key_id"])
            config["key_pinned"] = True
        if (isinstance(config["api_key"], str) and config["api_key"].strip()) or (
            not config.get("key_pinned") and config["provider"].get("key_rotation_enabled") is True
        ):
            configs.append(config)
    if not configs:
        raise HTTPException(status_code=503, detail="此 Key 没有可用服务商，请检查服务商配置")
    return configs


def models_for_access_key(access_key: dict, protocol: str | None = None) -> list[dict]:
    """Return model records; the default preserves the existing /v1/models view."""
    models = []
    protocols = (protocol,) if protocol is not None else ("openai", "anthropic")
    for api_type in protocols:
        if api_type not in PROTOCOLS or not access_key.get(api_type):
            continue
        prefix = MODEL_PREFIXES[api_type]
        models.extend(f"{prefix}-{tier}" for tier in ("low", "medium", "high"))
        for slot in access_key[api_type]:
            if slot["model_mode"] == "fixed":
                models.append(slot["model"])
            elif get_provider_by_id(slot["provider_id"]):
                section = get_provider_model_map(slot["provider_id"])[api_type]
                models.extend(section.get(tier) for tier in ("low", "medium", "high"))
                if section["other"]["mode"] == "override":
                    models.append(section["other"]["model"])
    return [{"id": model, "object": "model", "owned_by": "ai-proxy-service"}
            for model in dict.fromkeys(models) if isinstance(model, str) and model]
