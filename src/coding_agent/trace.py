from __future__ import annotations

"""
基于事件总线的 Trace 采集器：把扁平事件流折叠成有层级的 span 树。

设计要点：
- 只通过 ``AgentSession.subscribe`` 旁挂，内核（``src/agent_core``）不需要知道 trace 存在；
- ``handle`` 永不抛异常，采集失败只降级成 warning，不能影响对话；
- 默认关闭：``Tracer.from_env()`` 在未设置 ``GAOCLAW_TRACE`` 时返回 ``None``。
"""

import atexit
import json
import logging
import os
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Literal, cast

logger = logging.getLogger(__name__)

TRACE_ENV = "GAOCLAW_TRACE"
TRACE_FILE_ENV = "GAOCLAW_TRACE_FILE"
DEFAULT_TRACE_FILE = "~/.gaoclaw/trace.jsonl"
_TRUTHY = frozenset({"1", "true", "yes", "on"})

SpanKind = Literal["agent", "turn", "llm_call", "tool_call"]
SpanStatus = Literal["ok", "error"]

# 父 span 的查找顺序：优先最近的 turn，退到 agent，再退到根。
_PARENT_KINDS: dict[str, tuple[str, ...]] = {
    "agent": (),
    "turn": ("agent",),
    "llm_call": ("turn", "agent"),
    "tool_call": ("turn", "agent"),
}
_TOOL_TARGET_KEYS = ("path", "file_path", "command", "pattern", "query", "url")


def trace_enabled_from_env() -> bool:
    """是否通过环境变量开启了采集。"""
    return os.environ.get(TRACE_ENV, "").strip().lower() in _TRUTHY


def default_trace_file() -> Path:
    """默认落盘路径：``GAOCLAW_TRACE_FILE`` 或 ``~/.gaoclaw/trace.jsonl``。"""
    return Path(os.environ.get(TRACE_FILE_ENV) or DEFAULT_TRACE_FILE).expanduser()


@dataclass(eq=False)
class Span:
    """一次可观测操作。``kind`` 决定它在树里的位置，``parent_id`` 决定父子关系。"""

    span_id: int
    parent_id: int | None
    name: str
    kind: SpanKind
    started_at: float
    ended_at: float | None = None
    duration_ms: float = 0.0
    attributes: dict[str, Any] = field(default_factory=dict)
    status: SpanStatus = "ok"
    error_message: str | None = None
    # 计时用 perf_counter：Windows 上 time.time() 粒度约 15ms，会把短 span 算成 0。
    _perf_started: float = field(default=0.0, repr=False)

    def to_dict(self) -> dict[str, Any]:
        return {
            "span_id": self.span_id,
            "parent_id": self.parent_id,
            "name": self.name,
            "kind": self.kind,
            "started_at": self.started_at,
            "ended_at": self.ended_at,
            "duration_ms": self.duration_ms,
            "attributes": self.attributes,
            "status": self.status,
            "error_message": self.error_message,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Span:
        """从 JSONL 的一行还原；未知字段忽略，缺失字段取默认值。"""
        parent_id = data.get("parent_id")
        return cls(
            span_id=int(data["span_id"]),
            parent_id=None if parent_id is None else int(parent_id),
            name=str(data.get("name") or ""),
            kind=cast(SpanKind, data.get("kind") or "agent"),
            started_at=float(data.get("started_at") or 0.0),
            ended_at=None if data.get("ended_at") is None else float(data["ended_at"]),
            duration_ms=float(data.get("duration_ms") or 0.0),
            attributes=dict(data.get("attributes") or {}),
            status=cast(SpanStatus, data.get("status") or "ok"),
            error_message=data.get("error_message"),
        )


class Tracer:
    """把 ``AgentSession`` 的事件流折叠成 span 树。

    栈里只放严格嵌套的 ``agent`` / ``turn`` / ``llm_call``；``tool_call`` 在并行
    工具模式下会互相重叠（多个 start 之后才是多个 end），因此按 ``toolCallId``
    单独记账，层级只靠 ``parent_id`` 表达，不依赖栈序。
    """

    def __init__(
        self,
        *,
        enabled: bool = True,
        clock: Callable[[], float] | None = None,
        perf_clock: Callable[[], float] | None = None,
        max_attr_len: int = 500,
    ) -> None:
        self.enabled = enabled
        self._clock = clock or time.time
        self._perf_clock = perf_clock or time.perf_counter
        self._max_attr_len = max_attr_len
        self._spans: list[Span] = []
        self._stack: list[Span] = []
        self._open_tools: dict[str, Span] = {}
        self._next_id = 1
        self._turn_seq = 0
        self._anon_tool_seq = 0

    @classmethod
    def from_env(cls, **kwargs: Any) -> Tracer | None:
        """仅当 ``GAOCLAW_TRACE`` 打开时才创建；否则返回 ``None``（零开销）。"""
        return cls(**kwargs) if trace_enabled_from_env() else None

    @property
    def spans(self) -> list[Span]:
        return list(self._spans)

    @property
    def open_spans(self) -> list[Span]:
        return [*self._stack, *self._open_tools.values()]

    def as_listener(self) -> Callable[[dict[str, Any]], None]:
        """可直接传给 ``session.subscribe(...)`` 的同步监听器。"""
        return self.handle

    def handle(self, event: dict[str, Any]) -> None:
        if not self.enabled:
            return
        try:
            event_type = event.get("type") if isinstance(event, dict) else None
            handler = _HANDLERS.get(cast(str, event_type))
            if handler is not None:
                handler(self, event)
        except Exception:
            logger.warning("trace 采集失败，已忽略该事件", exc_info=True)

    # ---- 事件处理 -------------------------------------------------------

    def _on_agent_start(self, event: dict[str, Any]) -> None:
        self._turn_seq = 0
        self._start_span(
            "agent",
            "agent",
            {"run_id": event.get("runId"), "session_id": event.get("sessionId")},
        )

    def _on_agent_end(self, event: dict[str, Any]) -> None:
        self._close_open_tools()
        self._close_span("agent")

    def _on_turn_start(self, event: dict[str, Any]) -> None:
        self._turn_seq += 1
        turn_id = event.get("turnId") or self._turn_seq
        self._start_span("turn", f"turn#{turn_id}", {"turn_id": turn_id})

    def _on_turn_end(self, event: dict[str, Any]) -> None:
        self._close_open_tools()
        attributes: dict[str, Any] = {}
        tool_results = event.get("toolResults")
        if isinstance(tool_results, list):
            attributes["tool_result_count"] = len(tool_results)
        stop_reason = _field(event.get("message"), "stop_reason")
        if stop_reason:
            attributes["stop_reason"] = stop_reason
        self._close_span("turn", attributes=attributes)

    def _on_message_start(self, event: dict[str, Any]) -> None:
        message = event.get("message")
        if _field(message, "role") != "assistant":
            # 用户消息和工具结果消息也会走 message_start，它们不是一次 LLM 调用。
            return
        attributes = {"model": _field(message, "model"), "provider": _field(message, "provider")}
        existing = self._open_of_kind("llm_call")
        if existing is not None:
            # 流式实现可能对同一次调用先发 partial 再发 final 的 message_start。
            existing.attributes.update({k: v for k, v in attributes.items() if v})
            return
        self._start_span("llm_call", "llm_call", attributes)

    def _on_message_end(self, event: dict[str, Any]) -> None:
        message = event.get("message")
        if _field(message, "role") != "assistant":
            return
        self._close_span(
            "llm_call",
            attributes=_llm_attributes(message),
            error_message=_field(message, "error_message"),
        )

    def _on_tool_execution_start(self, event: dict[str, Any]) -> None:
        key = event.get("toolCallId")
        if not key:
            self._anon_tool_seq += 1
            key = f"anon-{self._anon_tool_seq}"
        if key in self._open_tools:
            return
        args = event.get("args")
        attributes: dict[str, Any] = {
            "tool_name": event.get("toolName"),
            "tool_call_id": key,
            "arguments": self._truncate(args),
        }
        target = _tool_target(args)
        if target:
            attributes["target"] = target
        self._open_tools[key] = self._start_span("tool_call", "tool_call", attributes, track_stack=False)

    def _on_tool_execution_end(self, event: dict[str, Any]) -> None:
        key = event.get("toolCallId")
        span = self._open_tools.pop(key, None) if key else None
        if span is None:
            # 没有配对的 start 也要留下记录，不能丢数据。
            span = self._start_span(
                "tool_call",
                "tool_call",
                {"tool_name": event.get("toolName"), "tool_call_id": key},
                track_stack=False,
            )
        is_error = bool(event.get("isError"))
        span.attributes.update({"is_error": is_error, "result": self._truncate(event.get("result"))})
        self._finish(span, status="error" if is_error else "ok")

    # ---- span 生命周期 --------------------------------------------------

    def _start_span(
        self,
        kind: SpanKind,
        name: str,
        attributes: dict[str, Any] | None = None,
        *,
        track_stack: bool = True,
    ) -> Span:
        parent = self._resolve_parent(kind)
        if track_stack:
            self._close_above(parent)
        span = Span(
            span_id=self._next_id,
            parent_id=parent.span_id if parent is not None else None,
            name=name,
            kind=kind,
            started_at=self._clock(),
            attributes={k: v for k, v in (attributes or {}).items() if v is not None},
            _perf_started=self._perf_clock(),
        )
        self._next_id += 1
        self._spans.append(span)
        if track_stack:
            self._stack.append(span)
        return span

    def _close_span(
        self,
        kind: SpanKind,
        attributes: dict[str, Any] | None = None,
        error_message: str | None = None,
    ) -> Span:
        span = self._open_of_kind(kind)
        if span is None:
            name = f"turn#{self._turn_seq or 1}" if kind == "turn" else kind
            span = self._start_span(kind, name)
        if span in self._stack:
            self._close_above(span)
            self._stack.remove(span)
        if attributes:
            span.attributes.update({k: v for k, v in attributes.items() if v is not None})
        self._finish(span, status="error" if error_message else "ok", error_message=error_message)
        return span

    def _finish(self, span: Span, *, status: SpanStatus = "ok", error_message: str | None = None) -> None:
        span.ended_at = self._clock()
        span.duration_ms = max(0.0, (self._perf_clock() - span._perf_started) * 1000.0)
        span.status = status
        if error_message:
            span.error_message = error_message

    def _close_above(self, parent: Span | None) -> None:
        """关闭 parent 之上（更内层）的残留 span；乱序或截断事件在这里被收尾。"""
        keep = 0
        if parent is not None:
            try:
                keep = self._stack.index(parent) + 1
            except ValueError:
                keep = 0
        while len(self._stack) > keep:
            self._finish(self._stack.pop(), status="error", error_message="span not closed")

    def _close_open_tools(self, error_message: str = "span not closed") -> None:
        for span in self._open_tools.values():
            self._finish(span, status="error", error_message=error_message)
        self._open_tools.clear()

    def _open_of_kind(self, kind: str) -> Span | None:
        for span in reversed(self._stack):
            if span.kind == kind:
                return span
        return None

    def _resolve_parent(self, kind: str) -> Span | None:
        for candidate in _PARENT_KINDS[kind]:
            span = self._open_of_kind(candidate)
            if span is not None:
                return span
        return None

    # ---- 落盘 -----------------------------------------------------------

    def close_open_spans(self) -> int:
        """把仍开着的 span 用当前时间收尾并标 error，返回被收尾的数量。"""
        closed = len(self._stack) + len(self._open_tools)
        while self._stack:
            self._finish(self._stack.pop(), status="error", error_message="span not closed")
        self._close_open_tools()
        return closed

    def sorted_spans(self) -> list[Span]:
        return sorted(self._spans, key=lambda span: (span.started_at, span.span_id))

    def flush(self, path: str | Path | None = None) -> Path:
        """按 ``started_at`` 排序写 JSONL（一行一个 span），返回实际写入路径。"""
        self.close_open_spans()
        target = Path(path).expanduser() if path is not None else default_trace_file()
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("w", encoding="utf-8") as handle:
            for span in self.sorted_spans():
                handle.write(json.dumps(span.to_dict(), ensure_ascii=False) + "\n")
        return target

    # ---- 属性提取 -------------------------------------------------------

    def _truncate(self, value: Any) -> str | None:
        if value is None:
            return None
        if isinstance(value, str):
            text = value
        else:
            try:
                text = json.dumps(value, ensure_ascii=False, default=str)
            except Exception:
                text = repr(value)
        if len(text) <= self._max_attr_len:
            return text
        return text[: self._max_attr_len] + "…(truncated)"


def _field(obj: Any, name: str) -> Any:
    """同时兼容 dataclass 消息对象和构造出来的 dict 事件。"""
    if isinstance(obj, dict):
        return obj.get(name)
    return getattr(obj, name, None)


def _llm_attributes(message: Any) -> dict[str, Any]:
    usage = _field(message, "usage")
    cost = _field(usage, "cost")
    attributes: dict[str, Any] = {
        "model": _field(message, "model"),
        "provider": _field(message, "provider"),
        "stop_reason": _field(message, "stop_reason"),
        "response_id": _field(message, "response_id"),
        "usage": (
            {
                "input": _field(usage, "input") or 0,
                "output": _field(usage, "output") or 0,
                "total_tokens": _field(usage, "total_tokens") or 0,
                "cache_read": _field(usage, "cache_read") or 0,
                "cache_write": _field(usage, "cache_write") or 0,
            }
            if usage is not None
            else None
        ),
        "cost": _field(cost, "total") if cost is not None else None,
    }
    return {k: v for k, v in attributes.items() if v is not None}


def _tool_target(args: Any) -> str | None:
    if not isinstance(args, dict):
        return None
    for key in _TOOL_TARGET_KEYS:
        value = args.get(key)
        if isinstance(value, str) and value:
            return value
    return None


_HANDLERS: dict[str, Callable[[Tracer, dict[str, Any]], None]] = {
    "agent_start": Tracer._on_agent_start,
    "agent_end": Tracer._on_agent_end,
    "turn_start": Tracer._on_turn_start,
    "turn_end": Tracer._on_turn_end,
    "message_start": Tracer._on_message_start,
    "message_end": Tracer._on_message_end,
    "tool_execution_start": Tracer._on_tool_execution_start,
    "tool_execution_end": Tracer._on_tool_execution_end,
}


_atexit_targets: list[tuple[Tracer, Path]] = []
_atexit_installed = False


def install_atexit_flush(tracer: Tracer, path: str | Path | None = None) -> None:
    """登记退出时落盘；多个会话共用同一个 atexit 钩子。"""
    global _atexit_installed
    target = Path(path).expanduser() if path is not None else default_trace_file()
    _atexit_targets.append((tracer, target))
    if not _atexit_installed:
        atexit.register(_flush_all_at_exit)
        _atexit_installed = True


def flush_all() -> list[Path]:
    """立刻落盘所有已登记的 tracer（正常退出走 atexit，这里供显式调用）。"""
    written: list[Path] = []
    for tracer, path in list(_atexit_targets):
        try:
            written.append(tracer.flush(path))
        except Exception:
            logger.warning("trace 落盘失败: %s", path, exc_info=True)
    return written


def _flush_all_at_exit() -> None:
    flush_all()
