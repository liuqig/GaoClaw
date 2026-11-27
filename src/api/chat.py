from __future__ import annotations

"""
对话端点：`POST /v1/chat`（一轮一响应）与 `POST /v1/chat/stream`（SSE）。

分工：会话的创建/复用/回收与串行锁在 `api.sessions.SessionPool`；这里只做
「取会话 → 拿该会话的锁 → 跑一轮 → 把结果或事件翻成 HTTP」。
"""

import asyncio
import contextlib
import json
import logging
from collections.abc import AsyncIterator
from typing import Any

from fastapi import Depends, FastAPI, HTTPException
from fastapi.responses import StreamingResponse

from agent_core.types import AgentEvent
from ai.types import AssistantMessage, TextContent
from coding_agent.agent_session import AgentSession

from .app import AppState, _require_store
from .auth import require_api_key
from .config import ApiConfig
from .schemas import ChatCost, ChatRequest, ChatResponse
from .sessions import SessionNotFound, SessionPool

logger = logging.getLogger("gaoclaw.api")

_STREAM_HEADERS = {"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}

# agent 事件自带的通用元字段，字段名与 agent_core 一致（camelCase），原样透传。
_BASE_EVENT_FIELDS = ("type", "runId", "turnId", "eventId", "timestamp", "sessionId")


def register_chat_routes(app: FastAPI, config: ApiConfig, state: AppState) -> None:
    """注册两个对话端点；复用装配阶段建好的 `config` 与 `state.pool`。"""

    pool = state.pool

    @app.post(
        "/v1/chat",
        response_model=ChatResponse,
        summary="对话（非流式）",
        description=(
            "跑完一轮对话后一次性返回最终助手文本、结束原因、用量与花费。"
            "不传 `session_id` 会新建会话并在响应里返回新 ID；传了则续在该会话上。"
            "只读与工作区是服务端策略，请求体里的同名字段会被忽略。"
        ),
    )
    async def chat(payload: ChatRequest, _: None = Depends(require_api_key)) -> ChatResponse:
        session_id, session, lock = await _acquire(pool, config, payload)
        async with lock:
            messages = await session.prompt(payload.prompt)
        assistant = _final_assistant(messages)
        usage, cost = _usage_payload(session)
        return ChatResponse(
            session_id=session_id,
            text=_text_of(assistant),
            stop_reason=getattr(assistant, "stop_reason", "stop"),
            usage=usage,
            cost=cost,
            read_only=config.read_only,
        )

    @app.post(
        "/v1/chat/stream",
        response_class=StreamingResponse,
        summary="对话（SSE 流式）",
        description=(
            "以 `text/event-stream` 逐条推送：首条 `{\"type\":\"session\"}`，中间是 agent 事件"
            "（`message_update` 的文本增量、`tool_execution_start/end`、`turn_start/turn_end` 等），"
            "最后一条 `{\"type\":\"done\"}` 带用量与花费；失败则以 `{\"type\":\"error\"}` 收尾。"
            "客户端中途断开只会取消这一轮，会话与锁都会被正确释放。"
        ),
    )
    async def chat_stream(
        payload: ChatRequest,
        _: None = Depends(require_api_key),
    ) -> StreamingResponse:
        session_id, session, lock = await _acquire(pool, config, payload)
        return StreamingResponse(
            _stream_events(
                session=session,
                lock=lock,
                prompt=payload.prompt,
                session_id=session_id,
                read_only=config.read_only,
            ),
            media_type="text/event-stream",
            headers=_STREAM_HEADERS,
        )


async def _acquire(
    pool: SessionPool,
    config: ApiConfig,
    payload: ChatRequest,
) -> tuple[str, AgentSession, asyncio.Lock]:
    """取（或建）会话。

    未知 `session_id` 与 `GET /v1/sessions/{id}` 用同一个 404 判断，语义保持一致；
    provider/model_id 解析失败是客户端参数问题，翻成 400。
    """

    if payload.session_id is not None:
        _require_store(config.workspace, payload.session_id)

    provider = payload.provider or config.provider
    model_id = payload.model_id or config.model_id
    try:
        return await pool.get_or_create(
            payload.session_id,
            provider=provider,
            model_id=model_id,
            system_prompt=payload.system_prompt or "",
        )
    except SessionNotFound as exc:
        raise HTTPException(status_code=404, detail=f"会话不存在：{exc}") from exc
    except KeyError as exc:  # ai.model_catalog.ModelNotFoundError
        logger.warning("模型解析失败 provider=%s model_id=%s: %s", provider, model_id, exc)
        raise HTTPException(
            status_code=400,
            detail=f"未知模型：provider={provider} model_id={model_id}，请先用 GET /v1/models 确认",
        ) from exc


async def _stream_events(
    *,
    session: AgentSession,
    lock: asyncio.Lock,
    prompt: str,
    session_id: str,
    read_only: bool,
) -> AsyncIterator[str]:
    """把一轮对话翻成 SSE 帧。

    agent 的 listener 是同步回调，只能 `put_nowait`，所以事件统一进队列；驱动任务
    结束时也往同一个队列投一条结束标记，事件与结束标记的先后天然正确，不需要额外同步。
    """

    queue: asyncio.Queue[tuple[str, Any]] = asyncio.Queue()
    unsubscribe = session.subscribe(lambda event: queue.put_nowait(("event", event)))

    async def _drive() -> None:
        try:
            async with lock:
                messages = await session.prompt(prompt)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # 错误也要走 SSE，不能让连接裸断
            queue.put_nowait(("error", exc))
        else:
            queue.put_nowait(("done", messages))

    driver = asyncio.create_task(_drive())
    try:
        # 两个键名都发：agent 事件用 camelCase（`sessionId`），而 `/v1/chat` 响应体用
        # snake_case（`session_id`），客户端对哪一边都能直接取到。
        yield _sse({"type": "session", "session_id": session_id, "sessionId": session_id, "read_only": read_only})
        while True:
            kind, payload = await queue.get()
            if kind == "event":
                yield _sse(_event_payload(payload))
                continue
            if kind == "error":
                logger.warning("流式对话失败 session_id=%s: %s", session_id, payload)
                yield _sse({"type": "error", "message": str(payload)})
                return
            assistant = _final_assistant(payload)
            usage, cost = _usage_payload(session)
            yield _sse(
                {
                    "type": "done",
                    "session_id": session_id,
                    "sessionId": session_id,
                    "stop_reason": getattr(assistant, "stop_reason", "stop"),
                    "usage": usage,
                    "cost": cost.model_dump(),
                }
            )
            return
    finally:
        # 客户端断开时 Starlette 会取消本生成器（CancelledError）或 aclose（GeneratorExit）：
        # 无论哪条路径都要退订 + 取消驱动任务——驱动任务内部的 `async with lock` 随之释放锁，
        # 会话本身留在池里，下一次请求照常复用。
        unsubscribe()
        if not driver.done():
            driver.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await driver


def _event_payload(event: AgentEvent) -> dict[str, Any]:
    """把 agent 事件投影成 JSON 安全的 SSE 载荷。

    原始事件里带 dataclass 对象（`AssistantMessage` / `AgentToolResult`），直接
    `json.dumps` 会失败；因此元字段（camelCase，与 `agent_core` 一致）原样透传，
    消息类字段换成 `role` / 文本 / 增量这样的投影。
    """

    payload: dict[str, Any] = {name: event.get(name) for name in _BASE_EVENT_FIELDS}
    kind = str(event.get("type") or "")
    if kind in {"message_start", "message_update", "message_end"}:
        message = event.get("message")
        payload["role"] = getattr(message, "role", None)
        payload["text"] = _text_of(message)
    if kind == "message_update":
        update = event.get("assistantMessageEvent") or {}
        payload["delta"] = update.get("delta") or ""
        payload["contentIndex"] = update.get("contentIndex")
    elif kind == "tool_execution_start":
        payload["toolCallId"] = event.get("toolCallId")
        payload["toolName"] = event.get("toolName")
        payload["args"] = event.get("args") or {}
    elif kind == "tool_execution_end":
        payload["toolCallId"] = event.get("toolCallId")
        payload["toolName"] = event.get("toolName")
        payload["isError"] = bool(event.get("isError"))
        payload["text"] = _text_of(event.get("result"))
    elif kind == "turn_end":
        payload["stop_reason"] = getattr(event.get("message"), "stop_reason", None)
    elif kind == "error":
        payload["message"] = event.get("error")
    return payload


def _sse(payload: dict[str, Any]) -> str:
    return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"


def _final_assistant(messages: list[Any]) -> AssistantMessage | None:
    for message in reversed(messages):
        if isinstance(message, AssistantMessage):
            return message
    return None


def _text_of(message: Any) -> str:
    """拼接消息里的文本块；不是消息对象（或没有文本块）时返回空串。"""

    content = getattr(message, "content", None)
    if not isinstance(content, list):
        return ""
    return "".join(block.text for block in content if isinstance(block, TextContent))


def _usage_payload(session: AgentSession) -> tuple[dict[str, Any], ChatCost]:
    """取会话最近一次 LLM 调用的用量；没有调用过时给空用量与零花费。"""

    usage = session.last_usage or {}
    cost = usage.get("cost") or {}
    return usage, ChatCost(
        input=float(cost.get("input") or 0.0),
        output=float(cost.get("output") or 0.0),
        total=float(cost.get("total") or 0.0),
    )
