"""Long-context tiers apply per model call across raw-sessions and judge calibration."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest

from bench import judge_calibration, longmemeval, raw_sessions
from bench.agent_loop import extraction_cost_usd
from bench.raw_sessions import DatasetItem, Thread, Turn
from server.observability.cost_accumulator import turn_cost_usd

HAIKU = "claude-haiku-5-5"
SONNET = "claude-sonnet-5-5"


def test_extraction_estimate_prices_haiku_per_body_not_summed() -> None:
    turn = Turn("user", "x" * 490_000, datetime(2023, 5, 1, tzinfo=UTC), "s:0")
    bodies = tuple({"session_id": f"s{k}"} for k in range(45))
    item = DatasetItem("i", "i", bodies, (Thread("s", "Session", (turn,)),), ())

    haiku_low, haiku_high = raw_sessions.extraction_estimate(item, HAIKU)
    assert haiku_low == pytest.approx(0.1596, abs=5e-4)
    assert haiku_high == pytest.approx(0.2733, abs=5e-4)

    sonnet_low, sonnet_high = raw_sessions.extraction_estimate(item, SONNET)
    assert sonnet_low == pytest.approx(3.0007, abs=1e-4)
    assert sonnet_high == pytest.approx(5.3131, abs=1e-4)


def test_extraction_estimate_applies_tier_only_to_body_over_threshold() -> None:
    small_turn = Turn("user", "x" * 1_000, datetime(2023, 5, 1, tzinfo=UTC), "small:0")
    large_turn = Turn("user", "x" * 80_000, datetime(2023, 5, 1, tzinfo=UTC), "large:0")
    bodies = ({"session_id": "small"}, {"session_id": "large"})
    threads = (
        Thread("small", "Small", (small_turn,)),
        Thread("large", "Large", (large_turn,)),
    )
    item = DatasetItem("i", "i", bodies, threads, ())

    low, _ = raw_sessions.extraction_estimate(item, HAIKU)
    small_in = raw_sessions.EXTRACTION_PROMPT_TOKENS + int(
        1_000 * raw_sessions.EXTRACTION_IN_PER_CHAR
    )
    large_in = raw_sessions.EXTRACTION_PROMPT_TOKENS + int(
        80_000 * raw_sessions.EXTRACTION_IN_PER_CHAR
    )
    total_in = small_in + large_in
    out_low = int(81_000 * raw_sessions.EXTRACTION_OUT_PER_CHAR[0])
    cached_low = int(total_in * raw_sessions.EXTRACTION_CACHED_SHARE[0])
    out_shares = raw_sessions._apportion(out_low, [1_000, 80_000])
    cached_shares = raw_sessions._apportion(cached_low, [small_in, large_in])
    expected = extraction_cost_usd(
        HAIKU, small_in, out_shares[0], cached_shares[0]
    ) + extraction_cost_usd(HAIKU, large_in, out_shares[1], cached_shares[1])
    summed = extraction_cost_usd(HAIKU, total_in, out_low, cached_low)
    assert low == pytest.approx(expected)
    assert low < summed


def test_extraction_estimate_single_body_over_threshold_keeps_tier() -> None:
    turn = Turn("user", "x" * 80_000, datetime(2023, 5, 1, tzinfo=UTC), "only:0")
    item = DatasetItem("i", "i", ({"session_id": "only"},), (Thread("only", "Only", (turn,)),), ())
    low, _ = raw_sessions.extraction_estimate(item, HAIKU)
    total_in = raw_sessions.EXTRACTION_PROMPT_TOKENS + int(
        80_000 * raw_sessions.EXTRACTION_IN_PER_CHAR
    )
    expected = extraction_cost_usd(
        HAIKU,
        total_in,
        int(80_000 * raw_sessions.EXTRACTION_OUT_PER_CHAR[0]),
        int(total_in * raw_sessions.EXTRACTION_CACHED_SHARE[0]),
    )
    assert low == pytest.approx(expected)


def test_break_even_prices_extraction_usage_per_body() -> None:
    per_body = [[48_000, 1_000, 40_000] for _ in range(5)]
    summed_in = sum(c[0] for c in per_body)
    summed_out = sum(c[1] for c in per_body)
    summed_cached = sum(c[2] for c in per_body)
    per_body_haiku = sum(
        extraction_cost_usd(HAIKU, tin, tout, cached) for tin, tout, cached in per_body
    )
    per_body_sonnet = sum(
        extraction_cost_usd(SONNET, tin, tout, cached) for tin, tout, cached in per_body
    )
    arms = {
        raw_sessions.GATE_A: {
            "build_tok_ns": 250_000.0,
            "loop_tok": 100.0,
            "build_usd_ns": per_body_sonnet,
            "query_usd_modelled": 0.01,
            "extraction_tokens": [float(summed_in), float(summed_out), float(summed_cached)],
            "extraction_usage": [per_body],
        },
        raw_sessions.GATE_B: {
            "build_tok_ns": 1_000.0,
            "loop_tok": 200.0,
            "build_usd_ns": per_body_haiku / 2,
            "query_usd_modelled": 0.02,
        },
    }
    res = raw_sessions.break_even(arms, SONNET)
    assert res is not None
    expected_q = (per_body_haiku - per_body_haiku / 2) / (0.02 - 0.01)
    assert res["price_only"] == f"Q = {expected_q:.1f} (raw cheaper below it)"


def test_extraction_calls_cost_usd_matches_per_body_sum() -> None:
    usage = [[48_000, 500, 40_000] for _ in range(4)]
    expected = sum(extraction_cost_usd(HAIKU, tin, tout, cached) for tin, tout, cached in usage)
    summed = extraction_cost_usd(HAIKU, 48_000 * 4, 2_000, 40_000 * 4)
    assert raw_sessions._extraction_calls_cost_usd(HAIKU, usage) == pytest.approx(expected)
    assert expected < summed


def test_lme_calibrate_prices_each_judge_call_separately(monkeypatch: pytest.MonkeyPatch) -> None:
    probes = [
        {
            "question": f"q{i}",
            "gold": "yes",
            "generated": "yes",
            "category": "single-session-user",
            "abstention": False,
            "truth": "CORRECT" if i % 2 == 0 else "WRONG",
        }
        for i in range(200)
    ]

    async def fake_judge(
        _client: httpx.AsyncClient,
        _question: str,
        _gold: str,
        _generated: str,
        _model: str,
        _api_key: str,
        _category: str,
        _abstention: bool,
        usage_sink: dict[str, Any],
    ) -> tuple[str, str]:
        usage_sink["tin"] += 1_000
        usage_sink["tout"] += 10
        usage_sink["calls"] += 1
        return "CORRECT", "yes"

    monkeypatch.setattr(judge_calibration, "build_lme_probes", lambda *_a, **_kw: probes)
    monkeypatch.setattr(longmemeval, "_llm_judge", fake_judge)

    adapter = longmemeval.LmeAdapter(raw={})

    async def run() -> tuple[dict[str, Any] | None, float]:
        async with httpx.AsyncClient() as client:
            return await adapter.calibrate(client, HAIKU, [])

    _, cost = asyncio.run(run())
    expected = 200 * turn_cost_usd(HAIKU, input_tokens=1_000, output_tokens=10)
    summed = turn_cost_usd(HAIKU, input_tokens=200_000, output_tokens=2_000)
    assert cost == pytest.approx(expected)
    assert cost < summed
