from __future__ import annotations

"""
启动入口：`python -m api`。

配置全部来自环境变量（见 `api.config`），这里只负责装载、组装、交给 uvicorn。
"""

import logging
import sys

from .app import create_app
from .config import load_config


def main(argv: list[str] | None = None) -> int:
    """装载配置并启动 uvicorn；配置错误时打印原因并返回非 0。

    `argv` 目前不使用：端口、主机、工作区都由环境变量决定，
    免得命令行参数和环境变量出现两套互相覆盖的配置来源。
    """

    try:
        config = load_config()
    except (RuntimeError, ValueError) as exc:
        print(f"配置错误：{exc}", file=sys.stderr)
        return 2

    try:
        import uvicorn
    except ImportError:
        print(
            "缺少依赖：请安装 API 额外依赖，例如 pip install -e '.[api]'",
            file=sys.stderr,
        )
        return 3

    app = create_app(config)
    # uvicorn 只配置自己的 logger，不配 root：不显式 basicConfig 的话，
    # gaoclaw.api 的访问日志（method/path/status/duration_ms）会被直接丢掉。
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    uvicorn.run(app, host=config.host, port=config.port, log_level="info")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
