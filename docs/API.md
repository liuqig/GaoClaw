# GaoClaw HTTP API 参考

把 GaoClaw 的编程 Agent 暴露成一层 HTTP 服务：一个进程、一组端点、Bearer 鉴权、默认只读。适合给内部工具、脚本、前端调用，**不是**面向公网多租户的生产级 API——边界见文末「已知限制」。

> 这一层是**可选层**：`src/api/` 只在 `pip install -e ".[api]"` 时可用，核心运行时依赖仍然只有 `httpx` + `pyyaml`。

## 目录

- [1. 启动服务](#1-启动服务)
- [2. 鉴权](#2-鉴权)
- [3. 只读模式](#3-只读模式)
- [4. 端点一览](#4-端点一览)
- [5. 端点详情](#5-端点详情)
- [6. SSE 流式](#6-sse-流式)
- [7. 会话与分叉](#7-会话与分叉)
- [8. 用量与成本](#8-用量与成本)
- [9. 错误码](#9-错误码)
- [10. 环境变量](#10-环境变量)
- [11. 已知限制](#11-已知限制)

## 1. 启动服务

### 本地开发

```powershell
# 1) 装带 API extra 的依赖
.\.venv\Scripts\python.exe -m pip install -e ".[api]"

# 2) 设密钥（未配置时服务直接拒绝启动，不会以「无鉴权」的方式跑起来）
$env:GAOCLAW_API_KEY = "your-api-key"

# 3) 启动（两个入口等价）
.\.venv\Scripts\gaoclaw-api.exe
# 或
.\.venv\Scripts\python.exe -m api
```

下面所有示例统一用 `http://127.0.0.1:8000`（uvicorn 的惯用默认端口）；实际监听地址以你的启动参数为准，换端口时把 URL 一起换掉即可。

### Docker

容器化部署、反向代理、阿里云轻量服务器的完整步骤在 [`docs/DEPLOY.md`](DEPLOY.md)，本文不重复。这里只给出最小形态：

```bash
docker compose up -d
curl http://127.0.0.1:8000/healthz
```

### 自动文档

服务用的是 FastAPI，所以自带两份机器可读的文档，**不需要手写**：

| 路径 | 内容 |
|------|------|
| `/docs` | Swagger UI，可以直接在浏览器里点着发请求 |
| `/openapi.json` | OpenAPI 3.1 描述，用于生成客户端或导入 Postman |

这两个路径由框架提供，**不计入下面的 9 个业务端点**。两者都不需要鉴权（和 `/healthz` 一样），因此在公网暴露前请确认是否要关掉它们。

## 2. 鉴权

除 `GET /healthz` 外，**每个端点**都要带一个 Bearer token，值就是环境变量 `GAOCLAW_API_KEY`：

```http
GET /v1/models HTTP/1.1
Host: 127.0.0.1:8000
Authorization: Bearer your-api-key
```

生成一个够长的随机串（不要手打，也不要提交进仓库）：

```powershell
# Python（跨平台，长度 32 的 URL-safe 随机串）
.\.venv\Scripts\python.exe -c "import secrets; print(secrets.token_urlsafe(32))"
```

```bash
# Linux / macOS 下也常用
openssl rand -hex 32
```

把输出设进 `GAOCLAW_API_KEY`，再用**同一个值**去调接口。密钥只从环境变量读，没有配置文件、没有多 key、没有过期时间——轮换的方式就是改环境变量后重启进程。

漏带或带错时返回 `401`：

```json
{
  "detail": "invalid or missing API key"
}
```

`/healthz` 是唯一例外：它是给存活探针用的，必须免鉴权。

## 3. 只读模式

`GAOCLAW_READ_ONLY` 默认 `true`，而且**由服务端强制**——请求体里传任何字段都不能覆盖它（比如塞一个 `"read_only": false` 进去，会被忽略，不会打开写权限）。

### 为什么默认开

Agent 手里有 `write` / `edit` / `bash` 三个能改动文件的工具。HTTP 端点一旦暴露出去，调用方就不再是坐在键盘前的那个人：可能是一个没测过的脚本、一个循环里的重试、或者一个你忘了关的定时任务。默认只读的意思是「**默认不会有人通过 HTTP 改掉你的仓库**」，要写就得显式关掉，并且知道自己在做什么。

### 开了之后 Agent 不能做什么

| 工具 | 只读模式下 |
|------|-----------|
| `read` | ✅ 正常 |
| `grep` | ✅ 正常 |
| `bash` | ❌ 拒绝执行 |
| `write` | ❌ 拒绝执行 |
| `edit` | ❌ 拒绝执行 |

拒绝发生在工具执行前，Agent 会收到一个工具错误并继续对话（而不是整个请求 500）。也就是说只读模式下 Agent 仍然能读代码、回答问题、做分析，只是改不动任何东西。

### 怎么关（不推荐）

```powershell
$env:GAOCLAW_READ_ONLY = "false"
```

关闭后 `write` / `edit` / `bash` 全部可用，作用范围就是 `GAOCLAW_WORKSPACE` 指向的目录。请注意 `bash` **不是沙箱**（正则黑名单，见 [已知限制](#11-已知限制)）：真要在公网上开写权限，请自己套容器或独立的低权限用户。

## 4. 端点一览

| # | 方法与路径 | 鉴权 | 用途 |
|---|-----------|------|------|
| 1 | `GET /healthz` | 免 | 存活探针 + 当前生效的 provider / model / 只读状态 |
| 2 | `GET /v1/models` | 需要 | 列出 provider 与其下模型（含上下文窗口与单价） |
| 3 | `POST /v1/chat` | 需要 | 非流式对话，一次拿到最终回复 |
| 4 | `POST /v1/chat/stream` | 需要 | 流式对话，SSE 逐条推送 agent 事件 |
| 5 | `GET /v1/sessions` | 需要 | 会话列表 |
| 6 | `GET /v1/sessions/{id}` | 需要 | 会话详情：消息历史 + 本次/累计用量 |
| 7 | `GET /v1/sessions/{id}/tree` | 需要 | 会话树（entry 的父子关系） |
| 8 | `POST /v1/sessions/{id}/fork` | 需要 | 从某个 entry 分叉出新会话 |
| 9 | `GET /v1/usage` | 需要 | 用量聚合，`?by=model\|day\|session` |

## 5. 端点详情

### 5.1 `GET /healthz`

**用途**：存活探针。也用来确认当前进程到底跑的是哪个 provider / model、只读有没有被关掉。

**请求**：无参数、无鉴权头。

```bash
curl -s http://127.0.0.1:8000/healthz
```

**响应**：

```json
{
  "status": "ok",
  "version": "0.4.0.dev0",
  "read_only": true,
  "provider": "anthropic",
  "model_id": "claude-sonnet-4-5"
}
```

`provider` / `model_id` 是**当前进程的默认模型**，不是你某次请求里指定的那个。

**错误码**：正常情况只有 `200`。进程没起来就是连接被拒，不会返回 HTTP 状态。

### 5.2 `GET /v1/models`

**用途**：让调用方知道能点哪些模型，以及它们的上下文窗口和单价——这些全部来自 `models.yaml`，改配置即生效。

**请求**：

```bash
curl -s http://127.0.0.1:8000/v1/models \
  -H "Authorization: Bearer your-api-key"
```

**响应**：

```json
{
  "providers": [
    {
      "provider": "anthropic",
      "models": [
        {
          "id": "claude-sonnet-4-5",
          "name": "Claude Sonnet 4.5",
          "context_window": 200000,
          "cost": {"input": 3.0, "output": 15.0}
        },
        {
          "id": "glm-4.7",
          "name": "GLM-4.7",
          "context_window": 200000,
          "cost": {"input": 0.6, "output": 2.2}
        }
      ]
    },
    {
      "provider": "openai-standard",
      "models": [
        {
          "id": "gpt-4o-mini",
          "name": "GPT-4o mini",
          "context_window": 128000,
          "cost": {"input": 0.15, "output": 0.6}
        }
      ]
    }
  ]
}
```

`cost` 的单位是**美元 / 每百万 token**，和 `models.yaml` 里的 `cost` 段是同一份数字（详见 [用量与成本](#8-用量与成本)）。

**错误码**：`401`。

### 5.3 `POST /v1/chat`

**用途**：非流式对话。发一条 prompt，等 Agent 跑完（可能包含多轮工具调用），一次拿回最终回复文本。

**请求**：`Content-Type: application/json`，`/v1/chat` 与 `/v1/chat/stream` **共用同一套请求体**。

| 字段 | 必填 | 说明 |
|------|------|------|
| `prompt` | 是 | 用户输入 |
| `session_id` | 否 | 传已有会话 ID 就在该会话上继续，不传则新建 |
| `provider` | 否 | 覆盖默认 provider |
| `model_id` | 否 | 覆盖默认模型 |
| `system_prompt` | 否 | 覆盖该会话的系统提示词 |

```bash
curl -s http://127.0.0.1:8000/v1/chat \
  -H "Authorization: Bearer your-api-key" \
  -H "Content-Type: application/json" \
  -d '{
    "prompt": "用一句话说明这个仓库在做什么",
    "provider": "anthropic",
    "model_id": "claude-sonnet-4-5",
    "system_prompt": "回答用中文，不超过 50 字。"
  }'
```

**响应**：

```json
{
  "session_id": "session_9f3a1c07b2d4",
  "text": "GaoClaw 是一个用 Python 从零实现的异步 AI 编程 Agent 框架。",
  "stop_reason": "stop",
  "usage": {
    "input_tokens": 1200,
    "output_tokens": 120,
    "total_tokens": 1320,
    "cache_read": 0,
    "cache_write": 0,
    "cost": {
      "input": 0.0036,
      "output": 0.0018,
      "total": 0.0054
    }
  },
  "cost": {
    "input": 0.0036,
    "output": 0.0018,
    "total": 0.0054
  },
  "read_only": true
}
```

- `text` 是**最终回复**，不含中间的工具调用过程（要过程用 `/v1/chat/stream`）。
- `stop_reason` 取值来自底层 `AssistantMessage`：正常结束是 `stop`，因工具调用而停下是 `toolUse`，输出被截断是 `length`。
- `usage` 是**最近一次 LLM 调用**的用量；一轮对话若触发了工具调用，底层会有多次请求，整轮累计看 `/v1/sessions` 里的 `cumulative_usage`。
- `cost` 是**对象**（`input` / `output` / `total`，单位美元），与 `usage.cost` 同源；`0.0036 + 0.0018 = 0.0054`。
- `read_only` 回报**服务端实际生效**的只读开关，客户端无法通过请求体改变它。
- 字段结构以服务实际提供的 `/openapi.json` 为准。

**错误码**：`401`、`422`、`500`。

### 5.4 `POST /v1/chat/stream`

**用途**：同一件事，但用 SSE 把 Agent 的每个事件实时推出来——适合做打字机效果、进度展示，或者只是想看到它到底调了哪些工具。

**请求**：请求体与 `/v1/chat` 完全一致。

```bash
curl -N http://127.0.0.1:8000/v1/chat/stream \
  -H "Authorization: Bearer your-api-key" \
  -H "Content-Type: application/json" \
  -d '{"prompt": "读一下 src/ai/router.py，用三句话讲清它的重试规则"}'
```

`curl` 要加 `-N`（禁用缓冲），否则你会在结束时一次性看到全部输出。

**响应**：`Content-Type: text/event-stream`，格式与事件类型见 [SSE 流式](#6-sse-流式)。

**错误码**：`401`、`422`（在流开始前返回普通 JSON 错误）；流开始后的异常以 `500` 之前的最后一条事件体现，连接随后关闭。

### 5.5 `GET /v1/sessions`

**用途**：列出会话，用来找回之前的 `session_id`。

**请求**：

```bash
curl -s "http://127.0.0.1:8000/v1/sessions" \
  -H "Authorization: Bearer your-api-key"
```

**响应**：

```json
{
  "sessions": [
    {
      "session_id": "session_9f3a1c07b2d4",
      "title": "用一句话说明这个仓库在做什么",
      "created_at": "2026-11-27T10:15:30+00:00",
      "updated_at": "2026-11-27T10:15:41+00:00"
    },
    {
      "session_id": "session_4c81de20aa75",
      "title": "读一下 src/ai/router.py",
      "created_at": "2026-11-27T09:02:11+00:00",
      "updated_at": "2026-11-27T09:03:47+00:00"
    }
  ]
}
```

**错误码**：`401`。

### 5.6 `GET /v1/sessions/{id}`

**用途**：读一个会话的完整消息历史，外加最近一次调用的用量和整段会话的累计用量。

**请求**：

```bash
curl -s "http://127.0.0.1:8000/v1/sessions/session_9f3a1c07b2d4" \
  -H "Authorization: Bearer your-api-key"
```

**响应**：

```json
{
  "session_id": "session_9f3a1c07b2d4",
  "created_at": "2026-11-27T09:35:33.920061+00:00",
  "updated_at": "2026-11-27T09:35:34.163786+00:00",
  "provider": "anthropic",
  "model_id": "claude-sonnet-4-5",
  "message_count": 2,
  "leaf_id": "e_7f2a91",
  "last_usage": null,
  "cumulative_usage": null,
  "entries": [
    {
      "id": "e_10b3c8",
      "parent_id": null,
      "timestamp": "2026-11-27T09:35:33.972060+00:00",
      "role": "user",
      "preview": "用一句话说明这个仓库在做什么",
      "depth": 0,
      "is_leaf": false
    },
    {
      "id": "e_7f2a91",
      "parent_id": "e_10b3c8",
      "timestamp": "2026-11-27T09:35:34.022158+00:00",
      "role": "assistant",
      "preview": "GaoClaw 是一个用 Python 从零实现的异步 AI 编程 Agent 框架。",
      "depth": 1,
      "is_leaf": true
    }
  ]
}
```

- `entries` 是会话树摊平后的列表；`preview` 是内容摘要（不是全文），完整对话在磁盘上的 `session.jsonl` 里。
- `last_usage` / `cumulative_usage` **只对当前进程内活跃的会话有值**；会话被 LRU 回收或进程重启后，本端点从磁盘读，两者为 `null`。要历史用量请用 `/v1/usage?by=session`。

**错误码**：`401`、`404`（会话不存在）。

### 5.7 `GET /v1/sessions/{id}/tree`

**用途**：会话是**树**不是列表。每次分叉都会产生新的分支，这个端点把 entry 的父子关系摊平给你，便于做「切回某个历史节点重来」的 UI。

**请求**：

```bash
curl -s "http://127.0.0.1:8000/v1/sessions/session_9f3a1c07b2d4/tree" \
  -H "Authorization: Bearer your-api-key"
```

**响应**：

```json
{
  "session_id": "session_9f3a1c07b2d4",
  "tree": [
    {
      "id": "e_10b3c8",
      "parent_id": null,
      "timestamp": "2026-11-27T09:35:33.972060+00:00",
      "role": "user",
      "preview": "用一句话说明这个仓库在做什么",
      "children": [
        {
          "id": "e_7f2a91",
          "parent_id": "e_10b3c8",
          "timestamp": "2026-11-27T09:35:34.022158+00:00",
          "role": "assistant",
          "preview": "GaoClaw 是一个用 Python 从零实现的异步 AI 编程 Agent 框架。",
          "children": []
        }
      ]
    }
  ]
}
```

- 返回的是**嵌套树**（`children`），不是摊平列表；需要摊平结构用 `/v1/sessions/{id}` 的 `entries`。
- 每个节点的 `id` 就是 `fork` 的 `entry_id`。
- 分叉会产生同一父节点下的多个 `children`，这就是「分支」。

**错误码**：`401`、`404`。

### 5.8 `POST /v1/sessions/{id}/fork`

**用途**：从会话树上的任意一个 entry 分叉出一个**新会话**。原会话不受影响，新会话从那个 entry 继续往下长。典型用法：某个回答不满意，回到它的前一个节点换个问法重来，而不是把整段对话重发一遍。

**请求**：

```bash
curl -s -X POST "http://127.0.0.1:8000/v1/sessions/session_9f3a1c07b2d4/fork" \
  -H "Authorization: Bearer your-api-key" \
  -H "Content-Type: application/json" \
  -d '{"entry_id": "e_10b3c8"}'
```

| 字段 | 必填 | 说明 |
|------|------|------|
| `entry_id` | 是 | 分叉点，取自 `/tree` 的树节点 `id`（或 `/v1/sessions/{id}` 的 `entries[].id`） |

**响应**：

```json
{
  "session_id": "session_4c81de20aa75"
}
```

拿到新 ID 后，把它作为 `session_id` 传给 `/v1/chat` 就继续在新分支上对话。

**错误码**：`401`、`403`（`GAOCLAW_READ_ONLY=true` 时 fork 会写盘，被拒绝）、`404`（会话或 `entry_id` 不存在）、`422`（缺 `entry_id`）。

### 5.9 `GET /v1/usage`

**用途**：按维度聚合成本，回答「哪个模型最贵 / 今天花了多少 / 哪个会话烧得多」。

**请求**：查询参数 `by` 取 `model`、`day`、`session` 之一。

```bash
curl -s "http://127.0.0.1:8000/v1/usage?by=model" \
  -H "Authorization: Bearer your-api-key"
```

**响应**（`?by=model`）：

```json
{
  "by": "model",
  "groups": {
    "claude-sonnet-4-5": {
      "calls": 4,
      "input_tokens": 5400,
      "output_tokens": 840,
      "cache_read_tokens": 0,
      "cache_write_tokens": 0,
      "total_tokens": 6240,
      "cost_usd": 0.0288
    }
  },
  "total": {
    "calls": 4,
    "input_tokens": 5400,
    "output_tokens": 840,
    "cache_read_tokens": 0,
    "cache_write_tokens": 0,
    "total_tokens": 6240,
    "cost_usd": 0.0288
  }
}
```

`groups` 是**以分组名为键的字典**：`?by=day` 时键是日期（`2026-11-27`），`?by=session` 时键是 `session_id`。`cost_usd` 单位是美元。算一遍对得上：`5400 / 1_000_000 × 3.0 + 840 / 1_000_000 × 15.0 = 0.0162 + 0.0126 = 0.0288`。

数据源是 `GAOCLAW_USAGE_FILE` 指向的 JSONL 账本（默认 `~/.gaoclaw/usage.jsonl`），与 `gaoclaw-usage` CLI 是同一份数据、同一套口径。

**错误码**：`401`、`422`（`by` 取值不在允许集合内）。

## 6. SSE 流式

### 事件格式

标准 Server-Sent Events：每条消息是 `data: ` 加一行 JSON，再用一个空行分隔。

```
data: {"type":"session","session_id":"session_9f3a1c07b2d4","sessionId":"session_9f3a1c07b2d4","read_only":true}

data: {"type":"agent_start","runId":"run_1","turnId":0,"eventId":"run_1:1","timestamp":1795771978604,"sessionId":"session_9f3a1c07b2d4"}

data: {"type":"done","session_id":"session_9f3a1c07b2d4","sessionId":"session_9f3a1c07b2d4","stop_reason":"stop","usage":{...},"cost":{"input":0.0036,"output":0.0018,"total":0.0054}}

```

约定：

- 只有 `data:` 行，没有 `event:` 行——**类型在 JSON 的 `type` 字段里**。
- 每条 `data:` 是一整行 JSON，不会跨行。
- 流的最后一条一定是 `done`，之后连接关闭。

### 事件类型

| 事件 | 何时出现 | 主要字段 |
|------|---------|---------|
| `session` | 流的第一条 | `session_id`、`sessionId`、`read_only` |
| `agent_start` | Agent 开始一次运行 | `runId`、`turnId`、`eventId`、`timestamp` |
| `turn_start` | 每一轮开始 | `runId`、`turnId` |
| `message_start` | 一条消息开始 | `role`、`text` |
| `message_update` | 流式增量（文本片段） | `delta`、`contentIndex`、`role`、`text` |
| `message_end` | 一条消息结束 | `role`、`text` |
| `tool_execution_start` | 工具开始执行 | `toolCallId`、`toolName`、`args` |
| `tool_execution_update` | 工具执行中（有进度时） | `toolCallId`、`toolName`、`partialResult` |
| `tool_execution_end` | 工具执行结束 | `toolCallId`、`toolName`、`result`、`isError` |
| `turn_end` | 每一轮结束 | `stop_reason` |
| `agent_end` | Agent 运行结束 | `messages` |
| `done` | 流的最后一条 | `usage`、`cost`（均为对象）、`stop_reason` |

前 11 类就是 `src/agent_core/types.py` 里的 Agent 事件原样透传（字段名是 camelCase，如 `runId`、`toolName`），`session` 与 `done` 是 API 层加的边界标记：一个告诉你会话 ID，一个给出这次运行的总用量与金额。

### Python 客户端（httpx，可直接粘贴）

```python
import json
import httpx

BASE = "http://127.0.0.1:8000"
HEADERS = {"Authorization": "Bearer your-api-key"}

with httpx.stream(
    "POST",
    f"{BASE}/v1/chat/stream",
    headers=HEADERS,
    json={"prompt": "读一下 src/ai/router.py，用三句话讲清它的重试规则"},
    timeout=None,
) as response:
    response.raise_for_status()
    for line in response.iter_lines():
        if not line.startswith("data: "):
            continue
        event = json.loads(line[len("data: "):])
        kind = event.get("type")

        if kind == "message_update":
            text = event.get("message", {}).get("content", "")
            print(text, end="", flush=True)
        elif kind == "tool_execution_start":
            print(f"\n[tool] {event['toolName']} {event.get('args')}")
        elif kind == "done":
            print(f"\n\ncost=${event['cost']:.6f} usage={event['usage']}")
            break
```

要装 `httpx` 才能跑这段；它已经是本项目的运行时依赖。

### curl 客户端

```bash
curl -N http://127.0.0.1:8000/v1/chat/stream \
  -H "Authorization: Bearer your-api-key" \
  -H "Content-Type: application/json" \
  -d '{"prompt": "用一句话总结 README"}' \
  | grep --line-buffered '^data: '
```

`grep --line-buffered` 让管道也保持逐行输出，否则你又会在最后一次性看到全部内容。

## 7. 会话与分叉

### `session_id` 如何复用

- 不传 `session_id`：服务新建一个会话，ID 形如 `session_9f3a1c07b2d4`，随响应返回。
- 传 `session_id`：在该会话**现有历史之后**继续对话，上下文、用量、trace 都接在同一个会话上。
- 传了一个不存在的 ID：返回 `404`，不会静默新建。

所以最省事的用法是：第一次请求记下 `session_id`，之后每次都带上它。

```bash
# 第一轮
curl -s http://127.0.0.1:8000/v1/chat \
  -H "Authorization: Bearer your-api-key" \
  -H "Content-Type: application/json" \
  -d '{"prompt": "这个仓库的路由层在哪个文件？"}'

# 第二轮：带上上一轮返回的 session_id
curl -s http://127.0.0.1:8000/v1/chat \
  -H "Authorization: Bearer your-api-key" \
  -H "Content-Type: application/json" \
  -d '{"prompt": "它遇到 429 会怎么做？", "session_id": "session_9f3a1c07b2d4"}'
```

### `tree` 与 `fork`

会话在磁盘上是**树**（`src/coding_agent/session_store.py` 的 entry 链，每个 entry 有 `id` 与 `parent_id`），不是一条平铺的消息列表。这带来一个很实用的能力：回到历史上任意一点重新开始，而不必把前面的对话重发一遍。

1. `GET /v1/sessions/{id}/tree` 拿到所有 entry 和它们的父子关系，找到你想回退到的那个 `id`。
2. `POST /v1/sessions/{id}/fork`，`entry_id` 填上一步的 `id`。
3. 响应给你一个**新的** `session_id`。原会话完全不受影响，新会话从那个 entry 之后继续长。

典型场景：Agent 在第三轮跑偏了。分叉到第二轮的末尾重问一次，而不是开一个全新会话把上下文再喂一遍。

## 8. 用量与成本

**所有金额单位都是美元（USD），所有单价都是「美元 / 每百万 token」。** 这是最容易错 100 万倍的地方：

```
cost = tokens / 1_000_000 × 单价
```

例如 `input: 3.0` 表示每百万输入 token 3 美元，`5400` 个输入 token 就是 `0.0162` 美元。

出现在三个地方：

| 位置 | 字段 | 含义 |
|------|------|------|
| `/v1/chat` 响应 | `usage` | 这次请求的 token 数与四项金额明细（`usage.cost`） |
| `/v1/chat` 响应 | `cost` | 这次请求的总金额（美元） |
| `/v1/chat/stream` 的 `done` 事件 | `usage`、`cost` | 同上，运行结束后一次性给出 |
| `/v1/sessions/{id}` | `last_usage`、`cumulative_usage` | 只有 token 数，不含金额 |
| `/v1/usage` | `cost` | 按维度聚合的金额 |

`usage` 里的四个 token 字段是**互不重叠**的：`input` 是未命中缓存的输入，`cache_read` / `cache_write` 单独计，`total_tokens = input + output + cache_read + cache_write`。OpenAI 兼容协议那边 `prompt_tokens` 本身已经包含缓存命中，服务内部会先减掉再填 `input`，所以不会重复计费。

单价来自 `models.yaml` 的 `cost` 段，是**手写常量**：上游调价不会自动同步，账本金额的准确性取决于这份表。

## 9. 错误码

| 状态码 | 什么时候 | 响应体 |
|--------|---------|--------|
| `401` | 缺 `Authorization` 头、scheme 不是 `Bearer`、或 key 不匹配 | `{"detail": "invalid or missing API key"}` |
| `404` | 路径里的 `session_id` / `entry_id` 不存在 | `{"detail": "session not found"}` |
| `422` | 请求体校验失败（缺 `prompt`、类型不对、`by` 取值非法） | `{"detail": [{"loc": [...], "msg": "...", "type": "..."}]}` |
| `500` | 服务内部异常（上游 LLM 报错未恢复、工具层未捕获异常等） | `{"detail": "internal server error"}` |

两个约定：

- **所有错误都是 JSON**，不是 HTML 错误页，也不是纯文本。
- `422` 的 `detail` 是 FastAPI 默认的**数组**结构（一条校验错误一个元素），和其余三个的字符串 `detail` 不同，写客户端时别假设它一定是字符串。

`/v1/chat/stream` 的错误分两段：流**开始前**的 `401` / `422` 是普通 JSON 响应；流开始后再出错，会先推完已有事件再断开连接。

## 10. 环境变量

| 变量 | 必填 | 默认值 | 作用 |
|------|------|--------|------|
| `GAOCLAW_API_KEY` | **是** | — | Bearer token。未配置时服务拒绝启动 |
| `GAOCLAW_READ_ONLY` | 否 | `true` | 只读模式，服务端强制 |
| `GAOCLAW_WORKSPACE` | 否 | 当前目录 | Agent 的工作区根目录 |
| `GAOCLAW_MAX_SESSIONS` | 否 | 实现默认值 | 进程内会话池上限 |
| `GAOCLAW_USAGE_FILE` | 否 | `~/.gaoclaw/usage.jsonl` | 用量账本路径，`/v1/usage` 的数据源 |
| `GAOCLAW_TRACE_FILE` | 否 | `~/.gaoclaw/trace.jsonl` | trace 落盘路径 |
| `GAOCLAW_MODELS_FILE` | 否 | 仓库根 `models.yaml` | 模型目录，`/v1/models` 的数据源 |

另外还需要上游模型自己的密钥（`ANTHROPIC_API_KEY` / `OPENAI_API_KEY`），否则对话请求会在调用模型时失败。

## 11. 已知限制

诚实列清楚，别按生产级系统的预期用它。

| 限制 | 具体表现 |
|------|----------|
| **单实例** | 没有共享状态、没有分布式锁。想横向扩多副本，会话池和账本会各算各的，`/v1/usage` 只能看到本进程写的那份 |
| **会话池在进程内存里** | 活跃会话由进程内的池管理，受 `GAOCLAW_MAX_SESSIONS` 约束；进程退出即丢失 |
| **重启后要按 `session_id` 从磁盘恢复** | 会话历史本身是落盘的（`<workspace>/.gaoclaw/sessions/<id>/`），所以重启后带上原来的 `session_id` 就能接着聊；但**只存在于内存里的东西（比如未被写盘的进行中状态）不会恢复** |
| **`bash` 不是沙箱** | 正则黑名单挡 `rm -rf /` 这类字符串，挡不住脚本里的等价破坏、`python -c "..."`、编码混淆。开了写权限就等于把 shell 交给调用方 |
| **没有多租户** | 一个 key、一份账本、一个工作区。多用户请各起一个进程并各给一套 `GAOCLAW_*_FILE` |
| **`/docs` 与 `/openapi.json` 免鉴权** | FastAPI 默认行为，公网部署前确认是否需要关掉 |
| **没有速率限制** | 请求进多少就排队处理多少，没有按 key 或按 IP 的限流 |
| **成本可能低估** | 上下文压缩摘要这类旁路调用不产生 Agent 事件，因此不进账本（与 CLI 路径同一个已知问题，见 [ROADMAP](../ROADMAP.md) P0） |

---

相关文档：[`README.md`](../README.md) 的「HTTP API」一节 · [`docs/DEPLOY.md`](DEPLOY.md) 部署上云 · [`docs/DESIGN.md`](DESIGN.md) 设计取舍 · [`ROADMAP.md`](../ROADMAP.md) 后续计划
