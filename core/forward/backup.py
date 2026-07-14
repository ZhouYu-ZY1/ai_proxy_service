import asyncio
import base64
import logging
import mimetypes
import re
from datetime import datetime
from pathlib import Path
from urllib.parse import urlparse

import httpx

logger = logging.getLogger("ai_proxy_service")
IMAGE_BACKUP_DIR = Path(__file__).resolve().parents[2] / "ai_image"


def _safe_filename_part(value: str, default: str) -> str:
    value = re.sub(r"[^a-zA-Z0-9._-]+", "_", value or "").strip("._-")
    return value[:60] or default


def _extension_from_content_type(content_type: str) -> str:
    content_type = (content_type or "").split(";", 1)[0].strip().lower()
    if content_type == "image/jpeg":
        return ".jpg"
    return mimetypes.guess_extension(content_type) or ".png"


def _extension_from_url(url: str) -> str:
    suffix = Path(urlparse(url).path).suffix.lower()
    if suffix in {".png", ".jpg", ".jpeg", ".webp", ".gif"}:
        return ".jpg" if suffix == ".jpeg" else suffix
    return ".png"


async def _write_image_backup(content: bytes, filename: str, target_dir: Path | None = None):
    def write_file():
        directory = target_dir or IMAGE_BACKUP_DIR
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / filename
        path.write_bytes(content)
        return path

    return await asyncio.to_thread(write_file)


async def _backup_image_response(response: httpx.Response, payload: dict):
    from core.forward.http_client import get_http_client
    task_id = payload.get("task_id")
    logger.info(
        "图像备份检查 状态=%s 内容类型=%s 模型=%s 任务ID=%s",
        response.status_code,
        response.headers.get("content-type", ""),
        payload.get("model"),
        task_id,
    )
    if response.status_code >= 400:
        return
    content_type = response.headers.get("content-type", "")
    if "application/json" not in content_type:
        return
    try:
        data = response.json()
    except ValueError as exc:
        logger.warning("跳过图像备份，响应非JSON格式：%s", exc)
        return

    items = data.get("data") if isinstance(data, dict) else None
    if not isinstance(items, list):
        return

    model = _safe_filename_part(str(payload.get("model", "image")), "image")
    task_id = payload.get("task_id")
    safe_task_id = _safe_filename_part(str(task_id), "") if task_id else ""
    date_dir = IMAGE_BACKUP_DIR / datetime.now().strftime("%Y-%m-%d")
    saved_count = 0
    for index, item in enumerate(items, start=1):
        if not isinstance(item, dict):
            continue
        if safe_task_id:
            stem = f"{safe_task_id}_{index}"
        else:
            timestamp = datetime.now().strftime("%H%M%S_%f")
            stem = f"{timestamp}_{model}_{index}"
        try:
            if item.get("b64_json"):
                raw = item["b64_json"]
                if "," in raw and raw.lstrip().startswith("data:"):
                    raw = raw.split(",", 1)[1]
                image_bytes = base64.b64decode(raw)
                path = await _write_image_backup(image_bytes, f"{stem}.png", date_dir)
            elif item.get("url"):
                image_url = item["url"]
                if image_url.startswith("data:image"):
                    header, raw = image_url.split(",", 1)
                    ext = _extension_from_content_type(header.split(";", 1)[0].removeprefix("data:"))
                    image_bytes = base64.b64decode(raw)
                    path = await _write_image_backup(image_bytes, f"{stem}{ext}", date_dir)
                else:
                    download = await get_http_client().get(image_url, timeout=httpx.Timeout(60, connect=15, pool=5))
                    download.raise_for_status()
                    ext = _extension_from_content_type(download.headers.get("content-type", ""))
                    if ext == ".png":
                        ext = _extension_from_url(image_url)
                    path = await _write_image_backup(download.content, f"{stem}{ext}", date_dir)
            else:
                continue
            saved_count += 1
            logger.info("图像备份已保存：%s", path)
        except Exception as exc:
            logger.warning("图像备份保存失败，项 %s：%s", index, exc)

    if saved_count:
        logger.info("图像备份完成，已保存 %d 项，目录=%s", saved_count, date_dir)
