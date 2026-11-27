from __future__ import annotations

"""
GaoClaw HTTP API 的应用工厂。

结构分三层，下一个任务（对话/流式端点）只需要往里挂东西，不用改结构：
1. `AppState` —— 跨路由共享的运行时状态（配置 + 会话池）；
2. `register_base_routes()` —— 只读端点；
3. `register_chat_routes()` —— `/v1/chat` 与 `/v1/chat/stream` 的注册点（实现在 `api.chat`）。
"""

import logging
import re
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.responses import Response

from ai.models import get_models, get_providers
from ai.types import Model
from ai.usage import AggregateBy, UsageLedger
from coding_agent.resources import RESOURCE_DIR_NAME
from coding_agent.session_store import SessionStore, new_session_id

from .auth import require_api_key
from .config import ApiConfig, load_config
from .schemas import (
    API_VERSION,
    ErrorBody,
    ErrorResponse,
    ForkRequest,
    ForkResponse,
    HealthResponse,
    ModelInfo,
    ModelsResponse,
    SessionDetail,
    SessionsResponse,
    SessionSummary,
    SessionTreeResponse,
    UsageResponse,
)
from .sessions import SessionPool

logger = logging.getLogger("gaoclaw.api")

STATE_ATTR = "api_state"

# 会话 ID 会拼进磁盘路径，只放行安全字符，避免 `../` 把读取带出会话目录。
_SAFE_SESSION_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")

_ERROR_CODES = {
    400: "bad_request",
    401: "unauthorized",
    403: "forbidden",
    404: "not_found",
    405: "method_not_allowed",
    409: "conflict",
    422: "validation_error",
    429: "too_many_requests",
    500: "internal_error",
}

_TOTAL_FIELDS = (
    "input_tokens",
    "output_tokens",
    "cache_read_tokens",
    "cache_write_tokens",
    "total_tokens",
)

_API_DESCRIPTION = """GaoClaw 的 HTTP 接口层。

- **单实例**：一个进程对应一个工作区（`GAOCLAW_WORKSPACE`）与一份 API key。
- **默认只读**（`GAOCLAW_READ_ONLY=true`）：只有显式关掉只读才会写盘。
- **鉴权**：除 `/healthz` 外，所有端点都要带 `Authorization: Bearer <GAOCLAW_API_KEY>`。
- **本层范围**：只读端点、会话 fork，以及对话与流式接口（`/v1/chat`、`/v1/chat/stream`）。
"""


@dataclass
class AppState:
    """跨路由共享的运行时状态。

    路由统一通过 `request.app.state.api_state` 取，扩展时不必改装配流程。
    """

    config: ApiConfig
    pool: SessionPool
    sessions: dict[str, Any] = field(default_factory=dict)


def create_app(config: ApiConfig | None = None) -> FastAPI:
    """组装 FastAPI 应用；不传配置时按环境变量装载（缺 key 会抛 RuntimeError）。"""

    cfg = config if config is not None else load_config()
    state = AppState(
        config=cfg,
        pool=SessionPool(workspace=cfg.workspace, read_only=cfg.read_only, max_sessions=cfg.max_sessions),
    )

    app = FastAPI(
        title="GaoClaw API",
        version=API_VERSION,
        description=_API_DESCRIPTION,
        lifespan=_make_lifespan(state),
    )
    setattr(app.state, STATE_ATTR, state)

    _install_middleware(app)
    _install_exception_handlers(app)
    register_base_routes(app)
    register_chat_routes(app, cfg, state)
    return app


def _make_lifespan(state: AppState) -> Callable[[FastAPI], Any]:
    """关闭钩子：进程退出时把池里的会话逐个 `close()`，别留下悬挂的订阅。"""

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        _ = app
        try:
            yield
        finally:
            await state.pool.close_all()

    return lifespan


def register_chat_routes(app: FastAPI, config: ApiConfig, state: AppState) -> None:
    """对话与流式端点的注册点；实现放在 `api.chat`，这里只做一次局部转发。

    `import` 写在函数内是为了打断 `app` ↔ `chat` 的循环依赖（`chat` 需要
    `_state` / `_require_store` 等本模块的装配细节）。
    """

    from .chat import register_chat_routes as _register_chat_routes

    _register_chat_routes(app, config, state)


def register_base_routes(app: FastAPI) -> None:
    """注册本任务实现的只读端点（`/healthz` 免鉴权，其余全部鉴权）。"""

    @app.get(
        "/healthz",
        response_model=HealthResponse,
        summary="健康检查",
        description="探活端点，**不需要鉴权**：只返回版本、只读开关与默认模型，不泄漏任何密钥或工作区路径。",
    )
    async def healthz(request: Request) -> HealthResponse:
        cfg = _state(request).config
        return HealthResponse(
            status="ok",
            version=API_VERSION,
            read_only=cfg.read_only,
            provider=cfg.provider,
            model_id=cfg.model_id,
        )

    @app.get(
        "/v1/models",
        response_model=ModelsResponse,
        summary="列出可用模型",
        description="返回 models.yaml 里全部 provider 与模型（含单价）。纯静态读取，不发起上游请求。",
    )
    async def list_models(request: Request, _: None = Depends(require_api_key)) -> ModelsResponse:
        providers = get_providers()
        models = [_model_info(model) for provider in providers for model in get_models(provider)]
        return ModelsResponse(providers=providers, models=models)

    @app.get(
        "/v1/usage",
        response_model=UsageResponse,
        summary="用量汇总",
        description="按 model / day / session 汇总用量账本（JSONL）。账本不存在时返回空分组与零合计。",
    )
    async def usage(
        request: Request,
        by: AggregateBy = Query("model", description="分组维度：model（按模型）/ day（按 UTC 日期）/ session（按会话）"),
        _: None = Depends(require_api_key),
    ) -> UsageResponse:
        ledger = _ledger(_state(request).config)
        groups = ledger.aggregate(by)
        return UsageResponse(by=by, groups=groups, total=_sum_groups(groups))

    @app.get(
        "/v1/sessions",
        response_model=SessionsResponse,
        summary="列出会话",
        description=(
            "扫描工作区 `<workspace>/.gaoclaw/sessions/` 下的会话目录，按创建时间倒序返回摘要。"
            "会话池里的活跃会话额外带上 `last_usage` / `cumulative_usage`，其余为 null。"
        ),
    )
    async def list_sessions(request: Request, _: None = Depends(require_api_key)) -> SessionsResponse:
        state = _state(request)
        workspace = state.config.workspace
        summaries: list[SessionSummary] = []
        for session_id in _iter_session_ids(workspace):
            store = SessionStore(workspace, session_id)
            meta = _read_meta(store)
            if meta is None:
                continue
            summaries.append(_summary(store, session_id, meta, usage=state.pool.usage(session_id)))
        summaries.sort(key=lambda item: item.created_at or "", reverse=True)
        return SessionsResponse(sessions=summaries)

    @app.get(
        "/v1/sessions/{session_id}",
        response_model=SessionDetail,
        summary="读取单个会话",
        description="返回会话元数据、消息条数与 entry 列表；会话不存在（或 ID 不合法）一律 404。",
    )
    async def get_session(
        session_id: str,
        request: Request,
        _: None = Depends(require_api_key),
    ) -> SessionDetail:
        store = _require_store(_state(request).config.workspace, session_id)
        meta = _read_meta(store) or {}
        summary = _summary(store, session_id, meta)
        return SessionDetail(
            **summary.model_dump(),
            updated_at=meta.get("updated_at"),
            provider=meta.get("provider"),
            model_id=meta.get("model_id"),
            leaf_id=store.get_leaf_id(),
            entries=store.list_entries(),
        )

    @app.get(
        "/v1/sessions/{session_id}/tree",
        response_model=SessionTreeResponse,
        summary="读取会话树",
        description="把会话的 entry 按 parent_id 组织成树（节点含 children），用于前端展示分支。",
    )
    async def get_session_tree(
        session_id: str,
        request: Request,
        _: None = Depends(require_api_key),
    ) -> SessionTreeResponse:
        store = _require_store(_state(request).config.workspace, session_id)
        return SessionTreeResponse(session_id=session_id, tree=store.get_session_tree())

    @app.post(
        "/v1/sessions/{session_id}/fork",
        response_model=ForkResponse,
        summary="分叉会话",
        description=(
            "从指定 entry 复制历史，生成一个新会话目录并返回其 ID。"
            "只读模式（`GAOCLAW_READ_ONLY=true`）下会 403：fork 会写盘，必须显式关闭只读。"
        ),
    )
    async def fork_session(
        session_id: str,
        payload: ForkRequest,
        request: Request,
        _: None = Depends(require_api_key),
    ) -> ForkResponse:
        state = _state(request)
        if state.config.read_only:
            raise HTTPException(
                status_code=403,
                detail="只读模式（GAOCLAW_READ_ONLY=true）下不允许创建会话：fork 会写盘，请显式设为 false 再调用",
            )
        store = _require_store(state.config.workspace, session_id)
        if payload.entry_id not in store.list_entry_ids():
            raise HTTPException(status_code=404, detail=f"会话 {session_id} 中不存在 entry：{payload.entry_id}")
        forked_id = new_session_id()
        store.fork_to(forked_id, from_entry_id=payload.entry_id)
        logger.info("会话分叉 session_id=%s entry_id=%s forked_id=%s", session_id, payload.entry_id, forked_id)
        return ForkResponse(session_id=forked_id)


def _install_middleware(app: FastAPI) -> None:
    """访问日志：只记 method / path / status / 耗时，绝不记请求体与 prompt 正文。"""

    @app.middleware("http")
    async def log_request(
        request: Request,
        call_next: Callable[[Request], Awaitable[Response]],
    ) -> Response:
        started_at = time.perf_counter()
        try:
            response = await call_next(request)
        except Exception:
            duration_ms = (time.perf_counter() - started_at) * 1000
            logger.warning(
                "method=%s path=%s status=500 duration_ms=%.1f",
                request.method,
                request.url.path,
                duration_ms,
            )
            raise
        duration_ms = (time.perf_counter() - started_at) * 1000
        logger.info(
            "method=%s path=%s status=%d duration_ms=%.1f",
            request.method,
            request.url.path,
            response.status_code,
            duration_ms,
        )
        return response


def _install_exception_handlers(app: FastAPI) -> None:
    """把所有错误响应统一成 `{"error": {"code", "message"}}`。"""

    @app.exception_handler(StarletteHTTPException)
    async def handle_http_exception(request: Request, exc: StarletteHTTPException) -> JSONResponse:
        return _error_response(exc.status_code, str(exc.detail))

    @app.exception_handler(RequestValidationError)
    async def handle_validation_error(request: Request, exc: RequestValidationError) -> JSONResponse:
        details = "; ".join(
            f"{'.'.join(str(part) for part in error.get('loc', ())) or 'request'}: {error.get('msg', '')}"
            for error in exc.errors()
        )
        return _error_response(422, f"请求参数校验失败：{details}", code="validation_error")

    @app.exception_handler(Exception)
    async def handle_unexpected_error(request: Request, exc: Exception) -> JSONResponse:
        # 堆栈只进日志；响应体固定文案，避免把内部路径/实现细节漏给调用方。
        logger.exception("未处理异常 method=%s path=%s", request.method, request.url.path)
        return _error_response(500, "服务器内部错误，详情见服务端日志", code="internal_error")


def _error_response(status_code: int, message: str, code: str | None = None) -> JSONResponse:
    body = ErrorResponse(
        error=ErrorBody(code=code or _ERROR_CODES.get(status_code, "error"), message=message)
    )
    return JSONResponse(status_code=status_code, content=body.model_dump())


def _state(request: Request) -> AppState:
    return getattr(request.app.state, STATE_ATTR)


def _model_info(model: Model) -> ModelInfo:
    return ModelInfo(
        id=model.id,
        name=model.name,
        api=str(model.api),
        provider=str(model.provider),
        base_url=model.base_url,
        context_window=model.context_window,
        max_tokens=model.max_tokens,
        reasoning=bool(model.reasoning),
        input=[str(item) for item in model.input],
        cost={
            "input": model.cost.input,
            "output": model.cost.output,
            "cache_read": model.cost.cache_read,
            "cache_write": model.cost.cache_write,
        },
    )


def _ledger(config: ApiConfig) -> UsageLedger:
    return UsageLedger(config.usage_file) if config.usage_file else UsageLedger()


def _sum_groups(groups: dict[str, dict[str, Any]]) -> dict[str, Any]:
    total: dict[str, Any] = {"calls": 0, **{name: 0 for name in _TOTAL_FIELDS}, "cost_usd": 0.0}
    for bucket in groups.values():
        total["calls"] += int(bucket.get("calls") or 0)
        for name in _TOTAL_FIELDS:
            total[name] += int(bucket.get(name) or 0)
        total["cost_usd"] = round(total["cost_usd"] + float(bucket.get("cost_usd") or 0.0), 6)
    return total


def _sessions_root(workspace: Path) -> Path:
    return workspace / RESOURCE_DIR_NAME / "sessions"


def _iter_session_ids(workspace: Path) -> list[str]:
    root = _sessions_root(workspace)
    if not root.is_dir():
        return []
    return [entry.name for entry in root.iterdir() if entry.is_dir() and _is_safe_session_id(entry.name)]


def _is_safe_session_id(session_id: str) -> bool:
    return bool(_SAFE_SESSION_ID.match(session_id)) and ".." not in session_id


def _read_meta(store: SessionStore) -> dict[str, Any] | None:
    """读 meta.json；坏文件只跳过该会话，不让整个列表 500。"""

    try:
        return store.read_meta()
    except (OSError, ValueError) as exc:
        logger.warning("跳过无法读取的会话 meta path=%s: %s", store.meta_file, exc)
        return None


def _require_store(workspace: Path, session_id: str) -> SessionStore:
    if not _is_safe_session_id(session_id):
        raise HTTPException(status_code=404, detail=f"会话不存在：{session_id}")
    store = SessionStore(workspace, session_id)
    if _read_meta(store) is None:
        raise HTTPException(status_code=404, detail=f"会话不存在：{session_id}")
    return store


def _summary(
    store: SessionStore,
    session_id: str,
    meta: dict[str, Any],
    usage: tuple[dict[str, Any] | None, dict[str, Any] | None] = (None, None),
) -> SessionSummary:
    last_usage, cumulative_usage = usage
    return SessionSummary(
        session_id=session_id,
        created_at=meta.get("created_at"),
        message_count=len(store.list_entry_ids()),
        last_usage=last_usage,
        cumulative_usage=cumulative_usage,
    )
