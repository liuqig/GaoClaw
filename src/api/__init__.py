from __future__ import annotations

"""
GaoClaw 的 HTTP 接口层。

包本身不做任何副作用导入：`config` / `schemas` 不需要 FastAPI 就能用，
真正组装应用请调 `api.app.create_app()`，启动请用 `python -m api`。
"""
