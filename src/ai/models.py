from __future__ import annotations

"""
模型查询的兼容层：保持原有函数签名，实际数据来自 `models.yaml`。

真正的加载、校验、缓存逻辑都在 `ai.model_catalog`；
保留这一层是为了让既有调用方（`coding_agent/factory.py`、`ai/__init__.py` 等）
一行都不用改。
"""

from .model_catalog import ModelCatalog, get_catalog, reload
from .types import Model

__all__ = ["get_model", "get_models", "get_providers", "reload"]


def get_model(provider: str, model_id: str) -> Model:
    """获取单个模型，找不到抛 `ModelNotFoundError`（KeyError 子类）。"""
    return get_catalog().get_model(provider, model_id)


def get_models(provider: str) -> list[Model]:
    """获取某 provider 的全部模型；provider 不存在时返回空列表。"""
    return get_catalog().get_models(provider)


def get_providers() -> list[str]:
    """列出当前已配置的 provider。"""
    return get_catalog().providers()
