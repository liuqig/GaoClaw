# GaoClaw 设计取舍

这份文档只讲**为什么**和**否掉了什么**。教学向的逐层讲解在 `docs/01_…` ~ `docs/04_…`，这里假设你已经知道四层各是什么。

阅读顺序建议按下面的编号走：前 8 节是「已经做了的决策」，第 9 节是「刻意没做的」，第 10 节是「已知缺口」——面试时最容易被追问的是第 9、10 节。

范围声明：四层骨架、内置工具、会话持久化、飞书桥接来自上游教学项目 XingClaw；本文档描述的 1–8 节决策是本人在改造中做的。

---

## 1. 模型表：从代码搬到 YAML

### 问题

改造前，`src/ai/models.py` 里硬编码了 3 个 `Model(...)` 字面量。后果不是"写起来麻烦"，而是三个具体故障：

1. 接一家中转站 = 改源码 = 发版；
2. 单价写在代码里，跟模型定义混在一起，改价格和改逻辑同一个 diff；
3. 想验证"配置错了会怎样"必须真的写错代码再跑起来。

### 决策

新增 `models.yaml` + `src/ai/model_catalog.py`，`models.py` 退化成一层兼容转发（保持 `get_model` / `get_models` / `get_providers` 签名不变，`coding_agent/factory.py` 等调用方一行没改）。

`models.yaml` 的结构是 `providers.<provider>.models.<model_id>`，两级嵌套和运行时概念一一对应。

### 为什么是 YAML，不是数据库

- **数据量**：3 个 provider、4 条模型配置。数据库的价值在并发写、跨进程共享、部分更新——这三样一个都没有。
- **部署形态**：这是单机 CLI 工具，YAML 随仓库走，用户 `git clone` 就有一份可用配置；数据库要多一个初始化步骤和一个连接生命周期。
- **可审查性**：单价变更应该出现在 code review 的 diff 里。数据库里的 UPDATE 没有 diff。
- **失败模式**：YAML 文件缺失可以优雅回退（`load_catalog` 回退内置默认集）；数据库连不上只能报错。

数据库方案真正会赢的场景是"多租户 + 运营后台改价"，那已经不是一个简历项目的形态了。

### 为什么是 YAML，不是继续硬编码但抽个常量表

硬编码 + 常量表解决了"重复"，没解决"改配置要发版"。而且硬编码天然无法支持 `${ENV}` 插值——密钥就只能写进代码。

### 关键设计点

**`${ENV_NAME}` 插值失败必须报错，不能静默降级。**

```python
def _lookup_env(name: str, path: str, source: str) -> str:
    value = os.environ.get(name)
    if value is None:
        raise MissingEnvVarError(
            f"{source} 的字段 {path} 引用了未定义的环境变量 ${{{name}}}。"
            f"请先设置环境变量 {name}（例如在 .env / 启动脚本里导出），或把该字段改成字面量。"
        )
    return value
```

静默降级成空字符串的后果是：`base_url` 变成 `""`，请求发到本机 80 端口，报一个跟配置毫无关系的连接错误。**配置错误的报错必须指向配置文件的那一行**，否则排障成本会转移到半夜。

实测报错（故意写坏 `base_url`）：

```
MissingEnvVarError: .../models.yaml 的字段 $.providers.demo.models.m1.base_url 引用了未定义的环境变量 ${MISSING_BASE_URL}。请先设置环境变量 MISSING_BASE_URL（例如在 .env / 启动脚本里导出），或把该字段改成字面量。
```

**四类异常，各自对应一种排障动作：**

| 异常 | 含义 | 用户该做什么 |
|------|------|--------------|
| `ModelConfigError` | 配置结构/字段不合法 | 改 YAML |
| `MissingEnvVarError` | 插值引用了未定义变量 | 设环境变量 |
| `ModelNotFoundError` | 查不到指定模型（`KeyError` 子类） | 检查 `provider/model_id` 拼写 |
| `ModelCatalogError` | 基类 | — |

`ModelNotFoundError` 继承 `KeyError` 是刻意的：既有调用方原本就在捕获 `KeyError`，继承让这次改造对它们完全透明。

**缓存 + `reload()`**：`get_catalog()` 进程内缓存，首次调用才读盘；`reload()` 强制重读。这样"每次 `get_model` 都读 YAML"的开销消失了，同时保留了热更新能力。

**配置路径优先级**：`GAOCLAW_MODELS_FILE` > 仓库根 `models.yaml` > 当前工作目录。第一项让测试和 demo 能把配置指向临时文件，不必污染仓库（`scripts/demo.py` 正是这么用的）。

---

## 2. 成本：为什么算在 provider 层，不是 session 层

### 问题

最自然的写法是在 `AgentSession` 里记账：拿到 `AssistantMessage` 就读 `usage`、算钱、写账本。这个写法有一个隐蔽的漏算。

### 决策

成本计算下沉到 `src/ai/pricing.py`，由 **provider 收尾时**调用：

```python
# providers/anthropic.py:218,224 与 providers/openai_compatible.py:206,212
apply_cost_safely(model, out.usage)
```

`AgentSession` 只负责**写账本**，不负责**算钱**。

### 为什么

**旁路调用不经过 session。** `AgentSession._llm_summary()` 做上下文压缩时是直接调 `complete_simple(...)`：

```python
result = await complete_simple(model, summary_context, SimpleStreamOptions(max_tokens=2000))
```

这条链路是 `complete_simple → stream_simple → router → provider`，**完全不产生 Agent 事件**，因此 `AgentSession._on_agent_event` 里的记账逻辑根本不会被执行。如果成本算在 session 层，这次摘要调用的成本会**连一个数字都不存在**。

算在 provider 层则不同：任何一次 HTTP 调用结束（无论谁发起）都会在 `AssistantMessage.usage.cost` 上留下正确金额。金额跟着消息走，不跟着调用者走。

### 代价（诚实）

provider 层解决的是"算得出"，不是"记得下"。摘要调用算出了成本，但它不产生 `message_end` 事件，所以**不会进账本**。这是已知缺口，见第 10 节。这个取舍仍然是对的：金额存在于消息对象上，未来任何记账入口都能读到它；而算在 session 层是**信息直接丢失**，事后无法补。

### 为什么是 `apply_cost_safely` 而不是 `apply_cost`

成本计算属于可观测性，不属于主链路。算不出来（模型没配单价、字段类型怪）应该降级成 0 并记一条 warning，绝不能让一次已经成功的对话因为记账失败而抛异常。

### 否掉的替代方案

| 方案 | 为什么否掉 |
|------|-----------|
| 算在 session 层 | 旁路调用漏算（见上） |
| 算在 `agent_loop` | 旁路调用根本不经过 loop |
| 事后按日志离线算 | 需要额外解析日志，且 SSE 流里拿不到完整 usage 时就永久丢失 |

---

## 3. `total_tokens` 与缓存 token 的双重计费

### 问题

"总 token 数"看起来是个不需要定义的字段，实际是三家的口径陷阱：

- OpenAI 的 `prompt_tokens` **包含**缓存命中的 token（`prompt_tokens_details.cached_tokens`）；
- Anthropic 的 `input_tokens` **不包含**缓存部分，缓存读写在 `cache_read_input_tokens` / `cache_creation_input_tokens`；
- 上游的 `total_tokens`（如果给）各家定义也不一致。

如果直接把上游 `total_tokens` 抄下来，同一个框架里两家 provider 的 `total_tokens` 含义不同，聚合报表就失去意义。

### 决策

**显式定义，自己算：**

```python
usage.total_tokens = input + output + cache_read + cache_write
```

四个分量互不重叠，`total_tokens` 是它们的和。定义写在 `src/ai/pricing.py` 的模块 docstring 里，因为它就是这个文件负责的不变量。

**缓存 token 必须从 `input` 里扣掉，否则双重计费：**

```python
# providers/openai_compatible.py:168-173
# prompt_tokens 含缓存命中部分：扣掉后再记 input，避免缓存 token 被计两次。
prompt_tokens = usage.get("prompt_tokens")
cached_tokens = (usage.get("prompt_tokens_details") or {}).get("cached_tokens") or 0
if isinstance(prompt_tokens, int):
    out.usage.cache_read = int(cached_tokens)
    out.usage.input = max(prompt_tokens - int(cached_tokens), 0)
```

Anthropic 侧不需要扣，因为它给的 `input_tokens` 本来就不含缓存：

```python
# providers/anthropic.py:109-110
out.usage.cache_read = usage.get("cache_read_input_tokens", out.usage.cache_read)
out.usage.cache_write = usage.get("cache_creation_input_tokens", out.usage.cache_write)
```

**两家的差异在 provider 层被抹平，`pricing.py` 只面对一套语义统一的四个数。** 这是分层最直接的收益：如果要加第三家 provider，需要理解的规则是"把缓存从 input 里扣干净"，而不是"记住 pricing.py 里有哪些 if 分支"。

### 双重计费到底贵多少

缓存读通常是一个数量级的差价（例如 `claude-sonnet-4-5`：input 3.0 / cache_read 0.3，美元每百万 token）。不扣的话，一次 90% 缓存命中的请求会被算成 input 全价，成本虚高接近 3 倍。

### 单位：美元 / 每百万 token

`models.yaml` 的 `cost` 是**每百万 token 的美元数**，计算时除以 `1_000_000`：

```python
PRICE_UNIT_TOKENS = 1_000_000
return round(tokens / PRICE_UNIT_TOKENS * unit_price, COST_DECIMALS)  # COST_DECIMALS = 6
```

这是最容易错 100 万倍的地方，所以单位写进了 `models.yaml` 的注释、`pricing.py` 的 docstring、以及 README 的字段表——三处都写，因为它错一次就很难在报表里发现。

保留 6 位小数：单次调用常常是 `$0.001440` 这个量级，4 位小数会归零；6 位够看清单次差异，又不至于累积浮点噪声。

---

## 4. 追踪：为什么挂在事件总线，不改内核

### 问题

要做 trace，最直接的做法是往 `agent_loop` 里插埋点：进入 loop 记一个开始，调用 LLM 前记一个开始，工具执行前后各记一次。这会污染内核，而且每加一种观测需求就再改一次内核。

### 决策

`src/coding_agent/trace.py` 只订阅已有的 Agent 事件总线：

```python
session.subscribe(tracer.as_listener())   # as_listener() 返回 self.handle
```

`agent_core` 一行没改。

### 为什么可行

因为事件总线本来就带着做 trace 所需的全部信息，只是它们是**扁平的**：

| 事件 | 提供的字段 |
|------|-----------|
| `agent_start` / `agent_end` | — |
| `turn_start` / `turn_end` | `turnId` |
| `message_start` / `message_end` | `message`（含 model / usage / cost / stop_reason） |
| `tool_execution_start` / `tool_execution_end` | `toolCallId` / `toolName` / `args` / `isError` |

`Tracer` 的工作就是把这些扁平事件**折叠成层级**：`agent → turn → (llm_call | tool_call)`。这是纯数据变换，不需要内核提供任何额外配合。

### 三个关键实现点

**1. 层级靠两种机制，不是一种。**

`agent` / `turn` / `llm_call` 严格嵌套，用一个栈就够了。但 `tool_call` 在并行执行模式下会**互相重叠**——多个 `tool_execution_start` 之后才是多个 `tool_execution_end`，栈模型会错乱。所以 `tool_call` 按 `toolCallId` 单独记账，层级只靠 `parent_id` 表达，不依赖栈序：

```python
# 栈里只放严格嵌套的 agent / turn / llm_call；
# tool_call 在并行工具模式下会互相重叠，因此按 toolCallId 单独记账。
```

**2. 乱序 / 缺失 `*_end` 的 span 在 flush 时标记 error，而不是丢弃。**

采集器崩掉或者进程被 kill 时，最需要 trace 的时刻恰恰是 span 不完整的时候。`flush()` 会把所有未关闭的 span 收尾成 `status="error"`，而不是让它们消失——丢数据的可观测性等于没有可观测性。

**3. 采集侧自己吞异常。**

`Agent._dispatch_event` 遍历监听器时**不捕获**异常（这是对的：内核不应该替监听器做决定）：

```python
for listener in list(self._listeners):
    await _maybe_await(listener(event))
```

所以隔离责任落在采集侧——`Tracer.handle` 整体包在 `try/except` 里，只记一条 warning：

```python
def handle(self, event):
    if not self.enabled:
        return
    try:
        ...
    except Exception:
        logger.warning("trace 采集失败，已忽略该事件", exc_info=True)
```

这条链路保证了"trace 出 bug 不会让用户的对话失败"。

### 默认关闭

`Tracer.from_env()` 只在 `GAOCLAW_TRACE` 取 `1/true/yes/on` 时才返回实例，否则返回 `None`。关闭时零开销、零对象、零订阅。

### 否掉的替代方案

| 方案 | 为什么否掉 |
|------|-----------|
| 在 `agent_loop` 里插埋点 | 内核被观测需求绑架；每加一种观测改一次内核 |
| 用 OpenTelemetry SDK | 为单机 CLI 引入 exporter / collector / 协议依赖，收益不匹配；`Span` 的字段形状刻意与 OTel 对齐，将来要接是替换而非重写 |
| 在 provider 层记 trace | 看不到 turn / tool 的层级，只有 LLM 调用 |

---

## 5. 故障转移：为什么靠观察事件流，不是 try/except

### 问题

第一直觉是：

```python
try:
    return provider.stream(model, context, options)
except SomeApiError:
    return provider.stream(backup_model, context, options)   # ← 永远走不到
```

### 为什么这个写法是错的

**provider 把异常吞进了 `error` 事件，不往外抛。**

看两个 provider 的收尾逻辑：HTTP 失败时它们不 raise，而是构造一个 `stop_reason="error"` 的 `AssistantMessage`，推一个 `{"type": "error", ...}` 事件，然后 `end(message)`。原因很实在——调用方拿到的是一**条流**，流需要有一个统一的结束方式，抛异常会让"流式"这个抽象在错误路径上破功。

结果就是：`stream()` 正常返回一个事件流对象，`try` 块里**没有异常可抓**，`except` 永远不执行。

### 决策

**故障转移的判断依据是"这次尝试的事件流是怎么结束的"，不是"有没有抛异常"。**

`_RoutedStream._attempt` 逐事件消费内层流，边消费边记录两件事：

```python
async for event in inner:
    if event.get("type") == "error":
        return await self._error_outcome(inner, model, delivered)
    self.push(event)
    delivered = True
```

- 收到 `error` 事件 → 这次尝试失败，取出最终消息里的 `error_message` 做分类；
- 流正常结束 → `await inner.result()` 拿最终消息；
- 外层 `try/except` 仍然保留，但只兜"provider 在消费过程中真的抛了"这种边缘情况（例如 `_attempt_fn` 直接抛）。

### 错误分类：可转移 vs 不可转移

`classify_error()` 只认两类信号：显式 `status_code`，或错误文本里的状态码/常见措辞——因为 provider 是把异常 `str()` 之后塞进 `error_message` 的，状态码只存在于文本里。

| 状态码 | 归类 | 转移？ |
|--------|------|--------|
| 401 / 403 | `auth` | 是 |
| 408 | `timeout` | 是 |
| 429 | `rate_limit` | 是 |
| 5xx | `server` | 是 |
| 其他 4xx（如 400） | `None` | **否** |
| 文本里出现连接/超时措辞 | `connection` / `timeout` | 是 |
| 认不出来 | `unknown` | 是 |

400 不转移是刻意的：请求本身有问题（参数错、消息格式错），换模型也一样错，转移只会把一次明确的错误变成一个更慢的错误。

### 调用链从哪个模型开始

`chain_for()` 的规则：**调用方显式指定的模型如果在策略链里，就从它开始往后续；如果不在链里，只尝试它自己。**

```python
start = next((index for index, candidate in enumerate(resolved) if _same_model(candidate, model)), None)
if start is None:
    return [model]
```

理由：用户 `--model-id glm-4.7` 点名要某个模型，系统却悄悄换成策略里的主模型，比不做故障转移更让人意外。显式点名是一种意图表达，不该被静默覆盖。

### 两个入口都接

`stream()` 和 `stream_simple()` 各接一次。这一点很关键：`agent_core.agent_loop` 的默认调用入口是 `stream_simple`（`agent_loop.py:228`：`fn = stream_fn or stream_simple`）。只接 `stream()` 的话，编程 Agent 的主循环拿不到故障转移——功能写了，但没生效。

---

## 6. 硬规则：已交付内容绝不重试

### 这条规则怎么定出来的

问自己一个问题：**故障转移失败时，最坏的结果是什么？**

不是"报错"——报错用户看得懂，会重试。最坏的是"看起来成功了，但内容是坏的"：

- 用户看到模型说了一半的话，然后**又说了一遍**；
- 一个 `write_file` 工具被**执行两次**；
- 会话历史里出现两条 assistant 消息，一条残缺一条完整。

这些都比一次干净的报错更难排查，因为用户会先怀疑"模型今天不太行"，而不是怀疑框架。

### 判定标准：`delivered`

```python
delivered = False
async for event in inner:
    if event.get("type") == "error":
        return await self._error_outcome(inner, model, delivered)
    self.push(event)      # 一旦转交出去，就不可撤回
    delivered = True
```

只要向下游推过**任何一个**事件，`delivered` 就为 `True`，此后不再转移。

**为什么连 `start` 事件也算已交付**：`start` 会把一条 `partial` 消息交给下游并进入消息历史。重试就会出现两条回答——正是上面说的最坏结果。这一点在 `tests/test_router.py` 的假 provider 里有专门注释：真实 provider 只在 HTTP 成功之后才推 `start`，所以"没推 start"等价于"这次尝试什么都没交出去"。

转移条件因此是三个条件的合取：

```python
retryable = reason is not None and not delivered and index < len(chain) - 1
```

（错误可归类）且（什么都没交出去）且（后面还有模型）。

### 代价：首字节之后超时不再转移

这是这条规则最实在的代价。一个流式响应，已经吐了 200 个 token 然后连接断了——**不转移**，直接把这次尝试的错误交给下游。

理由：已经交付的 200 个 token 收不回来，转移只会产生"半句话 + 一整段新回答"。这个场景下正确的产品行为是让用户看到错误并重试，而不是让框架假装一切正常。

**这条规则把"可用性"换成了"正确性"。** 我选正确性，因为编程 Agent 会执行有副作用的工具（写文件、跑命令），重复执行的代价不是"多花点钱"，而是可能破坏用户的工作区。

### 否掉的替代方案

| 方案 | 为什么否掉 |
|------|-----------|
| 无条件重试 | 重复输出、重复执行工具 |
| 只在"完全没有任何事件"时重试，但忽略 `start` | `start` 已经进了消息历史，忽略它就等于接受重复消息 |
| 缓冲全部输出，成功后再 flush | 破坏流式体验（用户要等到最后才看到第一个字），且长回答会把内存和延迟都放大 |

---

## 7. 退避：为什么必须在内部 task 里

### 问题

`stream()` 和 `stream_simple()` 是**同步返回**事件流对象的：

```python
def stream(self, model, context, options=None) -> AssistantMessageEventStream:
```

调用方拿到流之后才 `async for` 消费它。如果 `stream()` 内部要等退避，它就必须阻塞——而它是同步函数，阻塞意味着卡住整个事件循环（调用方通常就在同一个 loop 里）。

### 决策

退避发生在 `_RoutedStream` 内部的 task 里：

```python
class _RoutedStream(AssistantMessageEventStream):
    def __init__(self, router, chain, attempt_fn):
        super().__init__()
        ...
        asyncio.create_task(self._run())     # ← 所有等待都在这个 task 里

    async def _drive(self):
        ...
        delay_ms = policy.delay_ms(index)
        if delay_ms > 0:
            # 退避发生在内部 task 里，不阻塞事件循环也不阻塞 stream() 的同步返回。
            await asyncio.sleep(delay_ms / 1000)
```

`asyncio.create_task` 让"依次尝试多个模型"这件事变成一条对下游连续的事件流：调用方视角里只有一条流，中间的失败、退避、换模型都是流内部的实现细节。

### 退避公式

```python
raw = base_delay_ms * (2 ** failed_attempt)
capped = min(raw, max_delay_ms)
if jitter:
    capped = int(capped * (0.5 + random.random() / 2))   # 50% ~ 100%
```

指数增长（避免在持续故障上疯狂重试）、封顶（避免第 5 次尝试等半分钟）、抖动（避免多个会话在同一时刻一起重试，形成新的尖峰）。

`base_delay_ms <= 0` 直接返回 0——这是测试用的（`tests/test_router.py` 把退避换成 0，41 个测试跑完不到 1 秒）。

### 否掉的替代方案

| 方案 | 为什么否掉 |
|------|-----------|
| 在 `stream()` 里 `await` 退避 | 同步函数无法 await；改成 async 会破坏所有调用方签名 |
| 让调用方负责重试 | 每个调用方都要重新实现一遍分类 + 退避 + 已交付判断；`agent_loop` 就是这样一个容易漏掉的调用方 |
| 用 `time.sleep` | 阻塞事件循环，并发会话全部卡住 |

---

## 8. 账本：为什么默认全局，不是工作区级

### 决策

`UsageLedger` 默认写 `~/.gaoclaw/usage.jsonl`，`GAOCLAW_USAGE_FILE` 可覆盖。

### 为什么

**成本是账号级问题，不是项目级问题。** 用户真正想知道的是"这个月我在 AI 上花了多少钱"，而钱是绑在 API key 上的。工作区级账本回答的是"这个项目花了多少"，这个问题没人问——因为一个 key 通常横跨多个项目。

同样的道理让会话持久化走了相反的选择：`SessionStore` 是工作区级的（`.gaoclaw/sessions/<session_id>/`），因为对话历史天然属于某个项目。**两个存储的默认位置不同，是因为它们回答的问题不同。**

### 实现细节：线程锁而不是 asyncio.Lock

```python
self._lock = threading.Lock()
```

注释写得很直白：账本实例可能被**不同事件循环**（多次 `asyncio.run`）复用。`asyncio.Lock` 绑定在创建它的 loop 上，跨 loop 使用会炸；`threading.Lock` 没有这个问题。

每条记录一次 `write` + `flush`，不攒批：进程被 kill 时最多丢最后一条，不会丢掉整个缓冲区。

### 读回：坏行跳过，不整体失败

```python
except Exception as exc:
    self.skipped_lines += 1
    logger.warning("跳过损坏的用量记录 path=%s line=%d: %s", ...)
```

账本是追加写的 JSONL，进程被 kill 时最后一行可能是半截。这时候的正确行为是"读出前面所有能读的 + 报告跳过了几行"，而不是"整个账本报废"。`skipped_lines` 把跳过的事实暴露出来，避免静默丢数据。

同样的策略用在 trace 的 `load_spans()` 上。

### 三个聚合维度

`--by model`（哪家贵）、`--by day`（趋势）、`--by session`（哪个任务烧钱）。三个维度对应三种不同的问题，所以 `aggregate(by=...)` 接受维度参数而不是提供三套方法。

---

## 9. 刻意没做的（YAGNI）

这些不是"忘了"，是判断过收益不匹配。列出来是因为"为什么不做一个功能"比"做了什么"更能看出判断力。

| 没做 | 为什么不做 | 什么条件下会做 |
|------|-----------|----------------|
| **真沙箱** | `bash` 工具现在靠正则黑名单（`bash_block_patterns`），不是隔离。真沙箱要容器 / 用户命名空间 / seccomp，是另一个项目的体量，且会毁掉"pip install 就能跑"的体验 | 要跑不可信代码时 |
| **多智能体编排** | 单 Agent + 工具已经能覆盖编程助手场景。多智能体引入的是通信协议、任务分解、结果合并、成本失控——每一个都是独立课题，做了也是半成品 | 有明确需要并行的任务类型时 |
| **Eval Harness** | 做评测需要固定任务集 + 判定标准 + 可重复环境。没有真实任务集的评测只是自娱自乐；244 个单元测试已经覆盖了"代码对不对" | 有 20+ 真实任务和人工标注的期望结果时 |
| **跨调用熔断** | 熔断解决的是"某个下游持续故障，别再打它"。当前的 `max_attempts` 是**单次调用**内的预算，跨调用没有状态。做跨调用熔断需要一个共享的失败计数器 + 恢复探测，这是有状态的运维组件 | 多实例部署、需要保护上游配额时 |
| **分布式追踪导出** | `Span` 字段形状已对齐 OTel，但没有 exporter / collector。单机 CLI 用 `gaoclaw-trace` 读 JSONL 就够了 | 要接 Jaeger / Tempo 时 |
| **多租户隔离** | 单机单用户工具 | 要做 SaaS 时 |

**共同点**：这些都是"知道它存在、知道什么时候该做、现在不做"——而不是"不知道所以没做"。

---

## 10. 已知缺口（诚实清单）

面试官问"这个项目有什么问题"时，这一段就是答案。

### 10.1 旁路调用的成本不进账本

`AgentSession._llm_summary()`（上下文压缩摘要）通过 `complete_simple` 直接调模型，不产生 Agent 事件，因此 `_record_usage` 不会执行。成本在 provider 层算出来了、挂在消息上，但没有写进账本。

**影响**：账本会低估成本，低估幅度取决于压缩触发频率。**修法**：让 `pricing` 层提供一个可选的记账回调，或让 `complete_simple` 也发一条轻量事件。没做是因为它需要动 `src/**` 之外的调用约定，超出了本次改造的验收范围。

### 10.2 `total_tokens` 的聚合语义

账本里存的 `total_tokens` 是"四分量之和"。如果上游某次响应只给了部分字段（例如只给了 `input`/`output`，没给缓存），`total_tokens` 会偏小，但它仍然是**自洽**的（等于四个分量之和）。这比抄上游不一致的 `total_tokens` 好，但仍然不是"绝对准确"。

### 10.3 trace 的 span 是进程内的

`Tracer` 把 span 攒在内存里，`flush()` 或 atexit 时才落盘。进程被 `kill -9` 时 trace 丢失——这正是"未关闭 span 标记 error"想缓解的场景，但只能缓解到"进程正常退出"为止。

### 10.4 故障转移的成本只算最终模型

转移后成本按**成功那次尝试**的模型单价计算（演示里 `stable-backup` 的 1.0/2.0 而不是 `flaky-primary` 的 10.0/20.0）。失败尝试实际也可能被上游计费（尤其 5xx 之外的场景），当前没有为失败尝试记账。

### 10.5 `bash` 工具不是沙箱

正则黑名单挡的是"明显危险"的命令，挡不住 `python -c "..."` 里的任意代码。这是已知设计边界，不是 bug——但绝不能对外宣称"安全执行"。

---

## 附：一次故障转移的完整时序

把上面几节串起来，一次"主模型 401、备用模型接管"的真实过程：

```
调用方            stream_simple()      _RoutedStream          provider(primary)     provider(backup)
  │                     │                     │                      │                    │
  ├─ 调 stream_simple ──▶                     │                      │                    │
  │                     ├─ 有 routing 段 ─────▶                      │                    │
  │                     │  create_task(_run)  │                      │                    │
  │◀── 立即返回事件流 ───┤                     │                      │                    │
  │                     │                     ├─ attempt #1 ─────────▶                    │
  │                     │                     │                      ├─ 401，不推 start   │
  │                     │                     │◀── error 事件 ───────┤                    │
  │                     │                     │  delivered=False     │                    │
  │                     │                     │  classify→auth       │                    │
  │                     │                     │  sleep(backoff)      │                    │
  │                     │                     ├─ attempt #2 ──────────────────────────▶  │
  │                     │                     │                      │        推 start    │
  │◀── 转交 start 事件 ──┼─────────────────────┤                      │                    │
  │                     │                     │  delivered=True      │                    │
  │◀── 转交 text_delta ──┼─────────────────────┤                      │                    │
  │                     │                     │◀───────── done ──────────────────────┤  │
  │◀── 流结束 ───────────┼─────────────────────┤                      │                    │
```

关键在 `delivered=False` 那一行：它是"这次尝试可以撤销"的唯一凭证。一旦它变成 `True`，整条链上的重试逻辑就永久关闭。
