from __future__ import annotations

"""
控制台输出编码工具。

中文 Windows 上非 tty 的 stdout/stderr 默认用 cp936 编码，管道/重定向后终端按
UTF-8 解码就成了乱码；报告类模块统一在这里切到 UTF-8，避免每个入口各写一遍。
"""

import sys
from typing import TextIO


def _reconfigure(stream: TextIO) -> None:
    reconfigure = getattr(stream, "reconfigure", None)
    if reconfigure is None:
        return
    try:
        reconfigure(encoding="utf-8")
    except (ValueError, OSError):
        return


def ensure_utf8_stdout(stream: TextIO | None = None) -> None:
    """把标准输出（或给定流）重配置为 UTF-8。

    `io.StringIO` 之类不支持 `reconfigure` 的流会被静默跳过，因此可以在测试
    里用 `redirect_stdout` 包住而不报错。
    """
    _reconfigure(sys.stdout if stream is None else stream)


def ensure_utf8_stderr(stream: TextIO | None = None) -> None:
    """把标准错误（或给定流）重配置为 UTF-8；理由同 `ensure_utf8_stdout`。

    错误信息是乱码时最影响排查，所以 stderr 必须和 stdout 一起处理。
    """
    _reconfigure(sys.stderr if stream is None else stream)


def ensure_utf8_console() -> None:
    """把 stdout 与 stderr 一起切到 UTF-8。报告类 CLI 入口调用这一个即可。"""
    ensure_utf8_stdout()
    ensure_utf8_stderr()
