from __future__ import annotations

"""
多模型路由与故障转移。

为什么靠观察事件流判断失败：provider 捕获上游异常后并不向调用方抛出，而是推一个
`{"type": "error", ...}` 事件，并把 `AssistantMessage.stop_reason` 置为 "error"、
`error_message` 填上错误文本（见 providers/anthropic.py 的 except 分支）。
所以路由层用 try/except 抓不到一次尝试的失败，只能在消费事件流时识别它。

安全边界：一次尝试只要向下游交付过任何事件，就不再换模型重试，否则下游会看到重复
文本或重复的工具调用。是否已交付内容是唯一的重试闸门。

`stream` 与 `stream_simple` 共用同一套尝试链、退避与闸门（`_dispatch` + `_RoutedStream`），
两者只在「怎么发起一次尝试」上不同，由各自的 `attempt_fn` 提供。
"""

import asyncio
import logging
import random
import re
import time
from dataclasses import dataclass, field, replace
from typing import Callable, cast

from .api_registry import ApiProvider, get_api_provider
from .event_stream import AssistantMessageEventStream
from .types import AssistantMessage, Context, Model, SimpleStreamOptions, StreamOptions, ThinkingLevel

logger = logging.getLogger("gaoclaw.ai.router")

# 错误文本里出现的 HTTP 状态码。
_STATUS_IN_TEXT = re.compile(r"\b([1-5]\d\d)\b")

_AUTH_HINTS = (
    "unauthorized",
    "forbidden",
    "invalid api key",
    "invalid_api_key",
    "incorrect api key",
    "authentication",
    "permission denied",
    "鉴权",
    "认证失败",
)
_RATE_LIMIT_HINTS = (
    "rate limit",
    "rate_limit",
    "ratelimit",
    "too many requests",
    "quota",
    "throttl",
    "限流",
    "并发",
)
_TIMEOUT_HINTS = (
    "timeout",
    "timed out",
    "deadline exceeded",
    "read timeout",
    "超时",
)
_CONNECTION_HINTS = (
    "connect",
    "network",
    "getaddrinfo",
    "name or service not known",
    "reset by peer",
    "broken pipe",
    "unreachable",
    "eof occurred",
    "ssl",
    "socket",
    "连接",
)
_SERVER_HINTS = (
    "internal server error",
    "bad gateway",
    "service unavailable",
    "gateway timeout",
    "overloaded",
    "server error",
    "upstream",
    "上游",
)


class FailoverReason:
    """可故障转移的错误类别。

    用字符串常量而非 Enum：日志、测试断言、以后的外部配置都能直接读写。
    """

    AUTH = "auth"
    RATE_LIMIT = "rate_limit"
    SERVER = "server"
    TIMEOUT = "timeout"
    CONNECTION = "connection"
    UNKNOWN = "unknown"

    ALL = frozenset({AUTH, RATE_LIMIT, SERVER, TIMEOUT, CONNECTION, UNKNOWN})


def split_model_ref(ref: str) -> tuple[str, str]:
    """把 `"anthropic/claude-sonnet-4-5"` 拆成 (provider, model_id)。"""
    provider, sep, model_id = ref.partition("/")
    if not sep or not provider.strip() or not model_id.strip():
        raise ValueError(f"模型引用 {ref!r} 不合法，期望形如 'provider/model_id'。")
    return provider.strip(), model_id.strip()


def classify_error(error_message: str, status_code: int | None = None) -> str | None:
    """判断一个错误是否值得换模型重试。

    返回 `FailoverReason` 里的原因；返回 None 表示「换模型也没用」（如 400 参数错误）。
    判定依据只有两类信号：显式 status_code，或错误文本里的状态码 / 常见故障措辞——
    provider 把异常 `str()` 之后原样塞进 error_message，状态码只存在于文本里。
    """
    if status_code is not None:
        return _classify_status(status_code)
    text = (error_message or "").strip().lower()
    if not text:
        return FailoverReason.UNKNOWN
    hinted = _classify_hints(text)
    if hinted is not None:
        return hinted
    codes = {int(match.group(1)) for match in _STATUS_IN_TEXT.finditer(text)}
    for code in sorted(codes):
        reason = _classify_status(code)
        if reason is not None:
            return reason
    if any(400 <= code <= 499 for code in codes):
        # 明确的 4xx 且不属于鉴权/限流/超时：请求本身有问题，换模型无意义。
        return None
    return FailoverReason.UNKNOWN


def _classify_status(code: int) -> str | None:
    if code in (401, 403):
        return FailoverReason.AUTH
    if code == 408:
        return FailoverReason.TIMEOUT
    if code == 429:
        return FailoverReason.RATE_LIMIT
    if 500 <= code <= 599:
        return FailoverReason.SERVER
    return None


def _classify_hints(text: str) -> str | None:
    for hint in _AUTH_HINTS:
        if hint in text:
            return FailoverReason.AUTH
    for hint in _RATE_LIMIT_HINTS:
        if hint in text:
            return FailoverReason.RATE_LIMIT
    for hint in _TIMEOUT_HINTS:
        if hint in text:
            return FailoverReason.TIMEOUT
    for hint in _CONNECTION_HINTS:
        if hint in text:
            return FailoverReason.CONNECTION
    for hint in _SERVER_HINTS:
        if hint in text:
            return FailoverReason.SERVER
    return None


@dataclass
class RoutingPolicy:
    """一条路由策略：主模型 + 备用模型链 + 重试参数。"""

    name: str
    primary: str
    fallbacks: list[str] = field(default_factory=list)
    max_attempts: int = 3
    base_delay_ms: int = 800
    max_delay_ms: int = 8000
    jitter: bool = True
    disabled: bool = False

    def references(self) -> list[str]:
        """按尝试顺序返回模型引用，已按 `max_attempts` 截断（它是总尝试预算）。"""
        refs = [self.primary, *self.fallbacks]
        return refs[: max(1, self.max_attempts)]

    def delay_ms(self, failed_attempt: int) -> int:
        """第 `failed_attempt`（0 起）次尝试失败后的退避毫秒数。"""
        if self.base_delay_ms <= 0:
            return 0
        raw = self.base_delay_ms * (2**max(0, failed_attempt))
        capped = min(raw, self.max_delay_ms)
        if self.jitter:
            # 50%~100% 抖动：避免多个会话在同一时刻一起重试。
            capped = int(capped * (0.5 + random.random() / 2))
        return max(0, int(capped))


# 发起一次尝试的方式：给定模型，返回该次尝试的事件流。
AttemptFn = Callable[[Model], AssistantMessageEventStream]


def _provider_for(model: Model) -> ApiProvider:
    provider = get_api_provider(model.api)
    if provider is None:
        raise RuntimeError(f"No API provider registered for api: {model.api}")
    return provider


def _start_stream(model: Model, context: Context, options: StreamOptions | None) -> AssistantMessageEventStream:
    return _provider_for(model).stream(model, context, options)


def _start_simple_stream(
    model: Model,
    context: Context,
    options: SimpleStreamOptions | None,
) -> AssistantMessageEventStream:
    return _provider_for(model).stream_simple(model, context, options)


def simple_options(options: SimpleStreamOptions | None, reasoning: str | None) -> SimpleStreamOptions:
    """把 `reasoning` 快捷写法合并进 options。

    返回新对象而不是就地改写：同一个 options 可能被调用方复用给多次请求。
    """
    base = options or SimpleStreamOptions()
    if reasoning is None:
        return base
    return replace(base, reasoning=cast(ThinkingLevel, reasoning))


def _same_model(left: Model, right: Model) -> bool:
    return left.provider == right.provider and left.id == right.id


class ModelRouter:
    """按策略把一次请求分发给主模型，失败时换备用模型。"""

    def __init__(self, policy: RoutingPolicy, resolve: Callable[[str], Model]) -> None:
        self.policy = policy
        self._resolve = resolve

    def chain_for(self, model: Model) -> list[Model]:
        """从调用方指定的模型开始，拼出本次可用尝试链。

        调用方指定的模型不在策略里时只尝试它自己：显式点名某个模型却被悄悄换成
        策略里的主模型，比不做故障转移更让人意外。
        """
        resolved: list[Model] = []
        for ref in self.policy.references():
            try:
                resolved.append(self._resolve(ref))
            except Exception as exc:  # 配置热更新后引用可能失效，跳过而不是炸掉请求
                logger.warning(
                    "route policy=%s ref=%s result=unresolved error=%s",
                    self.policy.name,
                    ref,
                    exc,
                )
        start = next((index for index, candidate in enumerate(resolved) if _same_model(candidate, model)), None)
        if start is None:
            return [model]
        return resolved[start:]

    def stream(
        self,
        model: Model,
        context: Context,
        options: StreamOptions | None = None,
    ) -> AssistantMessageEventStream:
        """返回包装后的事件流；无需转移时直接返回 provider 的原流。"""
        return self._dispatch(model, lambda target: _start_stream(target, context, options))

    def stream_simple(
        self,
        model: Model,
        context: Context,
        options: SimpleStreamOptions | None = None,
        *,
        reasoning: str | None = None,
    ) -> AssistantMessageEventStream:
        """`stream_simple` 的路由入口，语义与 `stream` 完全一致。"""
        effective = simple_options(options, reasoning)
        return self._dispatch(model, lambda target: _start_simple_stream(target, context, effective))

    def _dispatch(self, model: Model, attempt_fn: AttemptFn) -> AssistantMessageEventStream:
        chain = self.chain_for(model)
        if len(chain) == 1:
            return attempt_fn(chain[0])
        return _RoutedStream(self, chain, attempt_fn)


class _RoutedStream(AssistantMessageEventStream):
    """把「依次尝试多个模型」折叠成一条对下游连续的事件流。"""

    def __init__(
        self,
        router: ModelRouter,
        chain: list[Model],
        attempt_fn: AttemptFn,
    ) -> None:
        super().__init__()
        self._router = router
        self._chain = chain
        self._attempt_fn = attempt_fn
        asyncio.create_task(self._run())

    async def _run(self) -> None:
        try:
            await self._drive()
        except Exception as exc:  # 路由自身出 bug 时也不能让下游永远等不到结果
            logger.exception("route policy=%s result=internal_error", self._router.policy.name)
            message = AssistantMessage(stop_reason="error", error_message=str(exc))
            self.push({"type": "error", "reason": "error", "error": message})
            self.end(message)

    async def _drive(self) -> None:
        policy = self._router.policy
        chain = self._chain
        for index, model in enumerate(chain):
            started = time.monotonic()
            message, delivered, reason = await self._attempt(model)
            elapsed_ms = (time.monotonic() - started) * 1000
            succeeded = reason is None and message.stop_reason != "error"
            if succeeded:
                _log_attempt(index, len(chain), model, "success", None, elapsed_ms)
                self.end(message)
                return
            retryable = reason is not None and not delivered and index < len(chain) - 1
            _log_attempt(
                index,
                len(chain),
                model,
                "retry" if retryable else "error",
                reason,
                elapsed_ms,
                delivered=delivered,
            )
            if not retryable:
                self.push({"type": "error", "reason": "error", "error": message})
                self.end(message)
                return
            delay_ms = policy.delay_ms(index)
            if delay_ms > 0:
                # 退避发生在内部 task 里，不阻塞事件循环也不阻塞 stream() 的同步返回。
                await asyncio.sleep(delay_ms / 1000)

    async def _attempt(self, model: Model) -> tuple[AssistantMessage, bool, str | None]:
        """跑一次尝试，返回 (最终消息, 是否已向下游交付内容, 错误原因)。"""
        try:
            inner = self._attempt_fn(model)
        except Exception as exc:
            message = AssistantMessage(
                api=model.api,
                provider=model.provider,
                model=model.id,
                stop_reason="error",
                error_message=str(exc),
            )
            return message, False, classify_error(str(exc))

        delivered = False
        try:
            async for event in inner:
                if event.get("type") == "error":
                    return await self._error_outcome(inner, model, delivered)
                # 任何被转交出去的事件都算「已交付」，包括 "start"——它会把一条
                # partial 消息交给下游并进入消息历史，重试就会出现两条回答。
                self.push(event)
                delivered = True
        except Exception as exc:
            message = AssistantMessage(
                api=model.api,
                provider=model.provider,
                model=model.id,
                stop_reason="error",
                error_message=str(exc),
            )
            return message, delivered, classify_error(str(exc))

        return await inner.result(), delivered, None

    async def _error_outcome(
        self,
        inner: AssistantMessageEventStream,
        model: Model,
        delivered: bool,
    ) -> tuple[AssistantMessage, bool, str | None]:
        try:
            message = await inner.result()
        except Exception as exc:
            message = AssistantMessage(
                api=model.api,
                provider=model.provider,
                model=model.id,
                stop_reason="error",
                error_message=str(exc),
            )
        return message, delivered, classify_error(message.error_message or "")


def _log_attempt(
    index: int,
    total: int,
    model: Model,
    result: str,
    reason: str | None,
    elapsed_ms: float,
    delivered: bool | None = None,
) -> None:
    level = logging.INFO if result == "success" else logging.WARNING
    logger.log(
        level,
        "route attempt=%d/%d model=%s/%s result=%s reason=%s delivered=%s elapsed_ms=%.1f",
        index + 1,
        total,
        model.provider,
        model.id,
        result,
        reason or "-",
        "-" if delivered is None else str(delivered).lower(),
        elapsed_ms,
    )
