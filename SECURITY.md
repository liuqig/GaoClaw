# 安全策略

## 支持版本

只有当前开发分支上的最新版本在支持范围内。GaoClaw 处于 Beta（`0.3.0.dev0`），会持续更新；旧版本的问题不单独修，请先升级再复现。

| 版本 | 是否支持 |
|------|----------|
| `0.3.x`（当前 `0.3.0.dev0`） | ✅ |
| `0.2.x` 及更早 | ❌ |

## 报告漏洞

**请不要开公开 Issue。** 公开披露会让所有部署实例在被修复前暴露。

通过 GitHub Security Advisories 私下报告：

<https://github.com/liuqig/GaoClaw/security/advisories/new>

报告里请尽量包含：

- 受影响的版本或提交号、操作系统与 Python 版本
- 复现步骤（最小可复现片段最好）
- 影响评估：能读到什么、能写到什么、是否需要本地用户交互
- 如果已有修复思路，一并写上

**响应时限：7 天内首次回复。** 修复时间取决于严重程度和复现难度；确认后我会在 advisory 里同步进展，并在修复版本发布时给出致谢（如果你希望署名）。

## 已知安全边界

以下都是**当前实现的真实状态**，不是「以后会修所以先别提」。部署前请按这些边界评估自己的使用场景。

### `bash` 工具不是沙箱

`bash` 工具靠**正则黑名单**（`src/coding_agent/builtin_tools.py` 的 `_is_dangerous_bash_command` 与 `bash_block_patterns`）拦截高风险命令，只能挡住字符串层面的明显破坏（`rm -rf /`、`dd` 写盘之类）。

- 它**不能防御任意代码执行**：脚本里等价的破坏、`python -c "..."`、编码/变量拼接混淆、调用外部程序都能绕过
- `allow_dangerous=true` 参数会直接跳过危险命令检查
- 因此：**不要在含敏感凭据的机器上让 Agent 跑不可信输入**；需要强隔离请自己套容器/虚拟机，并把工作目录限制在可丢弃的副本里

### API Key 走环境变量，不要写进 `models.yaml`

`models.yaml` 支持 `${ENV_NAME}` 插值，就是为了让你把密钥放在环境变量里（未定义的环境变量会在加载时报错，而不是静默变成空串）。把密钥明文写进 `models.yaml` 或 `headers` 里，一旦提交就等同于公开泄露。

- 密钥只从环境变量读取（如 `ANTHROPIC_API_KEY`、`OPENAI_API_KEY`、`FEISHU_APP_SECRET`）
- `.env` / `.env.ps1` 已被 `.gitignore` 覆盖，但仍要确认 `git status` 干净再提交
- 密钥泄露后立即到上游控制台吊销并轮换，不要只从代码里删掉

### 本地落盘内容包含对话正文

默认路径下会写入这些文件，其中包含你的对话内容、工具参数与执行结果：

| 路径 | 内容 |
|------|------|
| `~/.gaoclaw/usage.jsonl` | 每次 LLM 调用的用量与成本（含 session id、模型名） |
| `~/.gaoclaw/trace.jsonl` | 开启 `GAOCLAW_TRACE=1` 后的完整 span 树，含工具参数与结果摘要 |
| `<workspace>/.gaoclaw/sessions/` | 会话上下文与事件流 |
| `<workspace>/.gaoclaw/im/` | IM 桥接的事件与记忆 |

- 这些目录**不要提交到仓库**，也不要放进共享盘/同步盘
- 旧版本目录名为 `.xingclaw`，升级后不再被读取，但**里面的旧文件还在**，需要你自己清理
- 共享机器上请把 `GAOCLAW_USAGE_FILE` / `GAOCLAW_TRACE_FILE` 指到自己的目录

### 无多租户隔离

GaoClaw 是**进程级单用户**设计：会话、账本、trace 共享同一份 `~/.gaoclaw/`，没有用户身份、权限边界或配额。

- 不要用一个进程同时服务多个互不信任的用户
- 多用户场景必须每个用户各起一个进程，并各自指定工作区与 `GAOCLAW_USAGE_FILE` / `GAOCLAW_TRACE_FILE`
- 账本是追加写 JSONL + 线程锁，没有防篡改能力，不能作为计费凭证

### 飞书桥接的鉴权是可选的

webhook 模式只在**配置了** `FEISHU_VERIFY_TOKEN` 时才比对请求里的 token；不配置就不校验。生产部署请务必配置，并确保回调地址只对飞书开放。

### 依赖面

运行时依赖只有 `httpx` 和 `pyyaml`，飞书 SDK `lark-oapi` 是可选 extra。依赖越少攻击面越小，这也是本项目不引入新运行时依赖的原因之一（见 [CONTRIBUTING.md](CONTRIBUTING.md)）。

## 不在范围内

- 上游模型/网关自身的漏洞（请报告给对应厂商）
- 你自己在 `settings.json` 里放宽的限制（如关掉 `block_dangerous_bash`、开启 `allow_dangerous`）导致的后果
- 需要攻击者已具备本机代码执行权限才能触发的场景

---

项目来源与许可证边界见 [README.md](README.md) 的「来源说明」与 [NOTICE](NOTICE)。
