# AI Proxy Service

> 一个入口，连接不同模型。面向多客户端、多服务商的 AI API 代理与可视化管理面板。

[![Python](https://img.shields.io/badge/Python-3.10%2B-3776ab)](https://www.python.org/)
[![FastAPI](https://img.shields.io/badge/FastAPI-009688)](https://fastapi.tiangolo.com/)
[![SQLite](https://img.shields.io/badge/SQLite-本地存储-003b57)](#数据存储)
[![Web UI](https://img.shields.io/badge/Web_UI-浅色_%2F_深色-2563eb)](#界面预览)

为不同 AI 客户端统一提供访问地址，集中管理上游服务商、API Key、模型映射与代理线路。通过专用 Key，可以为 Codex、Claude Code、Cursor 等客户端分别指定服务商和模型，并按 Key 查看调用用量与请求表现。

项目地址：[Gitee · ai_proxy_service](https://gitee.com/zhou-yu6/ai_proxy_service)

## 功能特性

- **多种 API 入口**：支持 OpenAI Chat Completions / Responses、Anthropic Messages，以及图像生成与编辑。
- **服务商集中管理**：多 Key、备注、标签、搜索、排序等级和归档；桌面端采用三列瀑布流卡片布局。
- **独立主备路由**：OpenAI 与 Anthropic 分别设置主备服务商、目标模型、重试次数和超时，支持并发请求与自动切换策略。
- **专用访问 Key**：按客户端独立配置协议与主备服务商，支持启停、固定模型和用量筛选。
- **模型映射与测试**：使用低 / 中 / 高档位别名，按服务商映射模型；支持模型发现与请求测试。
- **Key 轮换与代理线路**：按服务商控制上游 Key 轮换；聊天请求支持直连、HTTP、HTTPS、SOCKS5 和 URL 网关线路。
- **用量与请求分析**：累计 / 今日 Token、请求量、成功率、首字耗时、总耗时、小时趋势、模型表现和请求明细。
- **在线验证与响应式界面**：内置聊天和生图入口，支持流式输出、浅色 / 深色外观及移动端布局。

## 界面预览

> 以下截图使用隔离的演示数据，服务商地址、Key、聊天内容和用量均为示例。

**服务商配置 · 协议路由与三列卡片**

![服务商配置：OpenAI、Anthropic 与图像路由，以及服务商卡片](docs/images/providers-light.png)

| **专用 Key · 为不同客户端分配独立路由** | **使用数据 · 用量、趋势与模型表现** |
| :---: | :---: |
| <a href="docs/images/access-keys.png"><img src="docs/images/access-keys.png" alt="专用 Key 配置演示，点击查看原图" width="400"></a> | <a href="docs/images/usage.png"><img src="docs/images/usage.png" alt="使用数据与请求分析演示，点击查看原图" width="400"></a> |

**在线聊天 · 模型与路由验证**

![在线聊天：模型选择、流式输出与示例对话](docs/images/chat.png)

<details>
<summary>查看深色外观与移动端预览</summary>

**深色外观**

![服务商配置深色外观](docs/images/providers-dark.png)

**移动端 · 首次使用**

<img src="docs/images/providers-mobile.png" alt="移动端服务商配置" width="390">

</details>

## 快速开始

### 运行环境

- Python 3.10 及以上。
- Windows、Linux 或 macOS；使用浏览器访问管理面板。
- 可访问所配置的上游 API；上游需支持对应的请求协议与模型。
- Node.js 仅用于运行前端回归测试，日常启动无需安装前端构建工具。

### 1. 获取代码并安装依赖

```bash
git clone https://gitee.com/zhou-yu6/ai_proxy_service.git
cd ai_proxy_service
python -m venv .venv
```

激活虚拟环境：

```powershell
# Windows PowerShell
.\.venv\Scripts\Activate.ps1
```

```bash
# Linux / macOS
source .venv/bin/activate
```

安装依赖：

```bash
python -m pip install -r requirements.txt
```

### 2. 创建本机配置

首次运行时，将示例配置复制为 `core/config.py`：

```powershell
# Windows PowerShell
Copy-Item core/config.example.py core/config.py
```

```bash
# Linux / macOS
cp core/config.example.py core/config.py
```

编辑 `core/config.py`，将 `PROXY_API_KEY` 改为自己生成的随机长字符串。它同时用于管理面板登录和通用 API 访问；此处使用的是本服务的访问凭证，上游服务商的 API Key 在管理面板中另外配置。

可用以下命令生成随机 Key：

```bash
python -c "import secrets; print(secrets.token_urlsafe(32))"
```

| 配置项 | 示例值 | 用途 |
| --- | --- | --- |
| `HOST` | `127.0.0.1` | 默认仅监听本机；如需局域网访问，可改为 `0.0.0.0` |
| `PORT` | `8888` | 服务端口 |
| `PROXY_API_KEY` | 自行设置 | 管理登录与通用访问 Key |
| `REQUEST_TIMEOUT` | `300` | 消息请求的默认超时秒数；槽位可单独设置 |
| `IMAGE_REQUEST_TIMEOUT` | `180` | 图像请求超时秒数 |

`core/config.py` 已加入 `.gitignore`。已有本机配置无需重新复制示例；修改该文件后需要重启服务。

如果从仍将 `core/config.py` 纳入 Git 跟踪的旧版本升级，请先将该文件备份到项目目录外，拉取新代码后恢复到原路径，避免升级时丢失原配置。数据库和图片也应按下方「数据存储」说明备份。

### 3. 启动服务

在项目根目录执行：

```bash
python app.py
```

- 管理面板：<http://127.0.0.1:8888/admin>
- 健康检查：<http://127.0.0.1:8888/health>，正常返回 `{"status":"ok"}`。
- OpenAI 兼容客户端的 Base URL：`http://127.0.0.1:8888/v1`。
- Anthropic 兼容客户端的服务地址：`http://127.0.0.1:8888`；请求端点为 `/v1/messages`。
- Gemini 原生客户端的服务地址：`http://127.0.0.1:8888`；默认版本为 `v1beta`，请求端点为 `/v1beta/models/{model}:generateContent`。

首次启动会自动创建 SQLite 数据库，管理面板从空数据状态开始。

### 4. 配置第一条可用路由

1. 使用 `PROXY_API_KEY` 登录管理面板。
2. 在「服务商配置」中添加名称、Base URL 和上游 API Key。
3. 检查该服务商的模型映射，也可发现上游模型并测试连通性。
4. 在服务商卡片中为 OpenAI、Claude 或 Gemini 分配线路 1；需要备用时，再设置线路 2。
5. 如需生图，切换到「图像生成」分配服务商与模型。
6. 打开「在线聊天」，发送一次请求，再到「使用数据」查看结果。

**服务商 Base URL 填写规则**：程序会追加完整的 `/v1/...` 路径。例如上游接口是 `https://api.example.com/v1/chat/completions`，服务商 Base URL 应填写 `https://api.example.com`，避免重复出现 `/v1/v1/`。上游带有额外路径前缀时，保留该前缀即可。

## 功能说明

### 服务商与模型

- OpenAI、Anthropic 和 Gemini 各有最多两个消息槽位，可分别配置主要与备用服务商。
- 对外提供 `openai-low/medium/high`、`claude-low/medium/high` 和 `gemini-low/medium/high` 三组档位别名，实际模型以服务商映射为准。
- 其他模型名可选择保持请求原值，或统一映射为指定模型；槽位也可直接固定目标模型。
- 服务商支持多把上游 Key。开启轮换后，按该服务商的 Key 列表依次选用；关闭时使用配置选中的 Key。
- 卡片支持标签筛选、名称 / 描述搜索和归档；选中的服务商置顶，其余按排序等级排列。

### 通用 Key 与专用 Key

| 类型 | 配置位置 | 访问范围 | 路由来源 |
| --- | --- | --- | --- |
| 通用 Key | `core/config.py` | 管理面板、管理 API、消息及图像接口 | 服务商页面中的通用路由 |
| 专用 Key | 管理面板 → Key 配置 | 已配置协议的消息接口及模型列表 | 该 Key 独立设置的主备槽位 |

- 专用 Key 创建时可以手动填写，也可以自动生成；**创建后不可修改 Key 本身**，名称、启用状态、服务商和模型等配置仍可编辑。
- 管理员可在 Key 配置列表中随时点击“复制 Key”，刷新页面或重启服务后仍可复制。列表默认只显示脱敏值，专用 Key 无权读取完整凭证。
- 数据库保存认证哈希、脱敏值和加密后的 Key 原值；独立加密文件位于 `data/access_keys.key`，请与数据库一同备份且不要提交到 Git。升级前仅保存哈希的旧 Key，可点击卡片上的“补录原 Key”，填写原值并验证一致后开启复制；不能填入不同的 Key，也无需更换客户端配置。
- 专用 Key 的 OpenAI / Anthropic / Gemini 槽位分别配置，可跟随服务商模型或指定固定模型。旧版专用 Key 升级后默认没有 Gemini 路由，需要在管理面板明确配置。
- **上游 Key 轮换始终以服务商配置为准**，使用专用 Key 时同样继承。
- 某个协议未配置，或引用的服务商不可用时，专用 Key 会返回相应错误；不会回退到通用路由。
- 专用 Key 不具备管理权限，也不能访问图像接口。

### 使用数据

- 上方用量总览按所选 Key 展示历史累计与今日数据。
- 下方请求分析可继续按日期、模型和成功 / 失败状态筛选，查看小时趋势和模型表现。
- 请求明细包含 Key 名称、模型、状态码、首字 / 总耗时、输入 / 输出 / 总 Token、流式模式及请求 ID。
- 无请求时成功率显示为 `—`；上游没有返回完整 Token 用量时会使用本地估算，不作为计费依据。

## API 使用示例

将下面的 `YOUR_PROXY_OR_DEDICATED_KEY` 替换为通用 Key 或具有对应协议权限的专用 Key。示例使用 Bash / 兼容 Shell 的续行语法；Windows 也可通过客户端或 API 调试工具发送相同请求。

### OpenAI Chat Completions

```bash
curl http://127.0.0.1:8888/v1/chat/completions \
  -H "Authorization: Bearer YOUR_PROXY_OR_DEDICATED_KEY" \
  -H "Content-Type: application/json" \
  -d '{"model":"openai-high","messages":[{"role":"user","content":"你好，请简要介绍你的能力。"}],"stream":false}'
```

### OpenAI Responses

```bash
curl http://127.0.0.1:8888/v1/responses \
  -H "Authorization: Bearer YOUR_PROXY_OR_DEDICATED_KEY" \
  -H "Content-Type: application/json" \
  -d '{"model":"openai-high","input":"用三点说明流式响应的优点。","stream":false}'
```

### Anthropic Messages

```bash
curl http://127.0.0.1:8888/v1/messages \
  -H "x-api-key: YOUR_PROXY_OR_DEDICATED_KEY" \
  -H "anthropic-version: 2023-06-01" \
  -H "Content-Type: application/json" \
  -d '{"model":"claude-high","max_tokens":512,"messages":[{"role":"user","content":"你好"}],"stream":false}'
```

流式请求将 `stream` 设为 `true`，使用 curl 时加上 `-N`。图像接口使用通用 Key，并在管理面板中预先分配图像服务商。

### Gemini 原生 API

在服务商卡片选择 Gemini 线路并配置模型映射。Google 官方上游 Base URL 可填写 `https://generativelanguage.googleapis.com` 或 `https://generativelanguage.googleapis.com/v1beta`；配置中指定的版本后缀优先，否则使用客户端请求的 API 版本。

```bash
curl http://127.0.0.1:8888/v1beta/models/gemini-high:generateContent \
  -H "x-goog-api-key: YOUR_PROXY_OR_DEDICATED_KEY" \
  -H "Content-Type: application/json" \
  -d '{"systemInstruction":{"parts":[{"text":"请用中文回答。"}]},"contents":[{"role":"user","parts":[{"text":"你好"}]}],"generationConfig":{"maxOutputTokens":512}}'
```

流式操作位于 URL 中，正文无需添加 `stream` 字段：

```bash
curl -N 'http://127.0.0.1:8888/v1beta/models/gemini-high:streamGenerateContent?alt=sse' \
  -H "x-goog-api-key: YOUR_PROXY_OR_DEDICATED_KEY" \
  -H "Content-Type: application/json" \
  -d '{"contents":[{"role":"user","parts":[{"text":"用三点介绍你自己。"}]}]}'
```

也支持查询参数 `key` 和 `Authorization: Bearer ...` 客户端鉴权。代理使用所选服务商的 Key 调用上游。SDK 可将 HTTP Base URL 设置为 `http://127.0.0.1:8888`、API version 设置为 `v1beta`，API Key 填代理访问 Key。

图片输入在 `contents[].parts` 中使用原生结构：

```json
{"role":"user","parts":[{"text":"描述这张图片"},{"inlineData":{"mimeType":"image/png","data":"BASE64_IMAGE_DATA"}}]}
```

工具声明、调用和返回同样保持 Gemini 原生格式，例如声明 `tools: [{"functionDeclarations": [{"name": "weather", "description": "查询天气", "parameters": {"type": "OBJECT", "properties": {"city": {"type": "STRING"}}, "required": ["city"]}}]}]`，收到 `functionCall` 后将对应 `functionResponse` 放入后续 `contents[].parts`。客户端负责执行工具，代理保留工具参数、图片、签名和额外原生字段。

支持 `/v1` 的生成及模型详情路径；模型列表使用 `/v1beta/models`，`/v1/models` 继续返回 OpenAI 格式。Gemini 请求转发到 Gemini 上游，不进行 OpenAI / Anthropic 格式转换。流式仅支持 SSE，省略 `alt` 时也采用 SSE。Token 统计优先读取 `usageMetadata`；缺少用量时的文本估算不等同于图片等多模态计费 Token。

| 方法 | 路径 | 用途 |
| --- | --- | --- |
| `GET` | `/health` | 健康检查，无需认证 |
| `GET` | `/v1/models` | 查询可用模型，需访问 Key |
| `POST` | `/v1/chat/completions` | OpenAI 兼容聊天 |
| `POST` | `/v1/responses` | OpenAI 兼容 Responses |
| `POST` | `/v1/messages` | Anthropic 兼容消息 |
| `POST` | `/v1beta/models/{model}:generateContent` | Gemini 原生普通请求，也支持 `/v1` 版本 |
| `POST` | `/v1beta/models/{model}:streamGenerateContent?alt=sse` | Gemini 原生 SSE，也支持 `/v1` 版本 |
| `GET` | `/v1beta/models` | Gemini 原生模型列表，支持分页 |
| `GET` | `/v1beta/models/{model}` | Gemini 原生模型详情，也支持 `/v1` 版本 |
| `POST` | `/v1/images/generations` | 图像生成，仅通用 Key |
| `POST` | `/v1/images/edits` | 图像编辑，仅通用 Key |
| `GET` | `/v1/images/task/{task_id}` | 按任务 ID 读取当天的本地图像备份，仅通用 Key |

## 数据存储

运行数据与源码分开保存，下列本地文件不会提交到 Git：

| 路径 | 内容 |
| --- | --- |
| `core/config.py` | 监听地址、通用 Key、超时与初始模型映射 |
| `data/ai_proxy.db` | SQLite 数据库：服务商、上游 Key、专用 Key 配置、代理线路、模型映射与请求统计 |
| `data/access_keys.key` | 专用 Key 原值的本机加密文件：请与数据库一同备份，丢失后不影响 Key 认证，但无法复制已保存的原值 |
| `ai_image/` | 图像接口返回图片的本地备份 |

旧版 `data/config_data.json` 与 `data/usage_stats.json` 会在首次数据库初始化时自动导入，并保留迁移备份。

迁移或备份时，建议先停止服务，再复制 `core/config.py`、`data/` 与需要保留的 `ai_image/`。数据库含上游连接凭证，请保存在可信位置。

## 开发与测试

后端使用 FastAPI，前端为原生 HTML / CSS / JavaScript，修改静态资源后刷新浏览器即可，无需前端打包。

在安装依赖、创建 `core/config.py` 后，从项目根目录运行：

```bash
# Python 回归测试
python -m unittest discover -s tests -p "test_*.py"
```

JavaScript 回归测试需要 Node.js。按终端类型选择命令：

```powershell
# Windows PowerShell
node --test (Get-ChildItem tests/test_*.js).FullName
```

```bash
# Linux / macOS
node --test tests/test_*.js
```

## 项目结构

```text
ai_proxy_service/
├── app.py                  # FastAPI 入口、生命周期与请求审计
├── requirements.txt        # Python 依赖
├── README.md
├── core/
│   ├── config.example.py   # 可提交的配置示例
│   ├── config.py           # 本机配置（自行创建，不提交）
│   ├── config_manager.py   # 服务商、槽位与模型映射
│   ├── access_keys.py      # 专用 Key 认证与独立路由
│   ├── key_rotation.py     # 服务商上游 Key 轮换
│   ├── storage.py          # SQLite 存储与迁移
│   ├── token_counter.py    # 本地 Token 估算
│   ├── usage_stats.py      # 用量与请求分析
│   ├── forward/           # 消息、流式、图像转发与代理线路
│   ├── routes/            # 管理与 API 路由
│   └── static/            # 服务商、Key、用量、代理、聊天页面
├── tests/                 # 永久回归测试
└── docs/images/           # README 演示截图
```

## 技术栈

Python · FastAPI · Uvicorn · HTTPX · SQLite · tiktoken · 原生 JavaScript / CSS
