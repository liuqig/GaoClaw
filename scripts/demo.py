"""GaoClaw 离线演示：不联网、不消耗 API、不需要任何 API key。

它驱动的是真实的生产路径，不是 mock 出来的假象：

    AgentSession -> agent_core.agent_loop -> ai.stream.stream_simple -> ai.router

只有最底层的 provider 被换成一个"按脚本回答"的假实现（`fake-api`），
路由策略、退避、成本核算、用量账本、trace span 全部是仓库里的真代码。

演示三件事：
1. 故障转移：主模型 401 -> 自动切到备用模型，用户只看到一份完整回答；
2. trace 树：span 层级、耗时、token、成本；
3. 成本报表：按 model 维度的聚合。
"""

from __future__ import annotations

import asyncio
import logging
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from agent_core.types import AgentTool, AgentToolResult  # noqa: E402
from ai.api_registry import ApiProvider, register_api_provider  # noqa: E402
from ai.event_stream import AssistantMessageEventStream  # noqa: E402
from ai.model_catalog import reload as reload_catalog  # noqa: E402
from ai.pricing import apply_cost_safely  # noqa: E402
from ai.types import (  # noqa: E402
    AssistantMessage,
    Context,
    Model,
    SimpleStreamOptions,
    StreamOptions,
    TextContent,
    ToolCall,
)
from coding_agent.agent_session import AgentSession  # noqa: E402
from coding_agent.console import ensure_utf8_stdout  # noqa: E402
from coding_agent.trace import Tracer  # noqa: E402
from coding_agent.trace_report import render_tree, summarize  # noqa: E402
from coding_agent.types import AgentSessionOptions  # noqa: E402
from coding_agent.usage_report import render_report  # noqa: E402
from ai.usage import UsageLedger  # noqa: E402

FAKE_API = "fake-api"

# 演示用模型目录：主模型单价故意设得很高，方便看出"成本按备用模型算"。
MODELS_YAML = """
providers:
  demo:
    models:
      flaky-primary:
        id: flaky-primary
        name: 演示主模型（必定 401）
        api: fake-api
        base_url: https://fake.invalid
        reasoning: false
        input: [text]
        context_window: 128000
        max_tokens: 4096
        cost: {input: 10.0, output: 20.0}
      stable-backup:
        id: stable-backup
        name: 演示备用模型
        api: fake-api
        base_url: https://fake.invalid
        reasoning: false
        input: [text]
        context_window: 128000
        max_tokens: 4096
        cost: {input: 1.0, output: 2.0}

routing:
  default_policy: demo
  policies:
    demo:
      primary: demo/flaky-primary
      fallbacks:
        - demo/stable-backup
      max_attempts: 2
      base_delay_ms: 50
      max_delay_ms: 200
      jitter: false
"""


class RouteLogCollector(logging.Handler):
    """把路由层日志攒起来，按演示顺序贴在故障转移那一节里，避免日志跑到标题前面。"""

    def __init__(self) -> None:
        super().__init__(level=logging.INFO)
        self.lines: list[str] = []
        self.setFormatter(logging.Formatter("%(levelname)-7s | %(message)s"))

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(self.format(record))


def banner(title: str) -> None:
    print()
    print("=" * 72)
    print(title)
    print("=" * 72)


class ScriptedProvider:
    """按 model.id 决定这次尝试怎么结束，并记录调用顺序。

    真实 provider 只在 HTTP 成功之后才推 `start` 事件；"已交付内容不重试"
    那道闸门正是靠它判断的，所以错误路径不推任何事件。
    """

    def __init__(self, scripts: dict[str, list[dict[str, Any]]]) -> None:
        self.scripts = scripts
        self.calls: list[str] = []

    def stream(self, model: Model, context: Context, options: StreamOptions | None = None) -> AssistantMessageEventStream:
        _ = context, options
        return self._respond(model)

    def stream_simple(
        self, model: Model, context: Context, options: SimpleStreamOptions | None = None
    ) -> AssistantMessageEventStream:
        _ = context, options
        return self._respond(model)

    def _respond(self, model: Model) -> AssistantMessageEventStream:
        self.calls.append(model.id)
        queue = self.scripts[model.id]
        script = queue.pop(0) if len(queue) > 1 else queue[0]
        stream = AssistantMessageEventStream()

        async def _run() -> None:
            out = AssistantMessage(api=model.api, provider=model.provider, model=model.id)
            if script.get("start"):
                stream.push({"type": "start", "partial": out})
            if script.get("text"):
                out.content.append(TextContent(text=script["text"]))
                stream.push({"type": "text_start", "contentIndex": 0, "partial": out})
                stream.push({"type": "text_delta", "contentIndex": 0, "delta": script["text"], "partial": out})
            call = script.get("tool_call")
            if call:
                tool_call = ToolCall(id=call["id"], name=call["name"], arguments=call.get("arguments") or {})
                out.content.append(tool_call)
                index = len(out.content) - 1
                stream.push({"type": "toolcall_start", "contentIndex": index, "partial": out})
                stream.push({"type": "toolcall_end", "contentIndex": index, "toolCall": tool_call, "partial": out})
            usage = script.get("usage") or {}
            out.usage.input = usage.get("input", 0)
            out.usage.output = usage.get("output", 0)
            apply_cost_safely(model, out.usage)
            if script.get("error"):
                out.stop_reason = "error"
                out.error_message = script["error"]
                stream.push({"type": "error", "reason": "error", "error": out})
                stream.end(out)
                return
            out.stop_reason = "toolUse" if call else "stop"
            stream.push({"type": "done", "reason": out.stop_reason, "message": out})
            stream.end(out)

        asyncio.create_task(_run())
        return stream


def _echo_tool() -> AgentTool:
    async def _execute(
        tool_call_id: str, params: dict[str, Any], signal: Any = None, on_update: Any = None
    ) -> AgentToolResult:
        _ = tool_call_id, signal, on_update
        return AgentToolResult(content=[TextContent(text=str(params.get("value", "")))])

    return AgentTool(
        name="echo",
        label="Echo",
        description="原样返回 value 参数",
        parameters={"type": "object", "properties": {"value": {"type": "string"}}},
        execute=_execute,
    )


def prepare_workspace() -> Path:
    """建一个仓库外的临时目录，避免 demo 产物污染 git 工作区。"""
    out_dir = Path(tempfile.gettempdir()) / "gaoclaw-demo"
    out_dir.mkdir(parents=True, exist_ok=True)
    for stale in out_dir.glob("*.jsonl"):
        stale.unlink()
    (out_dir / "models.yaml").write_text(MODELS_YAML, encoding="utf-8")
    os.environ["GAOCLAW_MODELS_FILE"] = str(out_dir / "models.yaml")
    os.environ["GAOCLAW_USAGE_FILE"] = str(out_dir / "usage.jsonl")
    os.environ["GAOCLAW_TRACE_FILE"] = str(out_dir / "trace.jsonl")
    os.environ["GAOCLAW_TRACE"] = "1"
    return out_dir


def run_agent(out_dir: Path) -> tuple[ScriptedProvider, Tracer | None, list[Any]]:
    provider = ScriptedProvider(
        {
            # 主模型：鉴权失败，且一个事件都没推出去（delivered=False），所以可转移。
            "flaky-primary": [{"error": "401 Unauthorized: invalid x-api-key"}],
            # 备用模型：第一轮要工具，第二轮给最终答复。
            "stable-backup": [
                {
                    "start": True,
                    "tool_call": {"id": "call_1", "name": "echo", "arguments": {"value": "42"}},
                    "usage": {"input": 1200, "output": 120},
                },
                {"start": True, "text": "演示完成：备用模型已接管这次对话。", "usage": {"input": 1500, "output": 260}},
            ],
        }
    )
    register_api_provider(
        ApiProvider(api=FAKE_API, stream=provider.stream, stream_simple=provider.stream_simple)
    )

    catalog = reload_catalog()
    model = catalog.get_model("demo", "flaky-primary")
    tracer = Tracer.from_env()
    session = AgentSession(
        AgentSessionOptions(
            model=model,
            workspace_dir=out_dir / "workspace",
            system_prompt="你是一个演示用的编程助手。",
            tools=[_echo_tool()],
            session_id="demo-session",
        )
    )
    if tracer is not None:
        session.subscribe(tracer.as_listener())

    messages = asyncio.run(session.prompt("请回显 42，然后给出一句结论。"))
    return provider, tracer, messages


def print_failover_evidence(provider: ScriptedProvider, messages: list[Any], route_logs: list[str]) -> None:
    banner("STEP 3  一次真实 agent loop：主模型 401 -> 备用模型接管（离线假 provider）")
    print("路由层日志（logger=gaoclaw.ai.router）：")
    for line in route_logs:
        print("  " + line)
    print()
    print("路由调用顺序（按 model.id 记录）：")
    print("  " + " -> ".join(provider.calls))
    print()
    print("最终进入消息历史的 AssistantMessage：")
    for message in messages:
        if not isinstance(message, AssistantMessage):
            continue
        text = "".join(block.text for block in message.content if isinstance(block, TextContent))
        tool = [block.name for block in message.content if isinstance(block, ToolCall)]
        print(
            f"  model={message.model:<14} provider={message.provider:<6} "
            f"stop_reason={message.stop_reason:<8} error={message.error_message} "
            f"cost=${message.usage.cost.total:.6f}"
        )
        if text:
            print(f"      text: {text}")
        if tool:
            print(f"      tool_call: {tool}")
    print()
    print("要点：主模型从未出现在最终结果里；成本按备用模型单价（1.0 / 2.0 美元每百万 token）计算。")


def print_trace(tracer: Tracer | None, out_dir: Path) -> Path | None:
    banner("STEP 4  trace 树（GAOCLAW_TRACE=1 时由事件总线折叠而成）")
    if tracer is None:
        print("trace 未开启")
        return None
    path = tracer.flush()
    spans = tracer.spans
    print(render_tree(spans))
    print()
    print(summarize(spans))
    return path


def print_usage() -> None:
    banner("STEP 5  成本报表（按 model 聚合）")
    print(render_report(UsageLedger(), by="model"))


def run_cli(out_dir: Path, trace_path: Path | None) -> None:
    """用真正的控制台入口再渲染一遍，证明 CLI 也能读到同一批产物。"""
    banner("STEP 6  同一批产物用 CLI 复现")
    commands: list[list[str]] = []
    if trace_path is not None:
        commands.append([sys.executable, "-m", "coding_agent.trace_report", "--file", str(trace_path)])
    commands.append(
        [sys.executable, "-m", "coding_agent.usage_report", "--by", "session", "--file", str(out_dir / "usage.jsonl")]
    )
    for command in commands:
        print()
        print("$ " + " ".join(command[1:]))
        result = subprocess.run(command, capture_output=True, text=True, encoding="utf-8")
        print(result.stdout.rstrip())
        if result.returncode != 0:
            print(f"[CLI 退出码 {result.returncode}] {result.stderr.strip()}")


def main() -> int:
    ensure_utf8_stdout()
    # 日志也走 stdout：PowerShell 5.1 会把子进程的 stderr 当成 NativeCommandError。
    logging.basicConfig(
        level=logging.INFO,
        format="%(levelname)-7s %(name)s | %(message)s",
        stream=sys.stdout,
    )
    logging.getLogger("gaoclaw.coding_agent").setLevel(logging.WARNING)
    collector = RouteLogCollector()
    router_logger = logging.getLogger("gaoclaw.ai.router")
    router_logger.addHandler(collector)
    router_logger.propagate = False

    banner("STEP 2  准备离线环境")
    out_dir = prepare_workspace()
    print(f"模型目录  : {out_dir / 'models.yaml'}")
    print(f"用量账本  : {out_dir / 'usage.jsonl'}")
    print(f"trace 文件: {out_dir / 'trace.jsonl'}")
    print("没有读取任何 API key，也不会发出任何网络请求。")

    provider, tracer, messages = run_agent(out_dir)
    print_failover_evidence(provider, messages, collector.lines)
    trace_path = print_trace(tracer, out_dir)
    print_usage()
    run_cli(out_dir, trace_path)

    banner("演示结束")
    print("以上 trace / 账本文件保留在临时目录，可直接用 gaoclaw-trace / gaoclaw-usage 再打开。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
