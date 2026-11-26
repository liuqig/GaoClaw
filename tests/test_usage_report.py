from __future__ import annotations

"""
用量报告与 --show-cost 的测试：表格渲染、CLI 入口、runner 的汇总行。
"""

import io
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, Mock, patch

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from ai.types import AssistantMessage, Cost, Usage
from ai.usage import UsageLedger, UsageRecord
from coding_agent import usage_report
from coding_agent.cli import build_parser, main as cli_main
from coding_agent.runner import RunOptions, run, run_interactive, run_print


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
        "latency_ms": 100.0,
        "stop_reason": "stop",
    }
    payload.update(overrides)
    return UsageRecord(**payload)


class RenderReportTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.ledger = UsageLedger(Path(self._tmp.name) / "usage.jsonl")

    def test_report_has_header_group_rows_and_total(self) -> None:
        self.ledger.record(make_record())
        self.ledger.record(make_record(model="gpt-4o-mini", input_tokens=10, output_tokens=5, total_tokens=15, cost_usd=0.001))

        lines = usage_report.render_report(self.ledger, by="model").splitlines()
        self.assertIn("分组", lines[0])
        self.assertIn("成本(USD)", lines[0])
        self.assertIn("claude-sonnet-4-5", lines[2])
        self.assertIn("gpt-4o-mini", lines[3])
        self.assertTrue(lines[4].startswith("总计"))
        self.assertIn("0.011335", lines[4])

    def test_rows_are_sorted_by_cost_descending(self) -> None:
        self.ledger.record(make_record(cost_usd=0.001, model="cheap"))
        self.ledger.record(make_record(cost_usd=0.5, model="pricey"))
        lines = usage_report.render_report(self.ledger, by="model").splitlines()
        self.assertTrue(lines[2].startswith("pricey"))
        self.assertTrue(lines[3].startswith("cheap"))

    def test_columns_stay_aligned_with_cjk_and_ascii(self) -> None:
        self.ledger.record(make_record(model="中文模型-长名字"))
        self.ledger.record(make_record(model="x"))
        lines = usage_report.render_report(self.ledger, by="model").splitlines()
        body = [line for line in lines if line.strip() and "-+-" not in line]
        self.assertEqual(len({line.count(" | ") for line in body}), 1)

    def test_report_aggregates_by_day_and_session(self) -> None:
        self.ledger.record(make_record(session_id="alpha"))
        self.ledger.record(make_record(session_id="beta"))
        self.assertIn("2023-11-14", usage_report.render_report(self.ledger, by="day"))
        by_session = usage_report.render_report(self.ledger, by="session")
        self.assertIn("alpha", by_session)
        self.assertIn("beta", by_session)

    def test_empty_ledger_still_renders_a_table(self) -> None:
        report = usage_report.render_report(self.ledger, by="model")
        self.assertIn("总计", report)
        self.assertIn("0.000000", report)

    def test_cli_entry_renders_from_file(self) -> None:
        self.ledger.record(make_record())
        buffer = io.StringIO()
        with redirect_stdout(buffer):
            code = usage_report.main(["--by", "model", "--file", str(self.ledger.path)])
        self.assertEqual(code, 0)
        self.assertIn("claude-sonnet-4-5", buffer.getvalue())

    def test_cli_entry_defaults_to_model_grouping(self) -> None:
        self.ledger.record(make_record())
        args = usage_report.build_parser().parse_args([])
        self.assertEqual(args.by, "model")
        self.assertIsNone(args.file)


class _CostSession:
    """只提供 runner 成本汇总所需接口的假 session。"""

    def __init__(self) -> None:
        self.session_id = "s1"
        self.messages: list[AssistantMessage] = []
        self.extension_commands: dict[str, Any] = {}
        self._listeners: list[Any] = []

    @property
    def cumulative_usage(self) -> dict[str, Any]:
        return {"input_tokens": 1_000, "output_tokens": 500, "total_tokens": 1_500, "total_cost": 0.00996}

    async def prompt(self, text: str, *, images: list[str] | None = None) -> list[Any]:
        _ = text, images
        self.messages.append(
            AssistantMessage(
                provider="anthropic",
                model="claude-sonnet-4-5",
                usage=Usage(input=1_000, output=500, total_tokens=1_500, cost=Cost(total=0.00996)),
            )
        )
        return []

    def subscribe(self, listener: Any) -> Any:
        self._listeners.append(listener)
        return lambda: self._listeners.remove(listener) if listener in self._listeners else None

    def close(self) -> None:
        return None


class ShowCostTests(unittest.IsolatedAsyncioTestCase):
    async def test_print_mode_prints_summary_when_enabled(self) -> None:
        outputs: list[str] = []
        await run_print(_CostSession(), "hi", output=outputs.append, show_tool_events=False, show_cost=True)
        summary = [line for line in outputs if line.startswith("[cost]")]
        self.assertEqual(len(summary), 1)
        self.assertIn("calls=1", summary[0])
        self.assertIn("total_tokens=1500", summary[0])
        self.assertIn("cost_usd=0.009960", summary[0])

    async def test_print_mode_stays_silent_when_disabled(self) -> None:
        outputs: list[str] = []
        await run_print(_CostSession(), "hi", output=outputs.append, show_tool_events=False)
        self.assertFalse([line for line in outputs if line.startswith("[cost]")])

    async def test_interactive_prints_summary_only_on_exit(self) -> None:
        outputs: list[str] = []
        inputs = iter(["hi", "exit"])
        await run_interactive(
            _CostSession(),
            input_fn=lambda _: next(inputs),
            output=outputs.append,
            show_tool_events=False,
            show_cost=True,
        )
        self.assertEqual(len([line for line in outputs if line.startswith("[cost]")]), 1)
        self.assertEqual(outputs[-2], "Bye.")

    async def test_run_options_forward_show_cost(self) -> None:
        outputs: list[str] = []
        await run(RunOptions(mode="print", session=_CostSession(), prompt="hi", output=outputs.append, show_cost=True))
        self.assertTrue([line for line in outputs if line.startswith("[cost]")])


class ShowCostCliTests(unittest.TestCase):
    def test_parser_flag_defaults_off(self) -> None:
        self.assertFalse(build_parser().parse_args([]).show_cost)

    def test_parser_flag_enables(self) -> None:
        self.assertTrue(build_parser().parse_args(["--show-cost"]).show_cost)

    def test_main_passes_show_cost_to_run_options(self) -> None:
        fake_session = Mock()
        fake_session.close = Mock()
        with patch("coding_agent.cli.create_agent_session", return_value=fake_session), patch(
            "coding_agent.cli.run", new_callable=AsyncMock
        ) as run_mock:
            code = cli_main(["--mode", "print", "--prompt", "hi", "--show-cost"])

        self.assertEqual(code, 0)
        options = run_mock.await_args.args[0]
        self.assertTrue(options.show_cost)


if __name__ == "__main__":
    unittest.main()
