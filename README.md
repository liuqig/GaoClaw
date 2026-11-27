# GaoClaw

中文 | [English](README.en.md)

[![CI](https://github.com/liuqig/GaoClaw/actions/workflows/ci.yml/badge.svg)](https://github.com/liuqig/GaoClaw/actions/workflows/ci.yml)
[![Python](https://img.shields.io/badge/python-3.10%20%7C%203.11%20%7C%203.12-blue)](https://github.com/liuqig/GaoClaw/blob/main/pyproject.toml)
[![License](https://img.shields.io/badge/license-Apache--2.0-blue)](LICENSE)
[![Status](https://img.shields.io/badge/status-beta-orange)](ROADMAP.md)
[![PRs](https://img.shields.io/badge/PRs-welcome-brightgreen)](CONTRIBUTING.md)

> 🚧 **开发中 · v0.4.0.dev0 · Beta**
>
> 这是一个正在迭代的工程，**不是最终版**，内部 API 仍可能变动。作者会持续更新，接口调整会记在 [CHANGELOG.md](CHANGELOG.md)。
>
> 但下面写的每条能力都已经实现，每条命令都能跑通——244 个测试全绿就是这条底线的证据。

## 一句话

一个用 Python 从零实现的**异步 AI 编程 Agent 框架**：统一 LLM 接口 + 编排内核 + 编程 Agent + IM 桥接四层可拆开单独用，并带一层**不侵入内核**的可运营性能力（配置驱动模型目录、成本账本、结构化追踪、多模型故障转移）。

### 它解决什么问题

LLM 应用真正难的从来不是"调通一次 API"，而是调通之后的事：

- **模型换一家要改多少代码？** —— 模型表放在 `models.yaml` 里，增删模型零改码。
- **这个月花了多少钱？谁花的？** —— 成本在 provider 层就记进 JSONL 账本，可按 model / day / session 三维聚合。
- **一次慢请求到底慢在哪一层？** —— 每次调用自动折成 `agent → turn → llm_call / tool_call` 的 span 树。
- **主模型挂了，用户看到什么？** —— 按错误类型分类切换备用模型，且**一旦有内容已交付就绝不重试**。

**凭什么值得看**：这四项不是写在 PPT 上的设计，而是四个独立模块 + 对应测试（路由与故障转移 41 个，可观测性与配置 78 个），并且**内核代码一行没改**——全部通过既有的事件总线、provider 边界和配置文件接入。这种"在边界上加能力"的做法，是这个项目真正想演示的东西。

## 目录

- [架构](#架构)
- [项目亮点](#项目亮点)
- [快速开始](#快速开始)
- [HTTP API](#http-api)
- [部署上云](#部署上云)
- [可观测性演示](#可观测性演示)
- [配置说明](#配置说明)
- [适合谁看 / 能学到什么](#适合谁看--能学到什么)
- [项目结构](#项目结构)
- [已知边界](#已知边界)
- [路线图 · 贡献 · 许可证](#路线图--贡献--许可证)
- [来源披露](#来源披露)

## 架构

四层骨架 + 一个横切的可运营性层 + 一层可选的 HTTP API。

**横切层不侵入内核：它通过事件总线、provider 边界和配置文件接入。** **API 层是可选的**：只在装了 `[api]` extra 时才存在，核心运行时依赖仍然只有 `httpx` + `pyyaml`。

```mermaid
flowchart TD
    subgraph API["可选层 · api —— HTTP API（[api] extra）"]
        App["FastAPI 应用<br/>9 个端点"]
        Auth["Bearer 鉴权<br/>GAOCLAW_API_KEY"]
        ReadOnly["只读守卫<br/>服务端强制"]
        Pool["进程内会话池"]
        Stream["SSE 事件转发"]
    end

    subgraph L4["第 4 层 · im —— 飞书桥接"]
        IMService["IMService"]
        FeishuAdapter["飞书适配器<br/>Webhook / 长连接"]
        SessionRouter["会话路由"]
        Memory["长期记忆 MEMORY.md"]
    end

    subgraph L3["第 3 层 · coding_agent —— 编程 Agent 应用"]
        Factory["会话工厂"]
        AgentSession["AgentSession<br/>上下文压缩 / 重试 / JSONL 持久化与分叉"]
        BuiltinTools["内置工具 read / write / edit / bash / grep"]
        Plugins["扩展 · Skill · MCP"]
        CLI["CLI · 4 个控制台入口"]
    end

    subgraph L2["第 2 层 · agent_core —— 编排内核"]
        AgentObj["Agent 生命周期"]
        Loop["agent_loop 主循环"]
        ToolProto["工具协议 + 串行 / 并行执行"]
        EventBus["事件总线"]
    end

    subgraph L1["第 1 层 · ai —— 统一 LLM 接口"]
        StreamEntry["stream / stream_simple"]
        Providers["anthropic-messages · openai-standard"]
        MsgTypes["消息 / 模型 / 工具类型 + SSE 解析"]
    end

    subgraph X["横切层 · 可运营性"]
        Catalog["model_catalog<br/>models.yaml 配置驱动"]
        Router["router<br/>故障转移 + 退避"]
        Pricing["pricing<br/>成本核算"]
        Usage["usage<br/>用量账本 JSONL"]
        Trace["trace<br/>span 树"]
    end

    CLI --> Factory
    Factory --> AgentSession
    AgentSession --> AgentObj
    AgentObj --> Loop
    Loop --> ToolProto
    Loop --> EventBus
    Loop --> StreamEntry
    StreamEntry --> Router
    Router --> Providers
    MsgTypes -.-> StreamEntry
    Catalog -.-> Router
    Catalog -.-> Pricing
    Providers --> Pricing
    Pricing --> Usage
    EventBus -.-> Trace
    IMService --> SessionRouter
    SessionRouter --> AgentSession
    FeishuAdapter --> IMService
    Memory --> IMService
    BuiltinTools --> Factory
    Plugins --> Factory
    App --> Auth
    Auth --> ReadOnly
    ReadOnly --> Pool
    Pool --> Factory
    Stream -.-> EventBus
    Pool --> Stream
```

三个接入点决定了这套架构的性质：

| 横切能力 | 接入方式 | 为什么内核不用改 |
|---------|---------|-----------------|
| 模型目录 / 路由 | 配置文件 + provider 边界 | Router 在 provider 之前、在 `stream()` 与 `stream_simple()` **之内**，所有调用方自动获得 |
| 成本核算 / 账本 | provider 边界 | 只要走 provider 就有 `usage`，记账发生在拿到 usage 的地方 |
| 结构化追踪 | 事件总线订阅 | Trace 只是一个事件监听器，内核不知道它存在 |

## 项目亮点

四项能力，每项按「**问题 → 做法 → 怎么验证**」展开。所有输出都是本机实测。

### 1. 配置驱动的模型目录

**问题**：模型 ID、协议、`base_url`、上下文窗口、单价原先硬编码在 `models.py` 里，换一个中转站就要改源码、跑发版。

**做法**：`models.yaml` + `src/ai/model_catalog.py`。模型全部声明在 YAML，支持 `${ENV}` 插值、字段级校验、进程内缓存 + `reload()`、缺配置时回退内置默认集。`models.py` 退化成一层兼容转发。`GAOCLAW_MODELS_FILE` 可覆盖配置路径。

**怎么验证**：

```powershell
.\.venv\Scripts\python.exe -c 'from ai.models import get_providers, get_models
for provider in get_providers():
    for model in get_models(provider):
        print(provider, model.id, model.context_window, model.cost.input, model.cost.output)'
```

实测输出：

```
anthropic claude-sonnet-4-5 200000 3.0 15.0
anthropic glm-4.7 200000 0.6 2.2
openai-standard gpt-4o-mini 128000 0.15 0.6
my-gateway demo-gpt-4o 128000 0.15 0.6
```

配置写错时给的是**可诊断报错**，不是一句 `KeyError`。异常体系共四类：`ModelCatalogError`（基类）、`ModelConfigError`（字段不合法）、`MissingEnvVarError`（插值缺变量）、`ModelNotFoundError`（查不到，`KeyError` 子类）。

```
MissingEnvVarError: .../models.yaml 的字段 $.providers.demo.models.m1.base_url 引用了未定义的环境变量 ${MISSING_BASE_URL}。请先设置环境变量 MISSING_BASE_URL（例如在 .env / 启动脚本里导出），或把该字段改成字面量。
```

> 10 个测试覆盖：`tests/test_model_catalog.py`。

### 2. 成本核算与用量账本

**问题**：账单月底才来。想知道"这个会话花了多少"、"哪个模型最贵"，只能去翻各家控制台，而且**换模型后就断片了**。

**做法**：

- `src/ai/pricing.py` —— 按「美元 / 每百万 token」计价，`input` / `output` / `cache_read` / `cache_write` 四项分别算。
- `src/ai/usage.py` —— 每次调用追加一行 JSONL 到 `~/.gaoclaw/usage.jsonl`（线程安全），`GAOCLAW_USAGE_FILE` 可覆盖。
- `src/coding_agent/usage_report.py` —— 按 model / day / session 三维聚合。

两个 provider 都解析缓存 token。OpenAI 侧特别处理了双重计费：`prompt_tokens` 本身已包含 `cached_tokens`，所以取 `input = max(prompt_tokens - cached_tokens, 0)`。

**怎么验证**：

```powershell
.\.venv\Scripts\python.exe -m coding_agent.usage_report --by model
```

实测输出（本机真实账本）：

```
分组              | 调用次数 | 输入 token | 输出 token | 缓存读 | 缓存写 | 成本(USD)
------------------+----------+------------+------------+--------+--------+----------
claude-sonnet-4-5 |        4 |       5400 |        840 |      0 |      0 |  0.028800
总计              |        4 |       5400 |        840 |      0 |      0 |  0.028800
```

`--by` 支持 `model` / `day` / `session`。算一遍对得上：`5400 / 1_000_000 × 3.0 + 840 / 1_000_000 × 15.0 = 0.0162 + 0.0126 = 0.0288`。

> 47 个测试覆盖：`test_pricing` 18 + `test_usage_ledger` 15 + `test_usage_report` 14。

### 3. 结构化追踪

**问题**：Agent 一次任务会发多次 LLM 请求、跑多次工具。出问题时日志是一堆扁平事件，看不出层级、耗时归属和成本分布。

**做法**：`src/coding_agent/trace.py` **订阅已有事件总线**，把扁平事件折叠成 `agent → turn → (llm_call | tool_call)` 的 span 树，每个 span 带耗时 / token / 成本 / 状态。三个刻意的设计：

- **内核零改动** —— 它只是一个事件监听器。
- **默认关闭** —— 未设 `GAOCLAW_TRACE` 时 `Tracer.from_env()` 返回 `None`，零开销。
- **异常隔离 + 不丢数据** —— 采集异常不影响主流程；乱序或缺失 `*_end` 的 span 在 `flush()` 时被 `close_open_spans()` 标成 `error`（`span not closed`）写盘，而不是静默丢弃。

**怎么验证**：开 trace 后跑一次 Agent，或直接看离线演示（见下节）。实测 span 树：

```
agent  367.3ms  [ok]
├─ turn#1  225.2ms  [ok]
│  ├─ llm_call  stable-backup  48.4ms  1200in/120out  $0.001440  [ok]
│  └─ tool_call  echo  7.6ms  [ok]
└─ turn#2  118.4ms  [ok]
   └─ llm_call  stable-backup  51.1ms  1500in/260out  $0.002020  [ok]

spans=6  duration=366.8ms  llm_calls=2  tool_calls=1  tokens=3080  cost=$0.003460  errors=0
```

> 21 个测试覆盖：`tests/test_trace.py`。

### 4. 多模型路由与故障转移

**问题**：主模型 429 或 5xx 时，用户看到的是报错。而"随便重试"更糟——用户会看到重复输出，工具会被重复执行。

**做法**：`src/ai/router.py`，在 `models.yaml` 的 `routing:` 段声明 `primary` + `fallbacks`。

| 错误类型 | 是否转移 |
|---------|---------|
| 401 / 403 鉴权失败 | ✅ |
| 429 限流 | ✅ |
| 上游 5xx | ✅ |
| 超时 / 连接失败 | ✅ |
| 400 这类参数错误 | ❌（换模型也没用） |

三条硬规则：

1. **一旦有内容已交付下游（含 `start` 事件），绝不重试。**
2. 退避为指数增长 + 抖动，且**在内部 task 里等**，不阻塞事件循环（`stream()` 是同步返回事件流的，阻塞它会卡住调用方）。
3. 故障转移后，成本按**备用模型单价**计算。

关键实现细节：故障转移**同时接入 `stream()` 和 `stream_simple()`**。后者是 `agent_core.agent_loop` 的默认入口，所以编程 Agent 的主循环真的拿到了故障转移，而不只是裸 API 调用。**未配置 `routing:` 段时，行为与改造前完全一致。**

**怎么验证**：

```powershell
.\.venv\Scripts\python.exe -m pytest tests\test_router.py -q
```

实测输出：

```
41 passed in 0.66s
```

其中包含端到端验收：驱动**真实的 `agent_core.agent_loop`**，主模型 401 → 备用模型完成两轮（工具调用 + 最终答复），并断言成本按备用模型单价计算。

### 工程质量

- **244 个测试全绿，零告警**（`pytest -q` 无 warning 汇总行）。
- **GitHub Actions 矩阵**覆盖 Python 3.10 / 3.11 / 3.12，每次 push 到 `main` 与每个 PR 都跑 `pytest tests -q`。
- 本次改造修了 **5 个原本失败的测试**（修实现而不是放宽断言）和 **1 个真 bug**：`src/im/service.py` 流式卡片占位发送失败时，回复既不更新到卡片、也不另发消息，用户什么都收不到——现在占位失败会回落到正常发送。
- 还修了 OpenAI 兼容 provider 的缓存 token 双重计费，以及中文 Windows 下报告类 CLI 的输出乱码（统一切 UTF-8 stdout）。

## 快速开始

```powershell
# 1) 建虚拟环境（Python >= 3.10）
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -U pip

# 2) 以开发模式安装（含 pytest 等 dev 依赖）
.\.venv\Scripts\python.exe -m pip install -e ".[dev]"

# 3) 配 API key（只有真正联网跑 Agent 时才需要）
$env:ANTHROPIC_API_KEY = "sk-ant-你的密钥"
```

下面的三条命令**都不需要 API key、不联网**，各演示一个能力：

```powershell
# ① 全量测试 —— 验证工程质量
.\.venv\Scripts\python.exe -m pytest tests -q

# ② 一键演示 —— 验证故障转移 + trace 树 + 成本报表（真实链路，离线假 provider）
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\demo.ps1

# ③ 成本报表 —— 验证用量账本
.\.venv\Scripts\python.exe -m coding_agent.usage_report --by model
```

三条命令的实测结果：

```
# ①
244 passed in 9.53s

# ③
分组              | 调用次数 | 输入 token | 输出 token | 缓存读 | 缓存写 | 成本(USD)
------------------+----------+------------+------------+--------+--------+----------
claude-sonnet-4-5 |        4 |       5400 |        840 |      0 |      0 |  0.028800
总计              |        4 |       5400 |        840 |      0 |      0 |  0.028800
```

（② 的输出较长，见下一节。）

真正联网跑 Agent：

```powershell
.\.venv\Scripts\gaoclaw.exe --provider anthropic --model-id claude-sonnet-4-5 --mode interactive
```

Windows 上也可以用 `.\dev.ps1 -Mode cli` / `.\dev.ps1 -Mode im` 启动——它会读 `.env.ps1` 并把 `GAOCLAW_PROVIDER` / `GAOCLAW_MODEL_ID` / `FEISHU_*` 转成 CLI 参数。

### 跑一层 HTTP API（可选）

```powershell
# 1) 装 API extra（FastAPI + uvicorn；核心依赖不变）
.\.venv\Scripts\python.exe -m pip install -e ".[api]"

# 2) 配一个访问密钥（不配则拒绝启动，不会裸奔）
$env:GAOCLAW_API_KEY = "your-api-key"

# 3) 起服务（示例用 127.0.0.1:8000）
.\.venv\Scripts\gaoclaw-api.exe

# 4) 探活（唯一免鉴权的端点）
curl.exe http://127.0.0.1:8000/healthz
```

```json
{"status":"ok","version":"0.4.0.dev0","read_only":true,"provider":"anthropic","model_id":"claude-sonnet-4-5"}
```

## HTTP API

`src/api/` 把编程 Agent 包成一层 HTTP 服务，**9 个端点**：探活、模型目录、非流式对话、SSE 流式对话、会话列表 / 详情 / 树 / 分叉、用量聚合。

- 除 `/healthz` 外全部要 `Authorization: Bearer $GAOCLAW_API_KEY`。
- **只读默认开启且由服务端强制**：请求体里传什么都不能覆盖 `GAOCLAW_READ_ONLY`。
- 会话是树，`/tree` + `/fork` 可以回到历史上任意一个节点重开分支。
- FastAPI 自带 `/docs`（Swagger UI）与 `/openapi.json`，不用手写接口文档。

```bash
curl -s http://127.0.0.1:8000/v1/chat \
  -H "Authorization: Bearer your-api-key" \
  -H "Content-Type: application/json" \
  -d '{"prompt": "用一句话说明这个仓库在做什么"}'
```

```json
{
  "session_id": "session_9f3a1c07b2d4",
  "text": "GaoClaw 是一个用 Python 从零实现的异步 AI 编程 Agent 框架。",
  "stop_reason": "stop",
  "usage": {"input": 1200, "output": 120, "cache_read": 0, "cache_write": 0, "total_tokens": 1320},
  "cost": 0.0054
}
```

完整参考（鉴权、只读模式、逐端点字段、SSE 事件表与 httpx 客户端、错误码、已知限制）见 [`docs/API.md`](docs/API.md)。

> 它是**单实例**服务：会话池在进程内存里，账本也是本进程写的那份。别按分布式系统的预期用它。

## 部署上云

仓库自带 `Dockerfile` 与 `docker-compose.yml`，也可以直接跑在阿里云轻量应用服务器上。

- 镜像只装 `[api]` extra，入口 `gaoclaw-api`。
- 密钥一律走环境变量（`GAOCLAW_API_KEY` / `ANTHROPIC_API_KEY`），不要写进镜像。
- 公网暴露前请确认 `/docs`、`/openapi.json` 是否要关，以及要不要在前面加一层反向代理与限流。

```bash
docker compose up -d
curl http://127.0.0.1:8000/healthz
```

逐步操作（服务器选型、安全组、systemd、反代、日志与更新）见 [`docs/DEPLOY.md`](docs/DEPLOY.md)。

## 可观测性演示

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\demo.ps1
```

这个脚本跑完五件事：全量测试 → 准备离线环境 → 一次真实 agent loop 的故障转移 → trace 树 → 成本报表 → 用 CLI 复现同一批产物。

**关键点：演示里只有最底层的 provider 被换成本地脚本化实现（`fake-api`）。** 路由、退避、成本核算、账本、trace 全部走仓库里的真实代码，驱动的是真实链路 `AgentSession → agent_core.agent_loop → ai.stream.stream_simple → ai.router`。

实测输出（节选）：

```
STEP 3  一次真实 agent loop：主模型 401 -> 备用模型接管（离线假 provider）
------------------------------------------------------------------------
路由层日志（logger=gaoclaw.ai.router）：
  WARNING | route attempt=1/2 model=demo/flaky-primary result=retry reason=auth delivered=false elapsed_ms=0.0
  INFO    | route attempt=2/2 model=demo/stable-backup result=success reason=- delivered=- elapsed_ms=0.0

路由调用顺序（按 model.id 记录）：
  flaky-primary -> stable-backup -> flaky-primary -> stable-backup

最终进入消息历史的 AssistantMessage：
  model=stable-backup  provider=demo   stop_reason=toolUse  error=None cost=$0.001440
      tool_call: ['echo']
  model=stable-backup  provider=demo   stop_reason=stop     error=None cost=$0.002020
      text: 演示完成：备用模型已接管这次对话。

STEP 4  trace 树（GAOCLAW_TRACE=1 时由事件总线折叠而成）
------------------------------------------------------------------------
agent  367.3ms  [ok]
├─ turn#1  225.2ms  [ok]
│  ├─ llm_call  stable-backup  48.4ms  1200in/120out  $0.001440  [ok]
│  └─ tool_call  echo  7.6ms  [ok]
└─ turn#2  118.4ms  [ok]
   └─ llm_call  stable-backup  51.1ms  1500in/260out  $0.002020  [ok]

spans=6  duration=366.8ms  llm_calls=2  tool_calls=1  tokens=3080  cost=$0.003460  errors=0

STEP 5  成本报表（按 model 聚合）
------------------------------------------------------------------------
分组          | 调用次数 | 输入 token | 输出 token | 缓存读 | 缓存写 | 成本(USD)
--------------+----------+------------+------------+--------+--------+----------
stable-backup |        2 |       2700 |        380 |      0 |      0 |  0.003460
总计          |        2 |       2700 |        380 |      0 |      0 |  0.003460
```

注意两个数字对得上：主模型从未出现在最终结果里；`2700 / 1e6 × 1.0 + 380 / 1e6 × 2.0 = 0.0027 + 0.00076 = 0.00346`，**按备用模型单价算的**。

产物保留在临时目录，可以单独再打开：

```powershell
.\.venv\Scripts\python.exe -m coding_agent.trace_report --file "$env:TEMP\gaoclaw-demo\trace.jsonl"
.\.venv\Scripts\python.exe -m coding_agent.usage_report --by session --file "$env:TEMP\gaoclaw-demo\usage.jsonl"
```

在真实使用中开 trace：`$env:GAOCLAW_TRACE = "1"`，或给 CLI 加 `--trace`（只对本次运行生效）。

## 配置说明

### `models.yaml` 字段

结构：`providers.<provider>.models.<model_id>`。

| 字段 | 必填 | 说明 |
|------|------|------|
| `id` | 是 | 模型 ID，作为请求体的 `model` 字段发给上游 |
| `name` | 是 | 展示名 |
| `api` | 是 | 协议实现：`anthropic-messages` \| `openai-standard` |
| `base_url` | 是 | 上游地址（官方服务 / 中转站 / 自建网关） |
| `reasoning` | 是 | 是否支持推理（`true` / `false`） |
| `input` | 是 | 输入模态列表：`text`、`image` |
| `context_window` | 是 | 上下文窗口（token） |
| `max_tokens` | 是 | 单次输出上限（token） |
| `cost` | 否 | `{input, output, cache_read, cache_write}`，**单位：美元 / 每百万 token** |
| `headers` | 否 | 额外请求头，值支持 `${ENV_NAME}` |
| `compat` | 否 | 预留的兼容开关字典，原样透传给 provider |

> ⚠️ **`cost` 的单位是最容易错 100 万倍的地方**：单价是**每百万 token 的美元数**，实际成本 `= tokens / 1_000_000 × 单价`。比如 `input: 3.0` 表示每百万输入 token 3 美元。

### `routing:` 段（故障转移）

```yaml
routing:
  default_policy: coding
  policies:
    coding:
      primary: anthropic/claude-sonnet-4-5
      fallbacks:
        - anthropic/glm-4.7
        - openai-standard/gpt-4o-mini
      max_attempts: 3      # 总尝试预算（含主模型）
      base_delay_ms: 800   # 退避起点，指数增长
      max_delay_ms: 8000   # 退避封顶
      jitter: true         # 抖动，避免多实例同时重试
```

引用写法是 `provider/model_id`，必须能在上面的 `providers` 段里找到。关闭路由的三种方式：删掉整个 `routing:` 段、`routing.disabled: true`、或单条策略下写 `disabled: true`。**未配置时行为与改造前完全一致。**

### `${ENV}` 插值

任何字符串值都支持 `${ENV_NAME}`，加载时用环境变量替换。密钥走环境变量，不要明文写进 YAML：

```yaml
providers:
  my-gateway:
    models:
      relay-gpt:
        id: relay-gpt
        api: openai-standard
        base_url: ${MY_GATEWAY_BASE_URL}
        headers:
          Authorization: Bearer ${MY_GATEWAY_API_KEY}
```

未定义的环境变量在加载时直接报错，不静默降级成空串（报错示例见 [项目亮点 1](#1-配置驱动的模型目录)）。

### 环境变量清单

代码直接读取：

| 变量 | 默认值 | 作用 |
|------|--------|------|
| `GAOCLAW_MODELS_FILE` | 仓库根 `models.yaml` | 覆盖模型目录路径 |
| `GAOCLAW_USAGE_FILE` | `~/.gaoclaw/usage.jsonl` | 覆盖用量账本路径 |
| `GAOCLAW_TRACE` | 关闭 | 取 `1` / `true` / `yes` / `on` 时开启追踪 |
| `GAOCLAW_TRACE_FILE` | `~/.gaoclaw/trace.jsonl` | 覆盖 trace 落盘路径 |
| `ANTHROPIC_API_KEY` | — | Anthropic 协议鉴权 |
| `OPENAI_API_KEY` | — | OpenAI 兼容协议鉴权 |

由 `dev.ps1` 读取并转成 CLI 参数（**不是 `src/` 读的**）：`GAOCLAW_PROVIDER`、`GAOCLAW_MODEL_ID`、`FEISHU_APP_ID`、`FEISHU_APP_SECRET`、`FEISHU_VERIFY_TOKEN`。

HTTP API 层另外读 `GAOCLAW_API_KEY`、`GAOCLAW_READ_ONLY`、`GAOCLAW_WORKSPACE`、`GAOCLAW_MAX_SESSIONS`，清单见 [`docs/API.md`](docs/API.md#10-环境变量)。

## 适合谁看 / 能学到什么

**面向**：想搞懂"一个 LLM Agent 到底是怎么搭起来的"的**学习者**，以及会追问实现细节的**面试官**。不需要你已经是异步高手，但需要你能读 Python。

按技术点索引，每一处都能在仓库里找到对应代码和测试：

| 技术点 | 在哪 | 能学到什么 |
|--------|------|-----------|
| **异步编程** | `src/ai/stream.py`、`event_stream.py`、`router.py` | `asyncio` 事件流封装；为什么退避要放在内部 task 里而不是 `await` 在调用方 |
| **SSE 流式解析** | `src/ai/providers/` | 两家协议的流式差异（Anthropic `content_block_delta` vs OpenAI `choices[].delta`）怎么统一成一个事件模型 |
| **设计模式** | `api_registry.py`、`model_catalog.py`、`router.py` | 注册表 + 策略 + 装饰器式包装；用配置替代硬编码的边界在哪 |
| **Agent Loop** | `src/agent_core/agent_loop.py` | 工具调用循环、`stop_reason` 驱动、串行 / 并行工具执行、上下文溢出处理 |
| **可观测性** | `src/coding_agent/trace.py`、`usage.py` | 怎么用事件总线做零侵入埋点；span 树怎么从扁平事件折叠出来；为什么缺失 `*_end` 要标 error 而不是丢弃 |
| **故障转移设计** | `src/ai/router.py` | 错误分类（哪些能转移、哪些不能）、指数退避 + 抖动、**幂等性边界**（已交付内容绝不重试） |
| **插件机制** | `src/coding_agent/extensions/`、`mcp/` | 扩展 / Skill / MCP 三种插件形态的取舍 |
| **会话持久化** | `session_store.py` | JSONL 追加写、会话分叉（fork）、压缩摘要 |

配套的中文逐层讲解在 [`docs/00_文件总览.md`](docs/00_文件总览.md)，设计取舍的深版在 [`docs/DESIGN.md`](docs/DESIGN.md)。

## 项目结构

只列关键文件（完整清单见 [`docs/00_文件总览.md`](docs/00_文件总览.md)）：

```
GaoClaw/
├── models.yaml                  # 模型目录 + routing 段（改模型只改这里）
├── pyproject.toml               # 依赖、控制台入口、pytest 配置（[api] 可选 extra）
├── Dockerfile                   # API 服务镜像（只装 [api] extra）
├── docker-compose.yml           # 本地 / 单机一键起服务
├── .github/workflows/ci.yml     # 三版本测试矩阵
├── dev.ps1 / dev.sh             # 本地启动脚本（cli / im 两种模式）
├── scripts/
│   ├── demo.ps1                 # 一键演示（离线、不需要 key）
│   └── demo.py                  # 演示主体：假 provider + 真实链路
├── src/
│   ├── ai/                      # 第 1 层：统一 LLM 接口
│   │   ├── types.py             #   消息 / 模型 / 工具核心数据结构
│   │   ├── model_catalog.py     #   models.yaml 加载、校验、缓存、reload
│   │   ├── pricing.py           #   成本核算（美元 / 百万 token）
│   │   ├── usage.py             #   用量账本（JSONL 追加写）
│   │   ├── router.py            #   多模型路由与故障转移
│   │   ├── stream.py            #   stream / stream_simple 统一入口
│   │   ├── overflow.py          #   Token 溢出粗算
│   │   └── providers/           #   anthropic.py / openai_compatible.py
│   ├── agent_core/              # 第 2 层：编排内核
│   │   ├── agent.py             #   Agent 生命周期 + 事件订阅
│   │   ├── agent_loop.py        #   主循环
│   │   └── types.py             #   工具协议、事件类型、配置
│   ├── coding_agent/            # 第 3 层：编程 Agent 应用
│   │   ├── factory.py           #   会话工厂
│   │   ├── agent_session.py     #   压缩 / 重试 / 用量记账
│   │   ├── builtin_tools.py     #   read / write / edit / bash / grep
│   │   ├── session_store.py     #   JSONL 持久化与分叉
│   │   ├── trace.py             #   span 树采集
│   │   ├── trace_report.py      #   gaoclaw-trace
│   │   ├── usage_report.py      #   gaoclaw-usage
│   │   ├── console.py           #   报告类 CLI 的 UTF-8 stdout
│   │   ├── cli.py / runner.py   #   命令行与运行模式
│   │   ├── extensions/          #   扩展与 Skill
│   │   └── mcp/                 #   MCP 工具代理
│   ├── im/                      # 第 4 层：飞书桥接
│   │   ├── service.py           #   IMService 核心
│   │   ├── feishu.py            #   Webhook 适配器
│   │   ├── feishu_longconn.py   #   长连接
│   │   ├── session_router.py    #   频道 → 会话路由
│   │   └── memory.py            #   长期记忆
│   └── api/                     # 可选层：HTTP API 服务（[api] extra，不属于四层核心）
├── tests/                       # 244 个测试
├── examples/                    # 从简到繁的示例脚本
└── docs/                        # 逐层教学文档 + DESIGN.md + API.md / DEPLOY.md
```

四个控制台入口（`pip install -e` 后可用；再装 `[api]` extra 会多一个 `gaoclaw-api.exe`）：

```powershell
Get-ChildItem .venv\Scripts\gaoclaw* | Select-Object -ExpandProperty Name
```

```
gaoclaw-im.exe
gaoclaw-trace.exe
gaoclaw-usage.exe
gaoclaw.exe
```

运行时依赖只有 **`httpx` + `pyyaml`** 两个；飞书 SDK `lark-oapi` 是可选 extra（`pip install -e ".[feishu]"`），HTTP API 层的 FastAPI + uvicorn 也是可选 extra（`pip install -e ".[api]"`），不装就不影响前面四层。

## 已知边界

诚实列清楚，避免你踩进去才发现。**这不是生产级框架，是一个用来学习和演示的工程。**

| 边界 | 说明 |
|------|------|
| **`bash` 不是沙箱** | 靠正则黑名单（`_is_dangerous_bash_command` + `bash_block_patterns`）挡 `rm -rf /` 这类字符串，**挡不住**脚本里的等价破坏、`python -c "..."`、编码混淆。`allow_dangerous=true` 直接放行。 |
| **无多租户** | 没有租户隔离，账本是账号级的。 |
| **无分布式追踪** | trace 是单进程 JSONL，不是 OpenTelemetry，跨服务链路不串。 |
| **成本会低估** | 旁路调用（上下文压缩摘要走 `_llm_summary → complete_simple`）不产生 Agent 事件，因此**既不进 trace 也不进账本**。`pricing.estimate_cost` 算得出这笔钱，但没有任何调用方写它。 |
| **首字节后不转移** | 一旦有内容交付下游就不再重试——这是"不重复输出"的代价。上游在首字节后超时，用户会看到半截输出加一个错误，而不是无缝切换。 |
| **无跨调用熔断** | `max_attempts` 只是**单次调用内**的尝试预算。上游持续故障时，每个新请求都会先撞一次主模型，每次都付一遍超时 / 限流的时间成本。 |
| **飞书桥接未离线验证** | 需要真实飞书应用凭据，离线跑不了端到端。 |
| **账本无轮转** | `usage.jsonl` 与 `trace.jsonl` 都是无界追加，长期使用会一直长。 |
| **HTTP API 是单实例** | 会话池在进程内存里，账本只反映本进程写的那份；重启后靠 `session_id` 从磁盘恢复会话，内存里未落盘的状态不恢复。详见 [`docs/API.md`](docs/API.md)。 |

以上待办按优先级列在 [ROADMAP.md](ROADMAP.md)，设计取舍的完整推演（为什么这么做、否掉了什么）在 [`docs/DESIGN.md`](docs/DESIGN.md)。

## 路线图 · 贡献 · 许可证

### 路线图

[ROADMAP.md](ROADMAP.md) 按优先级和难度（简单 / 中等 / 困难）排列待办，已完成项打勾。**它不是承诺书**：优先级会随 Issue 和实际使用反馈调整，动代码之前先改那里。

当前 P0 是**成本账本的准确性**——先把"已宣称的能力"做对：补旁路调用记账、让失败尝试也留痕。

### 贡献

欢迎 PR 和 Issue。动手前请读 [CONTRIBUTING.md](CONTRIBUTING.md)；行为准则见 [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md)；安全问题请按 [SECURITY.md](SECURITY.md) 私下报告，不要开公开 Issue。

最低门槛很明确：**`pytest tests -q` 必须 244 passed 且零告警**，CI 会在 Python 3.10 / 3.11 / 3.12 三个版本上各验一遍。

### 许可证与致谢

本项目采用 [Apache License 2.0](LICENSE)。

**重要边界**：上游 XingClaw v0.2.0 **没有任何许可证文件**（无 `LICENSE`、无 `COPYING`、无 `NOTICE`）。在缺少授权声明的情况下，其原始代码的版权仍归原作者所有（"all rights reserved"）。

因此 **Apache-2.0 只覆盖 GaoClaw 新增和修改的代码**，不覆盖未修改的 XingClaw 代码，也不应被理解为对该部分代码授予任何权利。完整说明见 [NOTICE](NOTICE)。

## 来源披露

**四层骨架改造自 XingClaw v0.2.0 —— 一个公开的中文教学项目**（逐层讲解如何用 Python 搭 AI 编程助手）。

来自上游的部分：四层目录结构（`src/ai/`、`src/agent_core/`、`src/coding_agent/`、`src/im/`）、统一 LLM 接口、Agent 主循环、工具协议、事件总线、内置工具、会话持久化、扩展 / Skill / MCP 机制、飞书桥接，以及 `docs/01` 到 `docs/04` 的教学文档。

GaoClaw 新增或修改的部分（[NOTICE](NOTICE) 里有逐项清单）：

| 模块 | 内容 |
|------|------|
| `models.yaml` + `src/ai/model_catalog.py` | 配置驱动模型目录 |
| `src/ai/pricing.py` | 成本核算 |
| `src/ai/usage.py` | 用量账本 |
| `src/ai/router.py` | 多模型路由与故障转移 |
| `src/coding_agent/trace.py` + `trace_report.py` | 结构化追踪 |
| `src/coding_agent/usage_report.py` | 成本报表 CLI |

此外还有品牌收敛（运行时目录 `.xingclaw` → `.gaoclaw`）、四个控制台入口、报告类 CLI 的 UTF-8 输出、CI 矩阵，以及前述 5 个测试与 1 个真 bug 的修复。

把来源写清楚不是减分项——真正会被追问的是"**哪部分是你想出来的**"。所以本文档对每一项能力都标了文件和测试位置，你可以自己去核对。
