from __future__ import annotations

"""
API key 鉴权：`Authorization: Bearer <token>` + 常量时间比较。

设计取舍：token 只与进程内的配置比对，不落盘、不进日志，
比较用 `hmac.compare_digest`（按字节比，避免非 ASCII 值让它抛 TypeError）。
"""

import hmac
import logging
from typing import TYPE_CHECKING

from fastapi import HTTPException, Request

if TYPE_CHECKING:
    from .app import AppState

logger = logging.getLogger("gaoclaw.api")

_BEARER_SCHEME = "bearer"
_UNAUTHORIZED_MESSAGE = "缺少或无效的 API key：请携带 Authorization: Bearer <GAOCLAW_API_KEY>"


def _extract_bearer_token(header_value: str | None) -> str | None:
    """从 Authorization 头取出 token；格式不符一律返回 None。"""

    if not header_value:
        return None
    parts = header_value.split(None, 1)
    if len(parts) != 2 or parts[0].lower() != _BEARER_SCHEME:
        return None
    token = parts[1].strip()
    return token or None


async def require_api_key(request: Request) -> None:
    """FastAPI 依赖：校验 API key，任何不合规都统一 401。"""

    state: AppState = getattr(request.app.state, "api_state")
    token = _extract_bearer_token(request.headers.get("authorization"))
    expected = state.config.api_key.encode("utf-8")
    if token is None or not hmac.compare_digest(token.encode("utf-8"), expected):
        # 只记录失败事实与路径，绝不记录 token 或它的片段。
        logger.warning("鉴权失败 path=%s", request.url.path)
        raise HTTPException(status_code=401, detail=_UNAUTHORIZED_MESSAGE)
