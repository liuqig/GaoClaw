# GaoClaw

[中文](README.md) | English

[![CI](https://github.com/liuqig/GaoClaw/actions/workflows/ci.yml/badge.svg)](https://github.com/liuqig/GaoClaw/actions/workflows/ci.yml)
[![Python](https://img.shields.io/badge/python-3.10%20%7C%203.11%20%7C%203.12-blue)](https://github.com/liuqig/GaoClaw/blob/main/pyproject.toml)
[![License](https://img.shields.io/badge/license-Apache--2.0-blue)](LICENSE)
[![Status](https://img.shields.io/badge/status-beta-orange)](ROADMAP.md)
[![PRs](https://img.shields.io/badge/PRs-welcome-brightgreen)](CONTRIBUTING.md)

> 🚧 **Work in progress · v0.4.0.dev0 · Beta**
>
> This is an actively evolving project, **not a final release**. Internal APIs may still change. Development continues; breaking changes get recorded in [CHANGELOG.md](CHANGELOG.md).
>
> That said, everything described below is already implemented and every command runs. 244 green tests are the floor, not the aspiration.

## In one line

An **asynchronous AI coding-agent framework in pure Python**: a unified LLM interface, an orchestration core, a coding-agent application, and an IM bridge — four layers you can use independently, plus a **non-invasive** operability layer (config-driven model catalog, cost ledger, structured tracing, multi-model failover).

### What problem it solves

The hard part of an LLM application was never "get one API call working." It's what comes after:

- **How much code does switching providers cost?** — Models live in `models.yaml`. Adding or removing one touches no source file.
- **How much did this month cost, and who spent it?** — Cost is recorded at the provider boundary into a JSONL ledger, aggregatable by model / day / session.
- **Where did that slow request actually spend its time?** — Every call folds into an `agent → turn → llm_call / tool_call` span tree.
- **What does the user see when the primary model dies?** — Errors are classified and failed over to a fallback model, with a hard rule: **once anything has been delivered downstream, never retry.**

**Why it's worth a look**: these four aren't slideware. They're four independent modules with their own tests (41 for routing and failover, 78 for observability and configuration), and **not a single line of the core was changed** — all of it attaches through the existing event bus, the provider boundary, and configuration files. That "add capability at the seams" approach is the actual thing this project demonstrates.

## Contents

- [Architecture](#architecture)
- [Highlights](#highlights)
- [Quick start](#quick-start)
- [HTTP API](#http-api)
- [Deployment](#deployment)
- [Observability demo](#observability-demo)
- [Configuration](#configuration)
- [Who it's for / what you can learn](#who-its-for--what-you-can-learn)
- [Project layout](#project-layout)
- [Known limitations](#known-limitations)
- [Roadmap · Contributing · License](#roadmap--contributing--license)
- [Provenance](#provenance)

## Architecture

Four layers, one cross-cutting operability layer, and one optional HTTP API layer.

**The cross-cutting layer does not invade the core: it attaches through the event bus, the provider boundary, and configuration files.** **The API layer is optional**: it exists only when the `[api]` extra is installed, and the core runtime dependencies stay at `httpx` + `pyyaml`.

```mermaid
flowchart TD
    subgraph API["Optional layer · api — HTTP API ([api] extra)"]
        App["FastAPI app<br/>9 endpoints"]
        Auth["Bearer auth<br/>GAOCLAW_API_KEY"]
        ReadOnly["Read-only guard<br/>enforced server-side"]
        Pool["In-process session pool"]
        Stream["SSE event relay"]
    end

    subgraph L4["Layer 4 · im — Feishu bridge"]
        IMService["IMService"]
        FeishuAdapter["Feishu adapter<br/>Webhook / long connection"]
        SessionRouter["Session router"]
        Memory["Long-term memory MEMORY.md"]
    end

    subgraph L3["Layer 3 · coding_agent — coding agent app"]
        Factory["Session factory"]
        AgentSession["AgentSession<br/>compaction / retry / JSONL persistence and fork"]
        BuiltinTools["Built-in tools read / write / edit / bash / grep"]
        Plugins["Extensions · Skills · MCP"]
        CLI["CLI · 4 console entry points"]
    end

    subgraph L2["Layer 2 · agent_core — orchestration core"]
        AgentObj["Agent lifecycle"]
        Loop["agent_loop main loop"]
        ToolProto["Tool protocol + serial / parallel execution"]
        EventBus["Event bus"]
    end

    subgraph L1["Layer 1 · ai — unified LLM interface"]
        StreamEntry["stream / stream_simple"]
        Providers["anthropic-messages · openai-standard"]
        MsgTypes["Message / model / tool types + SSE parsing"]
    end

    subgraph X["Cross-cutting · operability"]
        Catalog["model_catalog<br/>config-driven via models.yaml"]
        Router["router<br/>failover + backoff"]
        Pricing["pricing<br/>cost accounting"]
        Usage["usage<br/>JSONL ledger"]
        Trace["trace<br/>span tree"]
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

Three attachment points define the character of this design:

| Capability | Attaches via | Why the core stays untouched |
|-----------|--------------|------------------------------|
| Model catalog / routing | Config file + provider boundary | The router sits *inside* `stream()` and `stream_simple()`, ahead of the provider — every caller inherits failover for free |
| Cost accounting / ledger | Provider boundary | Anything that goes through a provider produces `usage`; accounting happens where `usage` arrives |
| Structured tracing | Event bus subscription | The tracer is just another event listener; the core doesn't know it exists |

## Highlights

Four capabilities, each laid out as **problem → approach → how to verify**. Every output below is from a real local run.

### 1. Config-driven model catalog

**Problem**: model ID, protocol, `base_url`, context window, and pricing were hardcoded in `models.py`. Pointing at a new relay meant editing source and cutting a release.

**Approach**: `models.yaml` + `src/ai/model_catalog.py`. Models are declared entirely in YAML, with `${ENV}` interpolation, field-level validation, an in-process cache plus `reload()`, and a fallback to the built-in default set when the file is missing. `models.py` degrades into a thin compatibility shim. `GAOCLAW_MODELS_FILE` overrides the config path.

**How to verify**:

```powershell
.\.venv\Scripts\python.exe -c 'from ai.models import get_providers, get_models
for provider in get_providers():
    for model in get_models(provider):
        print(provider, model.id, model.context_window, model.cost.input, model.cost.output)'
```

Actual output:

```
anthropic claude-sonnet-4-5 200000 3.0 15.0
anthropic glm-4.7 200000 0.6 2.2
openai-standard gpt-4o-mini 128000 0.15 0.6
my-gateway demo-gpt-4o 128000 0.15 0.6
```

A malformed config produces a **diagnosable error**, not a bare `KeyError`. The exception hierarchy has four members: `ModelCatalogError` (base), `ModelConfigError` (invalid field), `MissingEnvVarError` (unresolved interpolation), and `ModelNotFoundError` (unknown model, a `KeyError` subclass).

```
MissingEnvVarError: .../models.yaml 的字段 $.providers.demo.models.m1.base_url 引用了未定义的环境变量 ${MISSING_BASE_URL}。请先设置环境变量 MISSING_BASE_URL（例如在 .env / 启动脚本里导出），或把该字段改成字面量。
```

> Covered by 10 tests in `tests/test_model_catalog.py`.

### 2. Cost accounting and usage ledger

**Problem**: the bill arrives at the end of the month. Finding out "what did this session cost" or "which model is the expensive one" means opening each vendor's console — and **the trail breaks the moment you switch models**.

**Approach**:

- `src/ai/pricing.py` — prices in **USD per million tokens**, computed separately for `input`, `output`, `cache_read`, and `cache_write`.
- `src/ai/usage.py` — appends one JSONL line per call to `~/.gaoclaw/usage.jsonl` (thread-safe); `GAOCLAW_USAGE_FILE` overrides the path.
- `src/coding_agent/usage_report.py` — aggregates by model / day / session.

Both providers parse cache tokens. The OpenAI side specifically avoids double-billing: `prompt_tokens` already includes `cached_tokens`, so it computes `input = max(prompt_tokens - cached_tokens, 0)`.

**How to verify**:

```powershell
.\.venv\Scripts\python.exe -m coding_agent.usage_report --by model
```

Actual output (a real local ledger):

```
分组              | 调用次数 | 输入 token | 输出 token | 缓存读 | 缓存写 | 成本(USD)
------------------+----------+------------+------------+--------+--------+----------
claude-sonnet-4-5 |        4 |       5400 |        840 |      0 |      0 |  0.028800
总计              |        4 |       5400 |        840 |      0 |      0 |  0.028800
```

`--by` accepts `model` / `day` / `session`. The arithmetic checks out: `5400 / 1_000_000 × 3.0 + 840 / 1_000_000 × 15.0 = 0.0162 + 0.0126 = 0.0288`.

> Covered by 47 tests: `test_pricing` (18) + `test_usage_ledger` (15) + `test_usage_report` (14).

### 3. Structured tracing

**Problem**: one agent task fires several LLM requests and several tool runs. When it goes wrong, the logs are a flat pile of events with no hierarchy, no attribution of latency, and no cost breakdown.

**Approach**: `src/coding_agent/trace.py` **subscribes to the existing event bus** and folds flat events into an `agent → turn → (llm_call | tool_call)` span tree, where each span carries duration / tokens / cost / status. Three deliberate decisions:

- **Zero core changes** — it is only an event listener.
- **Off by default** — with `GAOCLAW_TRACE` unset, `Tracer.from_env()` returns `None`, so the overhead is zero.
- **Isolated and lossless** — collection errors never disturb the main flow; spans with out-of-order or missing `*_end` events get closed by `close_open_spans()` during `flush()` and written with status `error` (`span not closed`) rather than silently dropped.

**How to verify**: turn tracing on and run an agent, or use the offline demo (next section). Actual span tree:

```
agent  367.3ms  [ok]
├─ turn#1  225.2ms  [ok]
│  ├─ llm_call  stable-backup  48.4ms  1200in/120out  $0.001440  [ok]
│  └─ tool_call  echo  7.6ms  [ok]
└─ turn#2  118.4ms  [ok]
   └─ llm_call  stable-backup  51.1ms  1500in/260out  $0.002020  [ok]

spans=6  duration=366.8ms  llm_calls=2  tool_calls=1  tokens=3080  cost=$0.003460  errors=0
```

> Covered by 21 tests in `tests/test_trace.py`.

### 4. Multi-model routing and failover

**Problem**: when the primary model returns 429 or 5xx, the user sees an error. And "just retry" is worse — users see duplicated output and tools run twice.

**Approach**: `src/ai/router.py`, driven by the `routing:` section of `models.yaml` declaring `primary` plus `fallbacks`.

| Error type | Fails over? |
|-----------|-------------|
| 401 / 403 auth failure | ✅ |
| 429 rate limit | ✅ |
| Upstream 5xx | ✅ |
| Timeout / connection failure | ✅ |
| 400-class parameter errors | ❌ (a different model won't help) |

Three hard rules:

1. **Once anything has been delivered downstream — including the `start` event — never retry.**
2. Backoff grows exponentially with jitter, and **waits inside an internal task** so it never blocks the event loop (`stream()` returns its event stream synchronously; blocking it would stall the caller).
3. After a failover, cost is computed using the **fallback model's** unit price.

One implementation detail matters: failover hooks into **both `stream()` and `stream_simple()`**. The latter is the default entry point for `agent_core.agent_loop`, so the coding agent's main loop genuinely gets failover — not just direct API calls. **With no `routing:` section configured, behavior is identical to before this change.**

**How to verify**:

```powershell
.\.venv\Scripts\python.exe -m pytest tests\test_router.py -q
```

Actual output:

```
41 passed in 0.66s
```

That includes an end-to-end acceptance test: it drives the **real `agent_core.agent_loop`**, has the primary return 401, lets the fallback complete two turns (a tool call plus a final answer), and asserts the cost was computed at the fallback's unit price.

### Engineering quality

- **244 tests, all green, zero warnings** (`pytest -q` emits no warning summary line).
- **GitHub Actions matrix** across Python 3.10 / 3.11 / 3.12, running `pytest tests -q` on every push to `main` and every PR.
- This pass fixed **5 previously failing tests** (by fixing the implementation, not by loosening assertions) and **1 real bug**: in `src/im/service.py`, when the streaming card's placeholder send failed, the reply was neither patched into the card nor sent as a separate message — the user received nothing at all. It now falls back to a normal send.
- Also fixed: double-billing of cached tokens in the OpenAI-compatible provider, and mojibake from report CLIs on Chinese Windows (stdout is now forced to UTF-8).

## Quick start

```powershell
# 1) Create a virtualenv (Python >= 3.10)
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -U pip

# 2) Install in development mode (pulls in pytest and other dev deps)
.\.venv\Scripts\python.exe -m pip install -e ".[dev]"

# 3) Set an API key (only needed to actually run an agent against a live model)
$env:ANTHROPIC_API_KEY = "sk-ant-your-key"
```

The three commands below **need no API key and make no network calls**. Each demonstrates one capability:

```powershell
# 1. Full test suite — verifies engineering quality
.\.venv\Scripts\python.exe -m pytest tests -q

# 2. One-shot demo — verifies failover + trace tree + cost report (real pipeline, offline fake provider)
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\demo.ps1

# 3. Cost report — verifies the usage ledger
.\.venv\Scripts\python.exe -m coding_agent.usage_report --by model
```

Actual results from all three:

```
# 1.
244 passed in 9.53s

# 3.
分组              | 调用次数 | 输入 token | 输出 token | 缓存读 | 缓存写 | 成本(USD)
------------------+----------+------------+------------+--------+--------+----------
claude-sonnet-4-5 |        4 |       5400 |        840 |      0 |      0 |  0.028800
总计              |        4 |       5400 |        840 |      0 |      0 |  0.028800
```

(Command 2's output is long; see the next section.)

To actually run an agent against a live model:

```powershell
.\.venv\Scripts\gaoclaw.exe --provider anthropic --model-id claude-sonnet-4-5 --mode interactive
```

On Windows you can also launch via `.\dev.ps1 -Mode cli` / `.\dev.ps1 -Mode im` — it reads `.env.ps1` and translates `GAOCLAW_PROVIDER` / `GAOCLAW_MODEL_ID` / `FEISHU_*` into CLI arguments.

### Running the HTTP API (optional)

```powershell
# 1) Install the API extra (FastAPI + uvicorn; core dependencies unchanged)
.\.venv\Scripts\python.exe -m pip install -e ".[api]"

# 2) Set an access key (without one the server refuses to start rather than running unauthenticated)
$env:GAOCLAW_API_KEY = "your-api-key"

# 3) Start it (examples use 127.0.0.1:8000)
.\.venv\Scripts\gaoclaw-api.exe

# 4) Liveness check (the only endpoint that skips auth)
curl.exe http://127.0.0.1:8000/healthz
```

```json
{"status":"ok","version":"0.4.0.dev0","read_only":true,"provider":"anthropic","model_id":"claude-sonnet-4-5"}
```

## HTTP API

`src/api/` wraps the coding agent in an HTTP service with **9 endpoints**: liveness, model catalog, non-streaming chat, SSE streaming chat, and sessions (list / detail / tree / fork) plus usage aggregation.

- Every endpoint except `/healthz` requires `Authorization: Bearer $GAOCLAW_API_KEY`.
- **Read-only mode is on by default and enforced server-side**: nothing in a request body can override `GAOCLAW_READ_ONLY`.
- Sessions are trees, so `/tree` + `/fork` let you branch off any point in the history.
- FastAPI ships `/docs` (Swagger UI) and `/openapi.json`, so the reference is generated, not hand-written.

```bash
curl -s http://127.0.0.1:8000/v1/chat \
  -H "Authorization: Bearer your-api-key" \
  -H "Content-Type: application/json" \
  -d '{"prompt": "Describe what this repository does in one sentence."}'
```

```json
{
  "session_id": "session_9f3a1c07b2d4",
  "text": "GaoClaw is an asynchronous AI coding-agent framework built from scratch in Python.",
  "stop_reason": "stop",
  "usage": {"input": 1200, "output": 120, "cache_read": 0, "cache_write": 0, "total_tokens": 1320},
  "cost": 0.0054
}
```

The full reference — auth, read-only mode, per-endpoint fields, the SSE event table with a ready-to-paste httpx client, error codes, known limitations — is in [`docs/API.md`](docs/API.md) (Chinese).

> It is a **single-instance** service: the session pool lives in process memory and the ledger covers only what this process wrote. Don't treat it as a distributed system.

## Deployment

The repo ships a `Dockerfile` and `docker-compose.yml`; it also runs fine on a single Alibaba Cloud lightweight server.

- The image installs only the `[api]` extra and starts `gaoclaw-api`.
- Secrets go through environment variables (`GAOCLAW_API_KEY` / `ANTHROPIC_API_KEY`) — never baked into the image.
- Before exposing it publicly, decide whether to disable `/docs` and `/openapi.json`, and put a reverse proxy with rate limiting in front.

```bash
docker compose up -d
curl http://127.0.0.1:8000/healthz
```

Step-by-step instructions (server sizing, security groups, systemd, reverse proxy, logs and upgrades) are in [`docs/DEPLOY.md`](docs/DEPLOY.md) (Chinese).

## Observability demo

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\demo.ps1
```

The script does five things: run the full test suite → prepare an offline environment → drive one real agent loop through a failover → print the trace tree → print the cost report → replay the same artifacts through the CLIs.

**The key detail: only the bottom-most provider is swapped for a locally scripted implementation (`fake-api`).** Routing, backoff, cost accounting, the ledger, and tracing are all the real code in this repo, driving the real pipeline `AgentSession → agent_core.agent_loop → ai.stream.stream_simple → ai.router`.

Actual output (excerpt):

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

Two numbers are worth checking. The primary model never appears in the final result. And `2700 / 1e6 × 1.0 + 380 / 1e6 × 2.0 = 0.0027 + 0.00076 = 0.00346` — **priced at the fallback's rates**.

The artifacts stay in a temp directory and can be reopened on their own:

```powershell
.\.venv\Scripts\python.exe -m coding_agent.trace_report --file "$env:TEMP\gaoclaw-demo\trace.jsonl"
.\.venv\Scripts\python.exe -m coding_agent.usage_report --by session --file "$env:TEMP\gaoclaw-demo\usage.jsonl"
```

To enable tracing in real use: `$env:GAOCLAW_TRACE = "1"`, or pass `--trace` to the CLI (that run only).

## Configuration

### `models.yaml` fields

Shape: `providers.<provider>.models.<model_id>`.

| Field | Required | Description |
|-------|----------|-------------|
| `id` | yes | Model ID, sent upstream as the request body's `model` field |
| `name` | yes | Display name |
| `api` | yes | Protocol implementation: `anthropic-messages` \| `openai-standard` |
| `base_url` | yes | Upstream endpoint (official service / relay / self-hosted gateway) |
| `reasoning` | yes | Whether the model supports reasoning (`true` / `false`) |
| `input` | yes | Input modalities: `text`, `image` |
| `context_window` | yes | Context window in tokens |
| `max_tokens` | yes | Per-response output cap in tokens |
| `cost` | no | `{input, output, cache_read, cache_write}`, **unit: USD per million tokens** |
| `headers` | no | Extra request headers; values support `${ENV_NAME}` |
| `compat` | no | Reserved compatibility flag dict, passed through to the provider verbatim |

> ⚠️ **The `cost` unit is the easiest place to be off by a factor of a million.** Prices are **USD per million tokens**; actual cost is `tokens / 1_000_000 × price`. So `input: 3.0` means $3 per million input tokens.

### The `routing:` section (failover)

```yaml
routing:
  default_policy: coding
  policies:
    coding:
      primary: anthropic/claude-sonnet-4-5
      fallbacks:
        - anthropic/glm-4.7
        - openai-standard/gpt-4o-mini
      max_attempts: 3      # total attempt budget, primary included
      base_delay_ms: 800   # backoff start, grows exponentially
      max_delay_ms: 8000   # backoff ceiling
      jitter: true         # jitter, so multiple instances don't retry in lockstep
```

References use the form `provider/model_id` and must resolve against the `providers` section above. Three ways to turn routing off: delete the entire `routing:` section, set `routing.disabled: true`, or set `disabled: true` on a single policy. **When unconfigured, behavior is identical to before this change.**

### `${ENV}` interpolation

Any string value supports `${ENV_NAME}`, substituted at load time. Keep secrets in environment variables rather than in plain YAML:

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

An undefined variable fails at load time rather than silently degrading to an empty string (see the error example in [Highlight 1](#1-config-driven-model-catalog)).

### Environment variables

Read directly by the code:

| Variable | Default | Purpose |
|----------|---------|---------|
| `GAOCLAW_MODELS_FILE` | repo-root `models.yaml` | Override the model catalog path |
| `GAOCLAW_USAGE_FILE` | `~/.gaoclaw/usage.jsonl` | Override the usage ledger path |
| `GAOCLAW_TRACE` | off | Tracing is on when set to `1` / `true` / `yes` / `on` |
| `GAOCLAW_TRACE_FILE` | `~/.gaoclaw/trace.jsonl` | Override the trace output path |
| `ANTHROPIC_API_KEY` | — | Anthropic-protocol auth |
| `OPENAI_API_KEY` | — | OpenAI-compatible auth |

Read by `dev.ps1` and translated into CLI arguments (**not** read by `src/`): `GAOCLAW_PROVIDER`, `GAOCLAW_MODEL_ID`, `FEISHU_APP_ID`, `FEISHU_APP_SECRET`, `FEISHU_VERIFY_TOKEN`.

The HTTP API layer additionally reads `GAOCLAW_API_KEY`, `GAOCLAW_READ_ONLY`, `GAOCLAW_WORKSPACE`, and `GAOCLAW_MAX_SESSIONS`; see the environment variable section of [`docs/API.md`](docs/API.md#10-环境变量) (Chinese).

## Who it's for / what you can learn

**Audience**: **learners** who want to understand how an LLM agent is actually assembled, and **interviewers** who will probe implementation details. You don't need to be an async expert, but you should be able to read Python.

Indexed by topic — every row maps to real code and tests in the repo:

| Topic | Where | What you can learn |
|-------|-------|-------------------|
| **Async programming** | `src/ai/stream.py`, `event_stream.py`, `router.py` | Wrapping `asyncio` event streams; why backoff belongs in an internal task rather than `await`-ing in the caller |
| **SSE stream parsing** | `src/ai/providers/` | How two protocols differ on the wire (Anthropic `content_block_delta` vs OpenAI `choices[].delta`) and how to unify them into one event model |
| **Design patterns** | `api_registry.py`, `model_catalog.py`, `router.py` | Registry + strategy + decorator-style wrapping; where configuration should replace hardcoding |
| **Agent loop** | `src/agent_core/agent_loop.py` | The tool-calling loop, `stop_reason`-driven control flow, serial vs parallel tool execution, context overflow handling |
| **Observability** | `src/coding_agent/trace.py`, `usage.py` | Zero-invasive instrumentation via an event bus; folding a span tree out of flat events; why a missing `*_end` should be marked `error`, not discarded |
| **Failover design** | `src/ai/router.py` | Error classification (which are retryable, which aren't), exponential backoff with jitter, and the **idempotency boundary** (never retry delivered content) |
| **Plugin mechanisms** | `src/coding_agent/extensions/`, `mcp/` | Trade-offs between three plugin shapes: extensions, Skills, and MCP |
| **Session persistence** | `session_store.py` | Append-only JSONL, session forking, compaction summaries |

Layer-by-layer Chinese teaching notes live in [`docs/00_文件总览.md`](docs/00_文件总览.md); the deeper design rationale is in [`docs/DESIGN.md`](docs/DESIGN.md).

## Project layout

Key files only (full listing in [`docs/00_文件总览.md`](docs/00_文件总览.md)):

```
GaoClaw/
├── models.yaml                  # Model catalog + routing section (change models here)
├── pyproject.toml               # Deps, console entry points, pytest config ([api] optional extra)
├── Dockerfile                   # API service image (installs the [api] extra only)
├── docker-compose.yml           # One-command local / single-host service
├── .github/workflows/ci.yml     # Three-version test matrix
├── dev.ps1 / dev.sh             # Local launchers (cli / im modes)
├── scripts/
│   ├── demo.ps1                 # One-shot demo (offline, no key needed)
│   └── demo.py                  # Demo body: fake provider + real pipeline
├── src/
│   ├── ai/                      # Layer 1: unified LLM interface
│   │   ├── types.py             #   Core message / model / tool types
│   │   ├── model_catalog.py     #   models.yaml load, validate, cache, reload
│   │   ├── pricing.py           #   Cost accounting (USD per million tokens)
│   │   ├── usage.py             #   Usage ledger (append-only JSONL)
│   │   ├── router.py            #   Multi-model routing and failover
│   │   ├── stream.py            #   stream / stream_simple unified entry
│   │   ├── overflow.py          #   Rough token overflow estimate
│   │   └── providers/           #   anthropic.py / openai_compatible.py
│   ├── agent_core/              # Layer 2: orchestration core
│   │   ├── agent.py             #   Agent lifecycle + event subscription
│   │   ├── agent_loop.py        #   Main loop
│   │   └── types.py             #   Tool protocol, event types, config
│   ├── coding_agent/            # Layer 3: coding agent application
│   │   ├── factory.py           #   Session factory
│   │   ├── agent_session.py     #   Compaction / retry / usage accounting
│   │   ├── builtin_tools.py     #   read / write / edit / bash / grep
│   │   ├── session_store.py     #   JSONL persistence and forking
│   │   ├── trace.py             #   Span tree collection
│   │   ├── trace_report.py      #   gaoclaw-trace
│   │   ├── usage_report.py      #   gaoclaw-usage
│   │   ├── console.py           #   UTF-8 stdout for report CLIs
│   │   ├── cli.py / runner.py   #   Command line and run modes
│   │   ├── extensions/          #   Extensions and Skills
│   │   └── mcp/                 #   MCP tool proxy
│   ├── im/                      # Layer 4: Feishu bridge
│   │   ├── service.py           #   IMService core
│   │   ├── feishu.py            #   Webhook adapter
│   │   ├── feishu_longconn.py   #   Long connection
│   │   ├── session_router.py    #   Channel → session routing
│   │   └── memory.py            #   Long-term memory
│   └── api/                     # Optional layer: HTTP API service ([api] extra, not part of the four core layers)
├── tests/                       # 244 tests
├── examples/                    # Example scripts, simple to advanced
└── docs/                        # Layer-by-layer teaching docs + DESIGN.md + API.md / DEPLOY.md
```

Four console entry points (available after `pip install -e`; installing the `[api]` extra adds a fifth, `gaoclaw-api.exe`):

```powershell
Get-ChildItem .venv\Scripts\gaoclaw* | Select-Object -ExpandProperty Name
```

```
gaoclaw-im.exe
gaoclaw-trace.exe
gaoclaw-usage.exe
gaoclaw.exe
```

Runtime dependencies are just **`httpx` + `pyyaml`**; the Feishu SDK `lark-oapi` is an optional extra (`pip install -e ".[feishu]"`), and the API layer's FastAPI + uvicorn is an optional extra too (`pip install -e ".[api]"`) — skip it and the four core layers are unaffected.

## Known limitations

Listed honestly, so you don't discover them the hard way. **This is not a production framework — it's an engineering project for learning and demonstration.**

| Limitation | Detail |
|-----------|--------|
| **`bash` is not a sandbox** | A regex blocklist (`_is_dangerous_bash_command` + `bash_block_patterns`) stops strings like `rm -rf /`, but **not** equivalent damage inside a script, `python -c "..."`, or encoding tricks. `allow_dangerous=true` bypasses it entirely. |
| **No multi-tenancy** | No tenant isolation; the ledger is account-level. |
| **No distributed tracing** | Tracing is single-process JSONL, not OpenTelemetry; spans don't cross service boundaries. |
| **Cost is underestimated** | Side-channel calls (compaction summaries via `_llm_summary → complete_simple`) produce no agent events, so they enter **neither trace nor ledger**. `pricing.estimate_cost` can compute that cost, but no caller writes it. |
| **No failover after first byte** | Once content is delivered downstream, there is no retry — that's the price of never duplicating output. If the upstream times out after the first byte, the user sees a partial response plus an error rather than a seamless switch. |
| **No cross-call circuit breaker** | `max_attempts` is a budget for **one call only**. While an upstream stays down, every new request still hits the primary first and pays the timeout / rate-limit latency each time. |
| **Feishu bridge unverified offline** | Requires real Feishu app credentials; no offline end-to-end test. |
| **No ledger rotation** | `usage.jsonl` and `trace.jsonl` are unbounded appends; they grow forever in long-running use. |
| **The HTTP API is single-instance** | The session pool lives in process memory and the ledger covers only this process's writes; after a restart, sessions come back from disk by `session_id`, while anything not yet persisted in memory does not. See [`docs/API.md`](docs/API.md) (Chinese). |

Open items are prioritized in [ROADMAP.md](ROADMAP.md); the full design rationale (what was chosen and what was rejected) is in [`docs/DESIGN.md`](docs/DESIGN.md).

## Roadmap · Contributing · License

### Roadmap

[ROADMAP.md](ROADMAP.md) lists pending work by priority and difficulty (easy / medium / hard), with completed items checked off. **It is not a commitment**: priorities shift with issues and real-world feedback, and it gets updated before code moves.

The current P0 is **ledger accuracy** — making the already-claimed capabilities correct: accounting for side-channel calls, and leaving a trace when an attempt fails.

### Contributing

PRs and issues are welcome. Read [CONTRIBUTING.md](CONTRIBUTING.md) before you start; the code of conduct is [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md); report security issues privately per [SECURITY.md](SECURITY.md) rather than opening a public issue.

The bar is explicit: **`pytest tests -q` must report 244 passed with zero warnings**, and CI verifies it on Python 3.10 / 3.11 / 3.12.

### License and credits

This project is licensed under the [Apache License 2.0](LICENSE).

**Important boundary**: the upstream project XingClaw v0.2.0 **ships no license file whatsoever** (no `LICENSE`, no `COPYING`, no `NOTICE`). Absent a license grant, copyright in its original code remains with its original author ("all rights reserved").

Consequently, **Apache-2.0 covers only the code GaoClaw added or modified**. It does not cover unmodified XingClaw code, and must not be read as granting any rights over that code. See [NOTICE](NOTICE) for the full statement.

## Provenance

**The four-layer skeleton was adapted from XingClaw v0.2.0 — a public Chinese-language teaching project** that walks through building an AI coding assistant in Python, layer by layer.

Taken from upstream: the four-layer directory layout (`src/ai/`, `src/agent_core/`, `src/coding_agent/`, `src/im/`), the unified LLM interface, the agent main loop, the tool protocol, the event bus, the built-in tools, session persistence, the extension / Skill / MCP mechanisms, the Feishu bridge, and the teaching documents in `docs/01` through `docs/04`.

Added or modified by GaoClaw (itemized in [NOTICE](NOTICE)):

| Module | Content |
|--------|---------|
| `models.yaml` + `src/ai/model_catalog.py` | Config-driven model catalog |
| `src/ai/pricing.py` | Cost accounting |
| `src/ai/usage.py` | Usage ledger |
| `src/ai/router.py` | Multi-model routing and failover |
| `src/coding_agent/trace.py` + `trace_report.py` | Structured tracing |
| `src/coding_agent/usage_report.py` | Cost report CLI |

Plus brand consolidation (runtime directory `.xingclaw` → `.gaoclaw`), the four console entry points, UTF-8 output for report CLIs, the CI matrix, and the 5 test fixes and 1 real bug fix described above.

Being clear about provenance isn't a weakness — the question that actually gets asked is "**which parts did you think of**". So every capability above is tagged with its file and its tests, and you're welcome to check.
