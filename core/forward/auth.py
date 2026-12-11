from fastapi import Header, HTTPException, Request

from core.access_keys import authenticate_key
from core.config import PROXY_API_KEY


def verify_openai_auth(authorization: str = Header(default="")):
    token = authorization[7:] if authorization.startswith("Bearer ") else ""
    return authenticate_key(token, PROXY_API_KEY)


def verify_anthropic_auth(x_api_key: str = Header(default=""), authorization: str = Header(default="")):
    bearer_token = authorization[7:] if authorization.startswith("Bearer ") else ""
    if PROXY_API_KEY and PROXY_API_KEY in (x_api_key, bearer_token):
        return None
    # An explicit x-api-key takes precedence over an Authorization header.
    return authenticate_key(x_api_key or bearer_token, PROXY_API_KEY)


def verify_gemini_auth(request: Request):
    header_key = request.headers.get("x-goog-api-key", "")
    query_key = request.query_params.get("key", "")
    authorization = request.headers.get("authorization", "")
    bearer = authorization[7:] if authorization.startswith("Bearer ") else ""
    return authenticate_key(header_key or query_key or bearer, PROXY_API_KEY)


def set_access_key_audit(request: Request, access_key: dict | None) -> None:
    request.state.audit_access_key_id = access_key["id"] if access_key is not None else "general"
    request.state.audit_access_key_name = access_key["name"] if access_key is not None else "通用 Key"


def verify_general_auth(authorization: str = "", x_api_key: str = "", *, request: Request | None = None):
    access_key = verify_anthropic_auth(x_api_key, authorization)
    if request is not None:
        set_access_key_audit(request, access_key)
    if access_key is not None:
        raise HTTPException(status_code=403, detail="此接口仅允许通用 Key 访问")


def verify_admin_api(request: Request):
    path = request.scope["route"].path
    if path.startswith("/api/") and path != "/api/verify-key":
        verify_general_auth(request.headers.get("authorization", ""), request.headers.get("x-api-key", ""))
