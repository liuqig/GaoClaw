from __future__ import annotations

"""
成本计算：把 token 用量按模型单价折算成美元。

单位约定（最容易错 100 万倍的地方）：`models.yaml` 里的 `cost` 是
「美元 / 每百万 token」，因此 `cost = tokens / 1_000_000 * unit_price`。

`usage.total_tokens` 的定义：`input + output + cache_read + cache_write`。
provider 在填 `usage.input` 时必须扣掉缓存命中部分（OpenAI 的 `prompt_tokens`
本身含 `cached_tokens`，Anthropic 的 `input_tokens` 则不含），否则缓存 token 会被计两次。
"""

import logging

from .types import Cost, Model, Usage

logger = logging.getLogger("gaoclaw.ai.pricing")

# 单价的计价单位：每 1_000_000 token 的美元数。
PRICE_UNIT_TOKENS = 1_000_000
# 金额保留 6 位小数：够看清单次调用的微小成本，又不至于累积浮点噪声。
COST_DECIMALS = 6


def _token_count(value: int | None) -> int:
    try:
        count = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 0
    return count if count > 0 else 0


def _unit_price(value: float | None) -> float:
    try:
        price = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 0.0
    return price if price > 0 else 0.0


def _price(tokens: int | None, unit_price: float | None) -> float:
    """按「美元/每百万 token」把 token 数折算成美元。"""
    return round(_token_count(tokens) / PRICE_UNIT_TOKENS * _unit_price(unit_price), COST_DECIMALS)


def estimate_cost(
    model: Model,
    input_tokens: int,
    output_tokens: int,
    cache_read: int = 0,
    cache_write: int = 0,
) -> Cost:
    """纯函数：给定 token 数与模型单价，算出各项成本。"""
    prices = getattr(model, "cost", None) or Cost()
    cost = Cost(
        input=_price(input_tokens, getattr(prices, "input", 0.0)),
        output=_price(output_tokens, getattr(prices, "output", 0.0)),
        cache_read=_price(cache_read, getattr(prices, "cache_read", 0.0)),
        cache_write=_price(cache_write, getattr(prices, "cache_write", 0.0)),
    )
    cost.total = round(cost.input + cost.output + cost.cache_read + cost.cache_write, COST_DECIMALS)
    return cost


def apply_cost(model: Model, usage: Usage) -> Usage:
    """就地补齐 `usage.cost` 与 `usage.total_tokens`，并返回同一个 usage 对象。"""
    cost = estimate_cost(model, usage.input, usage.output, usage.cache_read, usage.cache_write)
    usage.cost.input = cost.input
    usage.cost.output = cost.output
    usage.cost.cache_read = cost.cache_read
    usage.cost.cache_write = cost.cache_write
    usage.cost.total = cost.total
    usage.total_tokens = (
        _token_count(usage.input)
        + _token_count(usage.output)
        + _token_count(usage.cache_read)
        + _token_count(usage.cache_write)
    )
    return usage


def apply_cost_safely(model: Model, usage: Usage) -> None:
    """provider 收尾用：算不出成本也只能降级为 0，不能让一次对话失败。"""
    try:
        apply_cost(model, usage)
    except Exception as exc:
        logger.warning("cost calculation failed model=%s: %s", getattr(model, "id", "?"), exc)
