from __future__ import annotations

"""
用量账本测试：JSONL 读写、坏行容错、分组汇总、并发安全，以及 AgentSession 的落账链路。
"""

import asyncio
import json
import os
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from ai.providers import anthropic as anthropic_provider
from ai.types import Cost, Model
from ai.usage import DEFAULT_USAGE_DIRNAME, DEFAULT_USAGE_FILENAME, USAGE_FILE_ENV_VAR, UsageLedger, UsageRecord
from coding_agent.agent_session import AgentSession
from coding_agent.types import AgentSessionOptions


def make_record(**overrides: Any) -> UsageRecord:
    payload: dict[str, Any] = {
        "ts": 1_700_000_000.0,
        "session_id": "s1",
        "provider": "anthropic",
        "model": "claude-sonnet-4-5",
        "input_tokens": 1_000,
        "output_tokens": 500,
        "cache_read_tokens": 200,
        "cache_write_tokens": 100,
        "total_tokens": 1_800,
        "cost_usd": 0.010335,
        "latency_ms": 123.4,
        "stop_reason": "stop",
    }
    payload.update(overrides)
    return UsageRecord(**payload)


class UsageLedgerPathTests(unittest.TestCase):
    def test_env_var_overrides_default_path(self) -> None:
        with patch.dict(os.environ, {USAGE_FILE_ENV_VAR: "C:/tmp/custom-usage.jsonl"}):
            self.assertEqual(UsageLedger().path, Path("C:/tmp/custom-usage.jsonl"))

    def test_default_path_is_under_home(self) -> None:
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop(USAGE_FILE_ENV_VAR, None)
            with patch("pathlib.Path.home", return_value=Path("C:/fake-home")):
                expected = Path("C:/fake-home") / DEFAULT_USAGE_DIRNAME / DEFAULT_USAGE_FILENAME
                self.assertEqual(UsageLedger().path, expected)

    def test_explicit_path_wins_over_env(self) -> None:
        with patch.dict(os.environ, {USAGE_FILE_ENV_VAR: "C:/tmp/env.jsonl"}):
            self.assertEqual(UsageLedger("C:/tmp/explicit.jsonl").path, Path("C:/tmp/explicit.jsonl"))


class UsageLedgerStorageTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.path = Path(self._tmp.name) / "nested" / "usage.jsonl"

    def test_record_creates_parent_directories_and_appends_jsonl(self) -> None:
        ledger = UsageLedger(self.path)
        ledger.record(make_record())
        ledger.record(make_record(model="gpt-4o-mini", cost_usd=0.0005))

        lines = self.path.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(lines), 2)
        self.assertEqual(json.loads(lines[0])["model"], "claude-sonnet-4-5")

        loaded = ledger.load_all()
        self.assertEqual(len(loaded), 2)
        self.assertEqual(loaded[1].model, "gpt-4o-mini")
        self.assertEqual(loaded[0].total_tokens, 1_800)
        self.assertEqual(loaded[0].latency_ms, 123.4)

    def test_non_ascii_values_are_written_unescaped(self) -> None:
        ledger = UsageLedger(self.path)
        ledger.record(make_record(model="模型-中文"))
        self.assertIn("模型-中文", self.path.read_text(encoding="utf-8"))

    def test_load_all_on_missing_file_returns_empty(self) -> None:
        ledger = UsageLedger(self.path)
        self.assertEqual(ledger.load_all(), [])
        self.assertEqual(ledger.skipped_lines, 0)

    def test_corrupt_lines_are_skipped_and_counted(self) -> None:
        ledger = UsageLedger(self.path)
        ledger.record(make_record())
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8") as handle:
            handle.write("{not json}\n")
            handle.write("[1, 2, 3]\n")
            handle.write("\n")
            handle.write('{"ts": "not-a-number", "session_id": "s1"}\n')
        ledger.record(make_record(model="gpt-4o-mini"))

        loaded = ledger.load_all()
        self.assertEqual([record.model for record in loaded], ["claude-sonnet-4-5", "gpt-4o-mini"])
        self.assertEqual(ledger.skipped_lines, 3)

    def test_aggregate_by_model(self) -> None:
        ledger = UsageLedger(self.path)
        ledger.record(make_record())
        ledger.record(make_record(cost_usd=0.0005))
        ledger.record(make_record(model="gpt-4o-mini", input_tokens=10, output_tokens=5, total_tokens=15, cost_usd=0.001))

        groups = ledger.aggregate("model")
        self.assertEqual(set(groups), {"claude-sonnet-4-5", "gpt-4o-mini"})
        self.assertEqual(groups["claude-sonnet-4-5"]["calls"], 2)
        self.assertEqual(groups["claude-sonnet-4-5"]["input_tokens"], 2_000)
        self.assertEqual(groups["claude-sonnet-4-5"]["total_tokens"], 3_600)
        self.assertEqual(groups["claude-sonnet-4-5"]["cost_usd"], 0.010835)
        self.assertEqual(groups["gpt-4o-mini"]["calls"], 1)
        self.assertEqual(groups["gpt-4o-mini"]["output_tokens"], 5)

    def test_aggregate_by_day_uses_utc(self) -> None:
        ledger = UsageLedger(self.path)
        first = datetime(2024, 3, 1, 23, 30, tzinfo=timezone.utc).timestamp()
        second = datetime(2024, 3, 2, 1, 15, tzinfo=timezone.utc).timestamp()
        ledger.record(make_record(ts=first))
        ledger.record(make_record(ts=second))

        groups = ledger.aggregate("day")
        self.assertEqual(set(groups), {"2024-03-01", "2024-03-02"})
        self.assertEqual(groups["2024-03-01"]["calls"], 1)

    def test_aggregate_by_session(self) -> None:
        ledger = UsageLedger(self.path)
        ledger.record(make_record(session_id="a"))
        ledger.record(make_record(session_id="b"))
        ledger.record(make_record(session_id="a"))

        groups = ledger.aggregate("session")
        self.assertEqual(groups["a"]["calls"], 2)
        self.assertEqual(groups["b"]["calls"], 1)

    def test_aggregate_rejects_unknown_dimension(self) -> None:
        with self.assertRaises(ValueError):
            UsageLedger(self.path).aggregate("provider")  # type: ignore[arg-type]

    def test_concurrent_thread_writes_do_not_interleave(self) -> None:
        ledger = UsageLedger(self.path)
        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(lambda index: ledger.record(make_record(session_id=f"s{index}")), range(400)))

        lines = self.path.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(lines), 400)
        for line in lines:
            json.loads(line)
        self.assertEqual(len(ledger.load_all()), 400)

    def test_concurrent_coroutine_writes_do_not_interleave(self) -> None:
        ledger = UsageLedger(self.path)

        async def write(index: int) -> None:
            await asyncio.sleep(0)
            ledger.record(make_record(session_id=f"s{index}"))

        async def main() -> None:
            await asyncio.gather(*(write(index) for index in range(50)))

        asyncio.run(main())
        self.assertEqual(len(ledger.load_all()), 50)


SONNET_PRICES = Cost(input=3.0, output=15.0, cache_read=0.3, cache_write=3.75)

ANTHROPIC_SSE = [
    "event: message_start",
    'data: {"type":"message_start","message":{"id":"msg_e2e","usage":'
    '{"input_tokens":1200,"cache_read_input_tokens":800,"cache_creation_input_tokens":400,"output_tokens":1}}}',
    "",
    "event: content_block_start",
    'data: {"index":0,"content_block":{"type":"text","text":""}}',
    "",
    "event: content_block_delta",
    'data: {"index":0,"delta":{"type":"text_delta","text":"hello back"}}',
    "",
    "event: content_block_stop",
    'data: {"index":0}',
    "",
    "event: message_delta",
    'data: {"delta":{"stop_reason":"end_turn"},"usage":{"output_tokens":250}}',
]


class _FakeResponse:
    def __init__(self, lines: list[str]) -> None:
        self._lines = lines

    def raise_for_status(self) -> None:
        return None

    async def aiter_lines(self):
        for line in self._lines:
            yield line


class _FakeStreamContext:
    def __init__(self, response: _FakeResponse) -> None:
        self._response = response

    async def __aenter__(self) -> _FakeResponse:
        return self._response

    async def __aexit__(self, *exc_info: Any) -> bool:
        return False


class _FakeAsyncClient:
    def __init__(self, response: _FakeResponse) -> None:
        self._response = response

    async def __aenter__(self) -> "_FakeAsyncClient":
        return self

    async def __aexit__(self, *exc_info: Any) -> bool:
        return False

    def stream(self, *args: Any, **kwargs: Any) -> _FakeStreamContext:
        return _FakeStreamContext(self._response)


def make_model() -> Model:
    return Model(
        id="claude-sonnet-4-5",
        name="Claude Sonnet 4.5",
        api="anthropic-messages",
        provider="anthropic",
        base_url="https://example.invalid",
        reasoning=False,
        input=["text"],
        context_window=200_000,
        max_tokens=8_192,
        cost=SONNET_PRICES,
    )


class AgentSessionLedgerIntegrationTests(unittest.IsolatedAsyncioTestCase):
    def _make_session(self, tmp: Path, ledger_path: Path) -> AgentSession:
        env = {USAGE_FILE_ENV_VAR: str(ledger_path), "ANTHROPIC_API_KEY": "test-key"}
        patcher = patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)
        session = AgentSession(
            AgentSessionOptions(model=make_model(), workspace_dir=tmp / "ws", system_prompt="be nice")
        )
        self.addCleanup(session.close)
        return session

    async def _run_prompt(self, session: AgentSession) -> None:
        response = _FakeResponse(ANTHROPIC_SSE)
        with patch.object(anthropic_provider.httpx, "AsyncClient", lambda *a, **k: _FakeAsyncClient(response)):
            await session.prompt("hello")

    async def test_prompt_writes_one_ledger_record_with_cost(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp = Path(tmp_dir)
            ledger_path = tmp / "usage.jsonl"
            session = self._make_session(tmp, ledger_path)

            await self._run_prompt(session)

            usage = session.last_usage
            self.assertIsNotNone(usage)
            assert usage is not None
            self.assertGreater(usage["cost"]["total"], 0.0)
            self.assertEqual(session.cumulative_usage["total_cost"], 0.00909)

            records = UsageLedger(ledger_path).load_all()
            self.assertEqual(len(records), 1)
            record = records[0]
            self.assertEqual(record.session_id, session.session_id)
            self.assertEqual(record.provider, "anthropic")
            self.assertEqual(record.model, "claude-sonnet-4-5")
            self.assertEqual(record.input_tokens, 1_200)
            self.assertEqual(record.output_tokens, 250)
            self.assertEqual(record.cache_read_tokens, 800)
            self.assertEqual(record.cache_write_tokens, 400)
            self.assertEqual(record.total_tokens, 2_650)
            self.assertEqual(record.cost_usd, 0.00909)
            self.assertEqual(record.stop_reason, "stop")
            self.assertGreaterEqual(record.latency_ms, 0.0)

    async def test_ledger_failure_does_not_break_the_conversation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp = Path(tmp_dir)
            session = self._make_session(tmp, tmp / "usage.jsonl")

            with patch.object(session.usage_ledger, "record", side_effect=OSError("disk full")):
                with self.assertLogs("xingclaw.coding_agent.session", level="WARNING") as captured:
                    await self._run_prompt(session)

            self.assertTrue(any("disk full" in line for line in captured.output))
            self.assertEqual(len(session.messages), 2)
            self.assertGreater(session.cumulative_usage["total_cost"], 0.0)


if __name__ == "__main__":
    unittest.main()
