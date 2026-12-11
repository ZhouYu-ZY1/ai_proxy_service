"""Native Gemini path handling and response inspection (no protocol conversion)."""

import json
import re
from urllib.parse import quote, unquote, urlsplit, urlunsplit

from core.forward.proxy_manager import ProxyRoute, wrap_via_url_proxy

_GENERATE_PATH = re.compile(r"^/(v1(?:beta|alpha)?)/models/([^/?]+):(generateContent|streamGenerateContent)$")
_VERSION_SUFFIX = re.compile(r"/v1(?:beta|alpha)?$")


def is_gemini_path(path: str) -> bool:
    return bool(_GENERATE_PATH.fullmatch(urlsplit(path).path))


def gemini_model_from_path(path: str) -> str:
    match = _GENERATE_PATH.fullmatch(urlsplit(path).path)
    return unquote(match.group(2)) if match else ""


def resolve_gemini_path(path: str, model: str) -> str:
    """Replace only the model segment, retaining version, operation, and query."""
    parsed = urlsplit(path)
    match = _GENERATE_PATH.fullmatch(parsed.path)
    if not match or not model:
        return path
    model = str(model).removeprefix("models/")
    target = f"/{match.group(1)}/models/{quote(model, safe='-._~')}:{match.group(3)}"
    return urlunsplit(("", "", target, parsed.query, parsed.fragment))


def build_gemini_url(base_url: str, path: str, route: ProxyRoute | None = None) -> str:
    """Join a native path to a root/prefix or a configured API-version endpoint."""
    base = urlsplit(base_url)
    request = urlsplit(path)
    prefix = base.path.rstrip("/")
    target_path = request.path
    if _VERSION_SUFFIX.search(prefix):
        target_path = re.sub(r"^/v1(?:beta|alpha)?(?=/)", "", target_path)
    target = urlunsplit((base.scheme, base.netloc, prefix + "/" + target_path.lstrip("/"), request.query, ""))
    if route is not None and route.is_url_proxy and route.url_gateway:
        return wrap_via_url_proxy(route.url_gateway, target)
    return target


def gemini_output_text(data: dict) -> str:
    """Extract generated text and function calls without counting inline binary data."""
    output = []
    for candidate in data.get("candidates") or []:
        if not isinstance(candidate, dict):
            continue
        content = candidate.get("content") or {}
        if not isinstance(content, dict):
            continue
        for part in content.get("parts") or []:
            if not isinstance(part, dict):
                continue
            if isinstance(part.get("text"), str):
                output.append(part["text"])
            for key in ("functionCall", "executableCode", "codeExecutionResult"):
                if isinstance(part.get(key), dict):
                    output.append(json.dumps(part[key], ensure_ascii=False, separators=(",", ":")))
    return "".join(output)


def has_gemini_output(data: dict) -> bool:
    if gemini_output_text(data):
        return True
    for candidate in data.get("candidates") or []:
        if not isinstance(candidate, dict):
            continue
        for part in (candidate.get("content") or {}).get("parts") or []:
            if isinstance(part, dict) and any(part.get(key) for key in ("inlineData", "fileData")):
                return True
    return False


def is_gemini_terminal(data: dict) -> bool:
    """A safety block or finish reason is valid even when no content was generated."""
    feedback = data.get("promptFeedback")
    if isinstance(feedback, dict) and feedback.get("blockReason"):
        return True
    return any(isinstance(item, dict) and item.get("finishReason") for item in data.get("candidates") or [])
