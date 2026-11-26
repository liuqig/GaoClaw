from __future__ import annotations

"""
`ai.router` 多模型路由与故障转移测试。

全部使用注册进来的假 provider（按 model.id 决定这次尝试怎么结束），不连网络；
退避通过替换 `ai.router.asyncio` 记录，不真的等待。

`stream` 与 `stream_simple` 共用同一套故障转移语义，因此场景测试成对出现；
文件末尾的 `test_agent_loop_*` 是端到端验收：驱动真实 `agent_core.agent_loop`，
证明编程 Agent 的每一次真实 LLM 调用都会触发故障转移。
"""

import asyncio
import logging
from pathlib import Path
from typing import Any

import pytest

from agent_core.agent_loop import run_agent_loop
from agent_core.types import AgentContext, AgentEvent, AgentLoopConfig, AgentTool, AgentToolResult
from ai import model_catalog
from ai import router as router_module
from ai.api_registry import ApiProvider, clear_api_providers, register_api_provider
from ai.event_stream import AssistantMessageEventStream
from ai.model_catalog import ModelConfigError, get_routing_policy, reload
from ai.pricing import apply_cost_safely
from ai.router import FailoverReason, ModelRouter, RoutingPolicy, classify_error, split_model_ref
from ai.stream import complete, complete_simple, stream, stream_simple
from ai.types import (
    AssistantMessage,
    Context,
    Cost,
    Model,
    SimpleStreamOptions,
    StreamOptions,
    TextContent,
    ToolCall,
    ToolResultMessage,
    UserMessage,
)

FAKE_API = "fake-api"

_PROVIDERS_YAML = """
providers:
  fake:
    models:
      primary:
        id: primary
        name: Primary
        api: fake-api
        base_url: https://fake.example.com
        reasoning: false
        input: [text]
        context_window: 8000
        max_tokens: 1024
        cost: {input: 10.0, output: 20.0}
      backup:
        id: backup
        name: Backup
        api: fake-api
        base_url: https://fake.example.com
        reasoning: false
        input: [text]
        context_window: 8000
        max_tokens: 1024
        cost: {input: 1.0, output: 2.0}
      spare:
        id: spare
        name: Spare
        api: fake-api
        base_url: https://fake.example.com
        reasoning: false
        input: [text]
        context_window: 8000
        max_tokens: 1024
        cost: {input: 0.5, output: 1.0}
"""

_ROUTING_YAML = """
routing:
  default_policy: coding
  policies:
    coding:
      primary: fake/primary
      fallbacks:
        - fake/backup
      max_attempts: 2
      base_delay_ms: 1
      max_delay_ms: 2
      jitter: false
"""


class _FakeProvider:
    """按 `scripts[model.id]` 决定这次尝试怎么结束，并记录调用顺序。

    一个模型可以给一组脚本：按顺序消费，最后一条会一直复用（agent loop 会连续
    多次请求同一个模型）。只有脚本写了 `start=True` 才推 `start` 事件——真实
    provider 也只在 HTTP 成功之后才推它（见 providers/anthropic.py），而「已交付
    内容不重试」这道闸门正是靠它判断的，所以默认不推。
    """

    def __init__(self, scripts: dict[str, dict[str, Any] | list[dict[str, Any]]]) -> None:
        self.scripts: dict[str, list[dict[str, Any]]] = {
            model_id: list(items) if isinstance(items, list) else [items] for model_id, items in scripts.items()
        }
        self.calls: list[str] = []
        self.options: list[Any] = []

    def stream(
        self,
        model: Model,
        context: Context,
        options: StreamOptions | None = None,
    ) -> AssistantMessageEventStream:
        _ = context
        return self._respond(model, options)

    def stream_simple(
        self,
        model: Model,
        context: Context,
        options: SimpleStreamOptions | None = None,
    ) -> AssistantMessageEventStream:
        _ = context
        return self._respond(model, options)

    def _respond(self, model: Model, options: Any) -> AssistantMessageEventStream:
        self.calls.append(model.id)
        self.options.append(options)
        queue = self.scripts[model.id]
        script = queue.pop(0) if len(queue) > 1 else queue[0]
        s = AssistantMessageEventStream()

        async def _run() -> None:
            out = AssistantMessage(api=model.api, provider=model.provider, model=model.id)
            if script.get("start"):
                s.push({"type": "start", "partial": out})
            text = script.get("text")
            if text:
                out.content.append(TextContent(text=text))
                s.push({"type": "text_start", "contentIndex": 0, "partial": out})
                s.push({"type": "text_delta", "contentIndex": 0, "delta": text, "partial": out})
            call = script.get("tool_call")
            if call:
                tool_call = ToolCall(id=call["id"], name=call["name"], arguments=call.get("arguments") or {})
                out.content.append(tool_call)
                index = len(out.content) - 1
                s.push({"type": "toolcall_start", "contentIndex": index, "partial": out})
                s.push({"type": "toolcall_end", "contentIndex": index, "toolCall": tool_call, "partial": out})
            usage = script.get("usage") or {}
            out.usage.input = usage.get("input", 0)
            out.usage.output = usage.get("output", 0)
            apply_cost_safely(model, out.usage)
            error = script.get("error")
            if error:
                out.stop_reason = "error"
                out.error_message = error
                s.push({"type": "error", "reason": "error", "error": out})
                s.end(out)
                return
            out.stop_reason = script.get("stop_reason", "toolUse" if call else "stop")
            s.push({"type": "done", "reason": out.stop_reason, "message": out})
            s.end(out)

        asyncio.create_task(_run())
        return s


class _SleepRecorder:
    """替身 asyncio：记录退避时长，其余属性照旧委托给真模块。"""

    def __init__(self) -> None:
        self.delays: list[float] = []

    async def sleep(self, seconds: float) -> None:
        self.delays.append(seconds)

    def __getattr__(self, name: str) -> Any:
        return getattr(asyncio, name)


def _context() -> Context:
    return Context(messages=[UserMessage(content="hi")])


def _fake_models() -> dict[str, Model]:
    return {
        model_id: Model(
            id=model_id,
            name=model_id,
            api=FAKE_API,
            provider="fake",
            base_url="https://fake.example.com",
            reasoning=False,
            input=["text"],
            context_window=8000,
            max_tokens=1024,
            cost=Cost(input=price, output=price * 2),
        )
        for model_id, price in (("primary", 10.0), ("backup", 1.0), ("spare", 0.5))
    }


def _install_provider(scripts: dict[str, dict[str, Any] | list[dict[str, Any]]]) -> _FakeProvider:
    provider = _FakeProvider(scripts)
    register_api_provider(ApiProvider(api=FAKE_API, stream=provider.stream, stream_simple=provider.stream_simple))
    return provider


def _policy(fallbacks: list[str] | None = None, **kwargs: Any) -> RoutingPolicy:
    defaults: dict[str, Any] = {
        "name": "test",
        "primary": "fake/primary",
        "fallbacks": ["fake/backup"] if fallbacks is None else fallbacks,
        "max_attempts": 2,
        "base_delay_ms": 0,
        "max_delay_ms": 0,
        "jitter": False,
    }
    defaults.update(kwargs)
    return RoutingPolicy(**defaults)


def _router(policy: RoutingPolicy) -> ModelRouter:
    models = _fake_models()
    return ModelRouter(policy, lambda ref: models[split_model_ref(ref)[1]])


def _drive(
    open_stream: Any,
) -> tuple[type, list[dict[str, Any]], AssistantMessage]:
    """在运行中的事件循环里创建并消费事件流。

    provider 在 `stream()` 里就 `asyncio.create_task`，所以创建动作必须在循环内，
    和真实调用方（agent_loop 的 async 上下文）一致。
    """

    async def _main() -> tuple[type, list[dict[str, Any]], AssistantMessage]:
        s = open_stream()
        kind = type(s)
        events = [event async for event in s]
        return kind, events, await s.result()

    return asyncio.run(_main())


def _run_stream(policy: RoutingPolicy, model: Model) -> tuple[list[dict[str, Any]], AssistantMessage]:
    _, events, message = _drive(lambda: _router(policy).stream(model, _context()))
    return events, message


def _run_simple(
    policy: RoutingPolicy,
    model: Model,
    options: SimpleStreamOptions | None = None,
    *,
    reasoning: str | None = None,
) -> tuple[list[dict[str, Any]], AssistantMessage]:
    _, events, message = _drive(
        lambda: _router(policy).stream_simple(model, _context(), options, reasoning=reasoning)
    )
    return events, message


def _install_config(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    routing: str,
    *,
    load: bool = True,
) -> Path:
    """写一份临时 models.yaml 并指向它；`load=False` 留给「期望加载失败」的用例。"""
    path = tmp_path / "models.yaml"
    path.write_text(_PROVIDERS_YAML + routing, encoding="utf-8")
    monkeypatch.setenv(model_catalog.CONFIG_ENV_VAR, str(path))
    if load:
        reload()
    return path


@pytest.fixture(autouse=True)
def _restore(monkeypatch: pytest.MonkeyPatch):
    yield
    monkeypatch.delenv(model_catalog.CONFIG_ENV_VAR, raising=False)
    clear_api_providers()
    from ai import register_builtin_api_providers

    register_builtin_api_providers()
    reload()


# ==== classify_error ====


def test_classify_status_codes() -> None:
    assert classify_error("", 401) == FailoverReason.AUTH
    assert classify_error("", 403) == FailoverReason.AUTH
    assert classify_error("", 429) == FailoverReason.RATE_LIMIT
    assert classify_error("", 500) == FailoverReason.SERVER
    assert classify_error("", 503) == FailoverReason.SERVER
    assert classify_error("", 408) == FailoverReason.TIMEOUT
    # 换模型没用的错误。
    assert classify_error("", 400) is None
    assert classify_error("", 404) is None


def test_classify_from_message_text() -> None:
    assert classify_error("Client error '401 Unauthorized' for url ...") == FailoverReason.AUTH
    assert classify_error("429 Too Many Requests") == FailoverReason.RATE_LIMIT
    assert classify_error("500 Internal Server Error") == FailoverReason.SERVER
    assert classify_error("Request timed out") == FailoverReason.TIMEOUT
    assert classify_error("All connection attempts failed") == FailoverReason.CONNECTION
    assert classify_error("something odd happened") == FailoverReason.UNKNOWN
    assert classify_error("") == FailoverReason.UNKNOWN
    assert classify_error("400 Bad Request: unsupported parameter") is None


def test_split_model_ref() -> None:
    assert split_model_ref("anthropic/glm-4.7") == ("anthropic", "glm-4.7")
    with pytest.raises(ValueError):
        split_model_ref("glm-4.7")


# ==== ModelRouter ====


def test_primary_success_does_not_touch_fallbacks() -> None:
    provider = _install_provider({"primary": {}, "backup": {}})

    events, message = _run_stream(_policy(), _fake_models()["primary"])

    assert provider.calls == ["primary"]
    assert message.model == "primary"
    assert message.stop_reason == "stop"
    assert [event["type"] for event in events] == ["done"]


def test_auth_failure_fails_over_to_backup() -> None:
    provider = _install_provider({"primary": {"error": "401 Unauthorized"}, "backup": {"text": "ok"}})

    events, message = _run_stream(_policy(), _fake_models()["primary"])

    assert provider.calls == ["primary", "backup"]
    assert message.model == "backup"
    assert message.stop_reason == "stop"
    assert message.error_message is None
    assert [event["type"] for event in events] == ["text_start", "text_delta", "done"]


def test_rate_limit_fails_over() -> None:
    provider = _install_provider({"primary": {"error": "429 Too Many Requests"}, "backup": {}})

    _, message = _run_stream(_policy(), _fake_models()["primary"])

    assert provider.calls == ["primary", "backup"]
    assert message.model == "backup"


def test_server_error_fails_over() -> None:
    provider = _install_provider({"primary": {"error": "503 Service Unavailable"}, "backup": {}})

    _, message = _run_stream(_policy(), _fake_models()["primary"])

    assert provider.calls == ["primary", "backup"]
    assert message.model == "backup"


def test_bad_request_does_not_fail_over() -> None:
    provider = _install_provider({"primary": {"error": "400 Bad Request: invalid tool schema"}, "backup": {}})

    events, message = _run_stream(_policy(), _fake_models()["primary"])

    assert provider.calls == ["primary"]
    assert message.model == "primary"
    assert message.stop_reason == "error"
    assert "400" in (message.error_message or "")
    assert [event["type"] for event in events] == ["error"]


def test_never_retries_after_content_was_delivered() -> None:
    provider = _install_provider(
        {"primary": {"text": "half an answer", "error": "500 Internal Server Error"}, "backup": {}}
    )

    events, message = _run_stream(_policy(), _fake_models()["primary"])

    assert provider.calls == ["primary"], "已经交付内容后不允许再换模型"
    assert [event["type"] for event in events] == ["text_start", "text_delta", "error"]
    assert message.stop_reason == "error"
    assert message.model == "primary"


def test_start_event_alone_counts_as_delivered() -> None:
    """`start` 事件也会把一条 partial 消息交给下游，重试就会变成两条回答。"""
    provider = _install_provider({"primary": {"start": True, "error": "500 Internal Server Error"}, "backup": {}})

    events, message = _run_stream(_policy(), _fake_models()["primary"])

    assert provider.calls == ["primary"]
    assert [event["type"] for event in events] == ["start", "error"]
    assert message.stop_reason == "error"


def test_all_attempts_failing_returns_last_error() -> None:
    provider = _install_provider(
        {
            "primary": {"error": "401 Unauthorized"},
            "backup": {"error": "429 Too Many Requests"},
            "spare": {"error": "503 Service Unavailable"},
        }
    )
    policy = _policy(fallbacks=["fake/backup", "fake/spare"], max_attempts=3)

    events, message = _run_stream(policy, _fake_models()["primary"])

    assert provider.calls == ["primary", "backup", "spare"]
    assert message.model == "spare"
    assert message.stop_reason == "error"
    assert "503" in (message.error_message or "")
    assert [event["type"] for event in events] == ["error"]


def test_backoff_happens_between_attempts(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_provider({"primary": {"error": "500 Internal Server Error"}, "backup": {}})
    recorder = _SleepRecorder()
    monkeypatch.setattr(router_module, "asyncio", recorder)
    policy = _policy(base_delay_ms=250, max_delay_ms=1000, jitter=False)

    _, message = _run_stream(policy, _fake_models()["primary"])

    assert message.model == "backup"
    assert recorder.delays == [0.25]


def test_backoff_is_capped_and_jittered() -> None:
    policy = _policy(base_delay_ms=100, max_delay_ms=300, jitter=False)

    assert policy.delay_ms(0) == 100
    assert policy.delay_ms(1) == 200
    assert policy.delay_ms(5) == 300  # 封顶

    jittered = _policy(base_delay_ms=100, max_delay_ms=10_000, jitter=True)
    for _ in range(20):
        assert 50 <= jittered.delay_ms(0) <= 100


def test_failover_cost_uses_backup_unit_price() -> None:
    _install_provider(
        {
            "primary": {"error": "401 Unauthorized"},
            "backup": {"text": "ok", "usage": {"input": 1000, "output": 500}},
        }
    )

    _, message = _run_stream(_policy(), _fake_models()["primary"])

    assert message.model == "backup"
    # backup 单价 input=1.0 / output=2.0（美元每百万 token）；主模型是 10.0 / 20.0。
    assert message.usage.cost.input == pytest.approx(0.001)
    assert message.usage.cost.output == pytest.approx(0.001)


def test_attempt_logging_is_structured(caplog: pytest.LogCaptureFixture) -> None:
    _install_provider({"primary": {"error": "401 Unauthorized"}, "backup": {}})

    with caplog.at_level(logging.INFO, logger="gaoclaw.ai.router"):
        _run_stream(_policy(), _fake_models()["primary"])

    lines = [record.getMessage() for record in caplog.records if record.name == "gaoclaw.ai.router"]
    assert len(lines) == 2
    assert "attempt=1/2" in lines[0] and "model=fake/primary" in lines[0]
    assert "result=retry" in lines[0] and "reason=auth" in lines[0]
    assert "attempt=2/2" in lines[1] and "result=success" in lines[1]
    assert "elapsed_ms=" in lines[1]


def test_model_outside_policy_is_passed_through_untouched() -> None:
    provider = _install_provider({"primary": {"error": "401 Unauthorized"}, "backup": {}, "spare": {}})

    _, events, message = _drive(lambda: _router(_policy()).stream(_fake_models()["spare"], _context()))

    assert provider.calls == ["spare"]
    assert message.model == "spare"
    assert [event["type"] for event in events] == ["done"]


def test_single_attempt_chain_returns_raw_provider_stream() -> None:
    _install_provider({"primary": {}})

    kind, _, _ = _drive(lambda: _router(_policy(fallbacks=[])).stream(_fake_models()["primary"], _context()))

    assert kind is AssistantMessageEventStream


# ==== 配置加载 ====


def test_project_models_yaml_routing_is_self_consistent() -> None:
    """仓库里的 models.yaml 若配了 routing，就必须自洽；没配则等于没有路由。"""
    catalog = model_catalog.load_catalog()
    if catalog.routing is None:
        assert get_routing_policy() is None
        return

    policy = get_routing_policy()
    assert policy is not None
    assert policy.name == catalog.default_policy
    for ref in policy.references():
        provider, model_id = split_model_ref(ref)
        assert catalog.get_model(provider, model_id).id == model_id


def test_missing_routing_section_means_no_routing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _install_config(tmp_path, monkeypatch, "")

    assert get_routing_policy() is None


def test_disabled_routing_section_turns_everything_off(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _install_config(tmp_path, monkeypatch, "routing:\n  disabled: true\n")

    assert get_routing_policy() is None


def test_single_policy_can_be_disabled(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _install_config(
        tmp_path,
        monkeypatch,
        _ROUTING_YAML.replace("      max_attempts: 2", "      disabled: true\n      max_attempts: 2"),
    )

    policy = get_routing_policy()

    assert policy is not None
    assert policy.disabled is True


def test_unknown_policy_name_is_reported(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _install_config(tmp_path, monkeypatch, _ROUTING_YAML)

    with pytest.raises(ModelConfigError) as excinfo:
        get_routing_policy("nope")

    assert "nope" in str(excinfo.value)
    assert "coding" in str(excinfo.value)


def test_unknown_model_reference_is_reported(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config = _install_config(
        tmp_path,
        monkeypatch,
        _ROUTING_YAML.replace("- fake/backup", "- fake/ghost"),
        load=False,
    )

    with pytest.raises(ModelConfigError) as excinfo:
        reload()

    message = str(excinfo.value)
    assert "fake/ghost" in message
    assert "routing.policies.coding.fallbacks[0]" in message
    assert str(config) in message
    assert "providers.fake.models" in message


def test_unknown_primary_reference_is_reported(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _install_config(
        tmp_path,
        monkeypatch,
        _ROUTING_YAML.replace("primary: fake/primary", "primary: fake/nope"),
        load=False,
    )

    with pytest.raises(ModelConfigError) as excinfo:
        reload()

    assert "fake/nope" in str(excinfo.value)
    assert "routing.policies.coding.primary" in str(excinfo.value)


def test_unknown_default_policy_is_reported(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _install_config(
        tmp_path,
        monkeypatch,
        _ROUTING_YAML.replace("default_policy: coding", "default_policy: nope"),
        load=False,
    )

    with pytest.raises(ModelConfigError) as excinfo:
        reload()

    assert "nope" in str(excinfo.value)
    assert "default_policy" in str(excinfo.value)


# ==== stream() 接线 ====


def test_stream_without_routing_keeps_original_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _install_config(tmp_path, monkeypatch, "")
    provider = _install_provider({"primary": {"error": "401 Unauthorized"}, "backup": {}})
    model = model_catalog.get_catalog().get_model("fake", "primary")

    kind, events, message = _drive(lambda: stream(model, _context()))

    assert kind is AssistantMessageEventStream
    assert provider.calls == ["primary"], "没有 routing 段时不允许出现任何重试"
    assert message.stop_reason == "error"
    assert [event["type"] for event in events] == ["error"]


def test_stream_uses_configured_policy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _install_config(tmp_path, monkeypatch, _ROUTING_YAML)
    provider = _install_provider({"primary": {"error": "401 Unauthorized"}, "backup": {"text": "ok"}})
    model = model_catalog.get_catalog().get_model("fake", "primary")

    _, events, message = _drive(lambda: stream(model, _context()))

    assert provider.calls == ["primary", "backup"]
    assert message.model == "backup"
    assert [event["type"] for event in events] == ["text_start", "text_delta", "done"]


def test_complete_inherits_routing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _install_config(tmp_path, monkeypatch, _ROUTING_YAML)
    provider = _install_provider({"primary": {"error": "401 Unauthorized"}, "backup": {"text": "ok"}})
    model = model_catalog.get_catalog().get_model("fake", "primary")

    message = asyncio.run(complete(model, _context()))

    assert provider.calls == ["primary", "backup"]
    assert message.model == "backup"
    assert message.stop_reason == "stop"


# ==== stream_simple() 接线 ====


def test_stream_simple_fails_over_to_backup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """`stream_simple` 与 `stream` 一样受路由保护：主模型 401 时必须切到备用模型。

    这是 agent_loop 的真实入口（agent_loop.py 用的是 stream_simple），所以它必须
    具备故障转移能力，否则主模型一 401 整个编程 Agent 就失败。
    """
    _install_config(tmp_path, monkeypatch, _ROUTING_YAML)
    provider = _install_provider({"primary": {"error": "401 Unauthorized"}, "backup": {"text": "ok"}})
    model = model_catalog.get_catalog().get_model("fake", "primary")

    _, events, message = _drive(lambda: stream_simple(model, _context()))

    assert provider.calls == ["primary", "backup"]
    assert message.model == "backup"
    assert message.stop_reason == "stop"
    assert [event["type"] for event in events] == ["text_start", "text_delta", "done"]


def test_stream_simple_without_routing_keeps_original_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _install_config(tmp_path, monkeypatch, "")
    provider = _install_provider({"primary": {"error": "401 Unauthorized"}, "backup": {}})
    model = model_catalog.get_catalog().get_model("fake", "primary")

    kind, events, message = _drive(lambda: stream_simple(model, _context()))

    assert kind is AssistantMessageEventStream
    assert provider.calls == ["primary"], "没有 routing 段时不允许出现任何重试"
    assert message.stop_reason == "error"
    assert [event["type"] for event in events] == ["error"]


def test_complete_simple_inherits_routing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _install_config(tmp_path, monkeypatch, _ROUTING_YAML)
    provider = _install_provider({"primary": {"error": "401 Unauthorized"}, "backup": {"text": "ok"}})
    model = model_catalog.get_catalog().get_model("fake", "primary")

    message = asyncio.run(complete_simple(model, _context()))

    assert provider.calls == ["primary", "backup"]
    assert message.model == "backup"
    assert message.stop_reason == "stop"


# ==== stream_simple() 与 stream() 场景对齐 ====


def test_simple_primary_success_does_not_touch_fallbacks() -> None:
    provider = _install_provider({"primary": {}, "backup": {}})

    events, message = _run_simple(_policy(), _fake_models()["primary"])

    assert provider.calls == ["primary"]
    assert message.model == "primary"
    assert message.stop_reason == "stop"
    assert [event["type"] for event in events] == ["done"]


def test_simple_rate_limit_fails_over() -> None:
    provider = _install_provider({"primary": {"error": "429 Too Many Requests"}, "backup": {}})

    _, message = _run_simple(_policy(), _fake_models()["primary"])

    assert provider.calls == ["primary", "backup"]
    assert message.model == "backup"


def test_simple_server_error_fails_over() -> None:
    provider = _install_provider({"primary": {"error": "503 Service Unavailable"}, "backup": {}})

    _, message = _run_simple(_policy(), _fake_models()["primary"])

    assert provider.calls == ["primary", "backup"]
    assert message.model == "backup"


def test_simple_bad_request_does_not_fail_over() -> None:
    provider = _install_provider({"primary": {"error": "400 Bad Request: invalid tool schema"}, "backup": {}})

    events, message = _run_simple(_policy(), _fake_models()["primary"])

    assert provider.calls == ["primary"]
    assert message.model == "primary"
    assert message.stop_reason == "error"
    assert [event["type"] for event in events] == ["error"]


def test_simple_never_retries_after_content_was_delivered() -> None:
    provider = _install_provider(
        {"primary": {"text": "half an answer", "error": "500 Internal Server Error"}, "backup": {}}
    )

    events, message = _run_simple(_policy(), _fake_models()["primary"])

    assert provider.calls == ["primary"], "已经交付内容后不允许再换模型"
    assert [event["type"] for event in events] == ["text_start", "text_delta", "error"]
    assert message.stop_reason == "error"
    assert message.model == "primary"


def test_simple_start_event_alone_counts_as_delivered() -> None:
    provider = _install_provider({"primary": {"start": True, "error": "500 Internal Server Error"}, "backup": {}})

    events, message = _run_simple(_policy(), _fake_models()["primary"])

    assert provider.calls == ["primary"]
    assert [event["type"] for event in events] == ["start", "error"]
    assert message.stop_reason == "error"


def test_simple_all_attempts_failing_returns_last_error() -> None:
    provider = _install_provider(
        {
            "primary": {"error": "401 Unauthorized"},
            "backup": {"error": "429 Too Many Requests"},
            "spare": {"error": "503 Service Unavailable"},
        }
    )
    policy = _policy(fallbacks=["fake/backup", "fake/spare"], max_attempts=3)

    events, message = _run_simple(policy, _fake_models()["primary"])

    assert provider.calls == ["primary", "backup", "spare"]
    assert message.model == "spare"
    assert message.stop_reason == "error"
    assert "503" in (message.error_message or "")
    assert [event["type"] for event in events] == ["error"]


def test_simple_passes_reasoning_and_options_to_provider() -> None:
    provider = _install_provider({"primary": {}})
    options = SimpleStreamOptions(session_id="s1", temperature=0.2)

    _run_simple(_policy(fallbacks=[]), _fake_models()["primary"], options, reasoning="low")

    received = provider.options[-1]
    assert received.reasoning == "low"
    assert received.session_id == "s1"
    assert received.temperature == 0.2
    assert options.reasoning is None, "调用方传进来的 options 不允许被就地改写"


# ==== 端到端：真实 agent loop ====


def _echo_tool() -> AgentTool:
    async def _execute(
        tool_call_id: str,
        params: dict[str, Any],
        signal: Any = None,
        on_update: Any = None,
    ) -> AgentToolResult:
        _ = tool_call_id, signal, on_update
        return AgentToolResult(content=[TextContent(text=str(params.get("value", "")))])

    return AgentTool(
        name="echo",
        label="Echo",
        description="原样返回 value",
        parameters={"type": "object", "properties": {"value": {"type": "string"}}},
        execute=_execute,
    )


def test_agent_loop_fails_over_to_backup_and_finishes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """端到端验收：真实 `agent_core.agent_loop` 的每次 LLM 调用都会触发故障转移。

    场景：主模型 401 → 备用模型返回带 toolCall 的响应 → 工具执行 → 备用模型返回
    最终文本。整个过程不联网，provider 由注册表注入。
    """
    _install_config(tmp_path, monkeypatch, _ROUTING_YAML)
    provider = _install_provider(
        {
            "primary": {"error": "401 Unauthorized"},
            "backup": [
                {
                    "start": True,
                    "tool_call": {"id": "call_1", "name": "echo", "arguments": {"value": "42"}},
                    "usage": {"input": 1000, "output": 100},
                },
                {"start": True, "text": "done", "usage": {"input": 1000, "output": 500}},
            ],
        }
    )
    model = model_catalog.get_catalog().get_model("fake", "primary")
    config = AgentLoopConfig(
        model=model,
        convert_to_llm=lambda messages: list(messages),
        reasoning="high",
        session_id="e2e-failover",
    )
    context = AgentContext(system_prompt="test", messages=[], tools=[_echo_tool()])
    events: list[AgentEvent] = []

    messages = asyncio.run(run_agent_loop([UserMessage(content="hi")], context, config, events.append))

    # 路由是「每次调用」级别的：每一轮都从主模型开始，401 后当轮切到备用模型。
    assert provider.calls == ["primary", "backup", "primary", "backup"]

    assistants = [message for message in messages if isinstance(message, AssistantMessage)]
    assert [message.stop_reason for message in assistants] == ["toolUse", "stop"]
    assert [message.model for message in assistants] == ["backup", "backup"], "主模型的错误不能成为最终结果"
    assert all(message.error_message is None for message in assistants)

    tool_results = [message for message in messages if isinstance(message, ToolResultMessage)]
    assert len(tool_results) == 1
    assert tool_results[0].is_error is False
    assert tool_results[0].content == [TextContent(text="42")]

    final = assistants[-1]
    assert final.content == [TextContent(text="done")]
    # 成本按备用模型单价算（backup: input=1.0 / output=2.0 美元每百万 token）。
    assert final.usage.cost.input == pytest.approx(0.001)
    assert final.usage.cost.output == pytest.approx(0.001)
    # agent_loop 把 reasoning 放进 SimpleStreamOptions，路由层必须原样透传给 provider。
    assert [getattr(options, "reasoning", None) for options in provider.options] == ["high"] * 4

    event_types = [event["type"] for event in events]
    assert event_types.count("turn_end") == 2
    assert event_types.count("tool_execution_start") == 1
    assert event_types.count("tool_execution_end") == 1
    assert event_types[-1] == "agent_end"


def test_stream_skips_routing_for_disabled_policy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _install_config(tmp_path, monkeypatch, _ROUTING_YAML.replace("      max_attempts: 2", "      disabled: true\n      max_attempts: 2"))
    provider = _install_provider({"primary": {"error": "401 Unauthorized"}, "backup": {}})
    model = model_catalog.get_catalog().get_model("fake", "primary")

    kind, _, message = _drive(lambda: stream(model, _context()))

    assert kind is AssistantMessageEventStream
    assert provider.calls == ["primary"]
    assert message.stop_reason == "error"
