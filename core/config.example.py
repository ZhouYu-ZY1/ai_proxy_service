# 首次运行时复制为 core/config.py，并设置自己的 PROXY_API_KEY。
# core/config.py 是本机配置，不纳入 Git 版本控制。

# ==================== 服务配置 ====================
HOST = "127.0.0.1"
PORT = 8888
REQUEST_TIMEOUT = 300
IMAGE_REQUEST_TIMEOUT = 180
UPSTREAM_CONNECT_TIMEOUT = 30
UPSTREAM_POOL_TIMEOUT = 5
STREAM_IDLE_TIMEOUT_SECONDS = 60
UPSTREAM_MAX_CONNECTIONS = 50
UPSTREAM_MAX_KEEPALIVE_CONNECTIONS = 20
MAX_CONCURRENT_IMAGE_REQUESTS = 2
PROXY_API_KEY = "replace-with-a-long-random-key"

# ==================== 消息屏蔽词 ====================
BLOCKED_KEYWORDS = [
    "公益服务器压力很大",
    "当前繁忙，稍后恢复",
    "The request failed.",
    "The request failed. Please try again.",
]

# ==================== 初始模型映射 ====================
# 运行后可在管理面板中按服务商调整，以实际可用的上游模型为准。
OPENAI_MODEL_MAP = {
    "openai-low": "gpt-5.3-codex",
    "openai-medium": "gpt-5.4",
    "openai-high": "gpt-5.5",
}

ANTHROPIC_MODEL_MAP = {
    "claude-low": "claude-haiku-4-5-20251001",
    "claude-medium": "claude-sonnet-4-6",
    "claude-high": "claude-opus-4-6",
}

# Gemini 原生接口的 URL 模型别名；请求体中的 contents、图片和工具字段保持原样。
GEMINI_MODEL_MAP = {
    "gemini-low": "gemini-2.5-flash-lite",
    "gemini-medium": "gemini-2.5-flash",
    "gemini-high": "gemini-2.5-pro",
}
