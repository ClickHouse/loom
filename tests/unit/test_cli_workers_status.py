"""`loom workers status`: the lines it prints from the status route's answer, the
retirement worker's two readings, and what it answers a refusal or a missing worker."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import pytest

from server.cli import workers_cmd as cli
from server.cli._client import AGENT_SOURCE
from server.knowledge.app.source_retirements import WORKER as RETIRE
from server.workers.status import PUBLIC_COUNTS

COUNTS = {"expired_silent": 2, "expired_waiting": 1, "silent_over_day": 4}
READING = {
    "silent_over_day_max": 6,
    "expired_silent": 9,
    "expired_waiting": 3,
    "passes": 2688,
    "days": 28,
    "first_pass_at": "2026-02-01T00:00:00+00:00",
}
RAN = {"effective": True, "last_run_at": "2026-03-01T12:00:00+00:00"}
ANSWER: dict[str, Any] = {
    "workers": {
        RETIRE: {**RAN, "last_pass_status": "ok", "counts": COUNTS, "counts_28d": READING},
        "consolidator": {**RAN, "last_pass_status": "failed"},
        "aging": {"effective": True, "last_run_at": None},
        "entity_extractor": {"effective": False, "last_run_at": None},
    },
    "store": {"table": "loom.worker_status", "rows": 2},
}


@pytest.fixture
def asked(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    """The requests the command made; each is answered `ANSWER`."""
    seen: list[tuple[str, str]] = []

    def get_json(url: str, token: str, timeout: float = 5.0) -> tuple[int, dict[str, Any]]:
        seen.append((url, token))
        return 200, json.loads(json.dumps(ANSWER))

    monkeypatch.setattr(cli, "get_json", get_json)
    monkeypatch.setattr(cli, "connect", lambda args: (args.token or "", "--token"))
    return seen


def _args(**kw: Any) -> SimpleNamespace:
    base = {"worker": None, "json": False, "server_url": "http://loom.test/", "token": "t"}
    return SimpleNamespace(**(base | kw))


def test_the_command_names_the_worker_that_declares_counts() -> None:
    """Fails when the command prints the readings under another worker than the one
    whose pass declares them."""
    assert cli.RETIRE_WORKER == RETIRE and RETIRE in PUBLIC_COUNTS


def test_the_retirement_worker_prints_its_reading(
    asked: list[Any], capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a worker's line misses its state or last run, the workers are not
    sorted, or the retirement worker's two sentences misname a count."""
    assert cli._cmd_status(_args()) == 0
    assert asked == [("http://loom.test/v1/admin/workers.status", "t")]
    assert capsys.readouterr().out.splitlines() == [
        "aging: never ran",
        "consolidator: failed, last run 2026-03-01T12:00:00+00:00",
        "entity_extractor: disabled",
        f"{RETIRE}: ok, last run 2026-03-01T12:00:00+00:00",
        "  last pass: 2 expired (worker stopped), 1 expired (waiting for a person), "
        "4 not verified for over a day",
        "  last 28 days: at most 6 not verified for over a day in one pass; 9 and 3 "
        "expired; 2688 passes since 2026-02-01T00:00:00+00:00",
    ]
    # One worker alone, and a name the answer does not hold.
    assert cli._cmd_status(_args(worker="consolidator")) == 0
    assert capsys.readouterr().out.splitlines() == [
        "consolidator: failed, last run 2026-03-01T12:00:00+00:00"
    ]
    assert cli._cmd_status(_args(worker="no_such_worker")) == 1
    shown = capsys.readouterr()
    assert shown.out == "" and "unknown worker" in shown.err


def test_an_answer_without_counts_says_none_recorded() -> None:
    """Fails when an entry with neither key prints a sentence of zeros, which would
    read as passes that ran and counted nothing; or when one key hides the other."""
    assert cli.worker_lines(RETIRE, {**RAN, "last_pass_status": "ok"}) == [
        f"{RETIRE}: ok, last run 2026-03-01T12:00:00+00:00",
        "  no counts recorded",
    ]
    assert cli.count_lines({"counts": None, "counts_28d": "x"}) == ["no counts recorded"]
    only_reading = cli.count_lines({"counts_28d": {**READING, "first_pass_at": None}})
    assert only_reading == [
        "last 28 days: at most 6 not verified for over a day in one pass; 9 and 3 "
        "expired; 2688 passes"
    ]
    assert len(cli.count_lines({"counts": COUNTS})) == 1
    # No other worker prints a count line.
    assert cli.worker_lines("aging", {**RAN, "counts": COUNTS}) == [
        "aging: ok, last run 2026-03-01T12:00:00+00:00"
    ]


def test_a_refusal_exits_one_with_the_servers_line(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a refusal, an unreachable server or another server's page exits 0,
    prints an answer, or echoes a page that is not Loom's."""
    monkeypatch.setattr(cli, "connect", lambda args: ("t", "--token"))
    refusal = {"detail": {"code": "AUTH_INSUFFICIENT", "message": "platform admin required"}}
    monkeypatch.setattr(cli, "get_json", lambda url, token: (403, refusal))
    assert cli._cmd_status(_args()) == 1
    shown = capsys.readouterr()
    assert shown.out == ""
    assert shown.err.strip() == (
        "workers.status → HTTP 403 AUTH_INSUFFICIENT: platform admin required"
    )
    monkeypatch.setattr(cli, "get_json", lambda url, token: (0, {"detail": "URLError: refused"}))
    assert cli._cmd_status(_args()) == 1
    assert "no Loom answer" in capsys.readouterr().err
    monkeypatch.setattr(cli, "get_json", lambda url, token: (502, {"detail": "<html>proxy"}))
    assert cli._cmd_status(_args()) == 1
    shown = capsys.readouterr()
    assert "proxy" not in shown.err and "HTTP 502" in shown.err
    # An agent without a token is refused before any request.
    monkeypatch.setattr(cli, "connect", lambda args: ("", AGENT_SOURCE))
    monkeypatch.setattr(cli, "get_json", lambda url, token: pytest.fail("a request was made"))
    assert cli._cmd_status(_args(token=None)) == 2


def test_json_prints_the_answer(asked: list[Any], capsys: pytest.CaptureFixture[str]) -> None:
    """Fails when `--json` prints anything but the route's answer, or `--worker` with it
    keeps another worker's entry."""
    assert cli._cmd_status(_args(json=True)) == 0
    assert json.loads(capsys.readouterr().out) == ANSWER
    assert cli._cmd_status(_args(json=True, worker=RETIRE)) == 0
    printed = json.loads(capsys.readouterr().out)
    assert printed == {**ANSWER, "workers": {RETIRE: ANSWER["workers"][RETIRE]}}


def test_anchor_repositories_print_under_the_worker() -> None:
    """Each repository the document anchor worker follows prints on its own line under
    it: its state, gate, lag, why it was skipped or failed, and a day's marks."""
    row = {
        **RAN,
        "last_pass_status": "ok",
        "repositories": [
            {
                "org": "acme",
                "code_namespace": "acme-billing",
                "state": "failed",
                "lag_s": 90,
                "baselined_at_head": 2,
                "error": "boom",
                "raised_24h": 3,
                "cleared_24h": 1,
            },
            {
                "org": "acme",
                "code_namespace": "acme-web",
                "state": "skipped",
                "skipped_reason": "no git mirror on this host",
                "gate": "documents",
            },
        ],
    }
    first, *repos = cli.worker_lines(cli.ANCHOR_WORKER, row)
    assert first.startswith("code_doc_anchors: ")
    assert repos == [
        "  acme/acme-billing: failed, 90 s behind, 2 baselines taken at the head: boom;"
        " 3 marks raised, 1 cleared in a day",
        "  acme/acme-web: skipped, gate documents (no git mirror on this host);"
        " 0 marks raised, 0 cleared in a day",
    ]


def test_a_tokenless_401_says_to_sign_in(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a 401 to a call sent without a token prints the refusal alone, or a
    refused token is told to sign in."""
    refusal = {"detail": {"code": "AUTH_REQUIRED", "message": "a token is required"}}
    monkeypatch.setattr(cli, "get_json", lambda url, token: (401, refusal))
    line = "workers.status → HTTP 401 AUTH_REQUIRED: a token is required"
    monkeypatch.setattr(cli, "connect", lambda args: ("", "none"))
    assert cli._cmd_status(_args(token=None)) == 1
    shown = capsys.readouterr()
    assert shown.err.splitlines() == [line, "not signed in; run `loom login`"] and shown.out == ""
    monkeypatch.setattr(cli, "connect", lambda args: ("t", "--token"))
    assert cli._cmd_status(_args()) == 1
    assert capsys.readouterr().err.splitlines() == [line]
