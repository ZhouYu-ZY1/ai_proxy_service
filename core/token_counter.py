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
    from core.forward.gemini import is_gemini_path

    if is_gemini_path(path):
        return "gemini"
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
        # Count the complete prompt-bearing structure so instructions, tool schemas,
        # tool results, and multimodal descriptors are not silently omitted.
        excluded = {
            "model", "stream", "stream_options", "temperature", "top_p",
            "max_tokens", "max_completion_tokens", "max_output_tokens", "store",
            "service_tier", "background", "metadata", "user", "safety_identifier",
            "parallel_tool_calls",
        }
        material = {
            key: value for key, value in payload.items()
            if key not in excluded and value is not None
        }
        if api_type == "gemini":
            def without_binary(value):
                if isinstance(value, list):
                    return [without_binary(item) for item in value]
                if isinstance(value, dict):
                    return {
                        key: without_binary(item) for key, item in value.items()
                        if key not in {"inlineData", "inline_data", "thoughtSignature", "thought_signature"}
                    }
                return value
            material = without_binary(material)
        text = json.dumps(material, ensure_ascii=False, separators=(",", ":"))
        return len(encoder.encode(text)) if material else 0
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


def extract_usage_token_counts(data: dict) -> tuple[int | None, int | None, int | None]:
    """Extract upstream usage from normal responses or terminal SSE events."""
    sources = [data]
    for key in ("response", "message"):
        nested = data.get(key)
        if isinstance(nested, dict):
            sources.append(nested)

    usage = next(
        (source.get("usage") for source in sources if isinstance(source.get("usage"), dict)),
        None,
    )
    if usage is None:
        usage = data.get("usageMetadata")
    if not isinstance(usage, dict):
        return None, None, None

    def first_count(*keys: str) -> int | None:
        for key in keys:
            value = usage.get(key)
            if value is not None:
                try:
                    return max(int(value), 0)
                except (TypeError, ValueError):
                    continue
        return None

    input_tokens = first_count("input_tokens", "prompt_tokens", "promptTokenCount")
    # Anthropic 的 usage.input_tokens 只统计「未命中缓存」的部分，命中/写入缓存的提示词
    # 分别记在 cache_read_input_tokens 与 cache_creation_input_tokens 中。
    # Claude 客户端普遍开启提示词缓存，若不累加这两项，入参 token 会退化成个位数。
    # OpenAI 的 prompt_tokens 已包含缓存命中部分（明细在 prompt_tokens_details 里），不能重复累加。
    if usage.get("input_tokens") is not None:
        cached = 0
        for key in ("cache_read_input_tokens", "cache_creation_input_tokens"):
            value = usage.get(key)
            if value is None:
                continue
            try:
                cached += max(int(value), 0)
            except (TypeError, ValueError):
                continue
        if cached:
            input_tokens = (input_tokens or 0) + cached

    output_tokens = first_count("output_tokens", "completion_tokens", "candidatesTokenCount")
    total_tokens = first_count("total_tokens", "totalTokenCount")
    if total_tokens is None and input_tokens is not None and output_tokens is not None:
        total_tokens = input_tokens + output_tokens
    return input_tokens, output_tokens, total_tokens


def count_tokens_from_response(response_text: str, api_type: str) -> int:
    try:
        data = json.loads(response_text)
    except (json.JSONDecodeError, ValueError):
        return count_output_tokens(response_text, api_type)

    if api_type == "gemini":
        from core.forward.gemini import gemini_output_text

        return count_output_tokens(gemini_output_text(data), api_type) if isinstance(data, dict) else 0

    generated_values = []
    for choice in data.get("choices") or []:
        if not isinstance(choice, dict):
            continue
        generated_values.extend(value for value in (choice.get("message"), choice.get("delta")) if value)
    if data.get("content") is not None:
        generated_values.append(data["content"])
    generated_values.extend(data.get("output") or [])

    skipped_keys = {
        "id", "object", "type", "role", "status", "finish_reason",
        "call_id", "encrypted_content",
    }
    text_parts = []

    def collect_generated_text(value, key: str = "") -> None:
        if isinstance(value, str):
            if value and key not in skipped_keys:
                text_parts.append(value)
            return
        if isinstance(value, list):
            for item in value:
                collect_generated_text(item)
            return
        if isinstance(value, dict):
            for child_key, child_value in value.items():
                if child_key not in skipped_keys:
                    collect_generated_text(child_value, child_key)

    for value in generated_values:
        collect_generated_text(value)

    text_parts = [part for part in text_parts if part]
    if text_parts:
        return count_output_tokens("\n".join(text_parts), api_type)

    return 0


def resolve_response_token_counts(
    response_text: str, api_type: str, fallback_input_tokens: int = 0,
) -> tuple[int, int, int]:
    """Prefer exact upstream usage and fill missing values with local estimates."""
    try:
        data = json.loads(response_text)
    except (json.JSONDecodeError, ValueError):
        data = {}
    usage_input, usage_output, usage_total = extract_usage_token_counts(data)
    input_tokens = usage_input if usage_input is not None else max(int(fallback_input_tokens or 0), 0)
    local_output_tokens = count_tokens_from_response(response_text, api_type)
    exact_gemini_usage = api_type == "gemini" and usage_output is not None
    output_tokens = usage_output if usage_output is not None and (usage_output > 0 or exact_gemini_usage) else local_output_tokens
    total_tokens = usage_total if usage_total is not None and (api_type == "gemini" or output_tokens == usage_output) else input_tokens + output_tokens
    return input_tokens, output_tokens, total_tokens
