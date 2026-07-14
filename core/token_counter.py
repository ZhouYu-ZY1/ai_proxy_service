"""基于 tiktoken 的本地 token 计数模块。

通过请求路径判断 API 兼容类型:
- /v1/chat/completions, /v1/responses → OpenAI 兼容 → o200k_base
- /v1/messages → Anthropic 兼容 → cl100k_base
"""

import json
import logging

import tiktoken

logger = logging.getLogger("ai_proxy_service")

_OPENAI_ENCODING = "o200k_base"
_ANTHROPIC_ENCODING = "cl100k_base"

_encoder_cache: dict[str, tiktoken.Encoding] = {}


def _get_encoder(api_type: str) -> tiktoken.Encoding:
    encoding_name = _OPENAI_ENCODING if api_type == "openai" else _ANTHROPIC_ENCODING
    if encoding_name not in _encoder_cache:
        _encoder_cache[encoding_name] = tiktoken.get_encoding(encoding_name)
    return _encoder_cache[encoding_name]


def api_type_from_path(path: str) -> str:
    if "/v1/messages" in path:
        return "anthropic"
    return "openai"


def _extract_text_from_messages(messages: list) -> str:
    parts = []
    for msg in messages:
        if not isinstance(msg, dict):
            continue
        content = msg.get("content")
        parts.append(_stringify_content(content))
    return "\n".join(parts)


def _stringify_content(content) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        text_parts = []
        for item in content:
            if isinstance(item, dict):
                item_type = item.get("type")
                if item_type in {"text", "input_text", "output_text", "refusal"}:
                    text = item.get("text") or item.get("refusal")
                    if text:
                        text_parts.append(str(text))
            elif isinstance(item, str):
                text_parts.append(item)
        return "\n".join(text_parts)
    return str(content)


def _extract_responses_input_text(value) -> str:
    """Extract text from the OpenAI Responses API's ``input`` field."""
    if isinstance(value, str):
        return value
    if not isinstance(value, list):
        return ""
    parts = []
    for item in value:
        if isinstance(item, str):
            parts.append(item)
        elif isinstance(item, dict):
            content = item.get("content")
            if content is not None:
                parts.append(_stringify_content(content))
            elif item.get("text"):
                parts.append(str(item["text"]))
    return "\n".join(part for part in parts if part)


def count_input_tokens(payload: dict, api_type: str) -> int:
    try:
        encoder = _get_encoder(api_type)
        if api_type == "openai" and "input" in payload:
            text = _extract_responses_input_text(payload.get("input"))
        else:
            text = _extract_text_from_messages(payload.get("messages", []))
        return len(encoder.encode(text)) if text else 0
    except Exception:
        logger.debug("input token 计数失败, api_type=%s", api_type)
        return 0


def count_output_tokens(text: str, api_type: str) -> int:
    try:
        if not text:
            return 0
        encoder = _get_encoder(api_type)
        return len(encoder.encode(text))
    except Exception:
        logger.debug("output token 计数失败, api_type=%s", api_type)
        return 0


def count_tokens_from_response(response_text: str, api_type: str) -> int:
    try:
        data = json.loads(response_text)
    except (json.JSONDecodeError, ValueError):
        return count_output_tokens(response_text, api_type)

    choices = data.get("choices") or []
    text_parts = []
    for choice in choices:
        message = choice.get("message") or {}
        delta = choice.get("delta") or {}
        for obj in (message, delta):
            content = obj.get("content")
            if content:
                text_parts.append(str(content))

    content_block = data.get("content")
    if isinstance(content_block, list):
        for block in content_block:
            if isinstance(block, dict) and block.get("type") == "text":
                text = block.get("text")
                if text:
                    text_parts.append(str(text))

    # OpenAI Responses API: {"output": [{"content": [{"type": "output_text", "text": ...}]}]}
    for output_item in data.get("output") or []:
        if not isinstance(output_item, dict):
            continue
        text_parts.append(_stringify_content(output_item.get("content")))
        for key in ("text", "output_text", "refusal", "arguments"):
            value = output_item.get(key)
            if value:
                text_parts.append(str(value))

    text_parts = [part for part in text_parts if part]
    if text_parts:
        return count_output_tokens("\n".join(text_parts), api_type)

    return count_output_tokens(response_text, api_type)
