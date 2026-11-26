from __future__ import annotations

"""
统一调用入口：
- stream / complete
- stream_simple / complete_simple

故障转移对 `stream()` 与 `stream_simple()` 同时生效（`complete*` 基于它们，自动继承），
两条入口的接线方式保持一致：有路由就走 `ModelRouter`，没有路由就直连 provider。
"""

from .api_registry import get_api_provider
from .event_stream import AssistantMessageEventStream
from .model_catalog import get_catalog, get_routing_policy
from .router import ModelRouter, simple_options, split_model_ref
from .types import AssistantMessage, Context, Model, SimpleStreamOptions, StreamOptions


def _resolve_provider(api: str):
    provider = get_api_provider(api)
    if provider is None:
        raise RuntimeError(f"No API provider registered for api: {api}")
    return provider


def _resolve_model(ref: str) -> Model:
    """把 `"provider/model_id"` 解析成模型表里的 Model（供路由策略使用）。"""
    provider, model_id = split_model_ref(ref)
    return get_catalog().get_model(provider, model_id)


def _router_for(model: Model) -> ModelRouter | None:
    """取当前生效的路由器；没配路由或整条被关掉时返回 None。"""
    policy = get_routing_policy()
    if policy is None or policy.disabled:
        return None
    return ModelRouter(policy, _resolve_model)


def stream(model: Model, context: Context, options: StreamOptions | None = None) -> AssistantMessageEventStream:
    """返回统一事件流；命中路由策略时自带主备切换。

    请求的模型不在策略里时，`ModelRouter` 会原样直连它，不会悄悄换成策略主模型。
    """
    router = _router_for(model)
    if router is not None:
        return router.stream(model, context, options)
    provider = _resolve_provider(model.api)
    return provider.stream(model, context, options)


async def complete(model: Model, context: Context, options: StreamOptions | None = None) -> AssistantMessage:
    """返回一次完整回答（内部基于 stream.result()）。"""
    s = stream(model, context, options)
    return await s.result()


def stream_simple(
    model: Model,
    context: Context,
    options: SimpleStreamOptions | None = None,
    *,
    reasoning: str | None = None,
) -> AssistantMessageEventStream:
    """
    简化版流式接口。

    与 `stream()` 一样自带主备切换；reasoning 提供快捷写法：
    stream_simple(..., reasoning="low")
    """
    router = _router_for(model)
    if router is not None:
        return router.stream_simple(model, context, options, reasoning=reasoning)
    provider = _resolve_provider(model.api)
    return provider.stream_simple(model, context, simple_options(options, reasoning))


async def complete_simple(
    model: Model,
    context: Context,
    options: SimpleStreamOptions | None = None,
    *,
    reasoning: str | None = None,
) -> AssistantMessage:
    """简化版完整回答接口。"""
    s = stream_simple(model, context, options, reasoning=reasoning)
    return await s.result()
