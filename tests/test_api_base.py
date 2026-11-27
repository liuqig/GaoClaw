from __future__ import annotations

"""
API 基础层测试：配置解析、鉴权、只读端点、统一错误体。

全部走 FastAPI TestClient，不监听端口、不连真实网络。
"""

import asyncio
import os
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from fastapi import HTTPException
from fastapi.testclient import TestClient

from ai.types import TextContent, UserMessage
from ai.usage import UsageLedger, UsageRecord
from api.app import _is_safe_session_id, create_app
from api.auth import require_api_key
from api.config import ApiConfig, load_config
from coding_agent.session_store import SessionStore

API_KEY = "test-key-123"
AUTH = {"Authorization": f"Bearer {API_KEY}"}
SESSION_ID = "session_abc123456789"
EXPECTED_PATHS = {
    "/healthz",
    "/v1/models",
    "/v1/usage",
    "/v1/sessions",
    "/v1/sessions/{session_id}",
    "/v1/sessions/{session_id}/tree",
    "/v1/sessions/{session_id}/fork",
    "/v1/chat",
    "/v1/chat/stream",
}


def make_config(workspace: Path, **overrides: Any) -> ApiConfig:
    payload: dict[str, Any] = {"api_key": API_KEY, "read_only": True, "workspace": workspace}
    payload.update(overrides)
    return ApiConfig(**payload)


def make_client(config: ApiConfig) -> TestClient:
    return TestClient(create_app(config))


def create_session(workspace: Path, session_id: str = SESSION_ID) -> SessionStore:
    store = SessionStore(workspace, session_id)
    store.ensure_initialized(model_id="claude-sonnet-4-5", provider="anthropic", system_prompt="be brief")
    store.append_context_message(UserMessage(content=[TextContent(text="hello")], timestamp=1))
    return store


class _StubRequest:
    """只提供 require_api_key 需要的那几个属性，用来喂 HTTP 客户端发不出的头值。"""

    def __init__(self, authorization: str | None, config: ApiConfig) -> None:
        self.headers = {"authorization": authorization}
        self.app = SimpleNamespace(state=SimpleNamespace(api_state=SimpleNamespace(config=config)))
        self.url = SimpleNamespace(path="/v1/models")


class ConfigTests(unittest.TestCase):
    def test_missing_api_key_fails_closed(self) -> None:
        with patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(RuntimeError) as ctx:
                load_config()
        self.assertIn("GAOCLAW_API_KEY", str(ctx.exception))

    def test_blank_api_key_fails_closed(self) -> None:
        with patch.dict(os.environ, {"GAOCLAW_API_KEY": "   "}, clear=True):
            with self.assertRaises(RuntimeError):
                load_config()

    def test_defaults(self) -> None:
        with patch.dict(os.environ, {"GAOCLAW_API_KEY": API_KEY}, clear=True):
            config = load_config()
        self.assertEqual(config.api_key, API_KEY)
        self.assertTrue(config.read_only)
        self.assertEqual(config.workspace, Path("."))
        self.assertEqual(config.provider, "anthropic")
        self.assertEqual(config.model_id, "claude-sonnet-4-5")
        self.assertEqual(config.max_sessions, 32)
        self.assertIsNone(config.usage_file)
        self.assertEqual(config.host, "127.0.0.1")
        self.assertEqual(config.port, 8000)

    def test_read_only_accepts_documented_values(self) -> None:
        for raw in ("true", "TRUE", "True", "1", "yes", "YES"):
            with self.subTest(raw=raw):
                with patch.dict(os.environ, {"GAOCLAW_API_KEY": API_KEY, "GAOCLAW_READ_ONLY": raw}, clear=True):
                    self.assertTrue(load_config().read_only)
        for raw in ("false", "FALSE", "0", "no", "No"):
            with self.subTest(raw=raw):
                with patch.dict(os.environ, {"GAOCLAW_API_KEY": API_KEY, "GAOCLAW_READ_ONLY": raw}, clear=True):
                    self.assertFalse(load_config().read_only)

    def test_read_only_rejects_other_values(self) -> None:
        with patch.dict(os.environ, {"GAOCLAW_API_KEY": API_KEY, "GAOCLAW_READ_ONLY": "maybe"}, clear=True):
            with self.assertRaises(ValueError) as ctx:
                load_config()
        self.assertIn("GAOCLAW_READ_ONLY", str(ctx.exception))

    def test_bad_max_sessions_names_the_variable(self) -> None:
        with patch.dict(os.environ, {"GAOCLAW_API_KEY": API_KEY, "GAOCLAW_MAX_SESSIONS": "abc"}, clear=True):
            with self.assertRaises(ValueError) as ctx:
                load_config()
        self.assertIn("GAOCLAW_MAX_SESSIONS", str(ctx.exception))

    def test_bad_port_is_rejected(self) -> None:
        for raw in ("abc", "0", "70000"):
            with self.subTest(raw=raw):
                with patch.dict(os.environ, {"GAOCLAW_API_KEY": API_KEY, "GAOCLAW_PORT": raw}, clear=True):
                    with self.assertRaises(ValueError) as ctx:
                        load_config()
                self.assertIn("GAOCLAW_PORT", str(ctx.exception))


class HealthTests(unittest.TestCase):
    def test_healthz_needs_no_token(self) -> None:
        with patch.dict(os.environ, {"GAOCLAW_API_KEY": API_KEY}, clear=True):
            client = make_client(load_config())
        response = client.get("/healthz")
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(
            set(body),
            {"status", "version", "read_only", "provider", "model_id"},
        )
        self.assertEqual(body["status"], "ok")
        self.assertTrue(body["read_only"])
        self.assertEqual(body["provider"], "anthropic")
        self.assertEqual(body["model_id"], "claude-sonnet-4-5")
        self.assertTrue(body["version"])
        self.assertNotIn(API_KEY, response.text)

    def test_healthz_reflects_read_only_flag(self) -> None:
        with patch.dict(os.environ, {"GAOCLAW_API_KEY": API_KEY, "GAOCLAW_READ_ONLY": "false"}, clear=True):
            client = make_client(load_config())
        self.assertFalse(client.get("/healthz").json()["read_only"])


class AuthTests(unittest.TestCase):
    def setUp(self) -> None:
        self.client = make_client(make_config(Path(".")))

    def test_missing_token_is_unauthorized(self) -> None:
        response = self.client.get("/v1/models")
        self.assertEqual(response.status_code, 401)
        body = response.json()
        self.assertEqual(body["error"]["code"], "unauthorized")
        self.assertIn("message", body["error"])

    def test_wrong_token_is_unauthorized(self) -> None:
        response = self.client.get("/v1/models", headers={"Authorization": "Bearer wrong-key"})
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.json()["error"]["code"], "unauthorized")

    def test_malformed_header_is_unauthorized(self) -> None:
        for header in ("Basic abc", "Bearer", f"Bearer{API_KEY}", ""):
            with self.subTest(header=header):
                response = self.client.get("/v1/models", headers={"Authorization": header})
                self.assertEqual(response.status_code, 401)
                self.assertEqual(response.json()["error"]["code"], "unauthorized")

    def test_non_ascii_token_is_rejected_not_crashed(self) -> None:
        # 非 ASCII 值曾会让 str 版 compare_digest 抛 TypeError；这里固定住：只 401，不 500。
        request = _StubRequest("Bearer 密钥", make_config(Path(".")))
        with self.assertRaises(HTTPException) as ctx:
            asyncio.run(require_api_key(request))
        self.assertEqual(ctx.exception.status_code, 401)


class ModelsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.client = make_client(make_config(Path(".")))

    def test_models_with_token(self) -> None:
        response = self.client.get("/v1/models", headers=AUTH)
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertIn("anthropic", body["providers"])
        self.assertTrue(body["models"])
        model = next(item for item in body["models"] if item["provider"] == "anthropic")
        self.assertEqual(
            set(model),
            {
                "id",
                "name",
                "api",
                "provider",
                "base_url",
                "context_window",
                "max_tokens",
                "reasoning",
                "input",
                "cost",
            },
        )
        self.assertEqual(set(model["cost"]), {"input", "output", "cache_read", "cache_write"})


class UsageTests(unittest.TestCase):
    def setUp(self) -> None:
        import tempfile

        self._tmpdir = tempfile.TemporaryDirectory()
        self.usage_file = Path(self._tmpdir.name) / "usage.jsonl"
        ledger = UsageLedger(self.usage_file)
        ledger.record(
            UsageRecord(
                ts=1_700_000_000.0,
                session_id=SESSION_ID,
                provider="anthropic",
                model="claude-sonnet-4-5",
                input_tokens=1000,
                output_tokens=500,
                total_tokens=1500,
                cost_usd=0.5,
            )
        )
        ledger.record(
            UsageRecord(
                ts=1_700_100_000.0,
                session_id="session_other",
                provider="anthropic",
                model="claude-sonnet-4-5",
                input_tokens=10,
                output_tokens=5,
                total_tokens=15,
                cost_usd=0.25,
            )
        )
        self.client = make_client(make_config(Path("."), usage_file=str(self.usage_file)))

    def tearDown(self) -> None:
        self._tmpdir.cleanup()

    def test_usage_by_model(self) -> None:
        response = self.client.get("/v1/usage?by=model", headers=AUTH)
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["by"], "model")
        self.assertEqual(body["groups"]["claude-sonnet-4-5"]["calls"], 2)
        self.assertEqual(body["groups"]["claude-sonnet-4-5"]["total_tokens"], 1515)
        self.assertEqual(body["total"]["calls"], 2)
        self.assertEqual(body["total"]["cost_usd"], 0.75)

    def test_usage_by_day_and_session(self) -> None:
        by_day = self.client.get("/v1/usage?by=day", headers=AUTH)
        self.assertEqual(by_day.status_code, 200)
        day_groups = by_day.json()["groups"]
        self.assertEqual(len(day_groups), 2)
        self.assertTrue(all(len(key) == 10 and key.count("-") == 2 for key in day_groups))

        by_session = self.client.get("/v1/usage?by=session", headers=AUTH)
        self.assertEqual(by_session.status_code, 200)
        self.assertEqual(set(by_session.json()["groups"]), {SESSION_ID, "session_other"})

    def test_usage_defaults_to_model(self) -> None:
        response = self.client.get("/v1/usage", headers=AUTH)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["by"], "model")

    def test_usage_rejects_unknown_dimension(self) -> None:
        response = self.client.get("/v1/usage?by=provider", headers=AUTH)
        self.assertEqual(response.status_code, 422)
        self.assertEqual(response.json()["error"]["code"], "validation_error")

    def test_usage_requires_token(self) -> None:
        self.assertEqual(self.client.get("/v1/usage").status_code, 401)


class SessionTests(unittest.TestCase):
    def setUp(self) -> None:
        import tempfile

        self._tmpdir = tempfile.TemporaryDirectory()
        self.workspace = Path(self._tmpdir.name)
        self.client = make_client(make_config(self.workspace))

    def tearDown(self) -> None:
        self._tmpdir.cleanup()

    def test_sessions_empty_workspace(self) -> None:
        response = self.client.get("/v1/sessions", headers=AUTH)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"sessions": []})

    def test_sessions_lists_created_session(self) -> None:
        create_session(self.workspace)
        response = self.client.get("/v1/sessions", headers=AUTH)
        self.assertEqual(response.status_code, 200)
        sessions = response.json()["sessions"]
        self.assertEqual(len(sessions), 1)
        self.assertEqual(sessions[0]["session_id"], SESSION_ID)
        self.assertEqual(sessions[0]["message_count"], 1)
        self.assertTrue(sessions[0]["created_at"])
        self.assertIsNone(sessions[0]["last_usage"])

    def test_sessions_requires_token(self) -> None:
        self.assertEqual(self.client.get("/v1/sessions").status_code, 401)

    def test_session_detail(self) -> None:
        create_session(self.workspace)
        response = self.client.get(f"/v1/sessions/{SESSION_ID}", headers=AUTH)
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["session_id"], SESSION_ID)
        self.assertEqual(body["provider"], "anthropic")
        self.assertEqual(body["model_id"], "claude-sonnet-4-5")
        self.assertEqual(len(body["entries"]), 1)
        self.assertEqual(body["leaf_id"], body["entries"][0]["id"])

    def test_session_detail_missing_returns_error_body(self) -> None:
        response = self.client.get("/v1/sessions/session_missing", headers=AUTH)
        self.assertEqual(response.status_code, 404)
        body = response.json()
        self.assertEqual(set(body), {"error"})
        self.assertEqual(body["error"]["code"], "not_found")
        self.assertTrue(body["error"]["message"])

    def test_session_detail_rejects_path_traversal(self) -> None:
        response = self.client.get("/v1/sessions/%2E%2E%2Fescape", headers=AUTH)
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.json()["error"]["code"], "not_found")

    def test_session_id_guard(self) -> None:
        self.assertFalse(_is_safe_session_id("../escape"))
        self.assertFalse(_is_safe_session_id("a/b"))
        self.assertFalse(_is_safe_session_id(""))
        self.assertTrue(_is_safe_session_id(SESSION_ID))

    def test_session_tree(self) -> None:
        create_session(self.workspace)
        response = self.client.get(f"/v1/sessions/{SESSION_ID}/tree", headers=AUTH)
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["session_id"], SESSION_ID)
        self.assertEqual(len(body["tree"]), 1)
        self.assertEqual(body["tree"][0]["children"], [])

    def test_session_tree_missing(self) -> None:
        response = self.client.get("/v1/sessions/session_missing/tree", headers=AUTH)
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.json()["error"]["code"], "not_found")


class ForkTests(unittest.TestCase):
    def setUp(self) -> None:
        import tempfile

        self._tmpdir = tempfile.TemporaryDirectory()
        self.workspace = Path(self._tmpdir.name)
        self.store = create_session(self.workspace)
        self.entry_id = self.store.list_entry_ids()[0]

    def tearDown(self) -> None:
        self._tmpdir.cleanup()

    def test_fork_blocked_in_read_only_mode(self) -> None:
        client = make_client(make_config(self.workspace, read_only=True))
        response = client.post(f"/v1/sessions/{SESSION_ID}/fork", json={"entry_id": self.entry_id}, headers=AUTH)
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json()["error"]["code"], "forbidden")
        self.assertEqual(len(list((self.workspace / ".gaoclaw" / "sessions").iterdir())), 1)

    def test_fork_creates_new_session(self) -> None:
        client = make_client(make_config(self.workspace, read_only=False))
        response = client.post(f"/v1/sessions/{SESSION_ID}/fork", json={"entry_id": self.entry_id}, headers=AUTH)
        self.assertEqual(response.status_code, 200)
        new_id = response.json()["session_id"]
        self.assertNotEqual(new_id, SESSION_ID)
        self.assertTrue((self.workspace / ".gaoclaw" / "sessions" / new_id / "meta.json").is_file())

    def test_fork_unknown_entry(self) -> None:
        client = make_client(make_config(self.workspace, read_only=False))
        response = client.post(f"/v1/sessions/{SESSION_ID}/fork", json={"entry_id": "nope"}, headers=AUTH)
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.json()["error"]["code"], "not_found")

    def test_fork_missing_session(self) -> None:
        client = make_client(make_config(self.workspace, read_only=False))
        response = client.post("/v1/sessions/session_missing/fork", json={"entry_id": "nope"}, headers=AUTH)
        self.assertEqual(response.status_code, 404)

    def test_fork_requires_token(self) -> None:
        client = make_client(make_config(self.workspace, read_only=False))
        response = client.post(f"/v1/sessions/{SESSION_ID}/fork", json={"entry_id": self.entry_id})
        self.assertEqual(response.status_code, 401)


class AppShapeTests(unittest.TestCase):
    def test_all_endpoints_registered(self) -> None:
        app = create_app(make_config(Path(".")))
        paths = {route.path for route in app.routes}
        self.assertTrue(EXPECTED_PATHS.issubset(paths))
        self.assertIn("/v1/chat", paths)
        self.assertIn("/v1/chat/stream", paths)

    def test_openapi_lists_endpoints(self) -> None:
        app = create_app(make_config(Path(".")))
        paths = set(app.openapi()["paths"])
        self.assertTrue(EXPECTED_PATHS.issubset(paths))

    def test_openapi_description_is_chinese(self) -> None:
        app = create_app(make_config(Path(".")))
        self.assertIn("GaoClaw", app.description)
        self.assertIn("只读", app.description)

    def test_unhandled_exception_hides_traceback(self) -> None:
        app = create_app(make_config(Path(".")))

        @app.get("/boom")
        async def boom() -> None:
            raise RuntimeError("内部细节 secret-token")

        client = TestClient(app, raise_server_exceptions=False)
        response = client.get("/boom")
        self.assertEqual(response.status_code, 500)
        body = response.json()
        self.assertEqual(body["error"]["code"], "internal_error")
        self.assertEqual(body["error"]["message"], "服务器内部错误，详情见服务端日志")
        self.assertNotIn("Traceback", response.text)
        self.assertNotIn("RuntimeError", response.text)
        self.assertNotIn("secret-token", response.text)

    def test_unknown_path_uses_error_body(self) -> None:
        client = make_client(make_config(Path(".")))
        response = client.get("/v1/nope", headers=AUTH)
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.json()["error"]["code"], "not_found")


if __name__ == "__main__":
    unittest.main()
