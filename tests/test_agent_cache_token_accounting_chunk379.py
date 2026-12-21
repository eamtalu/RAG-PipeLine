"""Chunk 379: fresh, cache-read and cache-write input tokens are counted and priced apart.

A provider's prompt cache has three prices: normal input, a cheaper read and a dearer write.
Until this chunk the trace kept the reads and dropped the writes, so a write was charged as
normal input and any saving from caching would have looked larger than it is.
"""

import pytest

from app.agent.contracts import ModelPrice
from app.agent.evals.collecting import SpendMeter
from app.agent.gateway.accounting import cost_of, parse_prices
from app.agent.runtime.trace import RunTrace

#: a 5-minute cache at Anthropic's published multipliers: write 1.25 x, read 0.1 x
PRICE = ModelPrice(input_per_million=1.0, output_per_million=5.0, cached_input_per_million=0.1,
                   cache_write_per_million=1.25)


def _call(trace: RunTrace, usage: dict, **over) -> None:
    trace.record_model_call(**{"provider": "bedrock", "model": "m", "ms": 100, "ok": True,
                               "usage": usage, **over})


def _usage(total: int, *, read: int = 0, write: int = 0, output: int = 0, **details) -> dict:
    return {"input_tokens": total, "output_tokens": output,
            "input_token_details": {"cache_read": read, "cache_creation": write, **details}}


# ── what the trace keeps ────────────────────────────────────────────────────


def test_a_cache_write_is_kept_beside_the_read():
    trace = RunTrace()
    _call(trace, _usage(12_000, write=10_000))
    _call(trace, _usage(12_500, read=10_000))
    first, second = trace.model_calls_made
    assert (first["cache_write_tokens"], first["cached_tokens"]) == (10_000, 0)
    assert (second["cache_write_tokens"], second["cached_tokens"]) == (0, 10_000)


def test_writes_reported_per_lifetime_are_added_up():
    trace = RunTrace()
    _call(trace, {"input_tokens": 9_000, "output_tokens": 0, "input_token_details": {
        "ephemeral_5m_input_tokens": 6_000, "ephemeral_1h_input_tokens": 2_000}})
    assert trace.model_calls_made[0]["cache_write_tokens"] == 8_000


def test_a_write_reported_both_ways_is_counted_once():
    trace = RunTrace()
    _call(trace, _usage(9_000, write=8_000, ephemeral_5m_input_tokens=8_000))
    assert trace.model_calls_made[0]["cache_write_tokens"] == 8_000


def test_a_provider_that_reports_no_cache_has_zero_writes_and_reads():
    trace = RunTrace()
    _call(trace, {"input_tokens": 500, "output_tokens": 20})
    _call(trace, None, ok=False)
    assert [c["cache_write_tokens"] for c in trace.model_calls_made] == [0, 0]


def test_the_runs_totals_and_the_lines_per_purpose_carry_the_writes():
    trace = RunTrace()
    _call(trace, _usage(12_000, write=10_000))
    _call(trace, _usage(12_500, read=10_000))
    _call(trace, _usage(900), purpose="ask.classify")
    usage = trace.usage
    assert usage["cache_write_tokens"] == 10_000 and usage["cached_tokens"] == 10_000
    assert usage["by_model"][0]["cache_write_tokens"] == 10_000
    by_purpose = {row["purpose"]: row for row in trace.calls_by_purpose("ask.answer")}
    assert by_purpose["ask.answer"]["cache_write_tokens"] == 10_000
    assert by_purpose["ask.classify"]["cache_write_tokens"] == 0


# ── what a call costs ───────────────────────────────────────────────────────


def test_each_kind_of_input_token_has_its_own_price():
    # 12,000 in total: 10,000 written to the cache, 2,000 fresh
    cost = cost_of(PRICE, input_tokens=12_000, output_tokens=0, cached_tokens=0,
                   cache_write_tokens=10_000)
    assert cost == pytest.approx((10_000 * 1.25 + 2_000 * 1.0) / 1_000_000)
    # 12,500 in total: 10,000 read from the cache, 2,500 fresh
    cost = cost_of(PRICE, input_tokens=12_500, output_tokens=0, cached_tokens=10_000,
                   cache_write_tokens=0)
    assert cost == pytest.approx((10_000 * 0.1 + 2_500 * 1.0) / 1_000_000)


def test_one_cold_step_costs_more_with_caching_and_six_steps_cost_less():
    front, rest = 10_000, 2_000
    plain = lambda steps: steps * (front + rest) * 1.0 / 1_000_000  # noqa: E731
    cold = cost_of(PRICE, input_tokens=front + rest, output_tokens=0, cached_tokens=0,
                   cache_write_tokens=front)
    warm = cost_of(PRICE, input_tokens=front + rest, output_tokens=0, cached_tokens=front,
                   cache_write_tokens=0)
    assert cold > plain(1)
    assert cold + 5 * warm < plain(6)


def test_without_a_write_price_a_write_is_charged_as_normal_input():
    price = ModelPrice(input_per_million=1.0, output_per_million=5.0)
    cost = cost_of(price, input_tokens=12_000, output_tokens=0, cached_tokens=0,
                   cache_write_tokens=10_000)
    assert cost == pytest.approx(12_000 / 1_000_000)


def test_reads_and_writes_never_make_the_fresh_part_negative():
    cost = cost_of(PRICE, input_tokens=100, output_tokens=0, cached_tokens=80,
                   cache_write_tokens=80)
    assert cost == pytest.approx((80 * 0.1 + 80 * 1.25) / 1_000_000)


def test_the_price_list_takes_a_write_price():
    raw = ('{"m": {"input_per_million": 1, "output_per_million": 5, '
           '"cached_input_per_million": 0.1, "cache_write_per_million": 1.25}}')
    assert parse_prices(raw)["m"] == PRICE
    with pytest.raises(ValueError, match="ANALYTICS_AGENT_PRICES"):
        parse_prices('{"m": {"input_per_million": 1, "output_per_million": 5, "write": 2}}')


# ── the benchmark's spend limit ─────────────────────────────────────────────


def test_the_spend_meter_prices_reads_and_writes():
    meter = SpendMeter(price=PRICE, limit_usd=1.0)
    meter.record(ms=10, ok=True, usage=_usage(12_000, write=10_000))
    meter.record(ms=10, ok=True, usage=_usage(12_500, read=10_000))
    assert meter.spent_usd == pytest.approx((12_500 + 2_000 + 1_000 + 2_500) / 1_000_000)
    assert (meter.cached_tokens, meter.cache_write_tokens) == (10_000, 10_000)
