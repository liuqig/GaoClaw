from __future__ import annotations

"""
对话端点测试：`POST /v1/chat`、`POST /v1/chat/stream` 与会话池。

全程用注册进来的假 provider（`api="fake-api"`）替代真实上游，不连网络；
并发用例只用一个极小延迟，不真 sleep 长延时。
"""

import asyncio
import json
import os
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from ai import model_catalog
from ai.api_registry import ApiProvider, clear_api_providers, register_api_provider
from ai.event_stream import AssistantMessageEventStream
from ai.pricing import apply_cost_safely
from ai.types import (
    AssistantMessage,
    Context,
    Model,
    SimpleStreamOptions,
    StreamOptions,
    TextContent,
)
from api.app import create_app
from api.chat import _stream_events
from api.config import ApiConfig
from api.sessions import SessionPool

API_KEY = "test-key-123"
AUTH = {"Authorization": f"Bearer {API_KEY}"}
FAKE_API = "fake-api"
MUTATING_TOOLS = {"write", "write_file", "edit", "bash"}

_MODELS_YAML = """
providers:
  fake:
    models:
      primary:
        id: primary
        name: Fake Primary
        api: fake-api
        base_url: https://fake.example.com
        reasoning: false
        input: [text]
        context_window: 8000
        max_tokens: 1024
        cost:
          input: 1.0
          output: 2.0
"""


class _FakeProvider:
    """固定回一条文本的假 provider，并记录进入/退出顺序（并发用例靠它断言串行）。

    `enter` 在 `stream_simple()` 里同步追加、`exit` 在事件流末尾追加：
    两个请求若交错，序列里就会出现连续的 `enter`。
    """

    def __init__(self, *, text: str = "你好，我是假模型。", delay: float = 0.0) -> None:
        self.text = text
        self.delay = delay
        self.calls: list[str] = []

    def stream(
        self,
        model: Model,
        context: Context,
        options: StreamOptions | None = None,
    ) -> AssistantMessageEventStream:
        _ = context, options
        return self._respond(model)

    def stream_simple(
        self,
        model: Model,
        context: Context,
        options: SimpleStreamOptions | None = None,
    ) -> AssistantMessageEventStream:
        _ = context, options
        return self._respond(model)

    def _respond(self, model: Model) -> AssistantMessageEventStream:
        self.calls.append("enter")
        stream = AssistantMessageEventStream()

        async def _run() -> None:
            if self.delay:
                await asyncio.sleep(self.delay)
            message = AssistantMessage(api=model.api, provider=model.provider, model=model.id)
            message.content.append(TextContent(text=self.text))
            stream.push({"type": "start", "partial": message})
            stream.push({"type": "text_start", "contentIndex": 0, "partial": message})
            stream.push({"type": "text_delta", "contentIndex": 0, "delta": self.text, "partial": message})
            message.usage.input = 7
            message.usage.output = 3
            apply_cost_safely(model, message.usage)
            message.stop_reason = "stop"
            stream.push({"type": "done", "reason": "stop", "message": message})
            stream.end(message)
            self.calls.append("exit")

        asyncio.create_task(_run())
        return stream


@dataclass
class _Env:
    """一份隔离的测试环境：临时工作区 + 假 provider + 临时 models.yaml。"""

    workspace: Path
    provider: _FakeProvider

    def config(self, **overrides: Any) -> ApiConfig:
        payload: dict[str, Any] = {
            "api_key": API_KEY,
            "read_only": True,
            "workspace": self.workspace,
            "provider": "fake",
            "model_id": "primary",
        }
        payload.update(overrides)
        return ApiConfig(**payload)

    def app(self, **overrides: Any) -> Any:
        return create_app(self.config(**overrides))


@pytest.fixture
def env(tmp_path: Path) -> Any:
    """把 models.yaml 指到临时配置、注册假 provider，结束后恢复全局状态。"""

    previous = os.environ.get(model_catalog.CONFIG_ENV_VAR)
    config_path = tmp_path / "models.yaml"
    config_path.write_text(_MODELS_YAML, encoding="utf-8")
    os.environ[model_catalog.CONFIG_ENV_VAR] = str(config_path)
    model_catalog.reload()

    provider = _FakeProvider()
    register_api_provider(ApiProvider(api=FAKE_API, stream=provider.stream, stream_simple=provider.stream_simple))

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    try:
        yield _Env(workspace=workspace, provider=provider)
    finally:
        if previous is None:
            os.environ.pop(model_catalog.CONFIG_ENV_VAR, None)
        else:
            os.environ[model_catalog.CONFIG_ENV_VAR] = previous
        clear_api_providers()
        from ai import register_builtin_api_providers

        register_builtin_api_providers()
        model_catalog.reload()


def _parse_sse(body: str) -> list[dict[str, Any]]:
    """把 SSE 响应体拆成事件列表；顺带断言每一帧都是 `data: <json>`。"""

    events: list[dict[str, Any]] = []
    for frame in body.split("\n\n"):
        frame = frame.strip()
        if not frame:
            continue
        assert frame.startswith("data: "), f"非 SSE 帧：{frame!r}"
        events.append(json.loads(frame[len("data: ") :]))
    return events


def _post_chat(client: TestClient, **body: Any) -> httpx.Response:
    return client.post("/v1/chat", json=body, headers=AUTH)


# ==== POST /v1/chat ====


def test_chat_requires_token(env: _Env) -> None:
    client = TestClient(env.app())
    response = client.post("/v1/chat", json={"prompt": "hi"})
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "unauthorized"


def test_chat_returns_text_usage_and_cost(env: _Env) -> None:
    client = TestClient(env.app())
    response = _post_chat(client, prompt="你好")

    assert response.status_code == 200
    body = response.json()
    assert body["text"] == "你好，我是假模型。"
    assert body["stop_reason"] == "stop"
    assert body["session_id"]
    assert body["usage"]["input_tokens"] == 7
    assert body["usage"]["output_tokens"] == 3
    assert body["usage"]["total_tokens"] == 10
    assert body["cost"]["total"] > 0
    assert body["cost"]["input"] > 0
    assert body["read_only"] is True


def test_chat_read_only_follows_server_config(env: _Env) -> None:
    """同一份代码、两个配置：返回的只读开关必须跟着服务端配置走，而不是写死。"""

    read_only_client = TestClient(env.app(read_only=True))
    read_write_client = TestClient(env.app(read_only=False))

    assert _post_chat(read_only_client, prompt="hi").json()["read_only"] is True
    assert _post_chat(read_write_client, prompt="hi").json()["read_only"] is False


def test_chat_ignores_client_read_only_and_workspace(env: _Env) -> None:
    """请求体里塞 read_only / workspace 必须被丢弃：只读是服务端策略。"""

    app = env.app(read_only=True)
    client = TestClient(app)
    response = client.post(
        "/v1/chat",
        json={"prompt": "hi", "read_only": False, "workspace": "/etc", "model_id": None},
        headers=AUTH,
    )

    assert response.status_code == 200
    body = response.json()
    assert body["read_only"] is True
    assert client.get("/healthz").json()["read_only"] is True

    session = app.state.api_state.pool.peek(body["session_id"])
    assert session is not None
    assert session.workspace_dir == env.workspace
    tool_names = {tool.name for tool in session.agent.state.tools}
    assert not (tool_names & MUTATING_TOOLS), f"只读会话里出现了写工具：{tool_names & MUTATING_TOOLS}"


def test_chat_read_write_config_exposes_mutating_tools(env: _Env) -> None:
    """对照组：显式关掉只读后写工具才会出现，证明上一条不是恒真。"""

    app = env.app(read_only=False)
    client = TestClient(app)
    body = _post_chat(client, prompt="hi").json()
    session = app.state.api_state.pool.peek(body["session_id"])
    assert session is not None
    assert {tool.name for tool in session.agent.state.tools} & MUTATING_TOOLS


@pytest.mark.parametrize("prompt", ["", "   ", "\n\t "])
def test_chat_rejects_blank_prompt(env: _Env, prompt: str) -> None:
    client = TestClient(env.app())
    response = _post_chat(client, prompt=prompt)
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "validation_error"


def test_chat_rejects_missing_prompt(env: _Env) -> None:
    client = TestClient(env.app())
    response = client.post("/v1/chat", json={"session_id": None}, headers=AUTH)
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "validation_error"


def test_chat_reuses_session_and_grows_history(env: _Env) -> None:
    client = TestClient(env.app())

    first = _post_chat(client, prompt="第一条").json()
    session_id = first["session_id"]
    count_after_first = len(client.get(f"/v1/sessions/{session_id}", headers=AUTH).json()["entries"])

    second = _post_chat(client, prompt="第二条", session_id=session_id).json()
    assert second["session_id"] == session_id
    count_after_second = len(client.get(f"/v1/sessions/{session_id}", headers=AUTH).json()["entries"])

    assert count_after_second > count_after_first


def test_chat_unknown_session_is_404(env: _Env) -> None:
    client = TestClient(env.app())
    response = _post_chat(client, prompt="hi", session_id="session_missing")

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "not_found"
    # 与既有只读端点的 404 语义一致。
    assert client.get("/v1/sessions/session_missing", headers=AUTH).status_code == 404


def test_chat_unsafe_session_id_is_404(env: _Env) -> None:
    client = TestClient(env.app())
    response = _post_chat(client, prompt="hi", session_id="../escape")
    assert response.status_code == 404


def test_chat_unknown_model_is_400(env: _Env) -> None:
    client = TestClient(env.app())
    response = _post_chat(client, prompt="hi", model_id="no-such-model")
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "bad_request"


@pytest.mark.asyncio
async def test_chat_serializes_concurrent_requests(env: _Env) -> None:
    """同一个 session 上并发两个请求：provider 调用必须严格一进一出，不能交错。"""

    env.provider.delay = 0.01
    app = env.app()
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        session_id = (await client.post("/v1/chat", json={"prompt": "预热"}, headers=AUTH)).json()["session_id"]
        env.provider.calls.clear()

        responses = await asyncio.gather(
            client.post("/v1/chat", json={"prompt": "甲", "session_id": session_id}, headers=AUTH),
            client.post("/v1/chat", json={"prompt": "乙", "session_id": session_id}, headers=AUTH),
        )

    assert [response.status_code for response in responses] == [200, 200]
    assert env.provider.calls == ["enter", "exit", "enter", "exit"]


# ==== POST /v1/chat/stream ====


def test_chat_stream_emits_session_events_and_done(env: _Env) -> None:
    client = TestClient(env.app())
    response = client.post("/v1/chat/stream", json={"prompt": "你好"}, headers=AUTH)

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")

    events = _parse_sse(response.text)
    assert len(events) > 3

    assert events[0]["type"] == "session"
    assert events[0]["session_id"]
    assert events[0]["session_id"] == events[0]["sessionId"]
    assert events[0]["read_only"] is True

    # agent 事件自带的 camelCase 元字段原样透传，客户端不必猜事件来源。
    assert events[1]["type"] == "agent_start"
    assert events[1]["runId"]
    assert events[1]["eventId"]

    final = events[-1]
    assert final["type"] == "done"
    assert final["session_id"] == events[0]["session_id"]
    assert final["stop_reason"] == "stop"
    assert final["usage"]["input_tokens"] == 7
    assert final["cost"]["total"] > 0

    kinds = [event["type"] for event in events]
    assert "turn_start" in kinds
    assert "turn_end" in kinds
    assert any(event["type"] == "message_update" and event.get("delta") for event in events)


def test_chat_stream_requires_token(env: _Env) -> None:
    client = TestClient(env.app())
    response = client.post("/v1/chat/stream", json={"prompt": "hi"})
    assert response.status_code == 401


def test_chat_stream_unknown_session_is_404(env: _Env) -> None:
    """404 在开始流之前就以普通 JSON 返回，不会变成一条 SSE error 帧。"""

    client = TestClient(env.app())
    response = client.post("/v1/chat/stream", json={"prompt": "hi", "session_id": "session_missing"}, headers=AUTH)
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "not_found"


@pytest.mark.asyncio
async def test_stream_disconnect_releases_lock_and_keeps_session(env: _Env) -> None:
    """客户端中途断开：锁必须释放，会话留在池里可继续用。"""

    env.provider.delay = 0.05
    pool = SessionPool(workspace=env.workspace, read_only=True, max_sessions=4)
    session_id, session, lock = await pool.get_or_create(None, provider="fake", model_id="primary")

    stream = _stream_events(session=session, lock=lock, prompt="会被打断", session_id=session_id, read_only=True)
    first_frame = await stream.__anext__()
    assert json.loads(first_frame[len("data: ") :])["type"] == "session"

    await stream.aclose()

    assert lock.locked() is False
    assert pool.peek(session_id) is session

    env.provider.delay = 0.0
    frames = [
        json.loads(frame[len("data: ") :])
        async for frame in _stream_events(
            session=session, lock=lock, prompt="断开之后再来一轮", session_id=session_id, read_only=True
        )
    ]
    assert frames[-1]["type"] == "done"
    assert lock.locked() is False


# ==== 会话池与列表 ====


def test_pool_evicts_oldest_session(env: _Env) -> None:
    client = TestClient(env.app(max_sessions=2))
    pool = client.app.state.api_state.pool

    session_ids = [_post_chat(client, prompt=f"第 {index} 条").json()["session_id"] for index in range(2)]
    assert len(pool) == 2

    oldest = pool.peek(session_ids[0])
    assert oldest is not None
    closed: list[str] = []
    oldest.close = lambda: closed.append(session_ids[0])  # type: ignore[method-assign]

    third_id = _post_chat(client, prompt="第三条").json()["session_id"]

    assert closed == [session_ids[0]], "超限时最久未用的会话必须被 close()"
    assert pool.peek(session_ids[0]) is None
    assert len(pool) == 2
    assert pool.active_ids() == sorted([session_ids[1], third_id])


def test_sessions_list_reports_usage_for_active_sessions(env: _Env) -> None:
    client = TestClient(env.app())
    session_id = _post_chat(client, prompt="hi").json()["session_id"]

    sessions = client.get("/v1/sessions", headers=AUTH).json()["sessions"]
    entry = next(item for item in sessions if item["session_id"] == session_id)

    assert entry["last_usage"]["input_tokens"] == 7
    assert entry["cumulative_usage"]["total_tokens"] == 10


def test_shutdown_closes_pool(env: _Env) -> None:
    app = env.app()
    with TestClient(app) as client:
        _post_chat(client, prompt="hi")
        pool = app.state.api_state.pool
        assert len(pool) == 1

    assert len(pool) == 0


def test_openapi_documents_chat_endpoints(env: _Env) -> None:
    app = env.app()
    paths = app.openapi()["paths"]
    assert "/v1/chat" in paths
    assert "/v1/chat/stream" in paths
    for path in ("/v1/chat", "/v1/chat/stream"):
        assert paths[path]["post"]["summary"]
        assert paths[path]["post"]["description"]
