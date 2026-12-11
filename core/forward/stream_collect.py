import asyncio
import copy
import json

from fastapi import HTTPException

from core.forward.http_client import StreamAuditTracker, StreamIdleTimeout, StreamOutputDeadline, _next_stream_chunk


def _sse_events(chunks: list[bytes]):
    """Parse complete SSE frames into (event, decoded JSON) pairs."""
    buffer = b"".join(chunks).decode("utf-8", errors="replace").replace("\r\n", "\n")
    for frame in buffer.split("\n\n"):
        event = ""
        data_lines = []
        for line in frame.splitlines():
            if line.startswith("event:"):
                event = line.removeprefix("event:").strip()
            elif line.startswith("data:"):
                data_lines.append(line.removeprefix("data:").strip())
        data_text = "\n".join(data_lines)
        if not data_text or data_text == "[DONE]":
            continue
        try:
            yield event, json.loads(data_text)
        except json.JSONDecodeError:
            continue


def _merge_openai_chat(events):
    result = None
    choices = {}
    for _, data in events:
        if not isinstance(data, dict):
            continue
        if result is None and data.get("choices"):
            result = {key: value for key, value in data.items() if key != "choices"}
        if result is None:
            continue
        if data.get("usage"):
            result["usage"] = data["usage"]
        for choice in data.get("choices") or []:
            index = choice.get("index", 0)
            target = choices.setdefault(index, {"index": index, "message": {"role": "assistant"}, "finish_reason": None})
            delta = choice.get("delta") or {}
            for key, value in delta.items():
                if key == "role":
                    target["message"]["role"] = value
                elif key == "tool_calls":
                    calls = target["message"].setdefault("tool_calls", [])
                    for call in value:
                        call_index = call.get("index", len(calls))
                        while len(calls) <= call_index:
                            calls.append({"id": "", "type": "function", "function": {"name": "", "arguments": ""}})
                        merged = calls[call_index]
                        for field in ("id", "type"):
                            if call.get(field):
                                merged[field] = call[field]
                        fn = call.get("function") or {}
                        if fn.get("name"):
                            merged["function"]["name"] += fn["name"]
                        if fn.get("arguments"):
                            merged["function"]["arguments"] += fn["arguments"]
                elif isinstance(value, str):
                    target["message"][key] = target["message"].get(key, "") + value
                else:
                    target["message"][key] = value
            if choice.get("finish_reason") is not None:
                target["finish_reason"] = choice["finish_reason"]
    if result is None:
        return None
    result.setdefault("object", "chat.completion")
    result["choices"] = [choices[index] for index in sorted(choices)]
    return result if result["choices"] else None


def _merge_anthropic(events):
    message = None
    blocks = {}
    for event, data in events:
        if event == "message_start":
            message = dict(data.get("message") or {})
            message["content"] = []
        elif event == "content_block_start":
            index = data.get("index", 0)
            block = dict(data.get("content_block") or {})
            # tool_use 的初始 input 通常是 {}，后续 input_json_delta 才是 JSON 字符串分片。
            # 先将对象序列化为缓冲文本，收集完成后再还原为对象。
            if block.get("type") == "tool_use" and isinstance(block.get("input"), dict):
                block["input"] = json.dumps(block["input"], ensure_ascii=False) if block["input"] else ""
            blocks[index] = block
        elif event == "content_block_delta":
            block = blocks.setdefault(data.get("index", 0), {"type": "text", "text": ""})
            delta = data.get("delta") or {}
            if delta.get("type") == "text_delta":
                block["text"] = block.get("text", "") + delta.get("text", "")
            elif delta.get("type") == "thinking_delta":
                block["thinking"] = block.get("thinking", "") + delta.get("thinking", "")
            elif delta.get("type") == "input_json_delta":
                existing_input = block.get("input", "")
                if isinstance(existing_input, dict):
                    existing_input = json.dumps(existing_input, ensure_ascii=False)
                block["input"] = str(existing_input) + delta.get("partial_json", "")
        elif event == "message_delta" and message is not None:
            message.update(data.get("delta") or {})
            if data.get("usage"):
                message["usage"] = {**message.get("usage", {}), **data["usage"]}
    if message is None:
        return None
    message["content"] = [blocks[index] for index in sorted(blocks)]
    for block in message["content"]:
        if block.get("type") == "tool_use" and isinstance(block.get("input"), str):
            try:
                block["input"] = json.loads(block["input"])
            except json.JSONDecodeError:
                pass
    return message


def _merge_openai_responses(events):
    for event, data in reversed(events):
        if event == "response.completed" and isinstance(data.get("response"), dict):
            return data["response"]
    return None


def _merge_gemini(events):
    result = {}
    candidates = {}
    for _, data in events:
        if not isinstance(data, dict):
            continue
        result.update(copy.deepcopy({key: value for key, value in data.items() if key != "candidates"}))
        for position, candidate in enumerate(data.get("candidates") or []):
            if not isinstance(candidate, dict):
                continue
            index = candidate.get("index", position)
            target = candidates.setdefault(index, {"index": index})
            target.update(copy.deepcopy({key: value for key, value in candidate.items() if key != "content"}))
            content = candidate.get("content")
            if not isinstance(content, dict):
                continue
            merged_content = target.setdefault("content", {})
            merged_content.update(copy.deepcopy({key: value for key, value in content.items() if key != "parts"}))
            parts = merged_content.setdefault("parts", [])
            for part in content.get("parts") or []:
                if not isinstance(part, dict):
                    parts.append(copy.deepcopy(part))
                    continue
                # Only adjacent plain text deltas with identical metadata may coalesce.
                # Tool calls and signatures retain their exact part boundaries.
                previous = parts[-1] if parts else None
                metadata = {key: value for key, value in part.items() if key != "text"}
                if (isinstance(previous, dict) and isinstance(part.get("text"), str)
                        and isinstance(previous.get("text"), str)
                        and "thoughtSignature" not in part and "thoughtSignature" not in previous
                        and {key: value for key, value in previous.items() if key != "text"} == metadata):
                    previous["text"] += part["text"]
                else:
                    parts.append(copy.deepcopy(part))
    if candidates:
        result["candidates"] = [candidates[index] for index in sorted(candidates)]
    return result or None


def merge_sse_response(chunks: list[bytes], api_type: str, path: str) -> dict | None:
    events = list(_sse_events(chunks))
    if api_type == "gemini":
        return _merge_gemini(events)
    if api_type == "anthropic":
        return _merge_anthropic(events)
    if path == "/v1/responses":
        return _merge_openai_responses(events)
    return _merge_openai_chat(events)


async def collect_stream_as_json(
    upstream_cm, response, *, api_type: str, path: str, request=None, input_tokens: int = 0,
    idle_timeout: float | None = None,
) -> dict:
    """Consume an already-open upstream SSE response and reconstruct a normal JSON body."""
    chunks = list(getattr(response, "_prefetched_chunks", None) or [])
    deadline = getattr(response, "_stream_deadline", None)
    if deadline is None:
        deadline = StreamOutputDeadline(idle_timeout)
        response._stream_deadline = deadline
        for chunk in chunks:
            deadline.consume(chunk)
    audit_tracker = StreamAuditTracker(request, api_type, input_tokens) if request is not None else None
    if audit_tracker is not None:
        for chunk in chunks:
            audit_tracker.consume(chunk)
    stream_iter = getattr(response, "_stream_iter", None) or response.aiter_bytes()
    try:
        while True:
            try:
                chunk = await _next_stream_chunk(stream_iter, deadline=deadline)
            except StreamIdleTimeout as exc:
                raise HTTPException(status_code=504, detail="Upstream stream became idle while aggregating response") from exc
            if chunk is None:
                break
            if chunk:
                chunks.append(chunk)
                if audit_tracker is not None:
                    audit_tracker.consume(chunk)
    finally:
        await upstream_cm.__aexit__(None, None, None)
    if audit_tracker is not None:
        audit_tracker.finish()
    merged = merge_sse_response(chunks, api_type, path)
    if not merged:
        raise HTTPException(status_code=502, detail="Upstream stream did not produce a valid response")
    return merged
