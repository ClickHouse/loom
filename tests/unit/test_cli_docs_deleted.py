"""`loom docs deleted` over a scripted server: the body it sends, each reason's line, the
note of a source that may delete a restored copy again, what a restore brings back of the
retired decisions, the restore and let-back-in commands that a shell and `loom call` read
back as the op and fields they name, the line that lists the next page, and exits 0, 1 and
2."""

from __future__ import annotations

import shlex
from pathlib import Path
from typing import Any

import pytest
from loom.cli_docs import CLI_TEXT

from tests.unit.cli_commands import parsed
from tests.unit.docs_cli import ScriptedServer, Wire, docs, wiring

URI = "drive://Plans/Q3 plan's draft.md"


@pytest.fixture
def wired(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Wire:
    return wiring(monkeypatch, tmp_path)


def _row(reason: str = "", **more: Any) -> dict[str, Any]:
    return {
        "source_uri": URI,
        "title": "Q3 plan",
        "deleted_at": "2026-12-03T14:12:09Z",
        "deleted_reason": reason,
        "deleted_by": "",
        "deleted_source": "",
        "decisions_restorable": 0,
        "decisions_retired": 0,
        "decisions_restorable_until": None,
        **more,
    }


def _page(*rows: dict[str, Any], cursor: str | None = None) -> dict[str, Any]:
    return {"rows": list(rows), "next_cursor": cursor}


def _deleted(
    wired: Wire,
    capsys: pytest.CaptureFixture[str],
    *replies: dict[str, Any],
    args: tuple[str, ...] = (),
) -> tuple[ScriptedServer, int, list[str], str]:
    server = wired(ScriptedServer(knowledge_list=list(replies)))
    code, out, err = docs(capsys, "deleted", *args, "--namespace", "team")
    return server, code, out.splitlines(), err


def test_it_asks_for_the_deleted_documents_under_the_prefix(
    wired: Wire, capsys: pytest.CaptureFixture[str]
) -> None:
    server, code, _, _ = _deleted(
        wired, capsys, _page(_row()), args=("drive://Plans/", "--limit", "5", "--cursor", "c1")
    )
    assert code == 0
    (sent,) = server.sent("knowledge.list")
    assert {
        k: v for k, v in sent.items() if k not in ("agent", "user_id", "session_id", "run_id")
    } == {
        "org": "acme",
        "namespace": "team",
        "deleted_only": True,
        "limit": 5,
        "uri_prefix": ["drive://Plans/"],
        "cursor": "c1",
    }


@pytest.mark.parametrize(
    "row,words",
    [
        (_row(), "deleted"),
        (_row(deleted_by="dana"), "deleted by dana"),
        (_row("moved", deleted_by="dana"), "moved to another namespace by dana"),
        (
            _row("source_retired", deleted_by="dana", deleted_source="drive"),
            "deleted by dana; source retired: drive was removed",
        ),
        (
            _row("store_retired", deleted_source="drive"),
            "deleted; gone from the source: drive no longer lists it",
        ),
        (
            _row("copy_expired", deleted_source="drive"),
            "deleted; copy expired: drive's connection expired or lost access",
        ),
    ],
)
def test_each_reason_reads_as_its_words_after_the_time_address_and_title(
    wired: Wire, capsys: pytest.CaptureFixture[str], row: dict[str, Any], words: str
) -> None:
    _, code, lines, _ = _deleted(wired, capsys, _page(row))
    assert code == 0
    assert lines[0] == f"2026-12-03 14:12 UTC  {URI}  Q3 plan  {words}"


@pytest.mark.parametrize(
    "reason,note",
    [("store_retired", "cli.deleted.note_store"), ("copy_expired", "cli.deleted.note_copy")],
)
def test_a_source_that_may_delete_a_restored_copy_again_says_so(
    wired: Wire, capsys: pytest.CaptureFixture[str], reason: str, note: str
) -> None:
    _, _, lines, _ = _deleted(wired, capsys, _page(_row(reason, deleted_source="drive")))
    assert lines[1] == CLI_TEXT[note].format(source="drive")
    assert lines[2].startswith("  restore: ")


@pytest.mark.parametrize("reason", ["", "moved", "source_retired"])
def test_no_note_for_a_reason_whose_source_cannot_delete_it_again(
    wired: Wire, capsys: pytest.CaptureFixture[str], reason: str
) -> None:
    _, _, lines, _ = _deleted(wired, capsys, _page(_row(reason, deleted_source="drive")))
    assert len(lines) == 2 and lines[1].startswith("  restore: ")


def test_the_restore_command_reads_back_as_the_restore_of_that_address_in_that_place(
    wired: Wire, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when the printed command is split by a shell into other words than it was
    built from (the address holds a space and a quote), or names no namespace: `loom call`
    would restore at its own default namespace."""
    _, _, lines, _ = _deleted(wired, capsys, _page(_row()))
    command = lines[1].removeprefix("  restore: ")
    assert command.isprintable()
    again = parsed(command)
    assert (again.cmd, again.target) == ("call", "knowledge.restore")
    assert again.body == {"source_uri": URI}
    assert (again.namespace, again.org) == ("team", "acme")


def test_an_excluded_document_is_let_back_in_through_its_source(
    wired: Wire, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when an excluded document is offered a restore: the source's next sync
    deletes the restored copy again."""
    row = _row("excluded", deleted_by="dana", deleted_source="drive", decisions_restorable=2)
    _, code, lines, _ = _deleted(wired, capsys, _page(row))
    assert code == 0
    assert lines[0].endswith("  excluded from drive by dana")
    assert len(lines) == 2 and "restore:" not in lines[1]
    again = parsed(lines[1].removeprefix("  let back in: "))
    assert (again.cmd, again.target) == ("call", "knowledge.source.exclude")
    assert again.body == {"name": "drive", "remove": [URI]}
    assert (again.namespace, again.org) == ("team", "acme")


@pytest.mark.parametrize(
    "counts,tail",
    [
        (
            {"decisions_restorable": 3, "decisions_restorable_until": "2027-01-02T10:00:00Z"},
            "  3 decisions come back if restored by 2027-01-02",
        ),
        (
            {"decisions_restorable": 1, "decisions_restorable_until": "2027-01-02T10:00:00Z"},
            "  1 decision comes back if restored by 2027-01-02",
        ),
        ({"decisions_retired": 2}, "  its decisions won't come back"),
        ({}, ""),
    ],
)
def test_the_line_says_what_a_restore_brings_back_of_the_retired_decisions(
    wired: Wire, capsys: pytest.CaptureFixture[str], counts: dict[str, Any], tail: str
) -> None:
    _, _, lines, _ = _deleted(wired, capsys, _page(_row(**counts)))
    assert lines[0] == f"2026-12-03 14:12 UTC  {URI}  Q3 plan  deleted{tail}"


def test_the_next_page_line_runs_as_the_same_listing_from_the_cursor(
    wired: Wire, capsys: pytest.CaptureFixture[str]
) -> None:
    server, code, lines, _ = _deleted(
        wired, capsys, _page(_row(), cursor="n; x=1"), _page(_row()), args=("drive://",)
    )
    assert code == 0
    more = lines[-1].removeprefix("more: ")
    assert shlex.split(more)[:3] == ["loom", "docs", "deleted"]
    again = parsed(more)
    assert (again.prefix, again.cursor, again.namespace, again.org) == (
        "drive://",
        "n; x=1",
        "team",
        "acme",
    )
    code, out, _ = docs(capsys, *shlex.split(more)[2:])
    assert code == 0 and "more:" not in out
    assert server.sent("knowledge.list")[1]["cursor"] == "n; x=1"


def test_no_deleted_document_exits_1(wired: Wire, capsys: pytest.CaptureFixture[str]) -> None:
    _, code, lines, _ = _deleted(wired, capsys, _page())
    assert (code, lines) == (1, [])


def test_a_server_that_does_not_apply_deleted_only_exits_2(
    wired: Wire, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a server a release behind, which answers its ordinary listing and names
    `deleted_only` in `ignored_args`, is printed as a list of deleted documents."""
    answer = {**_page(_row()), "ignored_args": ["deleted_only"]}
    _, code, lines, err = _deleted(wired, capsys, answer)
    assert code == 2
    assert URI not in "\n".join(lines)
    assert "deleted_only" in err


def test_a_refused_listing_exits_2(wired: Wire, capsys: pytest.CaptureFixture[str]) -> None:
    refused = (422, {"error": {"code": "VALIDATION_FAILED", "message": "no"}})
    server = wired(ScriptedServer(knowledge_list=[refused]))
    code, out, _ = docs(capsys, "deleted", "--namespace", "team")
    assert code == 2 and out == ""
    assert len(server.sent("knowledge.list")) == 1
