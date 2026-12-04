from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse

from core import storage
from core.access_keys import provider_key_options, public_access_key, read_access_key_secret, write_access_key
from core.config_manager import load_config_data
from core.forward import auth

router = APIRouter()


@router.get("/api/access-keys")
async def list_access_keys():
    data = load_config_data()
    return {
        "items": [public_access_key(item, data) for item in storage.load_access_keys()],
        "provider_keys": {provider["id"]: provider_key_options(provider) for provider in data.get("providers", [])},
    }


@router.post("/api/access-keys", status_code=201)
async def create_access_key(request: Request):
    result = write_access_key(await request.json(), auth.PROXY_API_KEY)
    return JSONResponse(result, status_code=201, headers={"Cache-Control": "no-store"})


@router.get("/api/access-keys/{key_id}/secret")
async def get_access_key_secret(key_id: str):
    return JSONResponse({"key": read_access_key_secret(key_id)}, headers={"Cache-Control": "no-store"})


@router.put("/api/access-keys/{key_id}")
async def update_access_key(key_id: str, request: Request):
    result = write_access_key(await request.json(), auth.PROXY_API_KEY, key_id)
    return JSONResponse(result, headers={"Cache-Control": "no-store"})


@router.delete("/api/access-keys/{key_id}")
async def delete_access_key(key_id: str):
    if not storage.delete_access_key(key_id):
        raise HTTPException(status_code=404, detail="Key 配置不存在")
    return {"success": True}
