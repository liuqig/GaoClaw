# 贡献指南

感谢你愿意花时间。GaoClaw 是个人改造的开源项目，仍在开发中，Bug 报告、文档纠错、新 provider 适配、新的测试都欢迎。

**Issue 优先于 PR。** 提 PR 之前请先开 Issue 说清「要解决什么问题」，等一个「可以做」的回复再动手——不是为了走流程，而是为了避免你花两天做完一个方向不对的改动。小型修复（错别字、注释、明显的单行 Bug）可以直接提 PR。

- 发现安全问题：**不要开公开 Issue**，按 [SECURITY.md](SECURITY.md) 私下报告
- 提需求前先看 [ROADMAP.md](ROADMAP.md)，可能已经在计划里了
- 行为准则见 [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md)

## 开发环境

需要 **Python 3.10+**。运行时依赖只有 `httpx` 和 `pyyaml`；`lark-oapi`（飞书）是可选 extra。

```bash
git clone https://github.com/liuqig/GaoClaw.git
cd GaoClaw
python -m venv .venv
```

Windows（PowerShell）：

```powershell
.\.venv\Scripts\Activate.ps1
pip install -e ".[dev]"
```

macOS / Linux：

```bash
source .venv/bin/activate
pip install -e ".[dev]"
```

## 跑测试与演示

```bash
# 全量测试：应当是 184 passed、零告警
pytest tests -q

# 只跑某个模块
pytest tests/test_router.py -q

# 离线演示：不联网、不需要 API key，跑真实的 AgentSession -> agent_loop -> router 路径
# Windows
.\scripts\demo.ps1
# macOS / Linux
python scripts/demo.py
```

测试不会污染你的 `~/.gaoclaw/`：涉及账本和 trace 的用例都用 `GAOCLAW_USAGE_FILE` / `GAOCLAW_TRACE_FILE` 指向临时目录。

本地联调脚本：`dev.ps1`（Windows）/ `dev.sh`（macOS/Linux），支持 `cli` 与 `im` 两种模式，会自动从 `.env.ps1` / `.env` 加载环境变量。

## 代码风格

沿用现有代码的约定，不引入新的格式化工具链：

- 每个模块首行 `from __future__ import annotations`
- **docstring 用中文**，写「为什么这样做」而不是复述代码；复杂取舍在 docstring 里点明，别散落在注释里
- 公开函数带类型标注；`Optional[X]` 与 `X | None` 两种写法在仓库里都存在，**改哪个文件就跟哪个文件的风格**
- **不写冗余注释**：`# 遍历列表` 这种删掉；只注释「不看注释会误解」的地方
- 日志用 `logging.getLogger("gaoclaw.<模块>")`，不要在库代码里 `print`
- 新增依赖前先想清楚：运行时依赖目前只有两个，能不引入就不引入

## 测试要求

- **PR 必须带测试**，且 `pytest tests -q` 全绿。没有测试的行为改动不会被合并
- 不许用 `@pytest.mark.skip` / `xfail` / `pytest.skip()` 让失败的测试「变绿」
- 不许为了让测试通过而删断言、放宽断言、或改断言去迁就错误实现——**改实现**
- 修 Bug 的 PR 请先写一个能复现该 Bug 的失败测试，再改代码
- 新增能力请覆盖失败路径（异常、超时、鉴权失败），不只是 happy path
- 涉及文件系统或环境变量的测试，一律指向临时目录，不要写真实 `~/.gaoclaw/`

## 提交信息

使用 [Conventional Commits](https://www.conventionalcommits.org/zh-hans/v1.0.0/)：`<type>(<scope>): <说明>`。

| type | 用途 |
|------|------|
| `feat` | 新功能 |
| `fix` | 修 Bug |
| `docs` | 只改文档 |
| `test` | 只改测试 |
| `refactor` | 不改行为的重构 |
| `chore` | 构建、依赖、配置、杂务 |

示例：

```
feat(router): failover on both stream entries; polish config and packaging
fix(console): cover stderr with the UTF-8 reconfigure; sync doc numbers
docs: rewrite README, add DESIGN, add offline demo script
```

说明部分用中文或英文都可以，同一段保持一种语言。一次提交只做一件事；「顺手改了个无关文件」会让 review 变慢。

## 分支策略

- 从 `main` 开分支：`feat/xxx`、`fix/xxx`、`docs/xxx`
- PR 一律回 `main`
- 保持提交历史可读，合并前可以 rebase 整理；不要提交 `__pycache__/`、`.venv/`、`.env`、`.gaoclaw/`（`.gitignore` 已覆盖）

## PR 检查清单

提交 PR 前自查，模板里会再问一遍：

- [ ] `pytest tests -q` 全绿，且**没有新增告警**
- [ ] 新行为带了测试；修 Bug 的带了复现测试
- [ ] 没有新增 `skip` / `xfail`，没有删除或放宽既有断言
- [ ] 没有引入新的运行时依赖（如果必须引入，在 PR 描述里说明理由与替代方案）
- [ ] 改到 CLI 行为/配置字段的，同步更新了 `README.md` 与相关 `docs/`
- [ ] 改到账本/trace 字段的，考虑了旧 JSONL 的兼容读取
- [ ] 没有提交密钥、`.env`、`~/.gaoclaw/` 或工作区 `.gaoclaw/` 里的内容
- [ ] 提交信息符合 Conventional Commits

## Windows 开发注意事项

项目在 Windows 上开发，几个和平台相关的坑已经踩过，改动时别踩回去：

- **`scripts/demo.ps1` 必须保存为 UTF-8 with BOM**。PowerShell 5.1 对无 BOM 的 UTF-8 脚本按 ANSI 解析，脚本里的中文会变乱码、甚至语法报错。改这个文件请用能保留 BOM 的编辑器（VS Code 右下角选 `UTF-8 with BOM`）
- **报告类 CLI 已强制 UTF-8**：`src/coding_agent/console.py` 的 `ensure_utf8_stdio()` 会在 `gaoclaw-usage` / `gaoclaw-trace` 入口把 stdout/stderr 切到 UTF-8，避免中文 Windows 的 cp936 解码导致乱码。新增报告类入口时调用它
- 除 `demo.ps1` 外，仓库内所有文本文件都是 **UTF-8 无 BOM、LF 行尾**，新文件请保持一致
- 路径拼接用 `pathlib.Path`，不要手写 `"a\\b"`
- `bash` 工具在 Windows 上通过 PowerShell 执行，写跨平台测试时别假设 POSIX 工具存在（`grep` / `sed` 等）

## 需要帮助？

开一个 Issue 说明卡在哪里、试过什么，比在 PR 里猜要快得多。
