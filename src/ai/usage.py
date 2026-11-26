from __future__ import annotations

"""
用量账本：把每次 LLM 调用的 token/成本追加成 JSONL，供 `usage_report` 汇总。

落盘位置默认 `~/.gaoclaw/usage.jsonl`（全局账本：跨项目、跨会话的成本才看得全），
可用环境变量 `GAOCLAW_USAGE_FILE` 覆盖（测试指向临时目录）。
"""

import json
import logging
import os
import threading
from dataclasses import asdict, dataclass, fields
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Literal

logger = logging.getLogger("gaoclaw.ai.usage")

USAGE_FILE_ENV_VAR = "GAOCLAW_USAGE_FILE"
DEFAULT_USAGE_DIRNAME = ".gaoclaw"
DEFAULT_USAGE_FILENAME = "usage.jsonl"

AggregateBy = Literal["model", "day", "session"]

# aggregate() 里逐组累加的整数字段。
_TOTAL_FIELDS: tuple[str, ...] = (
    "input_tokens",
    "output_tokens",
    "cache_read_tokens",
    "cache_write_tokens",
    "total_tokens",
)

_AGGREGATE_DIMENSIONS: tuple[str, ...] = ("model", "day", "session")

# 读盘时的字段类型，用来把「JSON 能解析但类型不对」的行识别成坏行。
_FIELD_CASTERS: dict[str, Callable[[Any], Any]] = {
    "ts": float,
    "session_id": str,
    "provider": str,
    "model": str,
    "input_tokens": int,
    "output_tokens": int,
    "cache_read_tokens": int,
    "cache_write_tokens": int,
    "total_tokens": int,
    "cost_usd": float,
    "latency_ms": float,
    "stop_reason": str,
}


def default_usage_path() -> Path:
    """解析账本路径：`GAOCLAW_USAGE_FILE` 优先，否则 `~/.gaoclaw/usage.jsonl`。"""
    override = os.environ.get(USAGE_FILE_ENV_VAR)
    if override:
        return Path(override).expanduser()
    return Path.home() / DEFAULT_USAGE_DIRNAME / DEFAULT_USAGE_FILENAME


@dataclass
class UsageRecord:
    """一次 LLM 调用的用量快照。"""

    ts: float = 0.0
    session_id: str = ""
    provider: str = ""
    model: str = ""
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    total_tokens: int = 0
    cost_usd: float = 0.0
    latency_ms: float = 0.0
    stop_reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "UsageRecord":
        """按字段名与类型重建记录；多余键忽略，缺省键用默认值，类型不对抛 ValueError。"""
        payload: dict[str, Any] = {}
        for field_ in fields(cls):
            if field_.name not in raw:
                continue
            caster = _FIELD_CASTERS[field_.name]
            try:
                payload[field_.name] = caster(raw[field_.name])
            except (TypeError, ValueError) as exc:
                raise ValueError(f"字段 {field_.name} 的值非法：{raw[field_.name]!r}") from exc
        return cls(**payload)


class UsageLedger:
    """JSONL 账本：一行一条记录，追加写。"""

    def __init__(self, path: str | Path | None = None) -> None:
        self.path = Path(path).expanduser() if path is not None else default_usage_path()
        # 同一进程里多个协程/线程可能同时写一次运行，用线程锁保护「写一行 + flush」。
        # 线程锁而非 asyncio.Lock：账本实例可能被不同事件循环（多次 asyncio.run）复用。
        self._lock = threading.Lock()
        # 最近一次 load_all() 跳过的坏行数。
        self.skipped_lines = 0

    def record(self, record: UsageRecord) -> None:
        """追加一条记录；每行一次 write + flush，避免多条记录交错。"""
        line = json.dumps(record.to_dict(), ensure_ascii=False)
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a", encoding="utf-8") as handle:
                handle.write(line + "\n")
                handle.flush()

    def load_all(self) -> list[UsageRecord]:
        """读回全部记录；坏行跳过并计入 `skipped_lines`，不因一行坏而全崩。"""
        self.skipped_lines = 0
        if not self.path.is_file():
            return []

        records: list[UsageRecord] = []
        with self.path.open("r", encoding="utf-8") as handle:
            for line_no, line in enumerate(handle, start=1):
                text = line.strip()
                if not text:
                    continue
                try:
                    raw = json.loads(text)
                    if not isinstance(raw, dict):
                        raise ValueError(f"记录必须是 JSON 对象，实际是 {type(raw).__name__}")
                    records.append(UsageRecord.from_dict(raw))
                except Exception as exc:
                    self.skipped_lines += 1
                    logger.warning("跳过损坏的用量记录 path=%s line=%d: %s", self.path, line_no, exc)
        return records

    def aggregate(self, by: AggregateBy = "model") -> dict[str, dict[str, Any]]:
        """按 model/day/session 分组汇总调用次数、token 与成本。"""
        if by not in _AGGREGATE_DIMENSIONS:
            raise ValueError(f"不支持的分组维度 {by!r}，可选值：{' / '.join(_AGGREGATE_DIMENSIONS)}")

        groups: dict[str, dict[str, Any]] = {}
        for record in self.load_all():
            key = group_key(record, by)
            bucket = groups.get(key)
            if bucket is None:
                bucket = {"calls": 0, **{name: 0 for name in _TOTAL_FIELDS}, "cost_usd": 0.0}
                groups[key] = bucket
            bucket["calls"] += 1
            for name in _TOTAL_FIELDS:
                bucket[name] += int(getattr(record, name) or 0)
            bucket["cost_usd"] = round(bucket["cost_usd"] + float(record.cost_usd or 0.0), 6)
        return groups


def group_key(record: UsageRecord, by: AggregateBy) -> str:
    """计算一条记录的分组键；`day` 按 UTC 日期切分，避免随本机时区漂移。"""
    if by == "model":
        return record.model or "<unknown>"
    if by == "day":
        return datetime.fromtimestamp(float(record.ts or 0.0), tz=timezone.utc).strftime("%Y-%m-%d")
    if by == "session":
        return record.session_id or "<unknown>"
    raise ValueError(f"不支持的分组维度 {by!r}，可选值：model / day / session")
