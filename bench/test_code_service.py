"""Only synthetic export rows. No network, provider, checkout or benchmark."""

from __future__ import annotations

import json
import sys
from typing import Any

import pytest

from bench.code_service import Event, Window, main, observe
from bench.code_verdict import Capture

_LABELS = dict(scope="d" * 64, build="e" * 40, client="f" * 64, traffic="study")


def _window(**kwargs: Any) -> Window:
    spec: dict[str, Any] = dict(
        **_LABELS,
        complete=True,
        min_requests=2,
        target_p95_ms=90,
        attempts=[
            dict(
                attempt="a" * 64,
                requests=[
                    dict(request_id="1" * 64, connectivity="support"),
                    dict(request_id="2" * 64, connectivity="off"),
                ],
            ),
            dict(attempt="b" * 64, requests=[]),
        ],
    )
    return Window.model_validate(spec | kwargs, strict=True)


def _event(second: bool = False, **kwargs: Any) -> Event:
    row: dict[str, Any] = dict(
        **_LABELS,
        attempt="a" * 64,
        request_id=("2" if second else "1") * 64,
        operation="code.search",
        consumer="claude-code-prompt-pack",
        connectivity="off" if second else "support",
        success=True,
        latency_ms=85 if second else 40,
        upstream_cost_usd="0.000001",
        unpriced_calls=0,
        estimated=False,
        out_code_rank="observed=1"
        if second
        else "connectivity_support=1,observed=1,connectivity_candidates=2",
        out_session_rank="",
    )
    return Event.model_validate(row | kwargs, strict=True)


def test_bind_by_request_and_attempt_without_returning_ids() -> None:
    result, captures = observe(_window(), [_event(True), _event()])
    assert result["server_upstream_usd"] == "0.000002"
    assert result["ranking"] == {"ran": 1, "off": 1}
    assert result["latency"]["observed_ms"] == {"p50": 40, "p95": 85, "p99": 85}
    assert result["latency"]["within_p95_target"] is True
    assert result["zero_searches"] == 1
    assert captures[0].searches[0].work["connectivity_candidates"] == 2
    assert captures[1].complete and not captures[1].searches
    for value in ("1" * 64, "a" * 64, "f" * 64, "d" * 64):
        assert value not in json.dumps(result)


@pytest.mark.parametrize(
    "change", [dict(upstream_cost_usd=None), dict(unpriced_calls=1), dict(estimated=True)]
)
def test_unknown_price_is_not_free(change: dict[str, Any]) -> None:
    result, _ = observe(_window(), [_event(**change), _event(True)])
    assert result["server_upstream_usd"] is None and result["unverified_prices"] == 1


def test_missing_call_failed_call_and_unobserved_work_stay_distinct() -> None:
    result, captures = observe(
        _window(min_requests=1), [_event(success=False, out_code_rank="", latency_ms=210)]
    )
    assert result["failed"] == result["missing"] == 1
    assert result["ranking"] == {"unknown": 1}
    assert result["latency"]["observed_ms"]["p95"] == 210
    assert result["latency"]["within_p95_target"] is None
    assert not captures[0].complete and captures[1].complete
    assert result["server_upstream_usd"] is None
    full, captures = observe(
        _window(), [_event(out_code_rank="observed=1"), _event(True, latency_ms=None)]
    )
    assert full["ranking"] == {"unobserved": 1, "off": 1}
    assert full["latency"]["within_p95_target"] is None
    assert captures[0].complete
    failed, _ = observe(
        _window(), [_event(), _event(True, success=False, out_code_rank="", latency_ms=130)]
    )
    assert failed["latency"]["within_p95_target"] is False


def test_incomplete_register_and_small_samples() -> None:
    result, captures = observe(_window(complete=False), [_event(), _event(True)])
    assert result["server_upstream_usd"] is None and all(not row.complete for row in captures)
    assert result["latency"]["within_p95_target"] is None
    result, _ = observe(_window(min_requests=3), [_event(), _event(True)])
    assert result["latency"]["within_p95_target"] is None


@pytest.mark.parametrize(
    "change",
    [
        dict(scope="a" * 64),
        dict(attempt="b" * 64),
        dict(client="a" * 64),
        dict(build="a" * 40),
        dict(traffic="production"),
        dict(request_id="4" * 64),
        dict(connectivity="pagerank"),
        dict(out_code_rank="observed=1,connectivity_support=2"),
        dict(out_code_rank="observed=1,observed=1"),
        dict(out_code_rank="observed=1,connectivity_private=1"),
        dict(out_code_rank="observed=1,connectivity_edges=1…"),
        dict(out_code_rank="observed=1,connectivity_pagerank=1"),
        dict(out_session_rank="path=1"),
        dict(success=False),
    ],
)
def test_unrelated_or_malformed_evidence_cannot_be_reused(change: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        observe(_window(), [_event(**change)])


def test_double_counting_is_rejected() -> None:
    with pytest.raises(ValueError, match="duplicate"):
        observe(_window(), [_event(), _event()])
    row = _window().attempts[0].model_dump()
    with pytest.raises(ValueError, match="duplicate"):
        observe(_window(attempts=[row, row]), [])
    row["requests"].append(row["requests"][0])
    with pytest.raises(ValueError, match="reused"):
        observe(_window(attempts=[row]), [])


def test_only_an_isolated_study_can_emit_paired_observations(tmp_path, monkeypatch) -> None:
    path, events, searches = [tmp_path / name for name in ("window", "events", "searches")]
    monkeypatch.setattr(
        sys, "argv", ["observe", str(path), str(events), "--searches", str(searches)]
    )
    path.write_text(_window(traffic="production").model_dump_json())
    events.write_text("")
    with pytest.raises(ValueError, match="isolated study"):
        main()
    path.write_text(_window().model_dump_json())
    events.write_text(_event(True, out_session_rank="overlap_swaps=0").model_dump_json())
    with pytest.raises(ValueError, match="isolated study"):
        main()
    events.write_text("\n".join(e.model_dump_json() for e in [_event(), _event(True)]))
    main()
    assert all(
        Capture.model_validate_json(line).complete for line in searches.read_text().splitlines()
    )
    with pytest.raises(FileExistsError):
        main()
