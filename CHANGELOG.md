# 更新日志

本项目所有值得记录的变更都会写在这里。

格式遵循 [Keep a Changelog 1.1.0](https://keepachangelog.com/zh-CN/1.1.0/)，版本号遵循 [语义化版本 2.0.0](https://semver.org/lang/zh-CN/)。

- 仓库：<https://github.com/liuqig/GaoClaw>
- 版本对比：<https://github.com/liuqig/GaoClaw/compare>
- 尚未发布的计划：见 [ROADMAP.md](ROADMAP.md)
- 升级前请读 [SECURITY.md](SECURITY.md) 的「已知安全边界」

## [Unreleased]

计划中的变更全部登记在 [ROADMAP.md](ROADMAP.md)，按优先级和难度排列。落地时会把条目从这里移动到对应版本段。

## [0.4.0.dev0] - 2026-11-27

### 新增

- **HTTP API 层**（`src/api/`，可选依赖 `[api]`）：把编程 Agent 包成一层 FastAPI 服务，共 **9 个端点**——`GET /healthz`（免鉴权探活）、`GET /v1/models`、`POST /v1/chat`、`POST /v1/chat/stream`、`GET /v1/sessions`、`GET /v1/sessions/{id}`、`GET /v1/sessions/{id}/tree`、`POST /v1/sessions/{id}/fork`、`GET /v1/usage`。除 `/healthz` 外全部要求 `Authorization: Bearer $GAOCLAW_API_KEY`；未配置 `GAOCLAW_API_KEY` 时服务拒绝启动，不会以无鉴权的方式跑起来。
- **服务端强制的只读模式**：`GAOCLAW_READ_ONLY` 默认 `true`，`write` / `edit` / `bash` 在工具执行前被拒绝（Agent 收到工具错误并继续对话，不是整个请求 500），请求体里传任何字段都无法覆盖它。
- **SSE 流式**：`POST /v1/chat/stream` 按 `data: {...}\n\n` 逐条转发 agent 事件（`session` / `agent_start` / `turn_start` / `message_start` / `message_update` / `message_end` / `tool_execution_start` / `tool_execution_update` / `tool_execution_end` / `turn_end` / `agent_end` / `done`），最后一条 `done` 带本次运行的 `usage` 与 `cost`。
- **进程内会话池与会话分叉**：`session_id` 可跨请求复用，不传则新建；`/v1/sessions/{id}/tree` 暴露 entry 的父子关系，`/v1/sessions/{id}/fork` 从任意 entry 分出新会话，原会话不受影响。
- **自动文档**：FastAPI 自带 `/docs`（Swagger UI）与 `/openapi.json`，接口参考不需要手写。
- **文档**：新增 [`docs/API.md`](docs/API.md)（中文 API 参考手册）与 [`docs/DEPLOY.md`](docs/DEPLOY.md)（部署到云服务器）；`README.md` / `README.en.md` 增补「HTTP API」「部署上云」两节，架构图加入可选 API 层，项目结构补 `src/api/`、`Dockerfile`、`docker-compose.yml`。
- **版本号**：`pyproject.toml` 从 `0.3.0.dev0` 升到 `0.4.0.dev0`（新增可选 extra 与一个控制台入口，不影响四层核心）。
- **测试**：244 个测试全绿、零告警（相对 `0.3.0.dev0` 的 184 个，新增 60 个，覆盖 API 基础层与对话/流式端点）。

## [0.3.0.dev0] - 2026-11-27

本次改造的主线是**可运营性**：模型表离开代码、成本在 provider 层就记进账本、每次调用折成 span 树、主模型故障时按策略切换。骨架四层（`src/ai/`、`src/agent_core/`、`src/coding_agent/`、`src/im/`）来自上游 XingClaw v0.2.0，详见文末。

### 新增

- **配置驱动模型目录**（`models.yaml` + `src/ai/model_catalog.py`）：模型 ID、协议、`base_url`、上下文窗口、单价全部写在 YAML 里，增删模型不需要改源码。任何字符串值支持 `${ENV_NAME}` 插值（未定义的环境变量在加载时报错，而不是静默变成空串）。`GAOCLAW_MODELS_FILE` 可覆盖配置文件位置，`ai.models.reload()` 支持热加载。
- **成本核算**（`src/ai/pricing.py`）：按「美元 / 每百万 token」把 token 折算成金额，`input` / `output` / `cache_read` / `cache_write` 四项分别计价。`usage.total_tokens` 显式定义为 `input + output + cache_read + cache_write`，不直接采信上游口径。
- **用量账本**（`src/ai/usage.py`、`src/coding_agent/usage_report.py`）：每次 LLM 调用追加一行 JSONL 到 `~/.gaoclaw/usage.jsonl`（全局账本，跨项目看成本），`GAOCLAW_USAGE_FILE` 可覆盖路径。读取时按字段类型校验，坏行跳过而不是整体报错。`gaoclaw-usage` 支持按 `--by model|day|session` 聚合。
- **结构化追踪**（`src/coding_agent/trace.py`、`src/coding_agent/trace_report.py`）：挂在事件总线上采集，内核零改动。`turn` / `llm_call` / `tool_call` 三类 span 组成父子树，带耗时、token、成本、工具参数与结果摘要。默认关闭，`GAOCLAW_TRACE=1` 开启，`GAOCLAW_TRACE_FILE` 指定落盘位置（默认 `~/.gaoclaw/trace.jsonl`）。`gaoclaw-trace` 把 JSONL 折叠成树。
- **多模型路由与故障转移**（`src/ai/router.py`）：`models.yaml` 的 `routing:` 段声明 `primary` + `fallbacks` 与 `max_attempts`。401/403 鉴权失败、429 限流、上游 5xx、超时、连接失败时按顺序换模型重试；400 这类参数错误不重试（换模型也没用）。**一次尝试只要已经向下游交付过任何事件就不再重试**，避免用户看到重复文本或工具被重复执行。退避为指数增长 + 抖动，在内部 task 里等待，不阻塞调用方。
- **四个控制台入口**：`gaoclaw`（CLI）、`gaoclaw-im`（IM 服务）、`gaoclaw-usage`（成本报表）、`gaoclaw-trace`（追踪报表）。
- **CI 矩阵**（`.github/workflows/ci.yml`，工作流 `CI`，job `test`）：Python 3.10 / 3.11 / 3.12 三版本各跑一遍 `pytest tests -q`，`fail-fast: false`，一个版本挂不掩盖其他版本。
- **离线演示脚本**（`scripts/demo.ps1` / `scripts/demo.py`）：不联网、不消耗 API、不需要任何 API key。跑的是真实生产路径（`AgentSession` → `agent_core.agent_loop` → `ai.stream.stream_simple` → `ai.router`），只把最底层的 provider 换成按脚本返回的 `fake-api`，因此路由、退避、成本核算、账本、trace 全部是真代码。演示三件事：主模型 401 自动切备用模型、trace span 树、按模型维度的成本报表。
- **开发脚本**：`dev.ps1`（Windows）/ `dev.sh`（macOS/Linux），统一 `cli` / `im` 两种模式的本地启动。
- **测试**：184 个测试全绿、零告警。

### 变更

- **运行时目录 `.xingclaw` → `.gaoclaw`**：工作区资源（`settings.json` / `prompt.md` / `tools.json` / `skills/` / `extensions/`）、会话存储、IM 事件目录、全局账本与 trace 全部收敛到新名字。旧目录**只做一次性告警**提示改名，不再被读取——不做静默兼容，避免两套目录同时存在时读到过期配置。
- **工作区状态目录名收敛为单一常量**：`src/coding_agent/resources.py` 的 `RESOURCE_DIR_NAME` 是唯一来源，IM 事件目录与会话存储不再各写一份字面量。
- **报告类 CLI 强制 UTF-8 stdout/stderr**：`src/coding_agent/console.py` 统一提供 `ensure_utf8_stdout` / `ensure_utf8_stderr` / `ensure_utf8_stdio`，不支持 `reconfigure` 的流（如测试里的 `io.StringIO`）静默跳过。
- **文档重写**：`README.md` 改为面向外部读者的结构（问题、来源、架构、特性、快速开始、配置、可观测性、已知边界），新增 `README.en.md`、`docs/DESIGN.md`（设计取舍深版）；教学文档同步品牌与现状。
- **打包与入口**：`pyproject.toml` 声明四个 `[project.scripts]` 入口；运行时依赖保持 `httpx` + `pyyaml` 两个，飞书 SDK `lark-oapi` 作为可选 extra。

### 修复

- **5 个原本失败的测试**：基线从「部分失败」收敛为 184 passed 全绿、零告警。修复方式是改实现而不是放宽断言。
- **`src/im/service.py` 流式卡片占位失败时静默丢回复**：流式模式下先发「思考中...」占位卡片再持续 PATCH 更新；占位发送失败时原实现仍然走「更新占位」的分支，最终回复既没更新到卡片、也没另发消息，用户什么都收不到。现在由 `_prompt_with_streaming` 返回 `(最终文本, 是否已投递)`，未投递时主流程回落到 `_send_reply` 正常发出。
- **OpenAI 兼容 provider 缓存 token 双重计费**：OpenAI 的 `prompt_tokens` 本身已经包含 `prompt_tokens_details.cached_tokens`，原实现把两者都算进 `input`，命中缓存的部分被计了两次费。现在 `input = max(prompt_tokens - cached_tokens, 0)`（Anthropic 的 `input_tokens` 不含缓存，不受影响）。
- **中文 Windows 下报告输出乱码**：控制台默认按 cp936 解码，UTF-8 输出必然乱码。报告类 CLI 入口统一把 stdout/stderr 切到 UTF-8，`scripts/demo.ps1` 另存为 UTF-8 with BOM 以便 PowerShell 5.1 正确解析其中的中文。

## [0.2.0]

上游 **XingClaw v0.2.0** 的基线版本：四层骨架、内置工具、会话持久化与分叉、飞书桥接，以及逐层讲解的中文教学文档。GaoClaw 的 [Apache-2.0](LICENSE) 只覆盖本项目新增和修改的代码，来源与许可证边界见 [README.md](README.md) 的「来源说明」与 [NOTICE](NOTICE)。

[Unreleased]: https://github.com/liuqig/GaoClaw/compare/v0.4.0.dev0...HEAD
[0.4.0.dev0]: https://github.com/liuqig/GaoClaw/releases/tag/v0.4.0.dev0
[0.3.0.dev0]: https://github.com/liuqig/GaoClaw/releases/tag/v0.3.0.dev0
