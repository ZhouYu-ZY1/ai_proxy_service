import logging
import re

logger = logging.getLogger("ai_proxy_service")


def _multipart_boundary(content_type: str) -> str:
    match = re.search(r'boundary="?([^";]+)"?', content_type or "")
    return match.group(1) if match else ""


def _extract_multipart_field(body: bytes, field_name: str) -> str | None:
    marker = f'name="{field_name}"'.encode("utf-8")
    start = body.find(marker)
    if start < 0:
        logger.info("分片字段 %s 未找到", field_name)
        return None

    header_end = body.find(b"\r\n\r\n", start)
    separator_len = 4
    if header_end < 0:
        header_end = body.find(b"\n\n", start)
        separator_len = 2
    if header_end < 0:
        logger.info("分片字段 %s 头部结束标记未找到", field_name)
        return None

    value_start = header_end + separator_len
    value_end = body.find(b"\r\n--", value_start)
    if value_end < 0:
        value_end = body.find(b"\n--", value_start)
    if value_end < 0:
        value_end = len(body)

    value = body[value_start:value_end].decode("utf-8", errors="ignore").strip()
    logger.info("分片字段 %s 已解析值=%s", field_name, value[:120] if value else None)
    return value or None


def _multipart_with_overrides(body: bytes, boundary: str, values: dict[str, str]) -> bytes:
    result = body
    for field_name, field_value in values.items():
        value_bytes = str(field_value).encode("utf-8")
        marker = f'name="{field_name}"'.encode("utf-8")
        start = result.find(marker)
        if start >= 0:
            header_end = result.find(b"\r\n\r\n", start)
            separator_len = 4
            line_break = b"\r\n"
            if header_end < 0:
                header_end = result.find(b"\n\n", start)
                separator_len = 2
                line_break = b"\n"
            if header_end < 0:
                continue
            value_start = header_end + separator_len
            value_end = result.find(line_break + b"--", value_start)
            if value_end < 0:
                value_end = len(result)
            result = result[:value_start] + value_bytes + result[value_end:]
            continue

        closing = f"--{boundary}--".encode("utf-8")
        insertion = (
            f"--{boundary}\r\n"
            f"Content-Disposition: form-data; name=\"{field_name}\"\r\n\r\n"
            f"{field_value}\r\n"
        ).encode("utf-8")
        close_index = result.rfind(closing)
        if close_index >= 0:
            result = result[:close_index] + insertion + result[close_index:]
    return result
