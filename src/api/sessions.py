from __future__ import annotations

"""
API 层的会话池。

三条不变量：

1. **同一个 `session_id` 串行**：`agent_core.Agent` 在 `is_streaming` 时再 `prompt`
   会直接抛错，所以锁必须挂在会话上（per-session `asyncio.Lock`），而不是全局；
   全局锁只保护字典本身。
2. **只读由服务端决定**：`read_only_mode` 只从 `ApiConfig` 取，请求参数进不到这里。
3. **数量有上限**：超过 `max_sessions` 时回收最久未用且当前空闲的会话（先 `close()`
   退订再移出字典）；正在对话的会话不回收，宁可暂时超限也不打断请求。
"""

import asyncio
import logging
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from coding_agent.agent_session import AgentSession
from coding_agent.factory import create_agent_session
from coding_agent.types import CreateAgentSessionOptions

logger = logging.getLogger("gaoclaw.api")

# 注入点签名：测试用假工厂替换掉「真的去读 models.yaml / 建工具集」这一步。
SessionFactory = Callable[..., AgentSession]


class SessionNotFound(LookupError):
    """要恢复的会话不存在（HTTP 层翻译成 404）。"""


@dataclass
class _Entry:
    """一个活跃会话 + 它自己的串行锁 + 最近使用时刻。"""

    session: AgentSession
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    last_used: float = field(default_factory=time.monotonic)


def default_session_factory(
    *,
    workspace: Path,
    read_only: bool,
    provider: str,
    model_id: str,
    system_prompt: str,
    session_id: str | None,
) -> AgentSession:
    """按服务端策略建/恢复会话；`read_only_mode` 不接受任何外部输入。"""

    return create_agent_session(
        CreateAgentSessionOptions(
            workspace_dir=workspace,
            provider=provider,
            model_id=model_id,
            system_prompt=system_prompt or "",
            session_id=session_id,
            read_only_mode=read_only,
        )
    )


class SessionPool:
    """`session_id -> (AgentSession, per-session lock)` 的有界池。"""

    def __init__(
        self,
        *,
        workspace: str | Path,
        read_only: bool,
        max_sessions: int = 32,
        factory: SessionFactory | None = None,
    ) -> None:
        self._workspace = Path(workspace)
        self._read_only = bool(read_only)
        self._max_sessions = max(1, int(max_sessions))
        self._factory: SessionFactory = factory or default_session_factory
        self._entries: dict[str, _Entry] = {}
        self._lock = asyncio.Lock()

    async def get_or_create(
        self,
        session_id: str | None,
        *,
        provider: str,
        model_id: str,
        system_prompt: str = "",
    ) -> tuple[str, AgentSession, asyncio.Lock]:
        """取会话（带 `session_id` 就复用/从磁盘恢复），返回 (id, session, 该会话的锁)。

        调用方必须 `async with` 返回的锁再发 prompt——锁只在这里被创建和复用，
        不在这里持有，避免把整轮对话塞进全局锁里。
        """

        async with self._lock:
            if session_id is not None:
                existing = self._entries.get(session_id)
                if existing is not None:
                    existing.last_used = time.monotonic()
                    return existing.session.session_id, existing.session, existing.lock

            self._evict_locked()
            session = self._factory(
                workspace=self._workspace,
                read_only=self._read_only,
                provider=provider,
                model_id=model_id,
                system_prompt=system_prompt,
                session_id=session_id,
            )
            entry = _Entry(session=session)
            self._entries[session.session_id] = entry
            logger.info("会话池装载 session_id=%s active=%d", session.session_id, len(self._entries))
            return session.session_id, session, entry.lock

    async def close_all(self) -> None:
        """关闭全部会话（进程退出时调用）。"""

        async with self._lock:
            sessions = [entry.session for entry in self._entries.values()]
            self._entries.clear()
        for session in sessions:
            _close_quietly(session)

    def peek(self, session_id: str) -> AgentSession | None:
        """只读查看某个会话是否在池里（供 `GET /v1/sessions` 与测试断言用）。"""

        entry = self._entries.get(session_id)
        return entry.session if entry is not None else None

    def usage(self, session_id: str) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
        """返回 (last_usage, cumulative_usage)；不在池里则 (None, None)。"""

        session = self.peek(session_id)
        if session is None:
            return None, None
        return session.last_usage, session.cumulative_usage

    def active_ids(self) -> list[str]:
        """当前池里的会话 ID（按字典顺序，便于断言）。"""

        return sorted(self._entries)

    def __len__(self) -> int:
        return len(self._entries)

    def _evict_locked(self) -> None:
        """回收空闲的 LRU 会话，直到再放一个也不会超过上限。

        调用时必须已持有全局锁。正在被 `async with` 持有的会话跳过：关掉它会让
        进行中的一轮对话直接失败，代价远高于短暂超限。
        """

        while len(self._entries) >= self._max_sessions:
            idle = [sid for sid, entry in self._entries.items() if not entry.lock.locked()]
            if not idle:
                logger.warning("会话池已满且全部在用，暂时超限 active=%d max=%d", len(self._entries), self._max_sessions)
                return
            victim_id = min(idle, key=lambda sid: self._entries[sid].last_used)
            session = self._entries.pop(victim_id).session
            logger.info("会话池回收 session_id=%s active=%d", victim_id, len(self._entries))
            _close_quietly(session)


def _close_quietly(session: AgentSession) -> None:
    """关闭会话；失败只记日志，回收流程不能因为一个坏会话停住。"""

    try:
        session.close()
    except Exception:
        logger.warning("关闭会话失败 session_id=%s", getattr(session, "session_id", "?"), exc_info=True)
