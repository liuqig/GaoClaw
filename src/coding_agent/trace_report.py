from __future__ import annotations

"""
Trace 回看：把 ``Tracer.flush`` 写出的 JSONL 渲染成缩进树 + 一行总览。

用法：
    python -m coding_agent.trace_report [--file <path>]
"""

import argparse
import json
import logging
import sys
from pathlib import Path
from typing import Sequence

from .console import ensure_utf8_console
from .trace import Span, default_trace_file

logger = logging.getLogger(__name__)

_CONNECTOR_LAST = "└─ "
_CONNECTOR_MID = "├─ "
_INDENT_LAST = "   "
_INDENT_MID = "│  "


def _label(span: Span) -> str:
    if span.kind == "llm_call":
        model = span.attributes.get("model")
        return f"llm_call  {model}" if model else "llm_call"
    if span.kind == "tool_call":
        parts = ["tool_call"]
        tool_name = span.attributes.get("tool_name")
        target = span.attributes.get("target")
        if tool_name:
            parts.append(str(tool_name))
        if target:
            parts.append(str(target))
        return "  ".join(parts)
    return span.name or span.kind


def _format_span(span: Span) -> str:
    parts = [_label(span), f"{span.duration_ms:.1f}ms"]
    if span.kind == "llm_call":
        usage = span.attributes.get("usage")
        if isinstance(usage, dict):
            parts.append(f"{int(usage.get('input') or 0)}in/{int(usage.get('output') or 0)}out")
        cost = span.attributes.get("cost")
        if isinstance(cost, (int, float)):
            parts.append(f"${float(cost):.6f}")
    if span.status == "error":
        suffix = f"[ERROR] {span.error_message}" if span.error_message else "[ERROR]"
        parts.append(suffix)
    else:
        parts.append("[ok]")
    return "  ".join(parts)


def render_tree(spans: Sequence[Span]) -> str:
    """把 span 列表渲染成缩进树；父 span 缺失的孤儿 span 会作为根渲染，不丢数据。"""
    if not spans:
        return ""
    ordered = sorted(spans, key=lambda span: (span.started_at, span.span_id))
    known_ids = {span.span_id for span in ordered}
    children: dict[int | None, list[Span]] = {}
    for span in ordered:
        parent_id = span.parent_id if span.parent_id in known_ids else None
        children.setdefault(parent_id, []).append(span)

    lines: list[str] = []
    seen: set[int] = set()

    def _walk(span: Span, prefix: str, is_last: bool, is_root: bool) -> None:
        if span.span_id in seen:
            return
        seen.add(span.span_id)
        if is_root:
            lines.append(_format_span(span))
            child_prefix = ""
        else:
            lines.append(prefix + (_CONNECTOR_LAST if is_last else _CONNECTOR_MID) + _format_span(span))
            child_prefix = prefix + (_INDENT_LAST if is_last else _INDENT_MID)
        kids = children.get(span.span_id, [])
        for index, kid in enumerate(kids):
            _walk(kid, child_prefix, index == len(kids) - 1, False)

    roots = children.get(None, [])
    for root in roots:
        _walk(root, "", True, True)
    return "\n".join(lines)


def summarize(spans: Sequence[Span]) -> str:
    """一行总览：span 数、墙钟耗时、调用次数、token、成本、错误数。"""
    if not spans:
        return "spans=0  duration=0.0ms  llm_calls=0  tool_calls=0  tokens=0  cost=$0.000000  errors=0"

    started = min(span.started_at for span in spans)
    ended = max(span.ended_at if span.ended_at is not None else span.started_at for span in spans)
    llm_calls = [span for span in spans if span.kind == "llm_call"]
    tool_calls = [span for span in spans if span.kind == "tool_call"]

    tokens_in = 0
    tokens_out = 0
    cost = 0.0
    for span in llm_calls:
        usage = span.attributes.get("usage")
        if isinstance(usage, dict):
            tokens_in += int(usage.get("input") or 0)
            tokens_out += int(usage.get("output") or 0)
        raw_cost = span.attributes.get("cost")
        if isinstance(raw_cost, (int, float)):
            cost += float(raw_cost)
    errors = sum(1 for span in spans if span.status == "error")

    return (
        f"spans={len(spans)}  duration={(ended - started) * 1000.0:.1f}ms  "
        f"llm_calls={len(llm_calls)}  tool_calls={len(tool_calls)}  "
        f"tokens={tokens_in + tokens_out}  cost=${cost:.6f}  errors={errors}"
    )


def load_spans(path: str | Path) -> list[Span]:
    """读 JSONL；空行和坏行跳过，不因为一行脏数据丢掉整个 trace。"""
    spans: list[Span] = []
    for line in Path(path).expanduser().read_text(encoding="utf-8").splitlines():
        text = line.strip()
        if not text:
            continue
        try:
            spans.append(Span.from_dict(json.loads(text)))
        except Exception:
            logger.warning("跳过无法解析的 trace 行: %s", text[:120])
    return spans


def main(argv: Sequence[str] | None = None) -> int:
    ensure_utf8_console()
    parser = argparse.ArgumentParser(prog="python -m coding_agent.trace_report", description="渲染 GaoClaw trace 树")
    parser.add_argument("--file", default=None, help="trace JSONL 路径，默认取 GAOCLAW_TRACE_FILE 或 ~/.gaoclaw/trace.jsonl")
    args = parser.parse_args(argv)

    path = Path(args.file).expanduser() if args.file else default_trace_file()
    if not path.exists():
        print(f"trace 文件不存在: {path}", file=sys.stderr)
        return 1

    spans = load_spans(path)
    if not spans:
        print(f"trace 文件为空: {path}", file=sys.stderr)
        return 1

    print(render_tree(spans))
    print()
    print(summarize(spans))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
