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
        {
            "type": "user",
            "message": {"content": [{"type": "tool_result", "tool_use_id": "t"}] if calls else []},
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


@pytest.mark.parametrize("case", ["unknown", "duplicate", "missing", "repeated_result"])
def test_receipt_keeps_the_bill_without_certifying_a_broken_tool_stream(case):
    tool = "mcp__loom__loom_code_read"
    init = {"type": "system", "subtype": "init", "tools": [tool], "plugins": []}
    call = {"type": "tool_use", "id": "t", "name": tool}
    reply = {"type": "tool_result", "tool_use_id": "t"}
    blocks = [] if case == "unknown" else [call]
    if case == "duplicate":
        blocks.append(dict(call, name="Read"))
    replies = [] if case == "missing" else [reply]
    if case == "repeated_result":
        replies.append(reply)
    stream = [
        init,
        {"type": "assistant", "message": {"id": "a", "content": blocks}},
        {"type": "user", "message": {"content": replies}},
        {"type": "result", "total_cost_usd": 1},
    ]
    row = cost.receipt(stream, session("C"))
    if case == "duplicate":
        assert row["tool_calls"] == {tool: 1}
    assert row["dollars"] == 1 and not row["stream_complete"]
    assert cost.stats([row])["pointer_only"] == cost.stats([row])["no_calls"] == 0
    assert not cost.report([session(), row], "B", "C")["treatment"]["verified"]


@pytest.mark.parametrize("mode", ["timeout", "empty_error", "missing_message"])
def test_a_client_failure_or_missing_assistant_never_certifies_the_audit(
    mode, monkeypatch, tmp_path
):
    import argparse
    import subprocess

    from bench import agent_localization_ab as runner

    tool = {"type": "tool_use", "name": "Agent", "id": "x"}
    assistant = {"type": "assistant", "message": {"content": [tool] if mode == "timeout" else []}}
    if mode == "missing_message":
        assistant.pop("message")

    def run(*args, **kwargs):
        if mode == "timeout":
            raise subprocess.TimeoutExpired("client", 1, output=json.dumps(assistant).encode())
        result = {"type": "result", "result": "", "is_error": mode == "empty_error"}
        return subprocess.CompletedProcess(
            [], 0, stdout=json.dumps(assistant) + "\n" + json.dumps(result)
        )

    monkeypatch.setattr(runner.subprocess, "run", run)
    args = argparse.Namespace(
        session="bare", model="m", max_turns=1, timeout_s=1, unique_prompts=False
    )
    row = runner.run_arm("without", tmp_path, "q", args, "example")
    audit = runner.delegation_audit([row])
    assert not audit["verified"] and audit["arms"]["without"]["unknown"] == 1
    if mode == "timeout":
        assert row["tool_calls"] == {"Agent": 1} and row["cost_usd"] is None


def test_question_cost_mean_requires_a_price_for_every_included_row():
    from bench.agent_localization_ab import summarize

    base = {"arm": "with", "input_tokens": 1, "output_tokens": 2, "wall_s": 1, "turns": 1}
    assert summarize([base, dict(base, cost_usd=1)])["with"]["cost_usd_mean"] is None
    assert summarize([dict(base, cost_usd=0)])["with"]["cost_usd_mean"] == 0


def test_missing_assistant_payload_and_mixed_session_identifiers():
    init = {"type": "system", "subtype": "init", "session_id": "s", "tools": [], "plugins": []}
    result = {"type": "result", "total_cost_usd": 1}
    missing = {"type": "assistant", "message": {"id": "a"}}
    row = cost.receipt([init, missing, result], session())
    assert not row["stream_complete"] and row["dollars"] == 1
    with pytest.raises(ValueError, match="one client session"):
        cost.receipt([init, dict(result, session_id="other")], session())


@pytest.mark.parametrize(
    "invalid",
    [
        {"type": "assistant", "message": {"id": "a", "content": [{"id": "t", "name": "Agent"}]}},
        {
            "type": "assistant",
            "message": {"id": "a", "content": [{"type": "tool_use", "id": {}, "name": "Agent"}]},
        },
        {"type": "user", "message": {"content": [{"tool_use_id": "t"}]}},
        {"type": "user", "message": None},
        {"message": {"content": [{"type": "tool_use", "id": "t", "name": "Agent"}]}},
    ],
)
def test_incomplete_event_never_means_no_calls(invalid):
    from bench.agent_localization_ab import stream_trace

    events = [
        {"type": "system", "subtype": "init", "tools": [], "plugins": []},
        {"type": "assistant", "message": {"id": "ok", "content": [{"type": "text", "text": "ok"}]}},
        invalid,
        {"type": "result", "total_cost_usd": 1},
    ]
    result, _, _ = stream_trace("\n".join(map(json.dumps, events)))
    assert result["incomplete_tool_log"]
    row = cost.receipt(events, session())
    assert not row["stream_complete"] and row["dollars"] == 1


@pytest.mark.parametrize("priced", [True, False])
def test_cut_event_yields_an_incomplete_receipt_with_the_attempt(
    tmp_path, monkeypatch, capsys, priced
):
    import sys

    stream = tmp_path / "client"
    context = tmp_path / "context"
    context.write_text(json.dumps(session(resolved=False)))
    valid = [
        {"type": "system", "subtype": "init", "tools": [], "plugins": []},
        {"type": "assistant", "message": {"id": "a", "content": []}},
    ]
    if priced:
        valid.append({"type": "result", "total_cost_usd": 0.5})
    stream.write_bytes(("\n".join(map(json.dumps, valid)) + "\n").encode() + b'{"type":"\xe2')
    monkeypatch.setattr(sys, "argv", ["cost", "receipt", str(stream), str(context)])
    cost.main()
    row = json.loads(capsys.readouterr().out)
    assert not row["stream_complete"] and row["resolved"] is False
    assert row["dollars"] == (0.5 if priced else None)


@pytest.mark.parametrize("flag", ["long", "multi_file"])
def test_cohort_flags_must_be_boolean_in_both_comparison_orders(flag):
    a, b = session(), session("C")
    b[flag] = int(a[flag])
    for left, right in [("B", "C"), ("C", "B")]:
        with pytest.raises(ValueError, match="task flags"):
            cost.report([a, b], left, right)


@pytest.mark.parametrize(
    "usage", [["bad"], None, {"input_tokens": "private"}, {"input_tokens": False}]
)
def test_malformed_usage_keeps_the_price(usage):
    events = [
        {"type": "system", "subtype": "init", "tools": [], "plugins": []},
        {"type": "assistant", "message": {"id": "ok", "content": []}},
        {"type": "result", "total_cost_usd": 1, "usage": usage},
    ]
    row = cost.receipt(events, session())
    assert row["dollars"] == 1 and not row["stream_complete"]
    assert row["input_tokens"] is None
    assert "private" not in json.dumps(row)


def test_malformed_listing_never_copies_arguments():
    events = [
        {
            "type": "system",
            "subtype": "init",
            "tools": [{"name": "loom_code_search", "input": "private"}],
            "plugins": [],
        },
        {"type": "assistant", "message": {"id": "ok", "content": []}},
        {"type": "result", "total_cost_usd": 1},
    ]
    row = cost.receipt(events, session())
    assert row["listed"] is None and not row["stream_complete"]
    assert "private" not in json.dumps(row)


def test_bare_tools_and_a_mixed_comparison_fail_the_audit():
    a = dict(session("A", calls=False), listed=["Read"])
    b = dict(session("B", calls=False), listed=["Read", "loom_code_search"])
    prefix = "mcp__second__"
    e = dict(session("E", calls=False), listed=["Read", prefix + "code_read"], tool_prefix=prefix)
    assert cost.treatment([(a, b), (a, e)])["verified"]
    for row in (a, b, e):
        mixed = dict(row, listed=[*row["listed"], "loom_memory_set"])
        assert not cost.treatment([(a, mixed)])["verified"]
    for change in (
        dict(plugins=["clickhouse-loom"]),
        dict(listed=[*e["listed"], "mcp__loom__loom_code_read"]),
        dict(hooks=["pointer"]),
    ):
        assert not cost.treatment([(a, dict(e, **change))])["verified"]
    assert cost.treatment([(a, dict(e, arm="F", plugins=["clickhouse-loom"]))])["verified"]


@pytest.mark.parametrize(
    ("prefix", "tool"),
    [
        (["mcp__second__"], "mcp__second__read"),
        (" ", "mcp__second__read"),
        (None, "mcp__second__read"),
        ("Read", "Read"),
        ("Re", "Read"),
        ("mcp__", "mcp__second__read"),
        ("mcp__second", "mcp__second_other__read"),
        ("mcp__second__", "mcp__second__"),
        ("mcp__second__", "mcp__second__read me"),
        ("mcp__second__", "mcp__second__" + "r" * 148),
    ],
)
def test_an_invalid_comparator_prefix_cannot_lose_a_charge(prefix, tool):
    a = dict(session("A", calls=False), listed=["Read"])
    e = dict(session("E", paid=2), listed=[tool], tool_calls={tool: 1}, tool_prefix=prefix)
    result = cost.report([a, e], "A", "E")
    assert result["treatment"]["exceptions"] == {"comparison tools missing": 1}
    group = result["groups"]["all"]["candidate"]
    assert group["dollars"]["sum"] == 2
    assert group["external_tool_sessions"] == 0


def test_comparator_use_is_separate_from_its_listing_and_local_reads():
    prefix = "mcp__second__"
    tool = prefix + "read"
    baseline = dict(session("A", calls=False), listed=["Read"])
    comparator = dict(session("E", paid=2, calls=False), listed=["Read", tool], tool_prefix=prefix)
    rows = []
    for rep, calls in enumerate(({}, {"Read": 1}, {tool: 2}), start=1):
        rows.extend(
            [
                dict(baseline, repetition=rep),
                dict(comparator, repetition=rep, tool_calls=calls, resolved=rep == 3),
            ]
        )
    result = cost.report(rows, "A", "E")
    assert result["treatment"]["verified"]
    group = result["groups"]["all"]["candidate"]
    assert group["sessions"] == 3 and group["external_tool_sessions"] == 1
    assert group["no_calls"] == 1 and group["failed"] == 2
    assert group["client_dollars_per_solve"] == 6


@pytest.mark.parametrize("count", [0, -1, False, True, 1.0, "1", None])
def test_only_positive_integer_counts_show_comparator_use(count):
    prefix = "mcp__second__"
    tool = prefix + "read"
    a = dict(session("A", calls=False), listed=["Read"])
    e = dict(session("E", paid=2), listed=[tool], tool_calls={tool: count}, tool_prefix=prefix)
    result = cost.report([a, e], "A", "E")
    assert result["treatment"]["verified"]
    group = result["groups"]["all"]["candidate"]
    assert group["no_calls"] == 1 and group["external_tool_sessions"] == 0
    assert group["dollars"]["sum"] == 2


def test_unused_tool_entries_do_not_imply_calls_or_delegation():
    a = dict(session("A", calls=False), listed=["Read"], tool_calls={"Task": 0})
    c = session("C", calls=False)
    c["tool_calls"] = {c["listed"][0]: 0, "Read": 1}
    result = cost.report([a, c], "A", "C")
    assert result["treatment"]["verified"]
    group = result["groups"]["all"]["candidate"]
    assert group["no_calls"] == 0 and group["pointer_only"] == 1
