# ==================== 服务配置 ====================
HOST = "127.0.0.1"
PORT = 8888
REQUEST_TIMEOUT = 300
IMAGE_REQUEST_TIMEOUT = 180
UPSTREAM_CONNECT_TIMEOUT = 30
UPSTREAM_POOL_TIMEOUT = 5
# 流式空闲超时：首段与后续分片统一使用该阈值
STREAM_IDLE_TIMEOUT_SECONDS = 60
UPSTREAM_MAX_CONNECTIONS = 50
UPSTREAM_MAX_KEEPALIVE_CONNECTIONS = 20
MAX_CONCURRENT_IMAGE_REQUESTS = 2
PROXY_API_KEY = "zhouyu666"

# ==================== 消息屏蔽词 ====================
BLOCKED_KEYWORDS = [
    "公益服务器压力很大",
    "当前繁忙，稍后恢复",
    "The request failed.",
    "The request failed. Please try again."
]

# ==================== 模型映射 ====================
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

# ==================== api.code-relay.com上游可用模型参考 ====================
# OpenAI 兼容：
#   gpt-5.1-codex     输入 $5.0000/M  输出 $40.0000/M
#   gpt-5.3-codex     输入 $1.7500/M  输出 $14.0000/M
#   gpt-5.4           输入 $2.5000/M  输出 $20.0000/M
#   gpt-5.5           输入 $5.0000/M  输出 $40.0000/M
# Anthropic 兼容：
#   claude-3-5-haiku-20241022       输入 $1.0000/M  输出 $5.0000/M
#   claude-haiku-4-5-20251001       输入 $1.0000/M  输出 $2.5000/M
#   claude-opus-4-5-20251101        输入 $5.0000/M  输出 $25.0000/M
#   claude-opus-4-6                 输入 $5.0000/M  输出 $25.0000/M
#   claude-opus-4-6-thinking-medium 输入 $5.0000/M  输出 $25.0000/M
#   claude-opus-4-7                 输入 $5.0000/M  输出 $25.0000/M
#   claude-sonnet-4-20250514        输入 $3.0000/M  输出 $15.0000/M
#   claude-sonnet-4-5               输入 $3.0000/M  输出 $15.0000/M
#   claude-sonnet-4-5-20250929      输入 $3.0000/M  输出 $15.0000/M
#   claude-sonnet-4-6               输入 $3.0000/M  输出 $15.0000/M
