from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from ai.types import AssistantMessage, Cost, Usage, UserMessage
from coding_agent import trace as trace_module
from coding_agent.factory import create_agent_session
from coding_agent.trace import Span, Tracer, trace_enabled_from_env
from coding_agent.trace_report import load_spans, render_tree, summarize
from coding_agent.types import CreateAgentSessionOptions


class FakeClock:
    """每次读取前进 10ms，保证 duration 恒为正且可预测。"""

    def __init__(self, start: float = 1000.0, step: float = 0.01) -> None:
        self._now = start
        self._step = step

    def __call__(self) -> float:
        value = self._now
        self._now += self._step
        return value


def make_tracer() -> Tracer:
    return Tracer(clock=FakeClock(), perf_clock=FakeClock(start=500.0))


def assistant_message(
    *,
    model: str = "claude-sonnet-4-5",
    input_tokens: int = 1200,
    output_tokens: int = 300,
    cost: float = 0.0081,
    stop_reason: str = "toolUse",
) -> AssistantMessage:
    return AssistantMessage(
        model=model,
        provider="anthropic",
        usage=Usage(
            input=input_tokens,
            output=output_tokens,
            total_tokens=input_tokens + output_tokens,
            cost=Cost(input=0.0036, output=0.0045, total=cost),
        ),
        stop_reason=stop_reason,
        response_id="resp_1",
    )


def happy_path_events() -> list[dict]:
    assistant = assistant_message()
    user = UserMessage(content="看看这个文件")
    return [
        {"type": "agent_start", "runId": "run_1", "sessionId": "sess_1"},
        {"type": "turn_start", "turnId": 1},
        {"type": "message_start", "message": user},
        {"type": "message_end", "message": user},
        {"type": "message_start", "message": assistant},
        {"type": "message_end", "message": assistant},
        {
            "type": "tool_execution_start",
            "toolCallId": "call_1",
            "toolName": "read",
            "args": {"path": "/path/to/file.py"},
        },
        {
            "type": "tool_execution_end",
            "toolCallId": "call_1",
            "toolName": "read",
            "result": {"content": [{"type": "text", "text": "print('hi')"}]},
            "isError": False,
        },
        {"type": "turn_end", "message": assistant, "toolResults": []},
        {"type": "agent_end", "messages": []},
    ]


def drive(events: list[dict]) -> Tracer:
    tracer = make_tracer()
    for event in events:
        tracer.handle(event)
    return tracer


def by_kind(spans: list[Span], kind: str) -> list[Span]:
    return [span for span in spans if span.kind == kind]


class TracerHierarchyTests(unittest.TestCase):
    def test_normal_sequence_builds_span_tree(self) -> None:
        tracer = drive(happy_path_events())
        spans = tracer.spans

        self.assertEqual([span.kind for span in spans], ["agent", "turn", "llm_call", "tool_call"])
        agent, turn, llm_call, tool_call = spans

        self.assertIsNone(agent.parent_id)
        self.assertEqual(turn.parent_id, agent.span_id)
        self.assertEqual(llm_call.parent_id, turn.span_id)
        self.assertEqual(tool_call.parent_id, turn.span_id)
        self.assertEqual(agent.name, "agent")
        self.assertEqual(turn.name, "turn#1")

        for span in spans:
            self.assertGreater(span.duration_ms, 0.0, span.name)
            self.assertIsNotNone(span.ended_at, span.name)
            self.assertEqual(span.status, "ok", span.name)
        self.assertEqual(tracer.open_spans, [])

    def test_llm_call_and_tool_call_attributes(self) -> None:
        spans = drive(happy_path_events()).spans
        llm_call = by_kind(spans, "llm_call")[0]
        tool_call = by_kind(spans, "tool_call")[0]

        self.assertEqual(llm_call.attributes["model"], "claude-sonnet-4-5")
        self.assertEqual(llm_call.attributes["provider"], "anthropic")
        self.assertEqual(llm_call.attributes["usage"]["input"], 1200)
        self.assertEqual(llm_call.attributes["usage"]["output"], 300)
        self.assertAlmostEqual(llm_call.attributes["cost"], 0.0081)
        self.assertEqual(llm_call.attributes["stop_reason"], "toolUse")

        self.assertEqual(tool_call.attributes["tool_name"], "read")
        self.assertEqual(tool_call.attributes["target"], "/path/to/file.py")
        self.assertFalse(tool_call.attributes["is_error"])
        self.assertIn("file.py", tool_call.attributes["arguments"])
        self.assertIn("print('hi')", tool_call.attributes["result"])

    def test_long_arguments_are_truncated(self) -> None:
        tracer = make_tracer()
        tracer.handle({"type": "agent_start"})
        tracer.handle({"type": "turn_start", "turnId": 1})
        tracer.handle(
            {
                "type": "tool_execution_start",
                "toolCallId": "call_big",
                "toolName": "write",
                "args": {"path": "/tmp/big.py", "content": "x" * 5000},
            }
        )
        tool_call = by_kind(tracer.spans, "tool_call")[0]
        self.assertLessEqual(len(tool_call.attributes["arguments"]), 500 + len("…(truncated)"))
        self.assertTrue(tool_call.attributes["arguments"].endswith("…(truncated)"))

    def test_user_message_start_is_not_an_llm_call(self) -> None:
        tracer = make_tracer()
        tracer.handle({"type": "agent_start"})
        tracer.handle({"type": "turn_start", "turnId": 1})
        tracer.handle({"type": "message_start", "message": UserMessage(content="hi")})
        tracer.handle({"type": "message_end", "message": UserMessage(content="hi")})
        self.assertEqual(by_kind(tracer.spans, "llm_call"), [])

    def test_parallel_tool_calls_stay_siblings(self) -> None:
        tracer = make_tracer()
        tracer.handle({"type": "agent_start"})
        tracer.handle({"type": "turn_start", "turnId": 1})
        tracer.handle({"type": "tool_execution_start", "toolCallId": "a", "toolName": "read", "args": {}})
        tracer.handle({"type": "tool_execution_start", "toolCallId": "b", "toolName": "ls", "args": {}})
        tracer.handle({"type": "tool_execution_end", "toolCallId": "b", "toolName": "ls", "result": "ok", "isError": False})
        tracer.handle({"type": "tool_execution_end", "toolCallId": "a", "toolName": "read", "result": "ok", "isError": False})

        turn = by_kind(tracer.spans, "turn")[0]
        tools = by_kind(tracer.spans, "tool_call")
        self.assertEqual(len(tools), 2)
        self.assertEqual([tool.parent_id for tool in tools], [turn.span_id, turn.span_id])
        self.assertEqual([tool.status for tool in tools], ["ok", "ok"])
        self.assertEqual([span.kind for span in tracer.open_spans], ["agent", "turn"])

    def test_tool_error_marks_span_error(self) -> None:
        tracer = make_tracer()
        tracer.handle({"type": "agent_start"})
        tracer.handle({"type": "turn_start", "turnId": 1})
        tracer.handle({"type": "tool_execution_start", "toolCallId": "e1", "toolName": "bash", "args": {"command": "false"}})
        tracer.handle({"type": "tool_execution_end", "toolCallId": "e1", "toolName": "bash", "result": "boom", "isError": True})
        tool_call = by_kind(tracer.spans, "tool_call")[0]
        self.assertEqual(tool_call.status, "error")
        self.assertTrue(tool_call.attributes["is_error"])


class TracerResilienceTests(unittest.TestCase):
    def test_truncated_stream_is_closed_as_error_on_flush(self) -> None:
        tracer = make_tracer()
        for event in [
            {"type": "agent_start", "runId": "run_1"},
            {"type": "turn_start", "turnId": 1},
            {"type": "message_start", "message": assistant_message()},
            {"type": "tool_execution_start", "toolCallId": "call_1", "toolName": "read", "args": {}},
        ]:
            tracer.handle(event)

        with tempfile.TemporaryDirectory() as tmp_dir:
            path = tracer.flush(Path(tmp_dir) / "trace.jsonl")
            self.assertTrue(path.exists())
            lines = [line for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]

        self.assertEqual(len(lines), 4)
        for line in lines:
            payload = json.loads(line)
            self.assertEqual(payload["status"], "error")
            self.assertEqual(payload["error_message"], "span not closed")
            self.assertIsNotNone(payload["ended_at"])
        self.assertEqual(tracer.open_spans, [])

    def test_end_without_start_keeps_the_data(self) -> None:
        tracer = make_tracer()
        tracer.handle({"type": "message_end", "message": assistant_message()})
        tracer.handle({"type": "tool_execution_end", "toolCallId": "ghost", "toolName": "read", "result": "x", "isError": False})

        spans = tracer.spans
        self.assertEqual([span.kind for span in spans], ["llm_call", "tool_call"])
        self.assertEqual(spans[0].attributes["usage"]["input"], 1200)
        self.assertEqual(spans[1].attributes["tool_name"], "read")
        self.assertEqual([span.status for span in spans], ["ok", "ok"])

    def test_new_turn_closes_stale_open_spans(self) -> None:
        tracer = make_tracer()
        tracer.handle({"type": "agent_start"})
        tracer.handle({"type": "turn_start", "turnId": 1})
        tracer.handle({"type": "message_start", "message": assistant_message()})
        tracer.handle({"type": "turn_start", "turnId": 2})

        turns = by_kind(tracer.spans, "turn")
        self.assertEqual([turn.name for turn in turns], ["turn#1", "turn#2"])
        self.assertEqual(turns[0].status, "error")
        self.assertEqual(turns[0].error_message, "span not closed")
        self.assertEqual(turns[1].parent_id, by_kind(tracer.spans, "agent")[0].span_id)
        self.assertEqual([span.kind for span in tracer.open_spans], ["agent", "turn"])

    def test_handle_never_raises(self) -> None:
        tracer = make_tracer()
        for event in [None, {}, {"type": "unknown"}, {"type": "message_start"}, 42]:
            tracer.handle(event)  # type: ignore[arg-type]
        self.assertEqual(tracer.spans, [])

    def test_disabled_tracer_ignores_events(self) -> None:
        tracer = Tracer(enabled=False, clock=FakeClock(), perf_clock=FakeClock(start=500.0))
        for event in happy_path_events():
            tracer.handle(event)
        self.assertEqual(tracer.spans, [])


class TraceReportTests(unittest.TestCase):
    def sample_spans(self) -> list[Span]:
        return [
            Span(span_id=1, parent_id=None, name="agent", kind="agent", started_at=0.0, ended_at=1.2345, duration_ms=1234.5),
            Span(span_id=2, parent_id=1, name="turn#1", kind="turn", started_at=0.1, ended_at=1.3, duration_ms=1200.3),
            Span(
                span_id=3,
                parent_id=2,
                name="llm_call",
                kind="llm_call",
                started_at=0.2,
                duration_ms=800.1,
                attributes={"model": "claude-sonnet-4-5", "usage": {"input": 1200, "output": 300}, "cost": 0.0081},
            ),
            Span(
                span_id=4,
                parent_id=2,
                name="tool_call",
                kind="tool_call",
                started_at=0.3,
                duration_ms=250.2,
                attributes={"tool_name": "read", "target": "/path/to/file.py"},
            ),
            Span(
                span_id=5,
                parent_id=2,
                name="tool_call",
                kind="tool_call",
                started_at=0.4,
                duration_ms=10.0,
                status="error",
                error_message="span not closed",
                attributes={"tool_name": "bash"},
            ),
        ]

    def test_render_tree_matches_expected_layout(self) -> None:
        expected = "\n".join(
            [
                "agent  1234.5ms  [ok]",
                "└─ turn#1  1200.3ms  [ok]",
                "   ├─ llm_call  claude-sonnet-4-5  800.1ms  1200in/300out  $0.008100  [ok]",
                "   ├─ tool_call  read  /path/to/file.py  250.2ms  [ok]",
                "   └─ tool_call  bash  10.0ms  [ERROR] span not closed",
            ]
        )
        self.assertEqual(render_tree(self.sample_spans()), expected)

    def test_render_tree_from_real_events_has_hierarchy(self) -> None:
        tree = render_tree(drive(happy_path_events()).spans)
        lines = tree.splitlines()
        self.assertEqual(len(lines), 4)
        self.assertTrue(lines[0].startswith("agent  "))
        self.assertTrue(lines[1].startswith("└─ turn#1  "))
        self.assertTrue(lines[2].startswith("   ├─ llm_call  claude-sonnet-4-5  "))
        self.assertTrue(lines[3].startswith("   └─ tool_call  read  /path/to/file.py  "))

    def test_render_tree_handles_empty_and_orphans(self) -> None:
        self.assertEqual(render_tree([]), "")
        orphan = Span(span_id=7, parent_id=999, name="turn#1", kind="turn", started_at=0.0, duration_ms=1.0)
        self.assertEqual(render_tree([orphan]), "turn#1  1.0ms  [ok]")

    def test_summarize_counts(self) -> None:
        self.assertEqual(
            summarize(self.sample_spans()),
            "spans=5  duration=1300.0ms  llm_calls=1  tool_calls=2  tokens=1500  cost=$0.008100  errors=1",
        )

    def test_summarize_empty(self) -> None:
        self.assertIn("spans=0", summarize([]))

    def test_flush_roundtrip_through_jsonl(self) -> None:
        tracer = drive(happy_path_events())
        with tempfile.TemporaryDirectory() as tmp_dir:
            path = tracer.flush(Path(tmp_dir) / "nested" / "trace.jsonl")
            loaded = load_spans(path)
            self.assertEqual([span.to_dict() for span in loaded], [span.to_dict() for span in tracer.spans])
            self.assertEqual(render_tree(loaded).splitlines()[0].split("  ")[0], "agent")


class TraceSwitchTests(unittest.TestCase):
    def test_env_flag_parsing(self) -> None:
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("GAOCLAW_TRACE", None)
            self.assertFalse(trace_enabled_from_env())
            self.assertIsNone(Tracer.from_env())
            for value in ("1", "true", "TRUE", "on", "yes"):
                os.environ["GAOCLAW_TRACE"] = value
                self.assertTrue(trace_enabled_from_env(), value)
                self.assertIsInstance(Tracer.from_env(), Tracer)
            os.environ["GAOCLAW_TRACE"] = "0"
            self.assertFalse(trace_enabled_from_env())

    def test_factory_is_unchanged_when_trace_is_off(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            trace_path = Path(tmp_dir) / "trace.jsonl"
            with patch.dict(os.environ, {}, clear=False):
                os.environ.pop("GAOCLAW_TRACE", None)
                os.environ["GAOCLAW_TRACE_FILE"] = str(trace_path)
                session = create_agent_session(
                    CreateAgentSessionOptions(
                        workspace_dir=Path(tmp_dir) / "workspace",
                        provider="openai-standard",
                        model_id="gpt-4o-mini",
                        load_workspace_resources=False,
                    )
                )
            try:
                self.assertFalse(hasattr(session, "_tracer"))
                self.assertTrue(session.session_id)
                self.assertEqual(session.messages, [])
                self.assertFalse(trace_path.exists())
            finally:
                session.close()

    def test_factory_attaches_tracer_when_enabled(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            trace_path = Path(tmp_dir) / "trace.jsonl"
            with (
                patch.object(trace_module, "_atexit_targets", []),
                patch.object(trace_module, "_atexit_installed", True),
            ):
                session = create_agent_session(
                    CreateAgentSessionOptions(
                        workspace_dir=Path(tmp_dir) / "workspace",
                        provider="openai-standard",
                        model_id="gpt-4o-mini",
                        load_workspace_resources=False,
                        trace=True,
                        trace_file=trace_path,
                    )
                )
                try:
                    tracer = getattr(session, "_tracer")
                    self.assertIsInstance(tracer, Tracer)
                    self.assertEqual(trace_module._atexit_targets, [(tracer, trace_path)])

                    asyncio.run(session.agent._dispatch_event({"type": "agent_start", "runId": "run_1", "sessionId": "s1"}))
                    asyncio.run(session.agent._dispatch_event({"type": "turn_start", "turnId": 1}))
                    self.assertEqual([span.kind for span in tracer.spans], ["agent", "turn"])

                    tracer.flush(trace_path)
                    self.assertEqual(len(load_spans(trace_path)), 2)
                finally:
                    session.close()

    def test_tracer_failure_does_not_break_session_creation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            with patch("coding_agent.factory.Tracer", side_effect=RuntimeError("boom")):
                session = create_agent_session(
                    CreateAgentSessionOptions(
                        workspace_dir=Path(tmp_dir) / "workspace",
                        provider="openai-standard",
                        model_id="gpt-4o-mini",
                        load_workspace_resources=False,
                        trace=True,
                        trace_file=Path(tmp_dir) / "trace.jsonl",
                    )
                )
            try:
                self.assertFalse(hasattr(session, "_tracer"))
                self.assertTrue(session.session_id)
            finally:
                session.close()


if __name__ == "__main__":
    unittest.main()
