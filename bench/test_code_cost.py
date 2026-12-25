"""Audit observed tool requests and the complete paired bill without a model."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from bench import code_cost as cost
from bench.agent_localization_ab import delegation_audit


def test_delegation_audit_includes_failures_and_unobserved_rows():
    rows = [
        {"arm": "with", "tool_calls": {"Read": 3}},
        {"arm": "without", "tool_calls": {"Task": 1, "Agent": 2}, "error": "timeout"},
        {"arm": "without"},
    ]
    assert delegation_audit(rows[:1])["verified"]
    audit = delegation_audit(rows)
    assert not audit["verified"]
    assert audit["arms"]["without"] == {"sessions": 2, "flagged": 1, "calls": 3, "unknown": 2}
    assert not delegation_audit([])["verified"]


def test_saved_delegation_requests():
    path = Path(__file__).with_name("results") / "agent_conceptual_ab.jsonl"
    result = delegation_audit([json.loads(line) for line in path.read_text().splitlines()])
    assert result["arms"]["without"] == {"sessions": 360, "flagged": 32, "calls": 37, "unknown": 0}
    assert result["arms"]["with"]["calls"] == 0


def test_saved_timeline():
    data = cost.report(cost.timeline(), "N", "L", historical=True)["groups"]
    assert data["all"]["pairs"] == 297
    assert data["all"]["dearer"] == 227
    assert data["both_solved"]["dearer"] == 93
    assert data["all"]["median_change"] == pytest.approx(0.144116, abs=1e-5)
    assert data["all"]["pooled_change"] == pytest.approx(0.044627, abs=1e-5)
    assert data["long"]["pairs"] == 44
    assert data["not_long"]["pairs"] == 253
    assert data["all"]["candidate"]["server_dollars"]["sum"] is None


def session(arm="B", paid=1, resolved=True, calls=True):
    tool = "mcp__loom__loom_code_read"
    stream = [
        {"type": "system", "subtype": "init", "tools": [tool], "plugins": []},
        {
            "type": "assistant",
            "message": {
                "id": "a",
                "content": [{"type": "tool_use", "id": "t", "name": tool, "input": "private"}]
                if calls
                else [],
            },
        },
        {"type": "assistant", "message": {"id": "a", "content": []}},
        {
            "type": "result",
            "is_error": not resolved,
            "total_cost_usd": paid,
            "usage": {
                "input_tokens": 12,
                "cache_read_input_tokens": 40,
                "output_tokens": 6,
            },
        },
    ]
    context = dict.fromkeys(cost.FIXED, "pinned")
    span = dict(repo="r", revision="a", blob="b", path="f", start=1, end=4)
    return cost.receipt(
        stream,
        dict(
            context,
            arm=arm,
            task="t",
            repetition=1,
            long=True,
            multi_file=False,
            resolved=resolved,
            pointers_delivered=int(arm == "C"),
            hooks=["pointer"] if arm == "C" else [],
            version="1",
            spans=[
                dict(span, kind="read"),
                dict(span, kind="delivered"),
                dict(span, kind="read", blob="other"),
                dict(span, kind="read", revision="past"),
                dict(span, kind="read", start=5, end=8),
                dict(span, kind="read", start=4, end=8),
            ]
            if calls
            else [],
        ),
    )


def test_failed_fix_pointer_only_and_overlapping_read():
    a, b = session(), session("C", 2, False, False)
    assert a["tool_calls"] == {"mcp__loom__loom_code_read": 1}
    assert a["rereads"] == 1 and a["answered_requests"] == 1
    assert a["cache_creation_input_tokens"] is None and a["cache_read_input_tokens"] == 40
    assert "private" not in json.dumps(a)
    rows = [a, b, dict(a, repetition=2), dict(b, repetition=2, resolved=True)]
    result = cost.report(rows, "B", "C")
    right = result["groups"]["all"]["candidate"]
    assert right["pointer_only"] == 2 and right["no_calls"] == 2
    assert right["client_dollars_per_solve"] == 4
    assert right["solve_rate"] == 0.5
    assert right["wall_seconds"]["sum"] is None
    assert result["treatment"]["verified"]


def test_incomplete_coverage_and_controls():
    a, b = session(), session("C", None)
    result = cost.report([a, b], "B", "C")
    assert result["groups"]["all"]["pooled_change"] is None
    assert result["groups"]["all"]["candidate"]["client_dollars_per_solve"] is None
    assert not cost.report([a, dict(b, listed=[])], "B", "C")["treatment"]["verified"]
    with pytest.raises(ValueError, match="controls"):
        cost.report([a, dict(b, client="other")], "B", "C")
    with pytest.raises(ValueError, match="duplicate"):
        cost.report([a, a, b], "B", "C")
    assert cost.report([a], "B", "C")["excluded_pairs"] == {"unpaired": 1}


def test_treatment_needs_the_same_plugins_and_an_observed_code_tool():
    a, b = session(), session("C")
    assert not cost.report([a, dict(b, plugins=["clickhouse-loom"])], "B", "C")["treatment"][
        "verified"
    ]
    assert not cost.report([dict(r, listed=["mcp__bloom__decode"]) for r in [a, b]], "B", "C")[
        "treatment"
    ]["verified"]
    with pytest.raises(ValueError, match="controls"):
        cost.report(
            [a, b, dict(a, repetition=2, model="other"), dict(b, repetition=2, model="other")],
            "B",
            "C",
        )


def test_truncated_and_concatenated_streams():
    init = {"type": "system", "subtype": "init", "tools": [], "plugins": []}
    result = {"type": "result", "total_cost_usd": 2, "usage": {"output_tokens": 10}}
    row = cost.receipt([init, result], session())
    assert row["dollars"] == 2 and not row["stream_complete"]
    assert row["answered_requests"] is None and cost.stats([row])["no_calls"] == 0
    with pytest.raises(ValueError, match="session"):
        cost.receipt([init, result, init, result], session())
    with pytest.raises(ValueError, match="session"):
        cost.receipt([init, result, result], session())


def test_unmatched_tool_result_is_incomplete():
    from bench.agent_localization_ab import stream_trace

    events = [
        {
            "type": "user",
            "message": {"content": [{"type": "tool_result", "tool_use_id": "unseen"}]},
        },
        {"type": "assistant", "message": {"content": [{"type": "text", "text": "ok"}]}},
        {"type": "result"},
    ]
    result, _, _ = stream_trace("\n".join(map(json.dumps, events)))
    assert result["incomplete_tool_log"]


def test_no_plugin_or_other_server_in_an_on_demand_session():
    for update in ({"plugins": ["clickhouse-loom"]}, {"listed": ["mcp__other__loom_code_read"]}):
        a, b = [dict(session(arm), **update) for arm in ("B", "C")]
        assert not cost.report([a, b], "B", "C")["treatment"]["verified"]


def test_reset_clears_delivered_source_and_site_is_an_assignment_control():
    span = dict(repo="r", revision="v", path="a.py", blob="b", start=1, end=3)
    assert (
        cost.overlaps([dict(span, kind="delivered"), {"kind": "reset"}, dict(span, kind="read")])
        == 0
    )
    a, b = [dict(session(arm), known_site=True) for arm in ("B", "C")]
    assert cost.report([a, b], "B", "C")["groups"]["known_site"]["pairs"] == 1
    with pytest.raises(ValueError, match="controls"):
        cost.report([a, dict(b, known_site=False)], "B", "C")
