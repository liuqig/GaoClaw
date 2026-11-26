# GaoClaw

> 一个用 Python 从零实现的 AI 编程 Agent：统一 LLM 接口 + 编排内核 + 编程 Agent + 飞书桥接，四层可拆开单独用。

## 它解决什么问题

LLM 应用真正难的从来不是"调通一次 API"，而是调通之后的事：**模型换一家要改多少代码、这个月花了多少钱、一次慢请求到底慢在哪一层、主模型挂了用户看到什么。**

GaoClaw 是一个能跑的编程 Agent（读文件、写文件、跑命令、多轮工具调用、会话持久化与分叉），但它真正花力气的地方是**可运营性**：模型表在 YAML 里而不是代码里，成本在 provider 层就记进账本，每次调用自动折成 span 树，主模型 401/429/5xx 时按策略切备用模型且绝不重复输出。

判断依据不是自述，是仓库里 181 个测试和本文档每一条命令的实际输出。

## 来源说明（请先读这一段）

**本项目改造自 XingClaw —— 一个公开的中文教学项目**（逐层讲解如何用 Python 搭 AI 编程助手）。四层骨架、内置工具、会话持久化、飞书桥接、大部分教学文档都来自上游。

我做的部分集中在**可运营性**与**工程收尾**：配置驱动的模型目录、成本核算与用量账本、结构化追踪、多模型路由与故障转移，以及品牌收敛、CLI 入口、中文 Windows 编码等收尾工作。逐条边界见 [`docs/RESUME.md`](docs/RESUME.md) 的「诚实边界」一节。

把来源写清楚不是减分项——面试官真正会追问的是"哪部分是你想出来的"。

## 架构

四层骨架 + 一个横切的可运营性层。横切层不侵入内核：它通过既有的事件总线、provider 边界和配置文件接入。

```mermaid
flowchart TD
    subgraph L4["第 4 层 · im —— 飞书桥接"]
        IMService[IMService]
        FeishuAdapter[飞书适配器 / Webhook + 长连接]
        SessionRouter[会话路由]
        Memory[长期记忆 MEMORY.md]
    end

    subgraph L3["第 3 层 · coding_agent —— 编程 Agent 应用"]
        Factory[会话工厂]
        AgentSession[AgentSession<br/>上下文压缩 / 重试 / JSONL 持久化与分叉]
        BuiltinTools[内置工具 read / write / edit / bash / grep]
        Plugins[扩展 · Skill · MCP]
        CLI[CLI · 4 个控制台入口]
    end

    subgraph L2["第 2 层 · agent_core —— 编排内核"]
        AgentObj[Agent 生命周期]
        Loop[agent_loop 主循环]
        ToolProto[工具协议 + 串行/并行执行]
        EventBus[事件总线]
    end

    subgraph L1["第 1 层 · ai —— 统一 LLM 接口"]
        StreamEntry[stream / stream_simple]
        Providers[anthropic-messages · openai-standard]
        MsgTypes[消息 / 模型 / 工具类型 + SSE 解析]
    end

    subgraph X["横切层 · 可运营性"]
        Catalog[model_catalog<br/>models.yaml 配置驱动]
        Router[router<br/>故障转移 + 退避]
        Pricing[pricing<br/>成本核算]
        Usage[usage<br/>用量账本 JSONL]
        Trace[trace<br/>span 树]
    end

    CLI --> Factory --> AgentSession --> AgentObj --> Loop
    Loop --> ToolProto
    Loop --> EventBus
    Loop --> StreamEntry
    StreamEntry --> Router --> Providers
    MsgTypes -.-> StreamEntry
    Catalog -.-> Router
    Catalog -.-> Pricing
    Providers --> Pricing --> Usage
    EventBus -.-> Trace
    IMService --> SessionRouter --> AgentSession
    FeishuAdapter --> IMService
    Memory --> IMService
    BuiltinTools --> Factory
    Plugins --> Factory
```

关键点：**Router 在 provider 之前、在 `stream()` / `stream_simple()` 之内**，所以所有调用方（包括 `agent_core.agent_loop`）自动获得故障转移；**Trace 订阅事件总线**，所以不需要改内核一行代码。

## 核心特性

每条都给可执行验证命令，输出是本机实测。

### 1. 配置驱动的模型目录（`models.yaml` + `src/ai/model_catalog.py`）

增删模型只改 YAML，不动源码。取代了原先硬编码在 `models.py` 里的 3 个模型（`models.py` 现在只是一层兼容转发）。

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

支撑能力：`${ENV_NAME}` 插值（未定义环境变量直接报错，不静默降级）、字段级校验、进程内缓存 + `reload()`、缺配置文件时回退内置默认集。

### 2. 成本核算与用量账本

`src/ai/pricing.py` 按 `models.yaml` 的「美元 / 每百万 token」单价折算；`src/ai/usage.py` 追加写 JSONL；`src/coding_agent/usage_report.py` 按 model / day / session 三维度聚合。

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

### 3. 结构化追踪（`src/coding_agent/trace.py`）

订阅已有事件总线，把扁平事件还原成 `agent → turn → (llm_call | tool_call)` 的 span 树，带耗时 / token / 成本 / 状态。默认关闭，`GAOCLAW_TRACE=1` 开启；开启后零侵入，异常绝不影响主流程。

```powershell
.\.venv\Scripts\python.exe scripts\demo.py   # 会打印完整 span 树
```

实测片段：

```
agent  334.1ms  [ok]
├─ turn#1  195.7ms  [ok]
│  ├─ llm_call  stable-backup  44.7ms  1200in/120out  $0.001440  [ok]
│  └─ tool_call  echo  7.7ms  [ok]
└─ turn#2  117.6ms  [ok]
   └─ llm_call  stable-backup  43.6ms  1500in/260out  $0.002020  [ok]

spans=6  duration=333.7ms  llm_calls=2  tool_calls=1  tokens=3080  cost=$0.003460  errors=0
```

### 4. 多模型路由与故障转移（`src/ai/router.py`）

按 401/403/429/5xx/超时/连接失败分类，可转移才转移（400 这类参数错误不转移）；指数退避 + 抖动；**一旦有任何内容已交付给下游（包括 `start` 事件）绝不重试**。同时接入 `stream()` 和 `stream_simple()` —— 后者是 `agent_core.agent_loop` 的默认入口，所以编程 Agent 主循环真的拿到了故障转移。

```powershell
.\.venv\Scripts\python.exe -m pytest tests/test_router.py -q
```

实测输出：

```
41 passed in 0.68s
```

其中包含端到端验收：驱动真实 `agent_core.agent_loop`，主模型 401 → 备用模型完成两轮（工具调用 + 最终答复），并断言成本按备用模型单价计算。

### 5. 四层骨架可拆开单独用（上游自带）

`ai` 可以只当 LLM 客户端用；`agent_core` 可以配自己的工具集；`coding_agent` 是可运行的编程 Agent；`im` 把它接到飞书。

### 6. 工程收尾

运行时目录已从上游旧名收敛为 `.gaoclaw`（旧目录存在时给一次性告警）；4 个控制台入口；报告类 CLI 强制 UTF-8 stdout（修掉中文 Windows 管道乱码）；工作区状态目录名收敛为单一常量来源。

```powershell
Get-ChildItem .venv\Scripts\gaoclaw* | Select-Object -ExpandProperty Name
```

实测输出：

```
gaoclaw-im.exe
gaoclaw-trace.exe
gaoclaw-usage.exe
gaoclaw.exe
```

## 快速开始

```powershell
# 1) 建虚拟环境（Python >= 3.10）
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -U pip

# 2) 以开发模式安装
.\.venv\Scripts\python.exe -m pip install -e ".[dev]"

# 3) 配 API key（示例占位：填你自己的）
$env:ANTHROPIC_API_KEY = "sk-ant-你的密钥"

# 4) 跑 CLI（需要真实 key，会联网）
.\.venv\Scripts\gaoclaw.exe --provider anthropic --model-id claude-sonnet-4-5 --mode interactive

# 5) 不需要 key 的离线验证
.\.venv\Scripts\python.exe -m pytest tests -q
powershell -File scripts\demo.ps1
```

模型配置在仓库根的 `models.yaml`，默认已配好 `claude-sonnet-4-5` / `glm-4.7` / `gpt-4o-mini` 三条，改 `base_url` 即可指向中转站或自建网关。

Windows 上也可以用 `.\dev.ps1 -Mode cli` / `.\dev.ps1 -Mode im` 启动（它会读 `.env.ps1` 并把 `GAOCLAW_PROVIDER` / `GAOCLAW_MODEL_ID` / `FEISHU_*` 转成 CLI 参数）。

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

`cost` 的单位是最容易错 100 万倍的地方：单价是**每百万 token 的美元数**，实际成本 `= tokens / 1_000_000 × 单价`。比如 `input: 3.0` 表示每百万输入 token 3 美元。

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

未定义的环境变量会在加载时直接报错（实测）：

```
MissingEnvVarError: .../models.yaml 的字段 $.providers.demo.models.m1.base_url 引用了未定义的环境变量 ${MISSING_BASE_URL}。请先设置环境变量 MISSING_BASE_URL（例如在 .env / 启动脚本里导出），或把该字段改成字面量。
```

缺必填字段同样给可诊断报错：

```
ModelConfigError: .../models.yaml 的 providers.demo.models.m1 缺少必填字段：context_window。每个模型至少需要 id, name, api, base_url, reasoning, input, context_window, max_tokens。
```

异常体系共四类：`ModelCatalogError`（基类）、`ModelConfigError`（配置不合法）、`MissingEnvVarError`（插值缺变量）、`ModelNotFoundError`（查不到的模型，`KeyError` 子类）。

### 环境变量清单

代码直接读取：

| 变量 | 默认值 | 作用 |
|------|--------|------|
| `GAOCLAW_MODELS_FILE` | 仓库根 `models.yaml` | 覆盖模型目录路径 |
| `GAOCLAW_USAGE_FILE` | `~/.gaoclaw/usage.jsonl` | 覆盖用量账本路径 |
| `GAOCLAW_TRACE` | 关闭 | 取 `1`/`true`/`yes`/`on` 时开启追踪 |
| `GAOCLAW_TRACE_FILE` | `~/.gaoclaw/trace.jsonl` | 覆盖 trace 落盘路径 |
| `ANTHROPIC_API_KEY` | — | Anthropic 协议鉴权 |
| `OPENAI_API_KEY` | — | OpenAI 兼容协议鉴权 |

由 `dev.ps1` 读取并转成 CLI 参数（不是 `src/` 读的）：`GAOCLAW_PROVIDER`、`GAOCLAW_MODEL_ID`、`FEISHU_APP_ID`、`FEISHU_APP_SECRET`、`FEISHU_VERIFY_TOKEN`。

## 可观测性演示

一条命令跑完「测试 → 故障转移 → trace 树 → 成本报表 → CLI 复现」，**不联网、不需要任何 API key**：

```powershell
powershell -File scripts\demo.ps1
```

演示里只有最底层的 provider 被换成本地脚本化实现（`fake-api`）；路由、退避、成本核算、账本、trace 全部走仓库里的真实代码，驱动的是真实 `AgentSession → agent_loop → stream_simple → router` 链路。

实测输出（节选，完整版见 `scripts/demo.py`）：

```
========================================================================
STEP 1  全量测试 (pytest tests -q)
========================================================================
181 passed in 5.84s

========================================================================
STEP 3  一次真实 agent loop：主模型 401 -> 备用模型接管（离线假 provider）
========================================================================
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
```

单独看某一份产物：

```powershell
.\.venv\Scripts\python.exe -m coding_agent.trace_report --file "$env:TEMP\gaoclaw-demo\trace.jsonl"
.\.venv\Scripts\python.exe -m coding_agent.usage_report --by session --file "$env:TEMP\gaoclaw-demo\usage.jsonl"
```

`--by` 支持 `model` / `day` / `session` 三个维度。

在真实使用中开 trace：`$env:GAOCLAW_TRACE = "1"`，或给 CLI 加 `--trace`。

## 测试与 CI

```powershell
.\.venv\Scripts\python.exe -m pytest tests -q
```

实测输出：

```
181 passed in 5.84s
```

- 181 个测试，零告警（`pytest -q` 无 warning 汇总行）。
- `.github/workflows/ci.yml`：GitHub Actions 矩阵覆盖 **Python 3.10 / 3.11 / 3.12**，每次 push 到 `main` 与每个 PR 都跑 `pytest tests -q`。

测试分布（按关注点）：路由与故障转移 41 个；可观测性与配置 78 个（`test_trace` / `test_usage_ledger` / `test_pricing` / `test_usage_report` / `test_model_catalog`）；其余覆盖 agent loop、会话持久化、工具、CLI、MCP、IM。

## 项目结构

```
GaoClaw/
├── models.yaml                  # 模型目录 + routing 段（改模型只改这里）
├── pyproject.toml               # 依赖、4 个控制台入口、pytest 配置
├── .github/workflows/ci.yml     # 三版本测试矩阵
├── dev.ps1 / dev.sh             # 本地启动脚本
├── scripts/
│   ├── demo.ps1                 # 一键演示（离线）
│   └── demo.py                  # 演示主体：假 provider + 真实链路
├── src/
│   ├── ai/                      # 第 1 层：统一 LLM 接口
│   │   ├── types.py             #   消息 / 模型 / 工具核心数据结构
│   │   ├── model_catalog.py     #   models.yaml 加载、校验、缓存、reload
│   │   ├── models.py            #   兼容层，转发到 model_catalog
│   │   ├── pricing.py           #   成本核算（美元/百万 token）
│   │   ├── usage.py             #   用量账本（JSONL 追加写）
│   │   ├── router.py            #   多模型路由与故障转移
│   │   ├── stream.py            #   stream / stream_simple 统一入口
│   │   ├── event_stream.py      #   异步事件流封装
│   │   ├── api_registry.py      #   Provider 注册与查找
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
│   └── im/                      # 第 4 层：飞书桥接
│       ├── service.py           #   IMService 核心
│       ├── feishu.py            #   Webhook 适配器
│       ├── feishu_longconn.py   #   长连接
│       ├── session_router.py    #   频道 → 会话路由
│       └── memory.py            #   长期记忆
├── tests/                       # 181 个测试
├── examples/                    # 从简到繁的示例脚本
└── docs/
    ├── 00_文件总览.md            # 教学文档总览
    ├── 01_AI统一接口层/ … 04_IM飞书桥接层/
    ├── DESIGN.md                # 设计取舍（深版）
    └── RESUME.md                # 简历文案 + 面试问答 + 诚实边界
```

## 设计取舍

只列结论，展开见 [`docs/DESIGN.md`](docs/DESIGN.md)。

| 决策 | 为什么 | 否掉的替代方案 |
|------|--------|----------------|
| 模型表放 YAML | 换模型/换网关是运维动作，不该走发版 | 硬编码（原状）、数据库（为 4 条记录引入迁移和连接） |
| 成本算在 provider 层 | 旁路调用（上下文压缩摘要）也走 provider，算在 session 层会漏 | session 层记账 |
| `total_tokens` 显式定义 | `input + output + cache_read + cache_write`，避免各家口径不同 | 直接用上游 `total_tokens` |
| trace 挂在事件总线 | 内核零改动，采集失败不影响主流程 | 在 agent_loop 里插埋点 |
| 故障转移靠观察事件流 | provider 把异常吞进了 `error` 事件，`try/except` 抓不到 | 包一层 `try/except` |
| 已交付内容绝不重试 | 用户看到重复输出 / 工具被重复执行，比报错更糟 | 无条件重试 |
| 退避在内部 task 里 | `stream()` 是同步返回事件流的，阻塞它会卡住调用方 | 在调用方 await 退避 |
| 账本默认全局 | 成本是账号级问题，跨项目看才有意义 | 工作区级账本 |

刻意没做（YAGNI）：真沙箱、多智能体编排、Eval Harness、跨调用熔断。

## 已知边界

- 不是生产级框架：没有真沙箱（`bash` 工具靠正则黑名单，不是隔离），没有多租户隔离。
- 单机账本：JSONL 追加写 + 线程锁，够单机用，不是分布式计量。
- 首字节后超时不再转移：这是「不重复输出」的代价，详见 `docs/DESIGN.md`。
- 飞书桥接需要真实飞书应用凭据，离线无法端到端验证。

## 文档

| 文档 | 内容 |
|------|------|
| [`docs/00_文件总览.md`](docs/00_文件总览.md) | 教学文档总览与阅读路线 |
| [`docs/01_AI统一接口层/`](docs/01_AI统一接口层/) … [`docs/04_IM飞书桥接层/`](docs/04_IM飞书桥接层/) | 逐层讲解（上游教学文档，已同步品牌与现状） |
| [`docs/DESIGN.md`](docs/DESIGN.md) | 设计取舍：为什么这么做、否掉了什么 |
| [`docs/RESUME.md`](docs/RESUME.md) | 简历文案（中/英）、面试问答、诚实边界 |
