"""`loom knowledge source sync-now --qualify|--retry` and the contract and health lines of
`loom knowledge source list`, against a fake server that answers each op in turn."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from server.cli import _client, knowledge_source
from server.cli import knowledge_source_sync as sync
from server.cli._client import NOT_APPLIED_LINE
from server.cli.knowledge_source import UNSERVED_LINE
from server.knowledge.api.models_catalog import ContractView, KnowledgeSourceRate
from server.knowledge.api.models_sources import FailedCountsOut, KnowledgeSourceSync
from tests.unit.cli_notes import NOTED, NOTES, REQUEUED, server_answers
from tests.unit.clock_fake import ManualClock
from tests.unit.knowledge_source_cli import run_source
from tests.unit.login_session import empty_home

Reply = tuple[int, dict[str, Any]]
INSPECT, SYNC, LIST = (f"knowledge.source.{op}" for op in ("inspect", "sync_now", "list"))
SYNC_NOW = ["sync-now", "--namespace", "docs", "--org", "acme", "--name", "decks"]
QUALIFY = [*SYNC_NOW, "--qualify"]
ASSIGNED, REVISION = "a" * 64, "b" * 64
# The answer to a plain or `--retry` request for a source the server syncs, and to a
# qualification request, which only an assigned source takes and which keeps its copies.
REQUESTED = {"name": "decks", "enabled": True, "starts_after": ""}
RECORDED = {**REQUESTED, "copies": "kept"}
# What the command prints of a recorded qualification request, before the report.
RECORDED_LINES = [
    "source: decks",
    "sync enabled on the server: yes",
    "starts: at the sync worker's next pass (an assigned source: at its worker subject's "
    "next claim)",
    "Stored copies are kept.",
]
INSPECT_COMMAND = (
    "loom knowledge source inspect --namespace docs --name decks --server-url http://x --org acme"
)
WAITING = (
    "waiting up to 10 min for the qualification report, checking every 10 s; Ctrl-C stops "
    "waiting and keeps the request"
)


def _word(*, proven: bool = False, at: str | None = None, reason: str = "") -> dict[str, Any]:
    return {"declared": True, "proven": proven, "proven_at": at, "reason": reason}


def _report(ran_at: str, *, requalify: bool = False) -> dict[str, Any]:
    return {"stage": "live", "api_version": "2024-06", "ran_at": ran_at, "requalify": requalify}


def _contract(ran_at: str | None = None, **over: Any) -> dict[str, Any]:
    """A worker source's contract as `knowledge.source.inspect` serves it to a namespace
    admin."""
    contract = {
        "version": 2,
        "engine": "worker",
        "spec_digest": ASSIGNED,
        "words": {"listing": _word(proven=True, at="2026-11-30T08:00:00Z")},
        "lag_bounds": {
            "content_s": 3600,
            "permissions_s": 3600,
            "discoverability_s": 3600,
            "deletion_s": 86400,
        },
        "terms": {"storage": "allowed"},
        "credential_mode": "service",
        "data_sets": [],
        "qualification": _report(ran_at) if ran_at else None,
    }
    return contract | over


def _inspected(contract: dict[str, Any] | None) -> Reply:
    return 200, {"name": "decks", "kind": "gdrive", "contract": contract}


def _serve(monkeypatch: pytest.MonkeyPatch, ops: dict[str, list[Reply]]) -> list[tuple[str, dict]]:
    """A server that answers each op with its replies in turn, the last one again once
    they run out; each call it was sent, in order."""
    left = {op: list(replies) for op, replies in ops.items()}

    def answer(op: str, _sent: dict[str, Any]) -> Reply:
        replies = left[op]
        return replies.pop(0) if len(replies) > 1 else replies[0]

    return server_answers(monkeypatch, answer)


def _clock(monkeypatch: pytest.MonkeyPatch, *, interrupt_at: int = 0) -> ManualClock:
    """The wait's clock; with `interrupt_at`, its sleep number `interrupt_at` is a Ctrl-C."""
    clock = ManualClock()
    sleep: Callable[[float], None] = clock.sleep
    if interrupt_at:

        def sleep(seconds: float) -> None:
            if len(clock.sleeps) + 1 == interrupt_at:
                raise KeyboardInterrupt
            clock.sleep(seconds)

    monkeypatch.setattr(sync.time, "monotonic", clock.monotonic)
    monkeypatch.setattr(sync.time, "sleep", sleep)
    return clock


def _ops(seen: list[tuple[str, dict]]) -> list[str]:
    return [op.removeprefix("knowledge.source.") for op, _ in seen]


def _exit(argv: list[str]) -> int | str | None:
    """The exit status of a run, whether the command returned it or the parser exited."""
    try:
        return run_source(argv)
    except SystemExit as exited:
        return exited.code


# --- --qualify ---


def test_qualify_prints_each_claimed_word_with_its_date_or_reason(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The words print in the contract's order, whatever order the answer holds, and an
    undeclared word prints nothing. A run that lost a word an earlier run proved asks for
    another."""
    _clock(monkeypatch)
    words = {
        "list_changes": _word(reason="failed:cursor_gap"),
        "removal_evidence": _word(proven=True, at="2026-12-01T09:30:00Z"),
        "listing": _word(proven=True, at="2026-12-01T09:30:00Z", reason="partial"),
        "search": {"declared": False, "proven": False, "proven_at": None, "reason": ""},
        "live_ops": _word(reason="live_pending"),
        "facets": _word(),
    }
    seen = _serve(
        monkeypatch,
        {
            INSPECT: [
                _inspected(_contract("2026-11-01T00:00:00Z")),
                _inspected(
                    _contract(
                        "2026-12-01T09:30:00Z",
                        words=words,
                        qualification=_report("2026-12-01T09:30:00Z", requalify=True),
                    )
                ),
            ],
            SYNC: [(200, RECORDED)],
        },
    )
    assert run_source(QUALIFY) == 0
    assert _ops(seen) == ["inspect", "sync_now", "inspect"]
    assert seen[1][1] == {"org": "acme", "namespace": "docs", "name": "decks", "qualify": True}
    assert capsys.readouterr().out.splitlines() == [
        *RECORDED_LINES,
        "qualification: live at 2026-12-01 09:30 UTC (API version 2024-06)",
        "requalify: a run lost a word an earlier run proved; qualify again",
        "listing: proven 2026-12-01 (partial)",
        "removal_evidence: proven 2026-12-01",
        "list_changes: failed: cursor_gap",
        "live_ops: not proven: live_pending",
        "facets: declared, not proven yet",
    ]


def test_qualify_wait_zero_records_and_returns(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    clock = _clock(monkeypatch)
    seen = _serve(monkeypatch, {INSPECT: [_inspected(_contract())], SYNC: [(200, RECORDED)]})
    assert run_source([*QUALIFY, "--wait", "0"]) == 0
    assert _ops(seen) == ["inspect", "sync_now"] and clock.sleeps == []
    out = capsys.readouterr().out.splitlines()
    assert out[-1] == f"Qualification requested; {INSPECT_COMMAND} shows the report when it lands."


def test_qualify_times_out_with_exit_1(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    clock = _clock(monkeypatch)
    same = _inspected(_contract("2026-11-01T00:00:00Z"))
    seen = _serve(monkeypatch, {INSPECT: [same], SYNC: [(200, RECORDED)]})
    assert run_source(QUALIFY) == 1
    polls = sync.QUALIFY_WAIT_DEFAULT_S // sync.QUALIFY_POLL_S
    assert _ops(seen) == ["inspect", "sync_now"] + ["inspect"] * polls
    assert clock.sleeps == [sync.QUALIFY_POLL_S] * polls
    captured = capsys.readouterr()
    assert captured.err.splitlines() == [
        WAITING,
        "qualification did not finish within 10 min; the request stays recorded; "
        f"{INSPECT_COMMAND} shows the report when it lands",
    ]
    assert "waiting" not in captured.out


def test_qualify_reads_within_the_time_left(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Each read of the wait is given the time left to its end, from 5 s, at the read
    that ends it, up to 90 s, and the last one comes at the end of the wait."""
    clock = _clock(monkeypatch)
    same = _inspected(_contract("2026-11-01T00:00:00Z"))
    seen = _serve(monkeypatch, {INSPECT: [same], SYNC: [(200, RECORDED)]})
    timeouts: list[float] = []
    answer = _client._send_once

    def send(req: Any, timeout: float) -> Reply:
        timeouts.append(timeout)
        return answer(req, timeout)

    monkeypatch.setattr(_client, "_send_once", send)
    assert run_source([*QUALIFY, "--wait", "105"]) == 1
    assert _ops(seen) == ["inspect", "sync_now"] + ["inspect"] * 11
    assert clock.sleeps == [10] * 10 + [5]
    assert timeouts[2:] == [90, 85, 75, 65, 55, 45, 35, 25, 15, 5, 5]
    assert "did not finish within 1 min 45 s" in capsys.readouterr().err


def test_a_qualify_read_waits_at_most_as_long_as_any_other_op_call() -> None:
    """`QUALIFY_READ_MAX_S` says it is `post_op`'s own timeout. Fails when one of the two
    changes alone, which would leave the constant's reason untrue."""
    import inspect

    assert (
        sync.QUALIFY_READ_MAX_S == inspect.signature(_client.post_op).parameters["timeout"].default
    )


def test_qualify_ctrl_c_stops_waiting_with_exit_1(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _clock(monkeypatch, interrupt_at=2)
    seen = _serve(
        monkeypatch,
        {INSPECT: [_inspected(_contract("2026-11-01T00:00:00Z"))], SYNC: [(200, RECORDED)]},
    )
    assert run_source(QUALIFY) == 1
    assert _ops(seen) == ["inspect", "sync_now", "inspect"]
    assert capsys.readouterr().err.splitlines()[-1] == (
        f"stopped waiting; the request stays recorded; {INSPECT_COMMAND} shows the report "
        "when it lands"
    )


def test_qualify_keeps_waiting_through_reads_that_may_pass(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A read with no answer, a 429 or a 5xx, as while the server restarts, prints its line
    once and the wait goes on to the report."""
    _clock(monkeypatch)
    unavailable = (503, {"detail": {"code": "UNAVAILABLE", "message": "restarting"}})
    unanswered = (0, {"detail": "URLError: connection refused"})
    shed = (429, {"detail": {"code": "RATE_LIMITED", "message": "busy"}})
    done = _inspected(_contract("2026-12-01T09:30:00Z"))
    replies = [_inspected(_contract()), unavailable, unanswered, shed, unavailable, done]
    seen = _serve(monkeypatch, {INSPECT: replies, SYNC: [(200, RECORDED)]})
    assert run_source(QUALIFY) == 0
    assert _ops(seen) == ["inspect", "sync_now"] + ["inspect"] * 5
    captured = capsys.readouterr()
    assert captured.err.splitlines() == [
        WAITING,
        "knowledge.source.inspect → HTTP 503 UNAVAILABLE: restarting",
        sync.READ_AGAIN,
    ]
    assert captured.out.splitlines()[-1] == "listing: proven 2026-11-30"


@pytest.mark.parametrize("as_json", [False, True])
def test_qualify_a_refused_read_stops_waiting_and_keeps_the_request(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], as_json: bool
) -> None:
    """A read the server refuses for good mid-wait, such as a source removed meanwhile,
    ends the wait as Ctrl-C does: its line, then the command that shows the report
    later."""
    _clock(monkeypatch)
    held = _inspected(_contract("2026-11-01T00:00:00Z"))
    missing = {"detail": {"code": "NOT_FOUND", "message": "no source decks"}}
    seen = _serve(monkeypatch, {INSPECT: [held, held, (404, missing)], SYNC: [(200, RECORDED)]})
    assert run_source([*QUALIFY, "--json"] if as_json else QUALIFY) == 1
    assert _ops(seen) == ["inspect", "sync_now", "inspect", "inspect"]
    captured = capsys.readouterr()
    assert captured.err.splitlines()[-2:] == [
        "knowledge.source.inspect → HTTP 404 NOT_FOUND: no source decks",
        f"stopped waiting; the request stays recorded; {INSPECT_COMMAND} shows the report "
        "when it lands",
    ]
    if as_json:
        assert json.loads(captured.out) == {
            "knowledge.source.sync_now": RECORDED,
            "knowledge.source.inspect": held[1],
        }


@pytest.mark.parametrize("token", ["", "refused"])
def test_qualify_a_401_mid_wait_says_to_sign_in_only_without_a_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], token: str
) -> None:
    """Fails when the wait's refused read leaves a person who has no token with the refusal
    alone, or tells one whose token is refused to sign in."""
    empty_home(monkeypatch, tmp_path)
    _clock(monkeypatch)
    held = _inspected(_contract("2026-11-01T00:00:00Z"))
    refusal = {"detail": {"code": "AUTH_REQUIRED", "message": "a token is required"}}
    _serve(monkeypatch, {INSPECT: [held, held, (401, refusal)], SYNC: [(200, RECORDED)]})
    monkeypatch.setattr(knowledge_source, "_principal", lambda _args: (token, "acme"))
    assert run_source(QUALIFY) == 1
    told = capsys.readouterr().err.splitlines()
    assert "knowledge.source.inspect → HTTP 401 AUTH_REQUIRED: a token is required" in told
    assert any(line.startswith("not signed in") for line in told) is not bool(token)


def test_qualify_prints_the_notes_of_the_report_it_words(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The inspect answer whose report the command printed in words, or a native kind's,
    has its notes printed after it."""
    _clock(monkeypatch)
    done = _inspected(_contract("2026-12-01T09:30:00Z"))
    _serve(
        monkeypatch,
        {INSPECT: [_inspected(_contract()), (200, {**done[1], **NOTED})], SYNC: [(200, RECORDED)]},
    )
    assert run_source(QUALIFY) == 0
    assert capsys.readouterr().err.endswith(NOTES)
    native = (200, {**_inspected(_contract(engine="native"))[1], **NOTED})
    _serve(monkeypatch, {INSPECT: [native]})
    assert run_source(QUALIFY) == 0
    assert capsys.readouterr().err == NOTES


@pytest.mark.parametrize(
    ("seconds", "words"),
    [
        (0, "0 s"),
        (45, "45 s"),
        (90, "1 min 30 s"),
        (720, "12 min"),
        (10800, "3 h"),
        (11100, "3 h 5 min"),
        (86400, "1 day"),
        (187200, "2 days 4 h"),
        (172830, "2 days"),
    ],
)
def test_age_words(seconds: int, words: str) -> None:
    """Two units at most, the second one below the first: 2 days 30 s reads `2 days`."""
    assert sync.age_words(seconds) == words


def test_qualify_not_applied_exits_1_without_waiting(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A server a release behind records a plain sync and names `qualify` as ignored."""
    clock = _clock(monkeypatch)
    seen = _serve(
        monkeypatch,
        {
            INSPECT: [(200, {"name": "decks", "kind": "gdrive"})],
            SYNC: [(200, {**RECORDED, "ignored_args": ["qualify"]})],
        },
    )
    assert run_source(QUALIFY) == 1
    assert _ops(seen) == ["inspect", "sync_now"] and clock.sleeps == []
    captured = capsys.readouterr()
    assert captured.out.splitlines()[0] == "source: decks"
    assert captured.err.splitlines() == [
        NOT_APPLIED_LINE.format(fields="qualify", then="try again after the upgrade")
    ]


def test_qualify_json_prints_both_answers_under_their_op_names(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _clock(monkeypatch)
    done = _inspected(_contract("2026-12-01T09:30:00Z"))
    _serve(monkeypatch, {INSPECT: [_inspected(_contract()), done], SYNC: [(200, RECORDED)]})
    assert run_source([*QUALIFY, "--json"]) == 0
    captured = capsys.readouterr()
    assert json.loads(captured.out) == {
        "knowledge.source.sync_now": RECORDED,
        "knowledge.source.inspect": done[1],
    }
    assert captured.err.splitlines() == [WAITING]


def test_qualify_native_kind_sends_nothing(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    native = _contract(engine="native", spec_digest="")
    native["words"] = {"listing": _word(proven=True), "revisions": _word(reason="no_release_proof")}
    seen = _serve(monkeypatch, {INSPECT: [_inspected(native)]})
    assert run_source(QUALIFY) == 0
    assert _ops(seen) == ["inspect"]
    assert capsys.readouterr().out.splitlines() == [
        "listing: proven",
        "revisions: not proven: no_release_proof",
        sync.NATIVE_PROVEN,
    ]


@pytest.mark.parametrize("as_json", [False, True])
def test_qualify_source_without_contract_exits_1(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], as_json: bool
) -> None:
    """A contract the server could not read ends the run before anything is asked, with
    the notes that say why, or with `--json` the answer that holds them."""
    unread = (200, {**_inspected(None)[1], **NOTED})
    seen = _serve(monkeypatch, {INSPECT: [unread]})
    assert run_source([*QUALIFY, "--json"] if as_json else QUALIFY) == 1
    assert _ops(seen) == ["inspect"]
    captured = capsys.readouterr()
    line = (
        "knowledge.source.inspect answered no contract for decks: its card could not be "
        "read; nothing was requested\n"
    )
    if as_json:
        assert json.loads(captured.out) == {"knowledge.source.inspect": unread[1]}
        assert captured.err == line
    else:
        assert captured.out == "" and captured.err == line + NOTES


@pytest.mark.parametrize("as_json", [False, True])
def test_qualify_refused_exits_1(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], as_json: bool
) -> None:
    """A refused request prints the server's line; with `--json`, the inspect answer the
    run did receive."""
    refusal = {"detail": {"code": "AUTH_INSUFFICIENT", "message": "namespace admins only"}}
    inspected = _inspected(_contract())
    seen = _serve(monkeypatch, {INSPECT: [inspected], SYNC: [(403, refusal)]})
    assert run_source([*QUALIFY, "--json"] if as_json else QUALIFY) == 1
    assert _ops(seen) == ["inspect", "sync_now"]
    captured = capsys.readouterr()
    assert captured.err.splitlines() == [
        "knowledge.source.sync_now → HTTP 403 AUTH_INSUFFICIENT: namespace admins only"
    ]
    assert (json.loads(captured.out) if as_json else captured.out) == (
        {"knowledge.source.inspect": inspected[1]} if as_json else ""
    )


def test_qualify_on_an_unassigned_source_prints_the_refusal(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A source no worker subject syncs takes no qualification: the refusal is printed as
    served and nothing waits."""
    clock = _clock(monkeypatch)
    refusal = {
        "detail": {
            "code": "BAD_CONFIG",
            "message": "only a source assigned to a worker subject qualifies",
            "reason": "qualify_not_applicable",
        }
    }
    seen = _serve(monkeypatch, {INSPECT: [_inspected(_contract())], SYNC: [(422, refusal)]})
    assert run_source(QUALIFY) == 1
    assert _ops(seen) == ["inspect", "sync_now"] and clock.sleeps == []
    assert capsys.readouterr().err.splitlines() == [
        "knowledge.source.sync_now → HTTP 422 BAD_CONFIG: only a source assigned to a worker "
        "subject qualifies"
    ]


def test_qualify_prints_the_link_pattern_check(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _clock(monkeypatch)
    failed = {
        "pattern": "https://tracker.example.com/issue/{id}",
        "proven": False,
        "proven_at": None,
        "reason": "link_pattern:no_match (fixture issue-7.json)",
    }
    _serve(
        monkeypatch,
        {
            INSPECT: [
                _inspected(_contract()),
                _inspected(_contract("2026-12-01T09:30:00Z", link_pattern=failed)),
                _inspected(_contract()),
                _inspected(_contract("2026-12-01T09:30:00Z")),
            ],
            SYNC: [(200, RECORDED)],
        },
    )
    assert run_source(QUALIFY) == 0
    assert capsys.readouterr().out.splitlines()[-1] == (
        "link_pattern https://tracker.example.com/issue/{id}: failed: link_pattern:no_match "
        "(fixture issue-7.json)"
    )
    # A contract that declares no link pattern prints no such line.
    assert run_source(QUALIFY) == 0
    assert "link_pattern" not in capsys.readouterr().out


def _revision(ran_at: str | None, **over: Any) -> dict[str, Any]:
    revision = {
        "spec_digest": REVISION,
        "requested_at": "2026-12-01T09:00:00Z",
        "words": {"listing": _word(proven=True, at="2026-12-01T09:30:00Z")} if ran_at else {},
        "link_pattern": {
            "pattern": "https://wiki.example.com/p/{id}",
            "proven": bool(ran_at),
            "proven_at": ran_at,
            "reason": "",
        },
        "qualification": _report(ran_at) if ran_at else None,
        "approvable": bool(ran_at),
        "refusal": "" if ran_at else "revision_unqualified",
    }
    return revision | over


def test_qualify_a_revision_prints_its_words_and_whether_it_can_be_approved(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _clock(monkeypatch)
    pending = _inspected(_contract(revision=_revision(None)))
    done = _revision("2026-12-01T09:30:00Z")
    seen = _serve(
        monkeypatch,
        {INSPECT: [pending, _inspected(_contract(revision=done))], SYNC: [(200, RECORDED)]},
    )
    assert run_source([*QUALIFY, "--profile-digest", REVISION]) == 0
    assert seen[1][1] | {"qualify": True, "profile_digest": REVISION} == seen[1][1]
    assert capsys.readouterr().out.splitlines() == [
        *RECORDED_LINES,
        f"revision {REVISION}: requested 2026-12-01 09:00 UTC",
        "qualification: live at 2026-12-01 09:30 UTC (API version 2024-06)",
        "listing: proven 2026-12-01",
        "link_pattern https://wiki.example.com/p/{id}: proven 2026-12-01",
        "approvable: yes; approve it with `loom knowledge source assign --namespace docs "
        f"--name decks --profile-digest {REVISION} --server-url http://x --org acme` and the "
        "rest of the source's assignment, sent by the account that assigned the source "
        "(--dry-run previews it)",
    ]
    # A finished report that fails its link pattern is a result too: exit 0.
    failed = _revision(
        "2026-12-02T09:30:00Z",
        link_pattern={
            "pattern": "https://wiki.example.com/p/{id}",
            "proven": False,
            "proven_at": None,
            "reason": "link_pattern:no_match (fixture page-2.json)",
        },
        approvable=False,
        refusal="link_pattern_failed",
    )
    _serve(
        monkeypatch,
        {INSPECT: [pending, _inspected(_contract(revision=failed))], SYNC: [(200, RECORDED)]},
    )
    assert run_source([*QUALIFY, "--profile-digest", REVISION]) == 0
    assert capsys.readouterr().out.splitlines()[-2:] == [
        "link_pattern https://wiki.example.com/p/{id}: failed: link_pattern:no_match "
        "(fixture page-2.json)",
        "approvable: no (link_pattern_failed)",
    ]


def test_qualify_a_revision_waits_for_that_digest(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Another revision's report, which a later request replaced, ends no wait."""
    _clock(monkeypatch)
    other = _revision("2026-12-01T09:30:00Z", spec_digest="c" * 64)
    seen = _serve(
        monkeypatch,
        {
            INSPECT: [
                _inspected(_contract()),
                _inspected(_contract(revision=other)),
                _inspected(_contract(revision=_revision("2026-12-01T09:40:00Z"))),
            ],
            SYNC: [(200, RECORDED)],
        },
    )
    assert run_source([*QUALIFY, "--profile-digest", REVISION]) == 0
    assert _ops(seen) == ["inspect", "sync_now", "inspect", "inspect"]
    assert f"revision {REVISION}: requested 2026-12-01 09:00 UTC" in capsys.readouterr().out


def test_qualify_with_the_assigned_digest_is_a_plain_qualification(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _clock(monkeypatch)
    seen = _serve(
        monkeypatch,
        {
            INSPECT: [
                _inspected(_contract("2026-11-01T00:00:00Z")),
                _inspected(_contract("2026-12-01T09:30:00Z")),
            ],
            SYNC: [(200, RECORDED)],
        },
    )
    assert run_source([*QUALIFY, "--profile-digest", ASSIGNED]) == 0
    assert seen[1][1]["profile_digest"] == ASSIGNED
    assert capsys.readouterr().out.splitlines() == [
        *RECORDED_LINES,
        "qualification: live at 2026-12-01 09:30 UTC (API version 2024-06)",
        "listing: proven 2026-11-30",
    ]


def test_profile_digest_not_applied_exits_1_without_waiting(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A server that qualifies the assigned spec but serves no revision stored a
    qualification of the assigned spec, which the command prints, and waits for nothing."""
    clock = _clock(monkeypatch)
    seen = _serve(
        monkeypatch,
        {
            INSPECT: [_inspected(_contract())],
            SYNC: [(200, {**RECORDED, "ignored_args": ["profile_digest"]})],
        },
    )
    assert run_source([*QUALIFY, "--profile-digest", REVISION]) == 1
    assert _ops(seen) == ["inspect", "sync_now"] and clock.sleeps == []
    assert capsys.readouterr().err.splitlines() == [
        NOT_APPLIED_LINE.format(fields="profile_digest", then="try again after the upgrade")
    ]


@pytest.mark.parametrize(
    "argv",
    [
        [*SYNC_NOW, "--profile-digest", REVISION],
        [*QUALIFY, "--profile-digest", "ABC"],
        [*QUALIFY, "--profile-digest", REVISION.upper()],
    ],
)
def test_profile_digest_without_qualify_or_malformed_exits_2(
    monkeypatch: pytest.MonkeyPatch, argv: list[str]
) -> None:
    seen = _serve(monkeypatch, {INSPECT: [_inspected(_contract())]})
    assert _exit(argv) == 2 and seen == []


ASSIGN = ["assign", "--namespace", "docs", "--org", "acme", "--name", "wiki"]
ASSIGN += ["--worker-subject", "sa:w", "--reader", "pages", "--ref", "wiki-1"]
ASSIGN += ["--generation", "3", "--profile-digest", REVISION, "--selection", "selected"]
ASSIGN += ["--item", "page-1"]


@pytest.mark.parametrize(
    ("reason", "message"),
    [
        ("revision_unqualified", "profile bbbbbbbbbbbb has no live qualification report"),
        (
            "link_pattern_failed",
            "the spec's link_pattern failed its fixture check (no_match, fixture page-2.json)",
        ),
        ("rung_unproven", "rolling needs list_changes, which the revision does not prove"),
    ],
)
@pytest.mark.parametrize("dry_run", [False, True])
def test_assign_prints_each_revision_refusal_as_served(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    reason: str,
    message: str,
    dry_run: bool,
) -> None:
    """Approving a revision that has not qualified is refused, through the preview too."""
    refusal = {"detail": {"code": "BAD_CONFIG", "message": message, "reason": reason}}
    op = "worker_assign_preview" if dry_run else "worker_assign"
    seen = _serve(monkeypatch, {f"knowledge.source.{op}": [(422, refusal)]})
    assert run_source([*ASSIGN, "--dry-run"] if dry_run else ASSIGN) == 1
    assert _ops(seen) == [op]
    assert capsys.readouterr().err.splitlines() == [
        f"knowledge.source.{op} → HTTP 422 BAD_CONFIG: {message}"
    ]


# --- --retry ---


def test_retry_sends_the_classes_and_prints_requeued(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    seen = _serve(monkeypatch, {SYNC: [(200, {**REQUESTED, **REQUEUED})]})
    assert run_source([*SYNC_NOW, "--retry", "dependency"]) == 0
    assert seen == [
        (
            "knowledge.source.sync_now",
            {
                "org": "acme",
                "namespace": "docs",
                "name": "decks",
                "full": False,
                "retry": ["dependency"],
            },
        )
    ]
    assert capsys.readouterr().out.splitlines()[-1] == "requeued: 12 dependency"
    assert run_source([*SYNC_NOW, "--retry", "dependency,item"]) == 0
    assert seen[-1][1]["retry"] == ["dependency", "item"]
    assert capsys.readouterr().out.splitlines()[-1] == "requeued: 0 item, 12 dependency"
    # A mirrored source's answer counts nothing.
    _serve(monkeypatch, {SYNC: [(200, {**REQUESTED, "requeued": None})]})
    assert run_source([*SYNC_NOW, "--retry", "item"]) == 0
    assert capsys.readouterr().out.splitlines()[-1] == "requeued: not counted for this source"


@pytest.mark.parametrize(
    ("flags", "line"),
    [
        (["--retry", "item", "--full"], "--retry already lists every item again; drop --full"),
        (["--qualify", "--full"], "--qualify runs alone; drop --full"),
        (["--wait", "60"], "--wait applies only with --qualify"),
        (["--retry", "item", "--wait", "60"], "--wait applies only with --qualify"),
    ],
)
def test_a_flag_the_request_does_not_take_exits_2(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    flags: list[str],
    line: str,
) -> None:
    seen = _serve(monkeypatch, {SYNC: [(200, RECORDED)]})
    assert run_source([*SYNC_NOW, *flags]) == 2
    assert seen == [] and capsys.readouterr().err.splitlines() == [line]


@pytest.mark.parametrize(
    "flags",
    [
        ["--retry", "item,all"],
        ["--retry", "item,item"],
        ["--retry", ""],
        ["--qualify", "--wait", "3601"],
        ["--qualify", "--wait", "soon"],
        ["--qualify", "--retry", "item"],
        ["--qualify", "--accept-absent"],
        ["--retry", "item", "--accept-absent"],
    ],
)
def test_a_flag_the_parser_refuses_exits_2(
    monkeypatch: pytest.MonkeyPatch, flags: list[str]
) -> None:
    seen = _serve(monkeypatch, {SYNC: [(200, RECORDED)]})
    assert _exit([*SYNC_NOW, *flags]) == 2 and seen == []


def test_retry_not_applied_exits_1(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A server a release behind records a plain sync request; the line is printed once."""
    _serve(monkeypatch, {SYNC: [(200, {**REQUESTED, "ignored_args": ["retry"]})]})
    assert run_source([*SYNC_NOW, "--retry", "dependency"]) == 1
    captured = capsys.readouterr()
    assert "requeued" not in captured.out
    assert captured.err.splitlines() == [
        NOT_APPLIED_LINE.format(fields="retry", then="try again after the upgrade")
    ]


def test_sync_now_json_prints_the_answer(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _serve(monkeypatch, {SYNC: [(200, {**REQUESTED, **REQUEUED})]})
    assert run_source([*SYNC_NOW, "--retry", "dependency", "--json"]) == 0
    captured = capsys.readouterr()
    assert json.loads(captured.out) == {**REQUESTED, **REQUEUED} and captured.err == ""
    # Not applied: the answer whole, then the line, and 1.
    _serve(monkeypatch, {SYNC: [(200, {**REQUESTED, "ignored_args": ["retry"]})]})
    assert run_source([*SYNC_NOW, "--retry", "dependency", "--json"]) == 1
    captured = capsys.readouterr()
    assert json.loads(captured.out)["ignored_args"] == ["retry"]
    assert captured.err.startswith("not applied by this server: retry;")


# --- `list` ---


def _entry(name: str, **over: Any) -> dict[str, Any]:
    return {"name": name, "kind": "gdrive", "sync": {"last_synced_at": ""}} | over


def _health(**counts: int) -> dict[str, Any]:
    """A `knowledge.source.list` entry's sync state as the server serves it, with its
    health, its success age and bound and its failed items."""
    return KnowledgeSourceSync(
        last_synced_at="2026-12-13T15:05:00Z",
        health="behind",
        last_success_age_s=11100,
        lag_bound_s=7200,
        failed_counts=FailedCountsOut(**counts),
    ).model_dump(mode="json")


def test_list_prints_contract_and_health_lines_only_when_served(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The entries are the served models' dumps, so a field renamed on the server fails
    here rather than turning a line off."""
    words = {
        "listing": _word(proven=True, at="2026-12-01T09:30:00Z"),
        "list_changes": _word(proven=True, at="2026-12-01T09:30:00Z"),
        "removal_evidence": _word(reason="failed:cursor_gap"),
        "live_ops": _word(),
    }
    contract = ContractView.model_validate(
        _contract(
            "2026-12-01T09:30:00Z",
            words=words,
            link_pattern={
                "pattern": "https://wiki.example.com/p/{id}",
                "proven": False,
                "proven_at": None,
                "reason": "link_pattern:no_match (fixture page-2.json)",
            },
            revision=_revision(None),
        )
    ).model_dump(mode="json")
    # No declared word, a run that lost a word, and a revision ready for approval.
    lost = ContractView.model_validate(
        _contract(
            "2026-12-01T09:30:00Z",
            words={},
            qualification=_report("2026-12-01T09:30:00Z", requalify=True),
            revision=_revision("2026-12-01T09:40:00Z"),
        )
    ).model_dump(mode="json")
    paused = KnowledgeSourceRate(state="paused", paused_until="2026-12-13T16:00:00Z")
    served = {
        "sources": [
            _entry(
                "wiki",
                contract=contract,
                sync=_health(item=3, dependency=12, queued=5),
                rate=KnowledgeSourceRate().model_dump(mode="json"),
            ),
            _entry("drive", sync=_health(), rate=paused.model_dump(mode="json")),
            _entry("tracker", contract=lost),
            # An older server's entry: no contract and no health.
            _entry("notes"),
        ]
    }
    _serve(monkeypatch, {LIST: [(200, served)]})
    assert run_source(["list", "--namespace", "docs", "--org", "acme"]) == 0
    captured = capsys.readouterr()
    assert json.loads(captured.out) == served
    assert captured.err.splitlines() == [
        "wiki: contract: proven listing (2026-12-01), list_changes (2026-12-01); failed "
        "removal_evidence (cursor_gap); declared live_ops; link pattern failed: "
        "link_pattern:no_match (fixture page-2.json); revision bbbbbbbbbbbb not approvable "
        "(revision_unqualified)",
        "tracker: contract: no capability word declared; requalify; revision bbbbbbbbbbbb "
        "approvable",
        "wiki: health behind; last synced 2026-12-13 15:05 UTC; success age 3 h 5 min "
        "(bound 2 h); failures: 3 failed (item) · 12 failed (dependency) · 5 queued",
        "drive: health behind; last synced 2026-12-13 15:05 UTC; success age 3 h 5 min "
        "(bound 2 h); paused until 2026-12-13 16:00 UTC; failures: none",
    ]


def test_the_health_line_names_the_container_behind_longest(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    health = {
        "last_synced_at": "2026-12-13T15:05:00Z",
        "health": "behind",
        "last_success_age_s": 11100,
        "lag_bound_s": 7200,
    }
    served = {
        "sources": [
            _entry("chat", kind="slack", sync={**health, "lagging_container": "design"}),
            _entry("tracker", kind="linear", sync={**health, "lagging_container": "0b6d7a52"}),
            _entry("drive", sync={**health, "lagging_container": ""}),
        ]
    }
    _serve(monkeypatch, {LIST: [(200, served)]})
    assert run_source(["list", "--namespace", "docs", "--org", "acme"]) == 0
    captured = capsys.readouterr()
    assert json.loads(captured.out) == served
    line = "health behind; last synced 2026-12-13 15:05 UTC; success age 3 h 5 min (bound 2 h)"
    assert captured.err.splitlines() == [
        f"chat: {line}, behind in design",
        f"tracker: {line}, behind in project 0b6d7a52",
        f"drive: {line}",
    ]


def test_an_op_the_server_does_not_route_names_itself_and_exits_1(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A server that does not serve an op answers 404 `UNKNOWN_OP`, and an older build its
    transport's 404, whose detail is no Loom refusal."""
    unknown = {
        "detail": {
            "code": "UNKNOWN_OP",
            "message": "no operation 'knowledge.source.sync_now'; GET /v1/operations lists them",
            "did_you_mean": [],
        }
    }
    _serve(monkeypatch, {SYNC: [(404, unknown)]})
    assert run_source(SYNC_NOW) == 1
    assert capsys.readouterr().err.splitlines()[-1] == UNSERVED_LINE.format(
        op="knowledge.source.sync_now"
    )
    _serve(monkeypatch, {SYNC: [(404, {"detail": "Not Found"})]})
    assert run_source(SYNC_NOW) == 1
    assert capsys.readouterr().err.splitlines() == [
        "knowledge.source.sync_now → HTTP 404 Not Found",
        UNSERVED_LINE.format(op="knowledge.source.sync_now"),
    ]
    # A Loom refusal that names a missing source is no missing route.
    missing = {"detail": {"code": "NOT_FOUND", "message": "no source decks"}}
    _serve(monkeypatch, {SYNC: [(404, missing)]})
    assert run_source(SYNC_NOW) == 1
    assert capsys.readouterr().err.splitlines() == [
        "knowledge.source.sync_now → HTTP 404 NOT_FOUND: no source decks"
    ]


def test_a_word_with_control_characters_is_printed_escaped(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _clock(monkeypatch)
    words = {"listing": _word(reason="failed:\x1b[2Jcleared")}
    _serve(
        monkeypatch,
        {
            INSPECT: [
                _inspected(_contract()),
                _inspected(_contract("2026-12-01T09:30:00Z", words=words)),
            ],
            SYNC: [(200, RECORDED)],
        },
    )
    assert run_source(QUALIFY) == 0
    out = capsys.readouterr().out
    assert "\x1b" not in out and "listing: failed: \\x1b[2Jcleared" in out


@pytest.mark.parametrize(
    ("flag", "line", "group"),
    [
        (True, "proven 2026-12-01 · enumeration complete", "2026-12-01, enumeration complete"),
        (False, "proven 2026-12-01 · enumeration incomplete", "2026-12-01, enumeration incomplete"),
        (None, "proven 2026-12-01", "2026-12-01"),
    ],
)
def test_a_proven_person_listing_says_whether_enumeration_is_complete(
    flag: bool | None, line: str, group: str
) -> None:
    """Fails when the word lines of `sync-now --qualify` and `list` leave out the flag of
    a proven `person_listing`, or print one the answer did not carry."""
    proven = _word(proven=True, at="2026-12-01T09:30:00Z")
    words = {"person_listing": proven | {"enumeration_complete": flag}, "listing": proven}
    assert sync._word_lines(words) == ["listing: proven 2026-12-01", f"person_listing: {line}"]
    listed = {"sources": [_entry("wiki", contract=_contract(words=words))]}
    assert sync.contract_lines(listed) == [
        f"wiki: contract: proven listing (2026-12-01), person_listing ({group})"
    ]


def test_only_a_proven_person_listing_prints_the_flag() -> None:
    flagged = {"enumeration_complete": True}
    words = {
        "listing": _word(proven=True, at="2026-12-01T09:30:00Z") | flagged,
        "person_listing": _word(reason="failed:soundness:listed_denied") | flagged,
    }
    assert sync._word_lines(words) == [
        "listing: proven 2026-12-01",
        "person_listing: failed: soundness:listed_denied",
    ]
