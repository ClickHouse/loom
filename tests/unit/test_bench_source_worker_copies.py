"""Pure parts of the source worker copy capacity harness: its configuration, the source and
fault layout, the percentile math, the listing state and the fixed metrics shape."""

from __future__ import annotations

import inspect
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from bench.source_worker_copies import (
    FAULT_KINDS,
    SCHEMA,
    SETUP_OPS,
    SUMMARY_KEYS,
    Config,
    Exchange,
    PassRecord,
    TurnRecord,
    build_metrics,
    count_diff,
    listing_state,
    parse_config,
    parse_faults,
    percentile,
    plan_faults,
    plan_sources,
    summarize,
    validate_metrics,
)

_REQUIRED = ["--base-url", "http://127.0.0.1:7777", "--harness", "h.json", "--out", "m.json"]


def test_faults_parse_to_every_kind():
    assert parse_faults("") == dict.fromkeys(FAULT_KINDS, 0)
    assert parse_faults("none") == dict.fromkeys(FAULT_KINDS, 0)
    assert parse_faults("denied=1, slow=2,denied=1") == {
        **dict.fromkeys(FAULT_KINDS, 0),
        "denied": 2,
        "slow": 2,
    }


@pytest.mark.parametrize("spec", ["broken=1", "denied", "denied=-1", "denied=x", "slow=1.5"])
def test_faults_refuse_an_unknown_kind_or_count(spec):
    with pytest.raises(ValueError):
        parse_faults(spec)


def test_config_defaults():
    config = parse_config(_REQUIRED)
    assert config == Config(
        base_url="http://127.0.0.1:7777",
        harness=Path("h.json"),
        out=Path("m.json"),
        sources=40,
        resources=20,
        passes=6,
        pass_interval=60.0,
        refresh_interval=300,
        faults={
            **dict.fromkeys(FAULT_KINDS, 0),
            "denied": 1,
            "unsupported": 1,
            "timeout": 1,
            "unavailable": 1,
            "slow": 2,
        },
    )


@pytest.mark.parametrize(
    "extra",
    [
        ["--sources", "0"],
        ["--sources", "2001"],
        ["--resources", "241"],
        ["--passes", "0"],
        ["--pass-interval", "-1"],
        ["--refresh-interval", "299"],
        ["--faults", "nope=1"],
        ["--sources", "1", "--resources", "2", "--faults", "denied=3"],
    ],
)
def test_config_refuses_out_of_range_inputs(extra, capsys):
    with pytest.raises(SystemExit) as stopped:
        parse_config([*_REQUIRED, *extra])
    assert stopped.value.code == 2
    assert "error" in capsys.readouterr().err


def test_sources_cover_both_modes_and_profiles_in_every_collection():
    from server.knowledge.domain.mcp_identity import ResourceIdentity
    from server.knowledge.domain.mcp_worker_setup import checked_worker_selection
    from server.tracker.domain.sources import SOURCE_NAME_RE

    plans = plan_sources(8, 3, 2)
    assert [(p.mode, p.kind, p.collection) for p in plans[:4]] == [
        ("snapshot", "resource", 0),
        ("selected_refresh", "resource", 1),
        ("snapshot", "mapped", 0),
        ("selected_refresh", "mapped", 1),
    ]
    assert len({p.name for p in plans}) == 8
    ids = [rid for p in plans for rid in p.resources]
    assert len(set(ids)) == 24
    for plan in plans:
        assert SOURCE_NAME_RE.fullmatch(plan.name)
        selection = tuple(ResourceIdentity(type="resource", id=rid) for rid in plan.resources)
        assert checked_worker_selection(selection, plan.mode) == selection


def test_faults_land_on_distinct_sources_first_and_never_on_source_zero_first():
    plans = plan_sources(4, 2, 1)
    faults = plan_faults(plans, {"denied": 1, "unsupported": 1, "timeout": 1, "slow": 1})
    assert faults == {
        plans[1].resources[0]: "denied",
        plans[2].resources[0]: "unsupported",
        plans[3].resources[0]: "timeout",
        plans[0].resources[0]: "slow",
    }
    # Past one per source, the second resource of each takes the next.
    more = plan_faults(plans, {"unavailable": 5})
    assert list(more) == [*(p.resources[0] for p in (*plans[1:], plans[0])), plans[1].resources[1]]
    assert plan_faults(plans, dict.fromkeys(FAULT_KINDS, 0)) == {}
    with pytest.raises(ValueError):
        plan_faults(plans, {"denied": 9})


def test_percentile_is_nearest_rank():
    values = [float(v) for v in range(1, 11)]
    assert percentile(values, 50) == 5.0
    assert percentile(values, 90) == 9.0
    assert percentile(values, 99) == 10.0
    assert percentile(values, 100) == 10.0
    assert percentile([7.0], 50) == 7.0
    with pytest.raises(ValueError):
        percentile([], 50)
    with pytest.raises(ValueError):
        percentile(values, 0)


def test_summary_keys_are_fixed_with_or_without_values():
    assert tuple(summarize([])) == SUMMARY_KEYS
    assert set(summarize([]).values()) == {0, None}
    summary = summarize([3.0, 1.0, 2.0, 10.0])
    assert tuple(summary) == SUMMARY_KEYS
    assert summary == {"count": 4, "mean": 4.0, "p50": 2.0, "p90": 10.0, "p99": 10.0, "max": 10.0}


def test_counters_diff_keeps_only_what_grew():
    before = {"/v1/live": {"200": 3}, "/v1/check-access": {"200": 5, "429": 1}}
    after = {
        "/v1/live": {"200": 4},
        "/v1/check-access": {"200": 5, "429": 3},
        "/v1/enroll": {"200": 1},
    }
    assert count_diff(after, before) == {
        "/v1/live": {"200": 1},
        "/v1/check-access": {"429": 2},
        "/v1/enroll": {"200": 1},
    }


def test_listing_is_served_inside_the_stale_window():
    at = datetime(2030, 1, 1, tzinfo=UTC)
    listed = {
        "fresh": (at - timedelta(seconds=59)).isoformat(),
        "edge": (at - timedelta(seconds=60)).isoformat(),
    }
    state = listing_state(listed, ["fresh", "edge", "none"], at, 60)
    assert state == {"served": ["fresh"], "unserved": ["edge"], "never": ["none"]}


def _config() -> Config:
    return parse_config(_REQUIRED)


def _record() -> PassRecord:
    record = PassRecord(index=0, started_s=0.0, seconds=12.5)
    record.exchanges = [
        Exchange("cap00000", "copy", 40.0, "confirmed"),
        Exchange("cap00000", "check", 10.0, "confirmed"),
        Exchange("cap00001", "check", 30.0, "overloaded"),
        Exchange("cap00001", "check", 20.0, "denied_upstream"),
    ]
    record.turns = [
        TurnRecord("cap00000", "ok", False, 2, 1, 0, "", 1.0),
        TurnRecord("cap00001", "overloaded", True, 2, 0, 1, "", 2.0),
    ]
    record.listing = {"served": ["cap00000"], "unserved": ["cap00001"], "never": []}
    record.lapsed = ["cap00001"]
    record.worker_counts = {"/v1/check-access": {"200": 1, "429": 1}}
    record.worker_ms = {"/v1/check-access": [4.0, 6.0]}
    return record


def test_metrics_carry_the_fixed_shape_and_the_pass_figures():
    metrics = build_metrics(
        config=_config(), environment={}, setup={}, passes=[_record()], errors=[]
    )
    assert validate_metrics(metrics) == []
    assert metrics["schema"] == SCHEMA
    json.dumps(metrics)  # serializable as written
    entry = metrics["passes"][0]
    assert entry["copies"]["confirmed"] == 1 and entry["checks"]["attempted"] == 3
    assert entry["checks"]["outcomes"] == {"confirmed": 1, "denied_upstream": 1, "overloaded": 1}
    assert entry["checks"]["latency_ms"]["count"] == 1  # refusals are not timed as checks
    assert entry["pass_bound_marks"] == 1 and entry["overloaded"] == 1
    assert entry["listing"]["lapses"] == 1 and entry["worker"]["status_429"] == 1
    assert entry["written"] == 1 and entry["retired"] == 1
    totals = metrics["totals"]
    assert totals["confirmed"] == 2 and totals["worker_429"] == 1 and totals["lapses"] == 1
    assert totals["worker_latency_ms"]["/v1/check-access"]["p50"] == 4.0


def test_metrics_without_passes_still_conform():
    metrics = build_metrics(
        config=_config(), environment={}, setup={}, passes=[], errors=["setup failed"]
    )
    assert validate_metrics(metrics) == []
    assert metrics["totals"]["copy_latency_ms"]["count"] == 0


def test_validation_names_each_departure():
    good = build_metrics(config=_config(), environment={}, setup={}, passes=[_record()], errors=[])
    missing = json.loads(json.dumps(good))
    del missing["totals"]["lapses"]
    assert any("totals" in p for p in validate_metrics(missing))
    flagged = json.loads(json.dumps(good))
    flagged["passes"][0]["turns"] = True
    assert validate_metrics(flagged) == ["passes[0].turns: expected int"]
    renamed = json.loads(json.dumps(good))
    renamed["schema"] = "other"
    assert validate_metrics(renamed) == [f"schema: expected {SCHEMA}"]
    summary = json.loads(json.dumps(good))
    summary["totals"]["check_latency_ms"] = {"count": 0}
    assert validate_metrics(summary) == [
        f"totals.check_latency_ms: summary keys must be {SUMMARY_KEYS}"
    ]
    assert validate_metrics([]) == ["metrics: not an object"]


def test_the_timed_sync_seams_exist():
    """The harness wraps these to time each worker request and each turn."""
    from server.knowledge.app import source_sync, source_sync_worker

    exchange = inspect.signature(source_sync_worker._Turn._exchange)
    assert list(exchange.parameters) == ["self", "item", "content"]
    assert exchange.parameters["content"].kind is inspect.Parameter.KEYWORD_ONLY
    assert list(inspect.signature(source_sync_worker.turn).parameters) == ["src", "state", "run"]
    assert isinstance(source_sync_worker._LISTED, str)
    # The sync looks the turn up at call time, so the wrapped one runs.
    assert "return source_sync_worker.turn" in inspect.getsource(source_sync._turn_of)
    assert list(inspect.signature(source_sync.run_sync).parameters) == [
        "org",
        "namespace",
        "only",
        "full",
    ]


def test_setup_ops_are_served():
    from server.operations.registry import OPERATIONS_BY_NAME

    assert set(SETUP_OPS) <= set(OPERATIONS_BY_NAME)
