from __future__ import annotations

"""
用量报告：把账本渲染成对齐的表格。

用法：
    python -m coding_agent.usage_report --by model
    python -m coding_agent.usage_report --by day --file /path/to/usage.jsonl
"""

import argparse
import unicodedata
from typing import Sequence

from ai.usage import AggregateBy, UsageLedger

from .console import ensure_utf8_console

_HEADER: tuple[str, ...] = ("分组", "调用次数", "输入 token", "输出 token", "缓存读", "缓存写", "成本(USD)")
_TOTAL_FIELDS: tuple[str, ...] = (
    "input_tokens",
    "output_tokens",
    "cache_read_tokens",
    "cache_write_tokens",
    "total_tokens",
)


def _display_width(text: str) -> int:
    """按终端显示宽度算长度：CJK 全角字符占两列，否则表格会歪。"""
    return sum(2 if unicodedata.east_asian_width(char) in {"W", "F"} else 1 for char in text)


def _pad(text: str, width: int, *, right: bool = False) -> str:
    gap = width - _display_width(text)
    if gap <= 0:
        return text
    return " " * gap + text if right else text + " " * gap


def _format_table(header: Sequence[str], rows: Sequence[Sequence[str]]) -> str:
    widths = [max(_display_width(row[index]) for row in (header, *rows)) for index in range(len(header))]
    lines = [" | ".join(_pad(cell, widths[i], right=i > 0) for i, cell in enumerate(header)).rstrip()]
    lines.append("-+-".join("-" * width for width in widths))
    for row in rows:
        lines.append(" | ".join(_pad(cell, widths[i], right=i > 0) for i, cell in enumerate(row)).rstrip())
    return "\n".join(lines)


def render_report(ledger: UsageLedger, by: AggregateBy = "model") -> str:
    """渲染一张按 `by` 分组的成本表，末行是总计。"""
    groups = ledger.aggregate(by)
    totals = {"calls": 0, **{name: 0 for name in _TOTAL_FIELDS}, "cost_usd": 0.0}

    rows: list[list[str]] = []
    for key, bucket in sorted(groups.items(), key=lambda item: (-item[1]["cost_usd"], item[0])):
        totals["calls"] += int(bucket["calls"])
        for name in _TOTAL_FIELDS:
            totals[name] += int(bucket[name])
        totals["cost_usd"] = round(totals["cost_usd"] + float(bucket["cost_usd"]), 6)
        rows.append(
            [
                key,
                str(bucket["calls"]),
                str(bucket["input_tokens"]),
                str(bucket["output_tokens"]),
                str(bucket["cache_read_tokens"]),
                str(bucket["cache_write_tokens"]),
                f"{float(bucket['cost_usd']):.6f}",
            ]
        )

    rows.append(
        [
            "总计",
            str(totals["calls"]),
            str(totals["input_tokens"]),
            str(totals["output_tokens"]),
            str(totals["cache_read_tokens"]),
            str(totals["cache_write_tokens"]),
            f"{float(totals['cost_usd']):.6f}",
        ]
    )
    return _format_table(_HEADER, rows)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="GaoClaw 用量成本报告")
    parser.add_argument("--by", choices=["model", "day", "session"], default="model", help="分组维度")
    parser.add_argument("--file", default=None, help="账本路径（默认 ~/.gaoclaw/usage.jsonl）")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    ensure_utf8_console()
    args = build_parser().parse_args(list(argv) if argv is not None else None)
    ledger = UsageLedger(args.file) if args.file else UsageLedger()
    print(render_report(ledger, by=args.by))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
