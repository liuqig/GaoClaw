from __future__ import annotations

"""
API 配置：全部来自环境变量，缺关键项即拒绝启动（fail closed）。

这里刻意不读命令行参数、不读配置文件、也没有默认 API key：
云上部署时最危险的失败模式是「忘了设 key 但服务照样起来」。
"""

import os
from dataclasses import dataclass
from pathlib import Path

API_KEY_ENV_VAR = "GAOCLAW_API_KEY"
READ_ONLY_ENV_VAR = "GAOCLAW_READ_ONLY"
WORKSPACE_ENV_VAR = "GAOCLAW_WORKSPACE"
PROVIDER_ENV_VAR = "GAOCLAW_PROVIDER"
MODEL_ID_ENV_VAR = "GAOCLAW_MODEL_ID"
MAX_SESSIONS_ENV_VAR = "GAOCLAW_MAX_SESSIONS"
USAGE_FILE_ENV_VAR = "GAOCLAW_USAGE_FILE"
HOST_ENV_VAR = "GAOCLAW_HOST"
PORT_ENV_VAR = "GAOCLAW_PORT"

_TRUE_VALUES = frozenset({"true", "1", "yes"})
_FALSE_VALUES = frozenset({"false", "0", "no"})


@dataclass(frozen=True)
class ApiConfig:
    """一次进程运行所需的全部配置；构造出来即为不可变。"""

    api_key: str
    read_only: bool = True
    workspace: Path = Path(".")
    provider: str = "anthropic"
    model_id: str = "claude-sonnet-4-5"
    max_sessions: int = 32
    usage_file: str | None = None
    host: str = "127.0.0.1"
    port: int = 8000


def load_config() -> ApiConfig:
    """从环境变量装载配置；缺 `GAOCLAW_API_KEY` 或解析失败都直接抛错。"""

    api_key = _read_str(API_KEY_ENV_VAR)
    if not api_key:
        raise RuntimeError(
            f"缺少必填环境变量 {API_KEY_ENV_VAR}：GaoClaw API 没有默认 key，"
            f"请先设置它（例如 export {API_KEY_ENV_VAR}=<随机长串>）再启动。"
        )

    return ApiConfig(
        api_key=api_key,
        read_only=_read_bool(READ_ONLY_ENV_VAR, default=True),
        workspace=Path(_read_str(WORKSPACE_ENV_VAR) or ".").expanduser(),
        provider=_read_str(PROVIDER_ENV_VAR) or "anthropic",
        model_id=_read_str(MODEL_ID_ENV_VAR) or "claude-sonnet-4-5",
        max_sessions=_read_int(MAX_SESSIONS_ENV_VAR, default=32, minimum=1),
        usage_file=_read_str(USAGE_FILE_ENV_VAR) or None,
        host=_read_str(HOST_ENV_VAR) or "127.0.0.1",
        port=_read_int(PORT_ENV_VAR, default=8000, minimum=1, maximum=65535),
    )


def _read_str(name: str) -> str:
    return (os.environ.get(name) or "").strip()


def _read_bool(name: str, *, default: bool) -> bool:
    raw = _read_str(name).lower()
    if not raw:
        return default
    if raw in _TRUE_VALUES:
        return True
    if raw in _FALSE_VALUES:
        return False
    raise ValueError(
        f"环境变量 {name} 的值 {raw!r} 不是合法布尔值，可选值：true / false / 1 / 0 / yes / no（大小写不敏感）"
    )


def _read_int(name: str, *, default: int, minimum: int | None = None, maximum: int | None = None) -> int:
    raw = _read_str(name)
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        raise ValueError(f"环境变量 {name} 的值 {raw!r} 不是合法整数") from None
    if minimum is not None and value < minimum:
        raise ValueError(f"环境变量 {name} 的值 {value} 小于下限 {minimum}")
    if maximum is not None and value > maximum:
        raise ValueError(f"环境变量 {name} 的值 {value} 大于上限 {maximum}")
    return value
