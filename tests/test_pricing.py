from __future__ import annotations

"""
成本计算与 provider usage 解析的测试。

重点锁死单位：「美元 / 每百万 token」，1M input token 在 $3/M 的模型上必须正好是 3.0。
"""

import sys
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from ai.model_catalog import load_catalog
from ai.pricing import PRICE_UNIT_TOKENS, apply_cost, apply_cost_safely, estimate_cost
from ai.providers import anthropic as anthropic_provider
from ai.providers import openai_compatible as openai_provider
from ai.types import Context, Cost, Model, StreamOptions, Usage, UserMessage

SONNET_PRICES = Cost(input=3.0, output=15.0, cache_read=0.3, cache_write=3.75)


def make_model(cost: Cost | None = SONNET_PRICES, *, api: str = "anthropic-messages", provider: str = "anthropic") -> Model:
    return Model(
        id="test-model",
        name="Test Model",
        api=api,
        provider=provider,
        base_url="https://example.invalid",
        reasoning=False,
        input=["text"],
        context_window=1_000,
        max_tokens=100,
        cost=cost if cost is not None else Cost(),
    )


class PricingTests(unittest.TestCase):
    def test_one_million_input_tokens_costs_the_unit_price(self) -> None:
        cost = estimate_cost(make_model(), PRICE_UNIT_TOKENS, 0)
        self.assertEqual(cost.input, 3.0)
        self.assertEqual(cost.total, 3.0)

    def test_single_token_costs_one_millionth(self) -> None:
        cost = estimate_cost(make_model(), 1, 0)
        self.assertEqual(cost.input, 0.000003)
        self.assertEqual(cost.total, 0.000003)

    def test_each_kind_of_token_uses_its_own_unit_price(self) -> None:
        cost = estimate_cost(make_model(), PRICE_UNIT_TOKENS, PRICE_UNIT_TOKENS, PRICE_UNIT_TOKENS, PRICE_UNIT_TOKENS)
        self.assertEqual(cost.input, 3.0)
        self.assertEqual(cost.output, 15.0)
        self.assertEqual(cost.cache_read, 0.3)
        self.assertEqual(cost.cache_write, 3.75)
        self.assertEqual(cost.total, 22.05)

    def test_total_is_the_sum_of_rounded_parts(self) -> None:
        cost = estimate_cost(make_model(), 12_345, 678, 9_012, 345)
        self.assertEqual(cost.total, round(cost.input + cost.output + cost.cache_read + cost.cache_write, 6))

    def test_amounts_are_rounded_to_six_decimals(self) -> None:
        cost = estimate_cost(make_model(), 1, 1, 1, 1)
        self.assertEqual(cost.input, 0.000003)
        self.assertEqual(cost.output, 0.000015)
        self.assertEqual(cost.cache_read, 0.0)
        self.assertEqual(cost.cache_write, 0.000004)

    def test_zero_price_model_yields_zero_cost(self) -> None:
        cost = estimate_cost(make_model(Cost()), 5_000, 1_000, 100, 100)
        self.assertEqual((cost.input, cost.output, cost.cache_read, cost.cache_write, cost.total), (0.0, 0.0, 0.0, 0.0, 0.0))

    def test_missing_cost_object_is_treated_as_zero(self) -> None:
        model = make_model(None)
        model.cost = None  # type: ignore[assignment]
        self.assertEqual(estimate_cost(model, 1_000_000, 1_000_000).total, 0.0)

    def test_apply_cost_fills_cost_and_total_tokens(self) -> None:
        usage = Usage(input=800, output=500, cache_read=200, cache_write=100)
        apply_cost(make_model(), usage)
        self.assertEqual(usage.total_tokens, 1_600)
        self.assertEqual(usage.cost.input, 0.0024)
        self.assertEqual(usage.cost.output, 0.0075)
        self.assertEqual(usage.cost.cache_read, 0.00006)
        self.assertEqual(usage.cost.cache_write, 0.000375)
        self.assertEqual(usage.cost.total, 0.010335)

    def test_apply_cost_is_idempotent(self) -> None:
        usage = Usage(input=800, output=500, cache_read=200, cache_write=100)
        apply_cost(make_model(), usage)
        first = (usage.total_tokens, usage.cost.total)
        apply_cost(make_model(), usage)
        self.assertEqual((usage.total_tokens, usage.cost.total), first)

    def test_apply_cost_ignores_negative_and_missing_counts(self) -> None:
        usage = Usage(input=-10, output=0, cache_read=0, cache_write=0)
        usage.input = None  # type: ignore[assignment]
        apply_cost(make_model(), usage)
        self.assertEqual(usage.total_tokens, 0)
        self.assertEqual(usage.cost.total, 0.0)

    def test_apply_cost_safely_swallows_calculation_errors(self) -> None:
        usage = Usage(input=10, output=5)
        with patch("ai.pricing.estimate_cost", side_effect=RuntimeError("boom")):
            apply_cost_safely(make_model(), usage)
        self.assertEqual(usage.cost.total, 0.0)

    def test_catalog_prices_are_per_million_tokens(self) -> None:
        model = load_catalog().get_model("anthropic", "claude-sonnet-4-5")
        self.assertEqual(estimate_cost(model, 1_000_000, 0).total, 3.0)
        self.assertEqual(estimate_cost(model, 0, 1_000_000).total, 15.0)


class _FakeResponse:
    """假的 httpx 流式响应：按行吐出 SSE，可选地在中途或开头发难。"""

    def __init__(self, lines: list[str], *, status_error: Exception | None = None, fail_at: int | None = None) -> None:
        self._lines = lines
        self._status_error = status_error
        self._fail_at = fail_at

    def raise_for_status(self) -> None:
        if self._status_error is not None:
            raise self._status_error

    async def aiter_lines(self):
        for index, line in enumerate(self._lines):
            if self._fail_at is not None and index == self._fail_at:
                raise RuntimeError("stream broke")
            yield line


class _FakeStreamContext:
    def __init__(self, response: _FakeResponse) -> None:
        self._response = response

    async def __aenter__(self) -> _FakeResponse:
        return self._response

    async def __aexit__(self, *exc_info: Any) -> bool:
        return False


class _FakeAsyncClient:
    def __init__(self, response: _FakeResponse) -> None:
        self._response = response

    async def __aenter__(self) -> "_FakeAsyncClient":
        return self

    async def __aexit__(self, *exc_info: Any) -> bool:
        return False

    def stream(self, *args: Any, **kwargs: Any) -> _FakeStreamContext:
        return _FakeStreamContext(self._response)


ANTHROPIC_SSE = [
    "event: message_start",
    'data: {"type":"message_start","message":{"id":"msg_1","usage":'
    '{"input_tokens":1200,"cache_read_input_tokens":800,"cache_creation_input_tokens":400,"output_tokens":1}}}',
    "",
    "event: content_block_start",
    'data: {"index":0,"content_block":{"type":"text","text":""}}',
    "",
    "event: content_block_delta",
    'data: {"index":0,"delta":{"type":"text_delta","text":"hi"}}',
    "",
    "event: content_block_stop",
    'data: {"index":0}',
    "",
    "event: message_delta",
    'data: {"delta":{"stop_reason":"end_turn"},"usage":{"output_tokens":250}}',
    "",
    "event: message_stop",
    'data: {"type":"message_stop"}',
]

OPENAI_SSE = [
    'data: {"id":"chatcmpl-1","choices":[{"delta":{"content":"hi"},"finish_reason":null}]}',
    'data: {"id":"chatcmpl-1","choices":[{"delta":{},"finish_reason":"stop"}]}',
    'data: {"id":"chatcmpl-1","choices":[],"usage":{"prompt_tokens":1000,"completion_tokens":500,'
    '"total_tokens":1500,"prompt_tokens_details":{"cached_tokens":200}}}',
    "data: [DONE]",
]


def _context() -> Context:
    return Context(messages=[UserMessage(content="hello")])


class AnthropicUsageParsingTests(unittest.IsolatedAsyncioTestCase):
    async def test_cache_tokens_are_parsed_and_priced(self) -> None:
        model = make_model()
        response = _FakeResponse(ANTHROPIC_SSE)
        with patch.object(anthropic_provider.httpx, "AsyncClient", lambda *a, **k: _FakeAsyncClient(response)):
            message = await anthropic_provider.stream_anthropic(
                model, _context(), StreamOptions(api_key="test-key")
            ).result()

        self.assertEqual(message.stop_reason, "stop")
        self.assertEqual(message.usage.input, 1200)
        self.assertEqual(message.usage.output, 250)
        self.assertEqual(message.usage.cache_read, 800)
        self.assertEqual(message.usage.cache_write, 400)
        self.assertEqual(message.usage.total_tokens, 2_650)
        self.assertEqual(message.usage.cost.cache_read, 0.00024)
        self.assertEqual(message.usage.cost.cache_write, 0.0015)
        self.assertEqual(message.usage.cost.total, 0.00909)

    async def test_failure_mid_stream_still_returns_costed_message(self) -> None:
        model = make_model()
        response = _FakeResponse(ANTHROPIC_SSE, fail_at=4)
        with patch.object(anthropic_provider.httpx, "AsyncClient", lambda *a, **k: _FakeAsyncClient(response)):
            message = await anthropic_provider.stream_anthropic(
                model, _context(), StreamOptions(api_key="test-key")
            ).result()

        self.assertEqual(message.stop_reason, "error")
        self.assertIn("stream broke", message.error_message or "")
        self.assertEqual(message.usage.input, 1200)
        self.assertEqual(message.usage.cost.input, 0.0036)

    async def test_http_error_does_not_crash_on_incomplete_usage(self) -> None:
        model = make_model()
        response = _FakeResponse([], status_error=RuntimeError("403 Forbidden"))
        with patch.object(anthropic_provider.httpx, "AsyncClient", lambda *a, **k: _FakeAsyncClient(response)):
            message = await anthropic_provider.stream_anthropic(
                model, _context(), StreamOptions(api_key="test-key")
            ).result()

        self.assertEqual(message.stop_reason, "error")
        self.assertEqual(message.usage.total_tokens, 0)
        self.assertEqual(message.usage.cost.total, 0.0)


class OpenAICompatibleUsageParsingTests(unittest.IsolatedAsyncioTestCase):
    async def test_cached_tokens_are_split_out_of_prompt_tokens(self) -> None:
        model = make_model(api="openai-standard", provider="openai-standard")
        response = _FakeResponse(OPENAI_SSE)
        with patch.object(openai_provider.httpx, "AsyncClient", lambda *a, **k: _FakeAsyncClient(response)):
            message = await openai_provider.stream_openai_compatible(
                model, _context(), StreamOptions(api_key="test-key")
            ).result()

        self.assertEqual(message.usage.input, 800)
        self.assertEqual(message.usage.cache_read, 200)
        self.assertEqual(message.usage.output, 500)
        self.assertEqual(message.usage.total_tokens, 1_500)
        self.assertEqual(message.usage.cost.total, 0.00996)

    async def test_missing_prompt_token_details_keeps_plain_input(self) -> None:
        model = make_model(api="openai-standard", provider="openai-standard")
        lines = [
            'data: {"id":"c1","choices":[{"delta":{"content":"hi"},"finish_reason":"stop"}],'
            '"usage":{"prompt_tokens":1000,"completion_tokens":500,"total_tokens":1500}}',
            "data: [DONE]",
        ]
        response = _FakeResponse(lines)
        with patch.object(openai_provider.httpx, "AsyncClient", lambda *a, **k: _FakeAsyncClient(response)):
            message = await openai_provider.stream_openai_compatible(
                model, _context(), StreamOptions(api_key="test-key")
            ).result()

        self.assertEqual(message.usage.input, 1_000)
        self.assertEqual(message.usage.cache_read, 0)
        self.assertEqual(message.usage.total_tokens, 1_500)

    async def test_http_error_does_not_crash_on_incomplete_usage(self) -> None:
        model = make_model(api="openai-standard", provider="openai-standard")
        response = _FakeResponse([], status_error=RuntimeError("500 Server Error"))
        with patch.object(openai_provider.httpx, "AsyncClient", lambda *a, **k: _FakeAsyncClient(response)):
            message = await openai_provider.stream_openai_compatible(
                model, _context(), StreamOptions(api_key="test-key")
            ).result()

        self.assertEqual(message.stop_reason, "error")
        self.assertIn("500 Server Error", message.error_message or "")
        self.assertEqual(message.usage.cost.total, 0.0)


if __name__ == "__main__":
    unittest.main()
