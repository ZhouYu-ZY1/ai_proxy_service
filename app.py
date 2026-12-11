import logging
import re
import time
import uuid
from contextlib import asynccontextmanager

import uvicorn
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles

from core.config import HOST, PORT, REQUEST_TIMEOUT
from core.forward import close_http_client, init_http_client
from core.routes.admin import STATIC_DIR, router as admin_router
from core.routes.images import router as images_router
from core.routes.proxy import router as proxy_router
from core.routes.gemini import router as gemini_router
from core.forward.gemini import is_gemini_path
from core.storage import DATABASE_PATH, initialize_storage
from core.usage_stats import record_request_audit

class StreamProgressHandler(logging.StreamHandler):
    """在交互式终端中原地刷新流式 token 进度。"""

    def __init__(self):
        super().__init__()
        self._active_request_id: str | None = None

    def emit(self, record: logging.LogRecord) -> None:
        try:
            is_progress = getattr(record, "stream_progress", False)
            request_id = getattr(record, "stream_progress_request_id", None)

            if is_progress and self.stream.isatty():
                if self._active_request_id not in (None, request_id):
                    self.stream.write("\n")
                self.stream.write("\r\033[2K" + self.format(record))
                self.flush()
                self._active_request_id = request_id
                return

            if self._active_request_id is not None:
                self.stream.write("\n")
                self._active_request_id = None

            super().emit(record)
        except Exception:
            self.handleError(record)


class QueryKeyLogFilter(logging.Filter):
    """Redact URL query credentials without changing Uvicorn's access arguments."""

    _query_key = re.compile(r'''([?&]key=)[^&\s'"<>]*''', re.IGNORECASE)

    def filter(self, record: logging.LogRecord) -> bool:
        def redact(value):
            text = str(value)
            safe = self._query_key.sub(r'\1[REDACTED]', text)
            return safe if safe != text else value

        record.msg = redact(record.msg)
        if isinstance(record.args, dict):
            record.args = {key: redact(value) for key, value in record.args.items()}
        elif record.args:
            record.args = tuple(redact(value) for value in record.args)
        return True


query_key_log_filter = QueryKeyLogFilter()
for name in ('uvicorn.access', 'httpx'):
    logging.getLogger(name).addFilter(query_key_log_filter)


console_handler = StreamProgressHandler()
console_handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s"))
logging.basicConfig(level=logging.INFO, handlers=[console_handler])
logger = logging.getLogger("ai_proxy_service")


@asynccontextmanager
async def lifespan(app: FastAPI):
    initialize_storage()
    init_http_client(REQUEST_TIMEOUT)
    logger.info("AI 代理服务启动：http://%s:%s", HOST, PORT)
    logger.info("配置数据库：%s", DATABASE_PATH)
    logger.info("配置管理页面：http://%s:%s/admin", HOST, PORT)
    logger.info("支持接口：/v1/chat/completions、/v1/responses、/v1/messages、/v1beta/models/{model}:generateContent、/v1beta/models/{model}:streamGenerateContent、/v1/images/generations、/v1/images/edits")
    logger.info("对外模型：openai-low/medium/high、claude-low/medium/high、gemini-low/medium/high")
    yield
    await close_http_client()
    logger.info("AI 代理服务已关闭")


app = FastAPI(lifespan=lifespan)


def _audit_access_key(request) -> dict:
    return {
        "access_key_id": getattr(request.state, "audit_access_key_id", ""),
        "access_key_name": getattr(request.state, "audit_access_key_name", ""),
    }


@app.middleware("http")
async def audit_proxy_request(request, call_next):
    """Record actual proxy outcomes without retaining request content."""
    path = request.url.path
    is_proxy_call = request.method == "POST" and (
        (path.startswith("/v1/") and not path.endswith("/count_tokens")) or is_gemini_path(path)
    )
    if not is_proxy_call:
        return await call_next(request)

    request_id = request.headers.get("x-request-id") or uuid.uuid4().hex
    request.state.audit_request_id = request_id
    request.state.audit_model = "unknown"
    request.state.audit_access_key_id = "unauthenticated"
    request.state.audit_access_key_name = "未认证请求"
    started = time.perf_counter()
    request.state.audit_started_at = started
    request.state.audit_first_token_latency_ms = None
    request.state.audit_token_count = 0
    request.state.audit_input_tokens = None
    request.state.audit_output_tokens = None
    request.state.audit_total_tokens = None
    request.state.audit_client_stream = None
    request.state.audit_upstream_stream = None
    try:
        response = await call_next(request)
    except HTTPException as exc:
        await record_request_audit(
            request_id=request_id, model=getattr(request.state, "audit_model", "unknown"),
            status_code=exc.status_code, total_latency_ms=round((time.perf_counter() - started) * 1000),
            error_summary=f"Proxy response status {exc.status_code}",
            **_audit_access_key(request),
        )
        raise
    except Exception:
        await record_request_audit(
            request_id=request_id, model=getattr(request.state, "audit_model", "unknown"),
            status_code=502, total_latency_ms=round((time.perf_counter() - started) * 1000),
            error_summary="Request processing error",
            **_audit_access_key(request),
        )
        raise

    response.headers["X-Request-Id"] = request_id
    original_iterator = response.body_iterator

    async def audited_body():
        status_code = response.status_code
        error_summary = "" if status_code < 400 else f"Proxy response status {status_code}"
        try:
            async for chunk in original_iterator:
                yield chunk
        except Exception:
            status_code = getattr(request.state, "audit_stream_status", 502)
            error_summary = getattr(request.state, "audit_stream_error", "Response stream interrupted")
            raise
        finally:
            await record_request_audit(
                request_id=request_id, model=getattr(request.state, "audit_model", "unknown"),
                status_code=status_code, total_latency_ms=round((time.perf_counter() - started) * 1000),
                first_token_latency_ms=getattr(request.state, "audit_first_token_latency_ms", None),
                token_count=getattr(request.state, "audit_token_count", 0),
                input_tokens=getattr(request.state, "audit_input_tokens", None),
                output_tokens=getattr(request.state, "audit_output_tokens", None),
                total_tokens=getattr(request.state, "audit_total_tokens", None),
                client_stream=getattr(request.state, "audit_client_stream", None),
                upstream_stream=getattr(request.state, "audit_upstream_stream", None),
                error_summary=error_summary,
                **_audit_access_key(request),
            )

    response.body_iterator = audited_body()
    return response

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(proxy_router)
app.include_router(gemini_router)
app.include_router(admin_router)
app.include_router(images_router)
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


if __name__ == "__main__":
    uvicorn.run(
        "app:app", host=HOST, port=PORT, log_level="info",
        timeout_graceful_shutdown=1,
    )
