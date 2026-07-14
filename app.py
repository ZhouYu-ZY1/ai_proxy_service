import logging
from contextlib import asynccontextmanager

import uvicorn
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles

from core.config import HOST, PORT, REQUEST_TIMEOUT
from core.forward import close_http_client, init_http_client
from core.routes.admin import STATIC_DIR, router as admin_router
from core.routes.images import router as images_router
from core.routes.proxy import router as proxy_router
from core.storage import DATABASE_PATH, initialize_storage

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
logger = logging.getLogger("ai_proxy_service")


@asynccontextmanager
async def lifespan(app: FastAPI):
    initialize_storage()
    init_http_client(REQUEST_TIMEOUT)
    logger.info("AI 代理服务启动：http://%s:%s", HOST, PORT)
    logger.info("配置数据库：%s", DATABASE_PATH)
    logger.info("配置管理页面：http://%s:%s/admin", HOST, PORT)
    logger.info("支持接口：/v1/chat/completions、/v1/responses、/v1/messages、/v1/images/generations、/v1/images/edits")
    logger.info("对外模型：openai-low/medium/high、claude-low/medium/high")
    yield
    await close_http_client()
    logger.info("AI 代理服务已关闭")


app = FastAPI(lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(proxy_router)
app.include_router(admin_router)
app.include_router(images_router)
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


if __name__ == "__main__":
    uvicorn.run(
        "app:app", host=HOST, port=PORT, log_level="info",
        timeout_graceful_shutdown=1,
    )
