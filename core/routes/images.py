import base64
import logging
from datetime import datetime

from fastapi import APIRouter, Header, HTTPException
from fastapi.responses import JSONResponse

from core.forward import IMAGE_BACKUP_DIR
from core.forward.auth import verify_general_auth

logger = logging.getLogger("ai_proxy_service")

router = APIRouter()


@router.get("/v1/images/task/{task_id}")
async def get_image_by_task_id(task_id: str, authorization: str = Header(default="")):
    verify_general_auth(authorization)

    if not IMAGE_BACKUP_DIR.exists():
        raise HTTPException(status_code=404, detail="Backup directory not found")

    date_str = datetime.now().strftime("%Y-%m-%d")
    date_dir = IMAGE_BACKUP_DIR / date_str

    if not date_dir.exists():
        raise HTTPException(status_code=404, detail="Image not found for this task_id")

    patterns = [f"{task_id}_*.png", f"{task_id}_1_*.png", f"{task_id}_2_*.png"]
    found_files = []
    for pattern in patterns:
        found_files.extend(date_dir.glob(pattern))

    if not found_files:
        raise HTTPException(status_code=404, detail="Image not found for this task_id")

    file_path = sorted(found_files, key=lambda item: item.stat().st_mtime, reverse=True)[0]
    image_bytes = file_path.read_bytes()

    return JSONResponse(content={
        "task_id": task_id,
        "filename": file_path.name,
        "b64_json": base64.b64encode(image_bytes).decode(),
        "created_at": int(file_path.stat().st_mtime * 1000)
    })
