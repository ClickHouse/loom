"""`loom history get` (the Python SDK's command): the arguments it sends, what it prints
and its exit codes."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from loom import cli

from tests.unit.test_cli_curator import _wired

COVERAGE: dict[str, Any] = {
    "clock": "record",
    "known_as_of": "2030-01-01T09:00:00Z",
    "record_defaulted": False,
    "as_of": None,
    "namespace": "team",
    "complete": True,
    "gaps": [],
    "summary": "Record time 2030-01-01T09:00:00Z in team: complete.",
}
ANSWER: dict[str, Any] = {
    "found": True,
    "verdict": "value",
    "value": "ship on Tuesday\nafter the freeze",
    "version": 1893488400000000000,
    "since": "changed",
    "recorded_at": "2029-12-30T10:00:00Z",
    "superseded_at": "2030-01-02T08:00:00Z",
    "coverage": COVERAGE,
}


class _Wire:
    """A server that answers every call with one reply and keeps what it was sent."""

    def __init__(self, reply: Any, status: int = 200) -> None:
        self.reply, self.status = reply, status
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        self.calls.append((request.url.path, json.loads(request.content)))
        return httpx.Response(self.status, json=self.reply)


def _run(capsys: pytest.CaptureFixture[str], *args: str) -> tuple[int, str, str]:
    code = cli.main(["history", "get", *args, "--org", "acme"])
    printed = capsys.readouterr()
    return code, printed.out, printed.err


def test_a_record_time_read_prints_the_coverage_sentence_first(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    wire = _wired(monkeypatch, tmp_path, _Wire(ANSWER))
    code, out, err = _run(
        capsys, "deploy_window", "--namespace", "team", "--known-as-of", "2030-01-01T09:00:00Z"
    )
    assert (code, err) == (0, "")
    [(path, body)] = wire.calls
    assert path == "/v1/memory.get"
    assert (body["org"], body["namespace"], body["memory_key"]) == ("acme", "team", "deploy_window")
    assert body["agent"] == "*" and body["known_as_of"] == "2030-01-01T09:00:00Z"
    assert "as_of" not in body and "version" not in body and "stated_dates_only" not in body
    lines = out.splitlines()
    assert lines[0] == COVERAGE["summary"]
    assert lines[1] == "verdict: value  version 1893488400000000000  since: changed"
    assert "  recorded: 2029-12-30T10:00:00Z" in lines
    assert "  superseded: 2030-01-02T08:00:00Z" in lines
    assert lines[-2:] == ["ship on Tuesday", "after the freeze"]


def test_the_identity_the_world_time_and_the_stated_switch_are_sent(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    wire = _wired(monkeypatch, tmp_path, _Wire(ANSWER))
    code, _, err = _run(
        capsys,
        "deploy_window",
        "--namespace",
        "team",
        "--agent",
        "bot",
        "--user-id",
        "u-1",
        "--session-id",
        "s-1",
        "--as-of",
        "2029-06-01",
        "--stated-only",
    )
    assert (code, err) == (0, "")
    [(_, body)] = wire.calls
    assert (body["agent"], body["user_id"], body["session_id"]) == ("bot", "u-1", "s-1")
    assert body["as_of"] == "2029-06-01" and body["stated_dates_only"] is True
    assert "known_as_of" not in body


def test_an_id_is_read_by_id_and_a_version_by_key(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    wire = _wired(monkeypatch, tmp_path, _Wire(ANSWER))
    memory_id = "6f1c0c1e-5d0b-4d5e-9a57-2a1c8a3f7b11"
    code, _, err = _run(capsys, memory_id, "--id", "--known-as-of", "2030-01-01")
    assert (code, err) == (0, "")
    code, _, err = _run(capsys, "deploy_window", "--namespace", "team", "--version", "42")
    assert (code, err) == (0, "")
    (by_id_path, by_id), (by_key_path, by_key) = wire.calls
    assert by_id_path == "/v1/memory.get_by_id" and by_id["memory_id"] == memory_id
    assert "memory_key" not in by_id and "version" not in by_id
    assert by_key_path == "/v1/memory.get" and by_key["version"] == 42


def test_no_time_field_exits_2_and_sends_nothing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    wire = _wired(monkeypatch, tmp_path, _Wire(ANSWER))
    code, out, err = _run(capsys, "deploy_window", "--namespace", "team")
    assert (code, out) == (2, "") and "--known-as-of, --as-of or --version" in err
    code, _, err = _run(capsys, "deploy_window", "--as-of", "2029-06-01")
    assert code == 2 and "--namespace" in err
    code, _, err = _run(capsys, "an-id", "--id", "--version", "42")
    assert code == 2 and "--version reads a key" in err
    assert wire.calls == []


def test_an_answer_without_coverage_exits_1(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A server that does not read memory at another time answers today's state, with
    no coverage: the command prints none of it."""
    _wired(monkeypatch, tmp_path, _Wire({"found": True, "value": "today's text"}))
    code, out, err = _run(capsys, "deploy_window", "--namespace", "team", "--as-of", "2029-06-01")
    assert (code, out) == (1, "")
    assert "carries no coverage" in err and "today's text" not in err
    # With --fail-incomplete an answer without coverage is not a complete one: exit 3.
    code, out, err = _run(
        capsys, "deploy_window", "--namespace", "team", "--as-of", "2029-06-01", "--fail-incomplete"
    )
    assert (code, out) == (3, "")
    assert "carries no coverage" in err and "today's text" not in err


def test_a_refusal_exits_1(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    refusal = {"detail": {"code": "KNOWN_AS_OF_IN_FUTURE", "message": "known_as_of is after now"}}
    _wired(monkeypatch, tmp_path, _Wire(refusal, status=422))
    code, out, err = _run(capsys, "k", "--namespace", "team", "--known-as-of", "2999-01-01")
    assert (code, out) == (1, "") and "known_as_of is after now" in err


def test_fail_incomplete_exits_3_and_json_prints_the_answer(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    gaps = [{"kind": "memory", "reason": "date_not_stated", "count": 1}]
    incomplete = {
        "found": False,
        "verdict": "no_recorded_assertion",
        "coverage": {**COVERAGE, "complete": False, "gaps": gaps, "summary": "Incomplete."},
    }
    wire = _wired(monkeypatch, tmp_path, _Wire(incomplete))
    args = ("deploy_window", "--namespace", "team", "--as-of", "2029-06-01")
    code, out, err = _run(capsys, *args)
    assert (code, err) == (0, "")
    assert out.splitlines() == [
        "Incomplete.",
        "  not covered: date_not_stated (1)",
        "verdict: no_recorded_assertion",
    ]
    code, out, _ = _run(capsys, *args, "--fail-incomplete", "--json")
    assert code == 3 and json.loads(out) == incomplete
    wire.reply = ANSWER
    code, _, _ = _run(capsys, *args, "--fail-incomplete")
    assert code == 0


def test_a_withheld_or_redacted_version_prints_no_text(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    withheld = {**ANSWER, "value": None, "withheld": "refused"}
    wire = _wired(monkeypatch, tmp_path, _Wire(withheld))
    _, out, _ = _run(capsys, "k", "--namespace", "team", "--version", "7")
    assert "  text withheld: refused" in out.splitlines()
    redacted = {
        "found": True,
        "verdict": "redacted",
        "redacted_at": "2030-01-01T00:00:00Z",
        "redaction_reason": "pii\nx",
        "coverage": COVERAGE,
    }
    wire.reply = redacted
    _, out, _ = _run(capsys, "k", "--namespace", "team", "--version", "7")
    assert out.splitlines()[1:] == [
        "verdict: redacted",
        "  redacted: 2030-01-01T00:00:00Z",
        "  redaction reason: pii\\nx",
    ]


# ------------------------------------------------------------------ loom history list

ENTRY: dict[str, Any] = {
    "memory_key": "deploy/window",
    "verdict": "value",
    "value": "ship on Tuesday\nafter the freeze",
    "recorded_at": "2029-12-30T10:00:00Z",
    "since": "changed",
}


class _Pages:
    """A server that answers each call with the next page and keeps what it was sent."""

    def __init__(self, *pages: Any) -> None:
        self.pages = list(pages)
        self.calls: list[dict[str, Any]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/memory.list"
        self.calls.append(json.loads(request.content))
        page = self.pages[len(self.calls) - 1]
        # A page given as a response is one the server refuses.
        return page if isinstance(page, httpx.Response) else httpx.Response(200, json=page)


def _run_list(capsys: pytest.CaptureFixture[str], *args: str) -> tuple[int, str, str]:
    code = cli.main(["history", "list", "--namespace", "team", *args, "--org", "acme"])
    printed = capsys.readouterr()
    return code, printed.out, printed.err


def test_history_list_prints_coverage_and_exits_3(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """One line an entry and the coverage sentence last; a page that is not complete
    names its gaps and, with `--fail-incomplete`, exits 3. A list that printed today's
    rows for a server with no coverage, or exited 0 on a gap, fails."""
    gaps = [{"kind": "memory", "reason": "retention_window", "count": 2}]
    withheld = {**ENTRY, "memory_key": "deploy/secret", "value": None, "withheld": "refused"}
    page = {
        "entries": [ENTRY, withheld],
        "truncated": True,
        "next_cursor": "c-2",
        "coverage": {**COVERAGE, "complete": False, "gaps": gaps, "summary": "Incomplete."},
    }
    args = ("--known-as-of", "2030-01-01T09:00:00Z", "--prefix", "deploy/", "--tag", "ops")
    wire = _wired(monkeypatch, tmp_path, _Pages(page, page, {"entries": []}))
    code, out, err = _run_list(capsys, *args, "--type", "semantic", "--limit", "2")
    assert (code, err) == (0, "")
    [body] = wire.calls
    assert (body["org"], body["namespace"], body["agent"]) == ("acme", "team", "*")
    assert (body["prefix"], body["tags"], body["limit"]) == ("deploy/", ["ops"], 2)
    assert body["memory_type"] == "semantic" and body["known_as_of"] == "2030-01-01T09:00:00Z"
    assert "cursor" not in body and "as_of" not in body and "stated_dates_only" not in body
    assert out.splitlines() == [
        "deploy/window  2029-12-30T10:00:00Z  changed  ship on Tuesday\\nafter the freeze",
        "deploy/secret  2029-12-30T10:00:00Z  changed  (text withheld: refused)",
        "  not covered: retention_window (2)",
        "more: --cursor c-2",
        "Incomplete.",
    ]
    code, out, _ = _run_list(capsys, *args, "--fail-incomplete", "--json")
    assert code == 3 and [json.loads(line) for line in out.splitlines()] == [page]
    # An answer with no coverage is not an answer for the time asked.
    code, out, err = _run_list(capsys, *args)
    assert (code, out) == (1, "") and "carries no coverage" in err
    code, _, err = _run_list(capsys)
    assert code == 2 and "--known-as-of or --as-of" in err


def test_history_list_all_follows_the_cursor(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """`--all` sends each page's cursor with the same times and filters until a page
    has none; a follow that dropped a time field would read today's rows."""
    covered = {"coverage": COVERAGE}
    first = {"entries": [ENTRY], "truncated": True, "next_cursor": "c-2", **covered}
    second = {"entries": [], "truncated": True, "next_cursor": "c-3", **covered}
    last = {"entries": [{**ENTRY, "memory_key": "z"}], "truncated": False, **covered}
    wire = _wired(monkeypatch, tmp_path, _Pages(first, second, last))
    code, out, err = _run_list(
        capsys, "--as-of", "2029-06-01", "--stated-only", "--cursor", "c-1", "--all"
    )
    assert (code, err) == (0, "")
    assert [call.get("cursor") for call in wire.calls] == ["c-1", "c-2", "c-3"]
    for call in wire.calls:
        assert call["as_of"] == "2029-06-01" and call["stated_dates_only"] is True
    lines = out.splitlines()
    assert [line.split("  ")[0] for line in lines[:2]] == ["deploy/window", "z"]
    assert lines[2:] == [COVERAGE["summary"]]


def test_history_list_all_prints_each_page_as_it_arrives(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A page is printed when it arrives, with its own gaps under it: a third page the
    server refuses leaves the first two printed and the cursor to resume from. A list
    that printed after the last page would lose both."""
    gaps = [{"kind": "memory", "reason": "pending", "count": 1}]
    behind = {**COVERAGE, "complete": False, "gaps": gaps, "summary": "Incomplete."}
    first = {"entries": [ENTRY], "next_cursor": "c-2", "coverage": behind}
    second = {"entries": [{**ENTRY, "memory_key": "m"}], "next_cursor": "c-3", "coverage": COVERAGE}
    refused = httpx.Response(
        422, json={"error": {"code": "VALIDATION_FAILED", "message": "narrow it"}}
    )
    args = ("--known-as-of", "2030-01-01T09:00:00Z", "--all")
    last = {"entries": [], "coverage": COVERAGE}
    run = (first, second, refused)
    _wired(monkeypatch, tmp_path, _Pages(*run, *run, first, second, last))
    code, out, _ = _run_list(capsys, *args)
    assert code == 1
    lines = out.splitlines()
    assert [line.split("  ")[0] for line in lines[:1]] == ["deploy/window"]
    assert lines[1:] == [
        "  not covered: pending (1)",
        "m  2029-12-30T10:00:00Z  changed  ship on Tuesday\\nafter the freeze",
        "more: --cursor c-3",
    ]
    # Each page's answer on its own line; the last one printed carries the cursor.
    code, out, _ = _run_list(capsys, *args, "--json")
    assert code == 1 and [json.loads(line) for line in out.splitlines()] == [first, second]
    # Every page answered: the sentence of the page that is not complete comes last.
    code, out, err = _run_list(capsys, *args, "--fail-incomplete")
    assert (code, err) == (3, "")
    assert out.splitlines()[-1] == "Incomplete." and "more:" not in out
