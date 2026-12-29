"""Boundaries of a team review that runs in the CLI."""

from __future__ import annotations

import io
import json
import sys
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
from loom import curator_run as review

NOW = datetime(2025, 1, 2, tzinfo=UTC)


@pytest.mark.parametrize(
    "state",
    [
        "demoted",
        "edited",
        "other",
        "canceled",
        "hidden",
        "later",
        "missing",
        "changed",
        "different id",
    ],
)
async def test_curator_only_skips_the_result_of_its_own_expiry(state: str) -> None:
    item = {
        "memory_key": "alerts/first",
        "memory_id": "m",
        "agent": "operator",
        "content_sha256": "value",
        "version": 11,
        "written_at": NOW.isoformat(),
        "expires_at": None,
    }
    older = {
        **item,
        "version": 10,
        "expires_at": (NOW - timedelta(minutes=1)).isoformat(),
    }
    if state == "edited":
        older["content_sha256"] = "changed"
    if state == "canceled":
        older["expires_at"] = (NOW + timedelta(days=1)).isoformat()
    if state == "hidden":
        older["withheld"] = "refused"
    if state == "later":
        older["expires_at"] = None
    head = {
        **item,
        "found": True,
        "namespace": "ops",
        "user_id": "-",
        "session_id": "-",
        "status": "active",
        "expire_reason": "demoted on expiry: "
        + ("test" if state == "other" else "Team review - episodic"),
    }
    if state == "missing":
        head["found"] = False
    if state == "changed":
        head["version"] = 12
    if state == "different id":
        head["memory_id"] = "another"
    call = AsyncMock(side_effect=[{"rows": [item, older]}, head])
    agent = SimpleNamespace(call=call, namespace="ops")
    assert await review._skip_expiry(agent, item) == (
        state in ("demoted", "missing", "changed", "different id")
    )
    assert call.await_count == (1 if state in ("edited", "canceled", "hidden", "later") else 2)
    if call.await_count == 2:
        assert call.await_args.args == ("memory.get", review._identity(item))


@pytest.mark.parametrize("namespace", ["personal-bot", "col-me-x", "u-user-12345678", "*", ""])
async def test_personal_names_stop_before_reading(namespace: str) -> None:
    agent = SimpleNamespace(namespace=namespace, call=AsyncMock())
    with pytest.raises(ValueError, match="shared"):
        await review.run(agent, now=NOW)
    agent.call.assert_not_called()


def test_append_only_within_guide_limits() -> None:
    heading = "Title\r\n## Gotchas\r\n"
    tail = "## Reporting\r\nUse the inbox."
    body = heading + "- Older\r\n" * 9
    result = review.gotcha(body + tail, "Use a lease.")
    assert result == body + "- Use a lease.\r\n" + tail
    assert review.gotcha(result, "Use a lease.") == result
    for content in (result, heading + "\n" * 37, heading + heading, "# No section"):
        with pytest.raises(ValueError):
            review.gotcha(content, "A line")
    with pytest.raises(ValueError):
        review.gotcha(heading, "One\n## Another")


def test_hidden_and_low_confidence_queries() -> None:
    def row(query: str, score: float = 0.1) -> dict[str, Any]:
        return {"query": query, "abstain": False, "returned_scores": [score], "result_count": 1}

    result = {
        "rows": [row("How   often?"), row("how often?"), row(""), row(""), row("A", 1), row("A", 1)]
    }
    assert review.gaps(result, True)["repeated"] == [{"question": "how often?", "count": 2}]
    assert review.gaps(result, False) == {
        "reason": "",
        "at_limit": False,
        "withheld": 2,
        "repeated": [{"count": 2}],
    }


@pytest.mark.parametrize("op", ["memory.list", "memory.proposals"])
async def test_large_reviews_suggest_a_narrower_prefix_before_reading_all_pages(op: str) -> None:
    agent = SimpleNamespace(
        call=AsyncMock(
            return_value={
                "entries": [],
                "proposals": [],
                "total": 10204,
                "truncated": True,
                "rows_read": 200,
            }
        )
    )
    with pytest.raises(ValueError, match="--prefix"):
        await review._pages(agent, op, "entries" if op == "memory.list" else "proposals")
    assert agent.call.await_count == 1


@pytest.mark.parametrize("op", ["memory.list", "memory.proposals"])
async def test_the_review_prefix_applies_to_every_page(op: str) -> None:
    field = "entries" if op == "memory.list" else "proposals"
    more = {"truncated": True, "rows_read": 1} if op == "memory.list" else {"next_cursor": "next"}
    agent = SimpleNamespace(
        call=AsyncMock(
            side_effect=[
                {field: [{"memory_key": "logs/ok"}], **more},
                {field: [{"memory_key": "private/name"}]},
            ]
        )
    )
    with pytest.raises(ValueError, match="outside the review prefix"):
        await review._pages(agent, op, field, prefix="logs/")
    assert [c.args[1]["prefix"] for c in agent.call.await_args_list] == ["logs/", "logs/"]


@pytest.mark.parametrize("prefix", ["", "   ", "p" * 257])
def test_an_empty_or_long_prefix_cannot_expand_a_review(prefix: str) -> None:
    with pytest.raises(ValueError, match="prefix"):
        review._review_prefix(prefix, None, None)


def test_a_saved_review_cannot_add_another_prefix_or_a_merge() -> None:
    item = {"memory_key": "chart/one", "action": "expire"}
    plan: dict[str, Any] = {"prefix": "chart/", "items": [item]}
    assert review._review_prefix(None, plan, None) == "chart/"
    with pytest.raises(ValueError, match="prefix"):
        review._review_prefix("other/", plan, None)
    with pytest.raises(ValueError, match="weekly"):
        review._review_prefix("chart/", None, "writer")
    for key, action in (("other/one", "expire"), ("chart/one", "merge"), ("chart/one", "pin")):
        plan["items"] = [{"memory_key": key, "action": action}]
        with pytest.raises(ValueError, match="outside its prefix"):
            review._review_prefix(None, plan, None)


def test_a_filtered_summary_identifies_the_narrower_review_and_omits_its_prefix() -> None:
    message = review.summary({**_report(), "prefix": "private/customer/"})
    assert "filtered review" in message
    assert "private" not in message and "customer" not in message


def test_merge_only_reviews_keep_the_writer_and_reject_other_actions() -> None:
    agent = "private-writer"
    plan: dict[str, Any] = {"merges_only": agent, "items": [{"action": "merge", "agent": agent}]}
    assert review._merge_scope(None, plan, None, None, False) == agent
    assert review._merge_scope(agent, None, None, None, False) == agent
    for other in ("", " ", "*", "-"):
        with pytest.raises(ValueError, match="single agent"):
            review._merge_scope(other, None, None, None, False)
    for duplicate in [{"weekly": "a", "prefix": None}, {"prefix": "abc", "weekly": None}]:
        with pytest.raises(ValueError, match="separately"):
            review._merge_scope(agent, None, duplicate["weekly"], duplicate["prefix"], False)
    with pytest.raises(ValueError, match="recover"):
        review._merge_scope(None, plan, None, None, True)
    with pytest.raises(ValueError, match="saved"):
        review._merge_scope("other", plan, None, None, False)
    for action, writer in (("merge", "other"), ("accept", agent)):
        plan["items"] = [{"action": action, "agent": writer}]
        with pytest.raises(ValueError, match="outside"):
            review._merge_scope(None, plan, None, None, False)
    message = review.summary({**_report(), "mode": "apply", "merges_only": agent})
    assert "merges only" in message and "trial" not in message and agent not in message


async def test_a_saved_merge_only_review_skips_the_model_and_other_queues() -> None:
    async def call(op: str, args: dict[str, Any] | None = None) -> dict[str, Any]:
        if op == "memory.consolidate":
            assert args is not None and args["agent"] == "reviews" and args["dry_run"]
            return dict(
                examined=5,
                clusters_found=1,
                clusters_failed=0,
                skipped_protected=0,
                consolidated=[{"canonical_key": "summary"}],
            )
        return {
            "namespace.get": {"found": True, "active": True, "kind": "memory", "namespace": "team"},
            "curator.status": {"primer": {}},
            "namespace.guide_get": {"revision": 1},
            "stewardship.list": {"counts": {}},
            "memory.search_trace_log": {"rows": []},
        }[op]

    handler = AsyncMock(side_effect=call)
    agent = SimpleNamespace(call=handler, org="test", namespace="team")
    now = datetime.now(UTC)
    report = await review.run(agent, now=now, merges_only="reviews")
    assert report["weekly"]["examined"] == 5 and report["merges_only"] == "reviews"
    assert len(report["items"]) == 1 and report["items"][0]["selected"] is False
    result = await review.run(agent, now=now, plan=report, apply=True)
    assert result["items"] == [] and result["merges_only"] == "reviews"
    assert sum(c.args[0] == "memory.consolidate" for c in handler.await_args_list) == 1


async def test_distinct_session_and_monthly_run_windows() -> None:
    def read(i: int, days: int, s: str) -> dict[str, Any]:
        return {
            "run_id": str(i),
            "started_at": (NOW - timedelta(days=days)).isoformat(),
            "session_id": s,
        }

    runs = [
        read(1, 0, "a"),
        read(2, 2, "a"),
        read(3, 4, "-"),
        read(4, 7, "b"),
        read(5, 8, "c"),
        read(6, 31, "d"),
    ]
    agent = SimpleNamespace(
        call=AsyncMock(return_value={"runs": runs, "total": 6, "coverage": {"complete": True}})
    )
    assert await review._usage(agent, "key", NOW) == (2, 5)
    agent.call.return_value["coverage"]["complete"] = False
    assert await review._usage(agent, "key", NOW) is None


# Fails when a pin sends back a trace the op refuses from a caller (422), or drops the
# class and resource of text that is not the caller's own, which a server that decides a
# pin's class from its body then stores as asserted.
@pytest.mark.parametrize(
    ("trace", "sent", "source_class"),
    [
        ("copy_rule:r1", None, "imported"),
        ("correction:c1", None, "imported"),
        # The row an accepted correction published: `derived`, under the first document
        # its item cites.
        ("correction:c1:item-1", None, "derived"),
        ("notes/a.md", "notes/a.md", "imported"),
    ],
)
async def test_a_pin_leaves_out_a_reserved_trace_and_keeps_the_row_s_source(
    trace: str, sent: str | None, source_class: str
) -> None:
    item = {"agent": "a", "memory_key": "k", "memory_id": "m", "content_sha256": "h"}
    head = {"value": "v", "memory_type": "semantic", "source_trace": trace}
    source = {"source_class": source_class, "source_resource_id": "res-1"}
    agent = SimpleNamespace(call=AsyncMock(return_value={"memory_id": "m", "pinned": True}))
    await review._set_pin(agent, item, {**head, **source}, preview=False)
    op, body = agent.call.await_args.args
    assert op == "memory.pin" and body.get("source_trace") == sent
    assert body["value"] == "v" and body["if_match_sha256"] == "h"
    assert {k: body[k] for k in source} == source
    # The server stamps every class a caller may not declare.
    for stamped in ("asserted", "extracted", "observed"):
        await review._set_pin(agent, item, {**head, "source_class": stamped}, preview=False)
        assert "source_class" not in agent.call.await_args.args[1]


def test_rotation_stops_if_a_pin_cannot_be_accounted_for() -> None:
    rows = [{"action": "keep", "memory_id": str(i), "runs": 10 - i} for i in range(5)]
    candidate = {"action": "pin", "sessions": 4, "runs": 8, "memory_id": "new"}
    assert not review._rotation([*rows[:4], candidate], 5)
    (choice,) = review._rotation([*rows, candidate], 5)
    assert choice["replace"] == rows[-1]


def test_wrong_namespace_and_old_guide_block_writes() -> None:
    report = {"org": "o", "namespace": "team", "created_at": NOW.isoformat(), "guide_revision": 2}
    for change in (
        {"org": "x"},
        {"namespace": "other"},
        {"guide_revision": 1},
        {"created_at": (NOW - timedelta(days=1)).isoformat()},
    ):
        with pytest.raises(ValueError):
            review._validate({**report, **change}, report, False)


def _report() -> dict[str, Any]:
    return {
        "mode": "preview",
        "primer": {"unavailable": "too_large"},
        "notes": [],
        "gaps": {"reason": "log_off", "repeated": [{"question": "private question"}]},
        "items": [
            {
                "memory_key": "private key",
                "action": "merge",
                "reason": "Read both",
                "cluster": {"canonical_value": "secret text"},
            }
        ],
    }


@pytest.mark.parametrize("code", [200, 500])
async def test_webhook_posts_only_counts(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], code: int
) -> None:
    calls = []

    def reply(request: httpx.Request) -> httpx.Response:
        calls.append(json.loads(request.content))
        return httpx.Response(code)

    client = httpx.AsyncClient(transport=httpx.MockTransport(reply))
    monkeypatch.setenv("LOOM_CURATOR_WEBHOOK_URL", "https://example.org/private-token")
    monkeypatch.setattr(review, "run", AsyncMock(return_value=_report()))
    monkeypatch.setattr(httpx, "AsyncClient", lambda: client)
    args = SimpleNamespace(
        plan=None,
        recover=None,
        choose=False,
        post=True,
        dry_run=True,
        weekly="bot",
        prefix=None,
        merges_only=None,
        json=True,
        questions=True,
    )
    assert await review.command(None, args) == int(code == 500)
    output = capsys.readouterr()
    assert json.loads(output.out)["posted"] == (code == 200)
    assert "private-token" not in output.out + output.err
    assert len(calls) == 1 and "merge 1" in calls[0]["text"]
    assert "private" not in str(calls) and "secret text" not in str(calls)


@pytest.mark.parametrize("choose", [False, True])
@pytest.mark.parametrize("only", [False, True])
@pytest.mark.parametrize("partial", [False, True])
async def test_failed_merge_groups_count_even_after_a_choice(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    choose: bool,
    only: bool,
    partial: bool,
) -> None:
    calls = []

    def reply(request: httpx.Request) -> httpx.Response:
        calls.append(json.loads(request.content)["text"])
        return httpx.Response(200)

    client = httpx.AsyncClient(transport=httpx.MockTransport(reply))
    monkeypatch.setenv("LOOM_CURATOR_WEBHOOK_URL", "https://example.org/team")
    monkeypatch.setattr(httpx, "AsyncClient", lambda: client)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(review, "choose", AsyncMock())
    preview = _report()
    if not partial:
        preview["items"] = []
    writer = "private-writer"
    if only:
        preview["merges_only"] = writer
    checked = {**preview, "notes": []}
    preview["weekly"] = {
        "examined": 6,
        "clusters_found": 1 + int(partial),
        "clusters_failed": 1,
        "skipped_protected": 0,
    }
    monkeypatch.setattr(review, "run", AsyncMock(side_effect=[preview, checked]))
    args = SimpleNamespace(
        plan=None,
        recover=None,
        choose=choose,
        post=True,
        dry_run=True,
        weekly=None if only else writer,
        prefix=None,
        merges_only=writer if only else None,
        json=False,
        questions=False,
    )
    assert await review.command(None, args) == 1
    text = capsys.readouterr().out
    assert len(calls) == 1 and calls[0] in text
    assert "Failed merge previews 1" in calls[0] and "check 1" in calls[0]
    assert "private" not in calls[0]
    assert ("merge 1" if partial else "Review incomplete") in calls[0]
    assert "No actions" not in text and "Add --apply" not in text


def test_summary_counts_expiries_and_confirmed_guide_edits_without_quoting_them() -> None:
    report = _report()
    report.update(mode="apply", trials_at_preview=2)
    report["items"] = [
        {"action": "expire", "reason": "episodic"},
        {"action": "expire", "reason": "preference"},
        {"action": "expire", "reason": "bypassed proposal"},
        {"action": "expire", "reason": "preference", "result": "check"},
        {"action": "pin", "replace": {"memory_key": "private original"}},
        {"action": "convert", "destination": {"gotcha": "private note"}, "guide_line_added": True},
        {"action": "convert", "destination": {"gotcha": "private existing line"}},
    ]
    summary = review.summary(report)
    assert "expire 3" in summary and "check 1" in summary
    assert "episodic 1, preference 1, direct writes 1" in summary
    assert "On trial at preview 2, pins replaced 1, guide lines added 1" in summary
    assert "private" not in summary


async def test_choose_needs_a_deliberate_yes(monkeypatch: pytest.MonkeyPatch) -> None:
    agent = SimpleNamespace(call=AsyncMock(return_value={"content": "Our guide"}))
    for answer, selected in [("y", True), ("", False), ("no", False)]:
        report = _report()
        monkeypatch.setattr(sys, "stdin", io.StringIO(answer + "\n"))
        await review.choose(agent, report)
        assert report["items"][0]["selected"] is selected


async def test_high_sensitivity_never_fetches_a_value() -> None:
    call = AsyncMock(return_value={"proposals": [{"sensitivity": "high", "content_sha256": ""}]})
    notes: list[str] = []
    assert await review._proposals(SimpleNamespace(call=call), NOW, notes) == []
    assert notes and "manual review" in notes[0]
    call.assert_awaited_once()


def test_reject_malformed_and_overlapping_plans_before_writing() -> None:
    row = {
        "memory_id": "a",
        "agent": "bot",
        "version": "123",
        "memory_key": "first",
        "content_sha256": "a" * 64,
        "action": "expire",
        "reason": "episodic",
    }
    merge = {"agent": "bot", "memory_key": "summary", "action": "merge", "reason": "same fact"}
    with pytest.raises(ValueError, match="Incomplete merge"):
        review._validate_choices([row, merge])
    merge["cluster"] = {
        "cluster_hash": "0" * 64,
        "canonical_key": "summary",
        "canonical_value": "data",
        "members": [row, {**row, "memory_id": "b"}],
    }
    with pytest.raises(ValueError, match="twice"):
        review._validate_choices([row, merge])


@pytest.mark.parametrize(
    ("action", "version", "expiry", "problem"),
    [
        ("reject", 12, None, "version changed"),
        ("expire", 12, "scheduled", "version changed"),
        ("expire", 11, None, "Expiry changed"),
        ("expire", 11, "scheduled", "Expiry changed"),
        ("reject", 11, None, ""),
    ],
)
async def test_a_recovery_preview_verifies_the_exact_saved_change(
    monkeypatch: pytest.MonkeyPatch, action: str, version: int, expiry: str | None, problem: str
) -> None:
    report = {
        "org": "example",
        "namespace": "operations",
        "created_at": NOW.isoformat(),
        "guide_revision": 1,
        "notes": [],
        "items": [],
    }
    item = {"agent": "bot", "memory_id": "a", "memory_key": "chart", "content_sha256": "a" * 64}
    receipt = {
        **item,
        "action": action,
        "version": "10",
        "saved_version": "11",
        "version_source": "write",
        "reason": "Stale snapshot",
        "result": "applied",
    }
    monkeypatch.setattr(review, "_preview", AsyncMock(return_value=report))
    call = AsyncMock(
        side_effect=[
            {"found": True, "namespace": "operations", "kind": "memory", "active": True},
            {
                **item,
                "found": True,
                "namespace": "operations",
                "user_id": "-",
                "session_id": "-",
                "version": version,
                "expires_at": expiry,
                "expire_reason": "another change",
            },
            {"rows": [{"memory_id": "a", "version": 11}, {"memory_id": "a", "version": 10}]},
        ]
    )
    result = await review.run(
        SimpleNamespace(namespace="operations", call=call),
        now=NOW,
        plan={**report, "items": [receipt]},
        recover=True,
    )
    (choice,) = result["items"]
    assert choice["result"] == ("check" if problem else "preview")
    assert problem in choice.get("detail", "")
    expected = ["namespace.get", "memory.get_by_id"]
    if not problem:
        expected.append("memory.history")
    assert [c.args[0] for c in call.await_args_list] == expected


@pytest.mark.parametrize("action", ["expire", "reject"])
async def test_a_receipt_keeps_the_version_written_even_when_the_head_advances(action: str) -> None:
    item: dict[str, Any] = {
        "action": action,
        "reason": "preference",
        "memory_key": "clock",
        "memory_id": "a",
        "agent": "bot",
        "version": "10",
        "content_sha256": "a" * 64,
    }
    head = {
        **item,
        "version": 10,
        "found": True,
        "user_id": "-",
        "session_id": "-",
        "status": "active",
        "expires_at": None,
        "namespace": "ops",
    }
    later = {**head, "version": 12}
    written = (
        {
            "rows": [
                {
                    "memory_id": "a",
                    "status": "applied",
                    "version": 11,
                    "pinned": False,
                    "verified": False,
                    "has_files": False,
                }
            ]
        }
        if action == "expire"
        else {"decided": 1, "results": [{"version_text": "11"}]}
    )
    call = AsyncMock(side_effect=[head, written, later])
    await review._change(SimpleNamespace(namespace="ops", call=call), item, 1)
    assert item["saved_version"] == "11" and call.await_count == 2
    assert item["version_source"] == "write"
    if action == "reject":
        payload = call.await_args_list[1].args[1]
        assert payload["approved_rows"]["clock"] == {
            "memory_id": "a",
            "version": "10",
            "content_sha256": "a" * 64,
        }
        assert "approved_sha256" not in payload


@pytest.mark.parametrize("action", ["clear_expiry", "reopen"])
async def test_recovery_requires_a_version_from_the_write(action: str) -> None:
    # Another reviewer's version 12 may follow a write that history omits.
    item = {
        "action": action,
        "reason": "preference",
        "memory_key": "clock",
        "memory_id": "a",
        "agent": "bot",
        "content_sha256": "a" * 64,
        "version": "12",
        "reviewed_version": "10",
    }
    head = {
        **item,
        "found": True,
        "user_id": "-",
        "session_id": "-",
        "expires_at": "scheduled",
        "expire_reason": "Team review - preference",
        "namespace": "ops",
    }
    history = {"rows": [{"version": 12, "memory_id": "a"}, {"version": 10, "memory_id": "a"}]}
    call = AsyncMock(side_effect=[head, history, AssertionError("unexpected write")])
    with pytest.raises(ValueError, match="version from the write"):
        await review._change(SimpleNamespace(namespace="ops", call=call), item, 1)
    call.assert_not_awaited()


@pytest.mark.parametrize("action", ["clear_expiry", "reopen"])
@pytest.mark.parametrize("previous", [9, 10])
async def test_recovery_sends_only_the_versioned_operation(action: str, previous: int) -> None:
    item = {
        "action": action,
        "reason": "preference",
        "memory_key": "clock",
        "memory_id": "a",
        "agent": "bot",
        "version": "12",
        "reviewed_version": "10",
        "version_source": "write",
        "content_sha256": "a" * 64,
    }
    head = {
        **item,
        "found": True,
        "user_id": "-",
        "session_id": "-",
        "expires_at": "scheduled",
        "expire_reason": "Team review - preference",
        "namespace": "ops",
    }
    refused = review.LoomError("private body")
    refused.status = 409
    reply = (
        refused if action == "clear_expiry" else {"decided": 0, "results": [{"code": "changed"}]}
    )
    # The reviewed revision can be an entity update that history omits.
    history = {"rows": [{"version": 12, "memory_id": "a"}, {"version": previous, "memory_id": "a"}]}
    call = AsyncMock(side_effect=[head, history, reply])
    with pytest.raises(ValueError, match="changed"):
        await review._change(SimpleNamespace(namespace="ops", call=call), item, 1)
    assert call.await_count == 3
    op, payload = call.await_args_list[2].args
    if action == "clear_expiry":
        assert op == "memory.touch" and payload["clear_expiry_at_version"] == "12"
        assert "clear_expiry" not in payload and "ttl_seconds" not in payload
    else:
        assert (
            op == "memory.proposal_decide" and payload["approved_rows"]["clock"]["version"] == "12"
        )
        assert "approved_sha256" not in payload


@pytest.mark.parametrize("action", ["clear_expiry", "reopen"])
@pytest.mark.parametrize("problem", ["intervening", "hidden", "short", "another", "behind"])
async def test_a_receipt_cannot_skip_over_a_second_write(action: str, problem: str) -> None:
    item = {
        "action": action,
        "reason": "preference",
        "memory_key": "billing",
        "memory_id": "a",
        "agent": "bot",
        "version": "12",
        "reviewed_version": "10",
        "version_source": "write",
        "content_sha256": "a" * 64,
    }
    current = {
        **item,
        "found": True,
        "user_id": "-",
        "session_id": "-",
        "expires_at": "scheduled",
        "expire_reason": "Team review - preference",
        "namespace": "ops",
    }
    rows: list[dict[str, Any]] = [
        {"version": 12, "memory_id": "a"},
        {"version": 10, "memory_id": "a"},
    ]
    if problem == "intervening":
        rows[1]["version"] = 11
    elif problem == "hidden":
        rows[1]["withheld"] = True
    elif problem == "short":
        rows.pop()
    elif problem == "another":
        rows[1]["memory_id"] = "other"
    else:
        rows[0]["version"] = 11
    call = AsyncMock(side_effect=[current, {"rows": rows}])
    with pytest.raises(ValueError, match="last two versions"):
        await review._change(SimpleNamespace(namespace="ops", call=call), item, 1)
    assert [c.args[0] for c in call.await_args_list] == ["memory.get_by_id", "memory.history"]


def _merge_head(member: dict[str, Any]) -> dict[str, Any]:
    return {
        **member,
        "found": True,
        "expires_at": None,
        "pinned": False,
        "lock_mode": "",
        "source_class": "asserted",
        "status": "active",
        "sensitivity": "",
    }


@pytest.mark.parametrize("apply", [False, True])
@pytest.mark.parametrize(
    ("change", "problem"),
    [
        ({"namespace": "personal"}, "is no longer available here"),
        ({"content_sha256": "c" * 64}, "changed"),
        ({"pinned": True}, "is pinned"),
        ({"lock_mode": "no_delete"}, "is locked"),
        ({"lock_mode": "read_only"}, "is locked"),
        ({"source_class": "external"}, "is external"),
        ({"protected": True}, "is protected"),
        *[
            ({"memory_type": kind}, f"has type {kind}")
            for kind in ("requirement", "hypothesis", "experiment", "definition", "proven_query")
        ],
        ({"memory_type": "decision", "tags": ["set-aside:priority"]}, "was set aside"),
        ({"tags": ["ordinary", "clean-up:taken"]}, "was already reviewed for cleanup"),
        ({"tags": ["decision:maker:reviewer"]}, "names a decision maker"),
        ({"fact_scope": "branch"}, "has branch scope"),
        ({"fact_scope": "session"}, "has session scope"),
        ({"fact_scope": "person"}, "has person scope"),
        ({"sensitivity": "high"}, "has high sensitivity"),
        ({"status": "proposed"}, "is no longer eligible"),
    ],
)
async def test_a_saved_merge_identifies_a_source_that_became_ineligible(
    monkeypatch: pytest.MonkeyPatch, apply: bool, change: dict[str, Any], problem: str
) -> None:
    first = {"memory_key": "chart", "memory_id": "a", "content_sha256": "a" * 64}
    second = {"memory_key": "clock", "memory_id": "b", "content_sha256": "b" * 64}
    cluster = {
        "members": [first, second],
        "cluster_hash": "0" * 64,
        "canonical_key": "summary",
        "canonical_value": "The delay is ten minutes.",
    }
    report = {
        "org": "example",
        "namespace": "operations",
        "created_at": NOW.isoformat(),
        "guide_revision": 1,
        "notes": [],
        "items": [],
    }
    selected = {
        "action": "merge",
        "agent": "bot",
        "selected": True,
        "memory_key": "summary",
        "reason": "Duplicate",
        "cluster": cluster,
        "retired_keys": ["clock"],
        "result": "applied",
    }
    monkeypatch.setattr(review, "_preview", AsyncMock(return_value=report))
    call = AsyncMock(
        side_effect=[
            {"found": True, "namespace": "operations", "kind": "memory", "active": True},
            _merge_head(first),
            {**_merge_head(second), **change},
            {"primer": {}},
        ]
    )
    result = await review.run(
        SimpleNamespace(namespace="operations", call=call),
        now=NOW,
        plan={**report, "items": [selected]},
        apply=apply,
    )
    (item,) = result["items"]
    assert item["result"] == "check" and "retired_keys" not in item
    assert f'"clock" {problem}' in item["detail"] and "--weekly" in item["detail"]
    assert "--merges-only AGENT" in item["detail"]
    assert all(c.args[0] != "memory.consolidate_apply" for c in call.await_args_list)


def test_merge_exclusions_match_the_server() -> None:
    from server.memory.domain.memory_types import JUDGED_ALONE_TYPES
    from server.memory.domain.record_kinds import RESERVED

    assert review.JUDGED_ALONE == JUDGED_ALONE_TYPES
    assert set(review.RESERVED_TAGS) == set(RESERVED)


async def test_an_ordinary_captured_decision_can_still_merge() -> None:
    source = {"memory_key": "chart", "memory_id": "a", "content_sha256": "a" * 64}
    item = {"agent": "bot", "cluster": {"members": [source]}}
    head = {**_merge_head(source), "memory_type": "decision", "tags": ["project:reports"]}
    await review._check_merge_members(
        SimpleNamespace(namespace="operations", call=AsyncMock(return_value=head)), item
    )


@pytest.mark.parametrize("apply", [False, True])
@pytest.mark.parametrize("changed", ["", "source_trace", "value", "key"])
async def test_a_saved_summary_over_an_original_needs_inspection(apply: bool, changed: str) -> None:
    source = {"memory_key": "chart", "memory_id": "a", "content_sha256": "a" * 64}
    other = {"memory_key": "clip", "memory_id": "b", "content_sha256": "b" * 64}
    text = "The latest chart includes the last ten minutes."
    cluster = {
        "canonical_key": "chart" if changed != "key" else "other",
        "canonical_value": text,
        "members": [other, source],
    }
    item = {"action": "merge", "agent": "bot", "cluster": cluster}
    summary = {
        **_merge_head(source),
        "value": text,
        "source_trace": "memory.consolidate",
        "content_sha256": "c" * 64,
    }
    if changed in {"value", "source_trace"}:
        summary[changed] = "another value"

    async def reply(op: str, payload: dict[str, Any]) -> dict[str, Any]:
        assert op == "memory.get"
        if payload["memory_key"] == "chart":
            return summary
        # The other original may already be retired.
        return _merge_head(other) if changed else {"found": False}

    agent = SimpleNamespace(namespace="operations", call=reply)
    with pytest.raises(ValueError) as error:
        if apply:
            await review._merge(agent, item)
        else:
            await review._check_merge_members(agent, item)
    detail = str(error.value)
    assert '"chart"' in detail
    if changed:
        assert "changed" in detail and "--weekly" in detail
        assert "--merges-only AGENT" in detail
    else:
        assert "summary" in detail and "Compare" in detail and "--weekly" not in detail


@pytest.mark.parametrize("value", [{"topic": "tide tables"}, [{"topic": "tide tables"}]])
@pytest.mark.parametrize("change", ["", "version", "memory_id", "content_sha256", "absent"])
async def test_merge_compares_the_stored_hash_at_the_current_version(
    value: Any, change: str
) -> None:
    member = {
        "memory_key": "chart",
        "memory_id": "aabbccdd-1234-4521-9ace-000000000000",
        "content_sha256": "a" * 64,
    }
    head = {
        **_merge_head(member),
        "version": 7,
        "value": value,
        "status": "duplicate",
        # Objects can lose a null field on read. The served and stored hashes can differ
        # in either direction, even with the same ID and version.
        "content_sha256": member["content_sha256"] if change else "b" * 64,
    }
    stored = {**member, "version": 7}
    if change == "version":
        stored["version"] = 8
    elif change in ("memory_id", "content_sha256"):
        stored[change] = "c" * 64
    sibling = {
        **member,
        "memory_key": "charts",
        "memory_id": "aabbccdd-1234-4521-9ace-000000000001",
        "version": 7,
    }
    rows = [sibling] if change == "absent" else [sibling, stored]
    call = AsyncMock(side_effect=[head, {"entries": rows}])
    item = {"action": "merge", "cluster": {"members": [member]}, "agent": "bot"}
    agent = SimpleNamespace(call=call)
    if change:
        with pytest.raises(ValueError, match='"chart" changed'):
            await review._check_merge_members(agent, item)
    else:
        await review._check_merge_members(agent, item)
    op, args = call.await_args_list[-1].args
    assert op == "memory.list" and args["include_duplicates"]
    assert args["prefix"] == "chart" and args["agent"] == "bot"
    assert args["marker"] == "loom:aabbccdd1234.aaaaaaaa"


@pytest.mark.parametrize("present", [False, True])
async def test_merge_checks_a_structured_value_without_scanning_every_key_with_that_prefix(
    present: bool,
) -> None:
    original = {
        "memory_key": "chart",
        "memory_id": "aabbccdd-1234-4521-9ace-000000000000",
        "content_sha256": "a" * 64,
    }
    head = {**_merge_head(original), "version": 7, "value": {"topic": "tides"}}
    other = {**original, "memory_id": "aabbccdd-1234-4521-9ace-000000000001", "version": 7}
    rows = [other]
    if present:
        rows.append({**original, "version": 7})
    page = {"entries": rows, "truncated": True, "rows_read": len(rows)}
    call = AsyncMock(side_effect=[head, page])
    agent = SimpleNamespace(call=call)
    item = {"agent": "bot", "cluster": {"members": [original]}}
    if present:
        await review._check_merge_members(agent, item)
    else:
        with pytest.raises(ValueError, match='Could not verify "chart"'):
            await review._check_merge_members(agent, item)
    assert call.await_count == 2
    assert call.await_args_list[1].args[1]["marker"] == "loom:aabbccdd1234.aaaaaaaa"


@pytest.mark.parametrize(
    ("status", "reason", "detail"),
    [
        ("skipped", "changed", "Merge skipped"),
        ("skipped", "checks_required", "regression checks"),
        ("skipped", "unsafe_merge", "safety checks"),
        ("skipped", "not_reached", "Retry only this group"),
        ("applied", "members_left_live", "Summary saved"),
        ("failed", "unknown", "Merge incomplete"),
    ],
)
async def test_a_merge_receipt_distinguishes_skipped_from_partly_applied(
    status: str, reason: str, detail: str
) -> None:
    members = [
        {"memory_key": key, "memory_id": key, "content_sha256": key * 64} for key in ("a", "b")
    ]
    saved = {"status": status, "reason": reason, "canonical_key": "summary", "retired_keys": ["a"]}
    call = AsyncMock(
        side_effect=[
            *[_merge_head(source) for source in members],
            {"clusters": [saved]},
            {"primer": {}},
        ]
    )
    item: dict[str, Any] = {"action": "merge", "cluster": {"members": members}, "agent": "bot"}
    await review._apply(SimpleNamespace(call=call), {"guide_revision": 1}, [item])
    assert item["result"] == "check" and detail in item["detail"]
    if reason == "not_reached":
        assert "--weekly" not in item["detail"]
    if reason == "members_left_live":
        assert item["memory_key"] == "summary" and item["retired_keys"] == ["a"]


@pytest.mark.parametrize(("matching", "marker"), [(True, True), (False, True), (True, False)])
async def test_an_entity_copy_after_a_completed_preference_expiry(
    matching: bool,
    marker: bool,
) -> None:
    listed = {
        "memory_key": "alerts/first",
        "memory_id": "m",
        "agent": "operator",
        "memory_type": "preference",
        "content_sha256": "value",
        "version": 12,
        "expires_at": None,
    }
    demoted = {
        **listed,
        "version": 11,
        "written_at": NOW.isoformat(),
        "content_sha256": "value" if matching else "older",
    }
    prior = {**demoted, "version": 10, "expires_at": (NOW - timedelta(minutes=1)).isoformat()}
    live = {
        **listed,
        "found": True,
        "user_id": "-",
        "session_id": "-",
        "status": "active",
        "expire_reason": "demoted on expiry: Team review - preference" if marker else "",
    }
    call = AsyncMock(side_effect=[{"rows": [demoted, prior]}, live])
    assert await review._skip_expiry(SimpleNamespace(call=call), listed) == (matching and marker)
    assert call.await_count == (2 if matching else 1)


@pytest.mark.parametrize("status", ["applied", "already_applied"])
async def test_a_complete_merge_keeps_the_keys_retired_by_that_call(status: str) -> None:
    original = {"memory_key": "map", "memory_id": "a", "content_sha256": "a" * 64}
    retired = ["map"] if status == "applied" else []
    saved = {"status": status, "reason": "", "canonical_key": "summary", "retired_keys": retired}
    call = AsyncMock(side_effect=[_merge_head(original), {"clusters": [saved]}])
    item: dict[str, Any] = {"action": "merge", "agent": "bot", "cluster": {"members": [original]}}
    await review._merge(SimpleNamespace(call=call), item)
    assert item["memory_key"] == "summary" and item["retired_keys"] == retired


@pytest.mark.parametrize("operation", ["memory.get", "memory.list"])
@pytest.mark.parametrize("apply", [False, True])
async def test_a_merge_read_failure_names_the_original_and_omits_the_error_body(
    operation: str,
    apply: bool,
) -> None:
    members = [
        {"memory_key": k, "memory_id": k, "content_sha256": "a" * 64} for k in ("map", "tide")
    ]
    cluster = {"canonical_key": "summary", "members": members}
    item = {"action": "merge", "agent": "bot", "cluster": cluster}
    replies: list[Any] = [_merge_head(members[0])]
    if operation == "memory.list":
        replies.append({**_merge_head(members[1]), "value": {"title": "Tides"}})
    replies.append(httpx.ReadTimeout("private response"))
    agent = SimpleNamespace(call=AsyncMock(side_effect=replies))
    with pytest.raises(ValueError, match='Could not verify "tide"') as error:
        if apply:
            await review._merge(agent, item)
        else:
            await review._check_merge_members(agent, item)
    assert "Retry" in str(error.value) and "private response" not in str(error.value)
    assert agent.call.await_args_list[-1].args[0] == operation


async def test_bad_answer_does_not_lose_earlier_receipt(monkeypatch: pytest.MonkeyPatch) -> None:
    agent = SimpleNamespace(call=AsyncMock(return_value={}))
    report = {"guide_revision": 1, "notes": []}
    monkeypatch.setattr(review, "_change", AsyncMock(side_effect=[1, KeyError("status")]))
    choices = [{"action": "reject", "saved_version": "123"}, {"action": "merge"}]
    await review._apply(agent, report, choices)
    assert [r["result"] for r in report["items"]] == ["applied", "check"]
    assert choices[0]["saved_version"] == "123"


async def test_shared_u_prefix_uses_the_registry() -> None:
    agent = SimpleNamespace(namespace="u-team", call=AsyncMock(return_value={"found": False}))
    with pytest.raises(ValueError, match="active shared"):
        await review.run(agent, now=NOW)
    agent.call.assert_awaited_once_with("namespace.get")


async def test_version_can_precede_the_creation_stamp_across_a_second() -> None:
    row = {
        "agent": "a",
        "memory_key": "retry",
        "memory_id": "id",
        "created_at": NOW.isoformat(),
        "version": 34,
    }
    first = {
        "memory_id": "id",
        "version": 34,
        "written_at": (NOW - timedelta(milliseconds=1)).isoformat(),
    }
    agent = SimpleNamespace(call=AsyncMock(return_value={"rows": [first]}))
    assert await review._history(agent, row) == [first]
    first["written_at"] = (NOW + timedelta(seconds=1)).isoformat()
    assert await review._history(agent, row) == []


@pytest.mark.parametrize("count", [400, 401])
async def test_run_total_is_absent_on_full_later_pages(count: int) -> None:
    rows = [
        {"run_id": str(i), "started_at": NOW.isoformat(), "session_id": str(i)}
        for i in range(count)
    ]
    call = AsyncMock(
        side_effect=[
            {
                "runs": rows[offset : offset + 200],
                "total": count if offset == 0 or offset + 200 > count else None,
                "coverage": {"complete": True},
            }
            for offset in range(0, count, 200)
        ]
    )
    assert await review._usage(SimpleNamespace(call=call), "key", NOW) == (count, count)
    assert call.await_count == (count + 199) // 200


@pytest.mark.parametrize("state", ["match", "changed", "old", "wrong key", "wrong id"])
async def test_a_structured_proposal_matches_the_full_revision(state: str) -> None:
    listed: dict[str, Any] = {
        "memory_id": "a",
        "memory_key": "pricing",
        "version_text": "8",
        "sensitivity": "",
        "memory_type": "preference",
        "content_sha256": "b" * 64,
        "graded_passes": 0,
        "graded_fails": 0,
    }
    full = {
        **listed,
        "found": True,
        "version": 8,
        "content_sha256": "a" * 64,
        "namespace": "pricing",
        "agent": "ops",
        "user_id": "-",
        "session_id": "-",
    }
    if state == "changed":
        full.update(version=9, content_sha256=listed["content_sha256"])
    if state == "old":
        del listed["version_text"]
    if state == "wrong key":
        full["memory_key"] = "changed"
    if state == "wrong id":
        full["memory_id"] = "changed"
    agent = SimpleNamespace(
        namespace="pricing", call=AsyncMock(side_effect=[{"proposals": [listed]}, full])
    )
    notes: list[str] = []
    items = await review._proposals(agent, NOW, notes)
    if state == "match":
        assert not notes
        (item,) = items
        assert (item["action"], item["version"], item["content_sha256"]) == (
            "reject",
            "8",
            "a" * 64,
        )
    else:
        assert not items and notes
        if state == "old":
            assert "version" in notes[0] and agent.call.await_count == 1


async def test_all_proposals_get_their_guide_opinion() -> None:
    items = [{"memory_id": str(i), "action": "accept"} for i in range(101)]

    def answer(op: str, body: dict[str, Any]) -> dict[str, Any]:
        assert op == "curator.status" and body["sections"] == ["opinions"]
        assert len(body["memory_ids"]) <= 100
        return {
            "opinions": {
                "items": [
                    {"memory_id": mid, "verdict": {"code": "does_not_fit"}}
                    for mid in body["memory_ids"]
                    if mid in ("20", "100")
                ]
            }
        }

    call = AsyncMock(side_effect=answer)
    await review._opinions(SimpleNamespace(call=call), items, [])
    assert [i for i, row in enumerate(items) if row["action"] == "trial"] == [20, 100]
    assert call.await_count == 2


@pytest.mark.parametrize(
    "tag", ["repo:billing", "repo:012345678", "repo:0123456789a", "repo:012345678A"]
)
def test_conversion_needs_a_checkout_tag(tag: str) -> None:
    with pytest.raises(ValueError, match="checkout tag"):
        review._validate_dest({"repo": tag})
