from __future__ import annotations

import io
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from coding_agent import trace_report, usage_report
from coding_agent.console import ensure_utf8_console, ensure_utf8_stderr, ensure_utf8_stdout


class _Recorder:
    def __init__(self, error: Exception | None = None) -> None:
        self.calls: list[dict[str, object]] = []
        self._error = error

    def reconfigure(self, **kwargs: object) -> None:
        if self._error is not None:
            raise self._error
        self.calls.append(kwargs)


class EnsureUtf8StdoutTests(unittest.TestCase):
    def test_reconfigures_given_stream_to_utf8(self) -> None:
        stream = _Recorder()
        ensure_utf8_stdout(stream)  # type: ignore[arg-type]
        self.assertEqual(stream.calls, [{"encoding": "utf-8"}])

    def test_defaults_to_sys_stdout(self) -> None:
        stream = _Recorder()
        with patch.object(sys, "stdout", stream):
            ensure_utf8_stdout()
        self.assertEqual(stream.calls, [{"encoding": "utf-8"}])

    def test_skips_stream_without_reconfigure(self) -> None:
        buffer = io.StringIO()
        ensure_utf8_stdout(buffer)  # type: ignore[arg-type]
        self.assertEqual(buffer.getvalue(), "")

    def test_swallows_reconfigure_errors(self) -> None:
        ensure_utf8_stdout(_Recorder(ValueError("closed")))  # type: ignore[arg-type]
        ensure_utf8_stdout(_Recorder(OSError("boom")))  # type: ignore[arg-type]

    def test_usage_report_main_reconfigures_stdout(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            with patch.object(usage_report, "ensure_utf8_console") as mocked, redirect_stdout(io.StringIO()):
                code = usage_report.main(["--file", str(Path(tmp_dir) / "usage.jsonl")])
        self.assertEqual(code, 0)
        mocked.assert_called_once_with()

    def test_trace_report_main_reconfigures_stdout(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            with patch.object(trace_report, "ensure_utf8_console") as mocked, redirect_stdout(
                io.StringIO()
            ), redirect_stderr(io.StringIO()):
                code = trace_report.main(["--file", str(Path(tmp_dir) / "missing.jsonl")])
        self.assertEqual(code, 1)
        mocked.assert_called_once_with()

    def test_stderr_reconfigured_to_utf8(self) -> None:
        stream = _Recorder()
        ensure_utf8_stderr(stream)  # type: ignore[arg-type]
        self.assertEqual(stream.calls, [{"encoding": "utf-8"}])

    def test_stderr_defaults_to_sys_stderr(self) -> None:
        stream = _Recorder()
        with patch.object(sys, "stderr", stream):
            ensure_utf8_stderr()
        self.assertEqual(stream.calls, [{"encoding": "utf-8"}])

    def test_console_covers_both_streams(self) -> None:
        out, err = _Recorder(), _Recorder()
        with patch.object(sys, "stdout", out), patch.object(sys, "stderr", err):
            ensure_utf8_console()
        self.assertEqual(out.calls, [{"encoding": "utf-8"}])
        self.assertEqual(err.calls, [{"encoding": "utf-8"}])


if __name__ == "__main__":
    unittest.main()
