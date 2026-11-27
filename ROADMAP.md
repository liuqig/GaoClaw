# 路线图

GaoClaw 目前是 **Beta**（`0.4.0.dev0`），仍在开发中，作者会持续更新。这份路线图不是承诺书：优先级会随 Issue 和实际使用反馈调整，动代码之前先改这里。

- 已发布版本与逐条变更：见 [CHANGELOG.md](CHANGELOG.md)
- 想影响这个列表：开一个 [Issue](https://github.com/liuqig/GaoClaw/issues)（Bug 用 bug_report 模板，需求用 feature_request 模板），写清「你现在的做法为什么不行」
- 想直接动手：先读 [CONTRIBUTING.md](CONTRIBUTING.md)

难度用「简单 / 中等 / 困难」标注，判断标准是**改动面**：简单 ≈ 单文件加测试；中等 ≈ 跨 2–3 个模块且要设计取舍；困难 ≈ 需要引入新依赖或新运行环境。

## 已完成的里程碑

- [x] **配置驱动模型目录** —— `models.yaml` + `src/ai/model_catalog.py`，增删模型不改源码，支持 `${ENV}` 插值与热加载
- [x] **成本核算与用量账本** —— `src/ai/pricing.py`、`src/ai/usage.py`、`src/coding_agent/usage_report.py`，provider 层记账，`gaoclaw-usage` 按 model/day/session 聚合
- [x] **结构化追踪** —— `src/coding_agent/trace.py`、`trace_report.py`，事件总线挂载，`turn` / `llm_call` / `tool_call` span 树
- [x] **多模型路由与故障转移** —— `src/ai/router.py`，401/429/5xx/超时/连接失败切备用模型，已交付内容绝不重试
- [x] **工程质量** —— 244 个测试全绿零告警、GitHub Actions 矩阵（Python 3.10/3.11/3.12）、离线 demo（不需要 API key）、四个控制台入口、中文 Windows 编码收尾
- [x] **HTTP API 层** —— `src/api/`（可选 extra `[api]`，入口 `gaoclaw-api`），9 个端点、Bearer 鉴权、服务端强制只读、SSE 流式、进程内会话池与 `/tree` + `/fork` 分叉，参考 [`docs/API.md`](docs/API.md)，部署见 [`docs/DEPLOY.md`](docs/DEPLOY.md)

## 下一步计划

### P0 · 成本账本的准确性（先把已宣称的能力做对）

| 事项 | 难度 | 现状 | 要做什么 | 完成标准 |
|------|------|------|----------|----------|
| 旁路调用成本记账 | 中等 | 上下文压缩摘要走 `AgentSession._llm_summary` → `complete_simple`，**不产生 Agent 事件**，因此既不进 trace 也不进账本。`pricing.estimate_cost` 算得出这笔钱，但没有任何调用方写它 | 在 `src/ai/usage.py` 暴露一个不依赖 session 事件的记账入口（显式传 session_id / model / usage），由 `_llm_summary` 这类旁路调用点自行写入，`session_id` 用 `<session>:summary` 之类后缀区分 | 一个触发过上下文压缩的会话，账本里能查到摘要调用的独立行；新增测试断言「压缩发生 → 账本多一行」 |
| 失败尝试也记账 | 简单 | 账本只在拿到 `usage` 时追加。401/429/5xx 的尝试没有 usage，直接消失；而部分上游对失败请求照样计费 | 在 `src/ai/router.py` 的失败分支写一条 `stop_reason` 为失败原因、`cost_usd` 默认 0 的记录，并在 `models.yaml` 的 `cost` 下留一个「失败请求按输入计费」的可选开关，给确认计费的上游用 | 一次 401 → fallback 的调用在账本里留下 2 行；`gaoclaw-usage` 能报出「尝试次数 / 失败次数」 |

### P1 · 稳定性与安全边界

| 事项 | 难度 | 现状 | 要做什么 | 完成标准 |
|------|------|------|----------|----------|
| 跨调用熔断 | 中等 | `routing.policies.*.max_attempts` 只是**单次调用内**的尝试预算，退避也只在调用内生效。上游持续故障时，每个新请求都会重新先撞一次主模型，每次都要付一遍超时/限流的时间成本 | `ModelRouter` 维护进程内的失败计数与冷却窗口（按 provider/model 维度），冷却期内把该模型排到尝试链末尾；冷却状态可选落盘以便重启后延续 | 连续 N 次 429 后，第 N+1 次请求的首个尝试不再是主模型；单测覆盖「冷却过期后恢复」与「不同模型互不影响」 |
| 真实沙箱 | 困难 | `bash` 工具是**正则黑名单**（`_is_dangerous_bash_command` + `bash_block_patterns`），能挡 `rm -rf /` 这类字符串，挡不住任意代码执行：脚本里等价的破坏、`python -c "..."`、编码混淆都能绕过。`allow_dangerous=true` 直接放行 | 把命令执行挪进隔离环境（容器 / Windows Job Object + 受限用户 / Firejail），默认只挂载工作区可写，网络默认关闭 | 默认配置下，一条**不在黑名单里**的破坏性命令也执行失败；新增测试覆盖隔离生效路径 |
| 账本与 trace 的轮转/清理 | 简单 | `~/.gaoclaw/usage.jsonl` 与 `trace.jsonl` 都是无界追加，长期使用会一直长 | 按大小或天数轮转（`usage.jsonl.1`），并给 `gaoclaw-usage` / `gaoclaw-trace` 加 `--since` / `--prune` | 超过阈值后自动切新文件；`--since 7d` 只聚合近 7 天 |

### P2 · 能力扩展

| 事项 | 难度 | 现状 | 要做什么 | 完成标准 |
|------|------|------|----------|----------|
| Agent 评测集 / Eval Harness | 困难 | 只有单元测试，没有「换一代模型，Agent 还能不能把活干完」的回归口径 | 一批固定任务（修 bug / 加功能 / 读代码回答），每个任务带可机判的成功条件与 token/成本预算上限，复用现有 `usage` + `trace` 口径出分 | 一条命令输出 pass@1、平均 token、平均成本、超预算任务清单 |
| 更多 provider 适配 | 简单 | 内置 `anthropic-messages` 与 `openai-standard` 两种协议 | 每个适配只需实现 `ApiProvider` 的 `stream` / `stream_simple` 并注册（见 `src/ai/providers/register_builtins.py`），按需补 Gemini / Bedrock 等 | 新 provider 在 `models.yaml` 配好后能被 `routing:` 引用，且纳入 CI 的 fake provider 测试 |
| 更多 IM 平台适配 | 中等 | 只实现了飞书（webhook + 长连接） | 抽出平台无关的 `IMAdapter` 契约（`send_card` / `update_text` / `send_text`），补钉钉 / 企业微信 / Slack | 新增平台不改 `IMService` 主流程，只加一个 adapter 与一份测试 |
| 追踪导出（OTLP） | 中等 | span 是自定义 JSONL，字段语义对齐 OTel（span / parent / attributes / 起止时间），但没有 exporter，无法与外部 APM 串联 | 加一个可选的 OTLP exporter，把现有 span 结构映射成 OTel span，`GAOCLAW_TRACE_EXPORT=otlp` 开关控制 | 打开开关后能把 span 推到本地 collector；关闭时零额外依赖 |

### P2 · HTTP API 后续（先把单实例这件事说清，再谈扩展）

| 事项 | 难度 | 现状 | 要做什么 | 完成标准 |
|------|------|------|----------|----------|
| 请求级速率限制 | 中等 | 没有任何限流：请求进多少就排队处理多少，也没有按 key / 按 IP 的配额。一次误写的循环脚本可以把进程和上游配额一起打满 | 在 `src/api/` 加一层可配置的限流（固定窗口或令牌桶），维度至少支持「全局」与「每 API key」，超限返回 `429` 并带 `Retry-After` | 压测下超过阈值的请求拿到 `429` 而不是排队；新增测试覆盖「限流窗口过期后恢复」 |
| 多用户 API Key | 中等 | 只有一个 `GAOCLAW_API_KEY`，等于只有一个身份：账本、会话池、工作区全是共享的 | 支持一组 key（key → 名称/配额），并把 key 身份带进账本与会话归属；轮换与吊销不改代码 | 两个不同 key 的请求在 `/v1/usage` 里可区分；吊销后该 key 立即 `401` |
| Prometheus metrics | 简单 | 只有 `/healthz` 一个布尔式探活，拿不到 QPS、延迟分布、错误率、在途会话数 | 暴露 `/metrics`（Prometheus 文本格式），至少给请求计数、延迟直方图、错误计数、会话池占用 | 本地 Prometheus 能抓到指标并画出请求量与 p95 延迟 |
| OpenAPI 客户端 SDK 生成 | 简单 | `/openapi.json` 已经可用，但调用方仍要自己手写客户端 | 用 `openapi-generator` 之类的工具从 `/openapi.json` 生成 Python / TypeScript 客户端，纳入 CI 并随版本发布 | 生成物能直接跑通「探活 → 列模型 → 一次 chat」三步；接口变更后 CI 能发现生成物过期 |

## 暂不支持 / 已知边界

这一节是诚实披露，不是待办清单。里面的每一条都是**当前实现的真实状态**，别按生产级系统的预期使用。

| 边界 | 具体表现 |
|------|----------|
| **不是生产级框架** | 单机、单用户、无 SLA。适合学习、内部工具、原型；不适合直接承载线上业务 |
| **`bash` 不是沙箱** | 正则黑名单，不防任意代码执行（见上表 P1「真实沙箱」）。跑不可信代码请自己套容器 |
| **无多租户隔离** | 进程级单用户：会话、账本、trace 共享同一份 `~/.gaoclaw/`。多用户必须各起进程并各给 `GAOCLAW_USAGE_FILE` / `GAOCLAW_TRACE_FILE` |
| **无分布式追踪** | span 字段语义对齐 OTel，但**没有 exporter**，只能落本地 JSONL，不能跨服务串联 trace |
| **成本统计会低估** | 旁路调用（上下文压缩摘要）目前不进账本；失败尝试不计。两条都在 P0 里，修好之前账本金额是下限而非准确值 |
| **账本无轮转** | `usage.jsonl` / `trace.jsonl` 无界追加，长期运行需自己清理 |
| **首字节后不再故障转移** | 这是「不重复输出」的取舍：一次尝试只要已向下游交付过事件就不换模型重试，因此「主模型慢到吐出半个字才挂」的场景不会转移，用户会看到半截内容后报错。详见 [docs/DESIGN.md](docs/DESIGN.md) |
| **飞书桥接离线不可验证** | 需要真实飞书应用凭据，CI 里没有端到端覆盖；离线 demo 只覆盖 CLI 路径 |
| **模型单价需要自己维护** | `models.yaml` 的 `cost` 是手写常量，上游调价不会自动同步，账本金额的准确性取决于这份表 |
| **HTTP API 是单实例** | 没有共享状态、没有分布式锁：会话池在进程内存里（受 `GAOCLAW_MAX_SESSIONS` 约束），账本只反映本进程写的那份。起多个副本就是多份互不可见的会话与用量，不是水平扩容 |
| **重启后内存会话要靠 `session_id` 从磁盘恢复** | 会话历史本身落盘（`<workspace>/.gaoclaw/sessions/<id>/`），所以重启后带上原来的 `session_id` 就能接着聊；但进程内未落盘的状态不会恢复，重启瞬间正在跑的请求会直接断开 |
