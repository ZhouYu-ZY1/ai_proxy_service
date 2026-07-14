import logging

from fastapi import Header, HTTPException

from core.config import PROXY_API_KEY

logger = logging.getLogger("ai_proxy_service")


def verify_openai_auth(authorization: str = Header(default="")):
    if not authorization.startswith("Bearer ") or authorization[7:] != PROXY_API_KEY:
        logger.warning("OpenAI 认证失败")
        raise HTTPException(status_code=401, detail="Authorization invalid")


def verify_anthropic_auth(x_api_key: str = Header(default=""), authorization: str = Header(default="")):
    bearer_token = authorization[7:] if authorization.startswith("Bearer ") else ""
    if x_api_key == PROXY_API_KEY or bearer_token == PROXY_API_KEY:
        return
    logger.warning("Anthropic 认证失败")
    raise HTTPException(status_code=401, detail="x-api-key or Authorization invalid")
