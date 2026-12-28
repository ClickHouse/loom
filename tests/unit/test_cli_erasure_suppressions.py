"""`loom erasure suppressions remove --address` and the list's lines for it: the address is
the confirmation, never the entry id, which is refused before any request; at a terminal
the dialog's words and the other entries that hold the document come first, from one
locate call; a server a release behind is answered in its own words, with no retry. The
words are the dashboard's and the server's."""

from __future__ import annotations

import io
import re
from pathlib import Path
from typing import Any

import pytest
from loom import cli
from loom.erasure import CONFIRM_IS_ENTRY_ID, HELD_OUT_UNREAD, N1_REMOVE_WORDS, REMOVE_DIALOG

from server.erasure.domain import keep_out
from tests.unit.test_cli_curator import _wired
from tests.unit.test_cli_erasure import ENTRY, _Wire

ROOT = Path(__file__).resolve().parents[2]
ENTRY_ID = str(ENTRY["entry_id"])
ADDRESS = "wiki:page:1"
LINK = "https://wiki.example.com/p/1"
LET_BACK = "Loom stores this document again at its next sync."
LOCATED = {
    "entries": [
        {
            "entry": LINK,
            "matches": [
                {
                    "address": ADDRESS,
                    "holders": [
                        {"entry_id": ENTRY_ID, "created_at": "2026-12-03T10:12:00Z", "whole": True},
                        {
                            "entry_id": "sx_0b7d141a2c9e",
                            "created_at": "2026-11-20T09:00:00Z",
                            "whole": False,
                        },
                    ],
                }
            ],
            "more": False,
            "unrecognised": None,
        }
    ]
}
UNKNOWN_OP = {"detail": {"code": "UNKNOWN_OP", "message": "unknown op"}}


@pytest.fixture
def wired(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Any:
    def wire(*replies: tuple[int, Any]) -> _Wire:
        return _wired(monkeypatch, tmp_path, _Wire(*replies))

    return wire


class _Terminal(io.StringIO):
    def isatty(self) -> bool:
        return True


class Typed:
    """What the person types at the terminal, in order, and the prompts asked."""

    def __init__(self) -> None:
        self.answers: list[str] = []
        self.prompts: list[str] = []

    def ask(self, prompt: str = "") -> str:
        self.prompts.append(prompt)
        return self.answers.pop(0)


@pytest.fixture
def typed(monkeypatch: pytest.MonkeyPatch) -> Typed:
    at = Typed()
    monkeypatch.setattr("sys.stdin", _Terminal(""))
    monkeypatch.setattr("builtins.input", at.ask)
    return at


def _remove(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, str, str]:
    code = cli.main(["erasure", "suppressions", "remove", ENTRY_ID, "--namespace", "eng", *argv])
    printed = capsys.readouterr()
    return code, printed.out, printed.err


def test_at_a_terminal_the_address_is_asked_after_the_words_and_the_other_entries(
    wired: Any, capsys: pytest.CaptureFixture[str], typed: Typed
) -> None:
    wire = wired((200, LOCATED), (200, {"removed": True, "returns": LET_BACK, "address": ADDRESS}))
    typed.answers.append(LINK)
    code, out, _ = _remove(capsys, "--address", LINK)
    assert code == 0
    assert typed.prompts == [f"Type {LINK} to confirm: "]
    assert out.splitlines() == [
        REMOVE_DIALOG,
        "Other entries that hold this document:",
        "  Entry sx_0b7d141a2c9e, 2026-11-20, the person's turns only",
        LET_BACK,
    ]
    [(locate, asked), (op, body)] = wire.calls
    assert (locate, asked["entries"], asked["namespace"]) == (
        "knowledge.source.locate",
        [LINK],
        "eng",
    )
    assert op == "erasure.suppressions_remove"
    assert (body["entry_id"], body["confirm"], body["address"]) == (ENTRY_ID, LINK, LINK)


@pytest.mark.parametrize(
    "absent", [UNKNOWN_OP, {"detail": "Not Found"}], ids=["UNKNOWN_OP", "a 404 naming no code"]
)
def test_the_entry_id_typed_at_the_prompt_sends_nothing(
    wired: Any, capsys: pytest.CaptureFixture[str], typed: Typed, absent: dict[str, Any]
) -> None:
    wire = wired((404, absent))
    typed.answers.append(ENTRY_ID)
    code, out, err = _remove(capsys, "--address", LINK)
    assert (code, err) == (1, f"loom erasure: {CONFIRM_IS_ENTRY_ID}\n")
    # A server that does not check links names no other entry: the words stand alone.
    assert out == REMOVE_DIALOG + "\n"
    assert [op for op, _ in wire.calls] == ["knowledge.source.locate"]


def test_the_entry_id_as_confirm_with_an_address_is_refused_before_any_request(
    wired: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    wire = wired()
    code, out, err = _remove(capsys, "--address", LINK, "--confirm", ENTRY_ID)
    assert (code, out, err, wire.calls) == (1, "", f"loom erasure: {CONFIRM_IS_ENTRY_ID}\n", [])


def test_the_address_as_confirm_sends_without_a_prompt(
    wired: Any, capsys: pytest.CaptureFixture[str], typed: Typed
) -> None:
    wire = wired((200, {"removed": True, "returns": LET_BACK, "address": ADDRESS}))
    assert _remove(capsys, "--address", LINK, "--confirm", LINK)[:2] == (0, LET_BACK + "\n")
    assert typed.prompts == []
    [(op, body)] = wire.calls
    assert (op, body["confirm"], body["address"]) == ("erasure.suppressions_remove", LINK, LINK)


def test_without_an_address_the_prompt_and_confirm_take_the_entry_id(
    wired: Any, capsys: pytest.CaptureFixture[str], typed: Typed
) -> None:
    wire = wired(
        (200, {"removed": True, "returns": LET_BACK}),
        (200, {"removed": True, "returns": LET_BACK}),
    )
    typed.answers.append(ENTRY_ID)
    assert _remove(capsys)[0] == 0
    assert typed.prompts == [f"Type {ENTRY_ID} to confirm: "]
    assert _remove(capsys, "--confirm", ENTRY_ID)[0] == 0
    assert [(b["confirm"], "address" in b) for _, b in wire.calls] == [(ENTRY_ID, False)] * 2


def test_off_a_terminal_an_address_needs_confirm(
    wired: Any, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("sys.stdin", io.StringIO(""))
    wire = wired()
    code, _, err = _remove(capsys, "--address", LINK)
    assert (code, err, wire.calls) == (
        2,
        "loom erasure: remove needs --confirm with the address\n",
        [],
    )


def test_a_server_a_release_behind_is_answered_in_its_words_with_no_retry(
    wired: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    refused = {"detail": {"code": "CONFIRM_REQUIRED", "message": "Type the entry id in confirm."}}
    wire = wired((422, refused))
    code, out, err = _remove(capsys, "--address", LINK, "--confirm", LINK)
    assert (code, out, err) == (1, "", f"loom erasure: {N1_REMOVE_WORDS}\n")
    assert len(wire.calls) == 1


def test_the_confirm_help_names_the_address(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit):
        cli.main(["erasure", "suppressions", "remove", "--help"])
    helped = " ".join(capsys.readouterr().out.split())
    assert (
        "the entry id again, or with --address the document's address, to remove without the prompt"
    ) in helped
    assert "--address LINK" in helped


def test_the_list_counts_the_documents_kept_out_whole_and_says_what_a_limited_entry_keeps(
    wired: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    limited = {**ENTRY, "documents_held_out": 2, "limited_to_added_rows": True}
    limited["limited_line"] = keep_out.LIMITED_LINE
    wired((200, {"entries": [limited], "next_cursor": None}))
    code = cli.main(["erasure", "suppressions", "list", "--namespace", "eng"])
    lines = capsys.readouterr().out.splitlines()
    assert code == 0
    assert lines[0] == (
        f"{ENTRY_ID}  2026-12-03  14 turns kept out of 3 documents, last 2026-12-09; "
        "2 documents kept out whole"
    )
    assert lines[2] == f"    {keep_out.LIMITED_LINE}"


def test_a_count_the_server_could_not_read_is_not_shown_as_none_kept_out_whole(
    wired: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a count the server could not read (null) prints as no document kept out
    whole, or when an answer with no count (a server a release behind) says it was not read."""
    unread = {**ENTRY, "documents_held_out": None}
    wired((200, {"entries": [unread, ENTRY], "next_cursor": None}))
    assert cli.main(["erasure", "suppressions", "list", "--namespace", "eng"]) == 0
    lines = capsys.readouterr().out.splitlines()
    kept = "14 turns kept out of 3 documents, last 2026-12-09"
    assert (lines[0], lines[2]) == (
        f"{ENTRY_ID}  2026-12-03  {kept}; {HELD_OUT_UNREAD}",
        f"{ENTRY_ID}  2026-12-03  {kept}",
    )


def _ts_constant(path: str, name: str) -> str:
    source = (ROOT / path).read_text(encoding="utf-8")
    found = re.search(rf'export const {name} =\s*"((?:[^"\\]|\\.)*)";', source)
    assert found, name
    return found.group(1)


def test_the_words_are_the_dashboards_and_the_servers() -> None:
    api = "frontend/src/api/speakerErasure.ts"
    assert _ts_constant(api, "REMOVE_DIALOG") == REMOVE_DIALOG
    assert _ts_constant(api, "N1_REMOVE_WORDS") == N1_REMOVE_WORDS
    assert _ts_constant(api, "CONFIRM_IS_ENTRY_ID") == CONFIRM_IS_ENTRY_ID
    assert _ts_constant(api, "HELD_OUT_UNREAD") == HELD_OUT_UNREAD
    assert CONFIRM_IS_ENTRY_ID == keep_out.CONFIRM_IS_ENTRY_ID
