"""`loom knowledge source assign` switching who reads a source's copies, and the access
counts `list` names: what each run sends, prints and exits with, against a fake server."""

from __future__ import annotations

import json
import shlex
from typing import Any

import pytest

from server.cli import knowledge_source as cli
from tests.unit.knowledge_source_cli import run_source

HASH = "c3" * 32
ASSIGN = ["assign", "--namespace", "docs", "--org", "acme", "--name", "notes"]
ASSIGN += ["--worker-subject", "sa:w", "--reader", "pages", "--ref", "notes-1"]
ASSIGN += ["--generation", "3", "--profile-digest", "ab" * 32, "--selection", "selected"]
ASSIGN += ["--item", "page-1"]
PREVIEW = {
    "name": "notes",
    "source_id": "8f9c0f5e-0b4a-4a43-9a43-7d1f2b6f3e11",
    "created": False,
    "changed": True,
    "access_rule": {"reader_policy": "collection_wide"},
    "stores_copy": True,
    "includes_later_matches": False,
    "item_count": 1,
    "switch": "widen",
    "copies": 7,
    "access_stale": 2,
    "readers": 3,
    "preview_sha256": HASH,
}


class _Server:
    """Answers `post_op` as a server would: an assignment refused with `refusal` when one
    is set, and a preview answered `preview` (`PREVIEW` unless set) with `previewed` over
    it. Keeps each request."""

    def __init__(self, refusal: dict[str, Any] | None = None) -> None:
        self.refusal = refusal
        self.answer: dict[str, Any] = {"switch": "widen"}
        self.preview = PREVIEW
        self.previewed: dict[str, Any] = {}
        self.requests: list[tuple[str, dict[str, Any]]] = []

    def __call__(self, url: str, op: str, request: dict[str, Any], *_: Any) -> Any:
        self.requests.append((op, request))
        if op == "knowledge.source.worker_assign_preview":
            return 200, {**self.preview, **self.previewed}
        if self.refusal is not None:
            return 409, {"detail": self.refusal}
        return 200, {"name": "notes", "source_id": PREVIEW["source_id"], **self.answer}


@pytest.fixture
def server(monkeypatch: pytest.MonkeyPatch) -> _Server:
    fake = _Server()
    monkeypatch.setattr(cli, "post_op", fake)
    return fake


@pytest.mark.parametrize("switch", [[], ["--mining"], ["--no-mining"]])
def test_a_widening_without_its_hash_prints_the_preview_and_the_confirming_command(
    server: _Server, capsys: pytest.CaptureFixture[str], switch: list[str]
) -> None:
    """Fails when a widening refused `preview_required` exits other than 2, prints the
    refusal before what it widens, does not print the preview as JSON, or prints a
    confirming command that does not send the same flags, the mining switch included, and
    the preview's hash. The one assignment sent was refused, so nothing is written."""
    server.refusal = {
        "code": "PRECONDITION_FAILED",
        "message": "widening needs a preview",
        "reason": "preview_required",
    }
    assert run_source([*ASSIGN, "--access", "namespace", *switch]) == 2
    out, err = capsys.readouterr()
    assert [op for op, _ in server.requests] == [
        "knowledge.source.worker_assign",
        "knowledge.source.worker_assign_preview",
    ]
    assert "preview_sha256" not in server.requests[1][1]
    assert json.loads(out)["preview_sha256"] == HASH
    lines = err.splitlines()
    assert lines[0] == (
        "This widens who reads the copies: every reader of docs reads them once you confirm."
    )
    assert "Copies now: 7, 2 with a list past its bound." in lines
    readers = (
        "Readers then: 3 people, through grants on the namespace and the collections above it."
    )
    assert readers in lines
    assert "Read by: every reader of the namespace." in lines
    assert "PRECONDITION_FAILED" not in err
    (confirm,) = [line for line in lines if line.startswith("To confirm: ")]
    words = shlex.split(confirm.removeprefix("To confirm: "))
    assert words[:5] == ["loom", "knowledge", "source", "assign", "--namespace"]
    assert words[words.index("--preview-sha256") + 1] == HASH
    assert words[words.index("--access") + 1] == "namespace"
    assert words[words.index("--item") + 1] == "page-1"
    assert [w for w in words if w in ("--mining", "--no-mining")] == switch


@pytest.mark.parametrize(
    ("decisions", "line"),
    [
        (
            {"move": 1, "retire": 1},
            "1 decision a person confirmed moves into docs with its id; 1 unreviewed decision"
            " is removed and mined again from the copies in docs.",
        ),
        (
            {"move": 4, "retire": 3},
            "4 decisions people confirmed move into docs with their ids; 3 unreviewed"
            " decisions are removed and mined again from the copies in docs.",
        ),
        (
            {"move": 0, "retire": 3},
            "3 unreviewed decisions are removed and mined again from the copies in docs.",
        ),
        ({"move": 2, "retire": 0}, "2 decisions people confirmed move into docs with their ids."),
        ({"move": 0, "retire": 0}, None),
        (None, None),
    ],
)
def test_a_widenings_preview_says_what_becomes_of_the_decisions(
    server: _Server,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    decisions: dict[str, int] | None,
    line: str | None,
) -> None:
    """Fails when a widening's preview does not say how many decisions people confirmed
    move into the namespace and how many unreviewed ones are mined again, says a count of
    0, or prints a decisions line when the answer counts none."""
    server.refusal = {"code": "PRECONDITION_FAILED", "message": "m", "reason": "preview_required"}
    monkeypatch.setitem(PREVIEW, "decisions", decisions)
    assert run_source([*ASSIGN, "--access", "namespace"]) == 2
    lines = capsys.readouterr().err.splitlines()
    told = [entry for entry in lines if "decision" in entry]
    assert told == ([line] if line else [])


@pytest.mark.parametrize("ignored", [False, True])
def test_a_first_assignment_prints_the_switch_only_when_the_server_stored_it(
    server: _Server, capsys: pytest.CaptureFixture[str], ignored: bool
) -> None:
    """Fails when the call that makes the source does not print the switch `--mining`
    sent, or when an older server that names `mine_decisions` in `ignored_args`, and so
    stored no switch, gets that line beside its not-applied one or exits other than 1."""
    server.answer = {"created": True, "ignored_args": ["mine_decisions"] if ignored else []}
    assert run_source([*ASSIGN, "--mining"]) == (1 if ignored else 0)
    assert server.requests[0][1]["mine_decisions"] is True
    err = capsys.readouterr().err
    assert ("Decision mining: on (set by you)" in err) is not ignored
    assert ("mine_decisions" in err) is ignored


def test_a_changed_preview_says_to_preview_again_and_exits_2(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when the hash is not sent, when a `preview_changed` refusal exits other
    than 2, or when it prints anything but the sentence that asks for a new dry run."""
    server.refusal = {
        "code": "PRECONDITION_FAILED",
        "message": "changed",
        "reason": "preview_changed",
    }
    assert run_source([*ASSIGN, "--access", "namespace", "--preview-sha256", HASH]) == 2
    assert server.requests[0][1]["preview_sha256"] == HASH
    assert len(server.requests) == 1
    assert capsys.readouterr().err.strip() == (
        "what the change does has changed since its preview; run it again with --dry-run"
    )


def test_another_refusal_prints_its_line_and_exits_1(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a refusal other than a widening's is read as one."""
    server.refusal = {"code": "SOURCE_RETIRING", "message": "still being retired"}
    assert run_source([*ASSIGN, "--access", "mirrored", "--move-decisions"]) == 1
    assert len(server.requests) == 1
    assert "SOURCE_RETIRING" in capsys.readouterr().err


def _affected(n: int) -> dict[str, Any]:
    """A narrowing's preview whose `n` kept decisions change, three of them listed, the
    last a sensitive one, whose scenario is never shown."""
    listed = [
        {
            "memory_key": "decision:storage",
            "scenario": "storage retries",
            "moving": ["r1", "r2"],
            "staying": ["r3"],
            "rederive": ["r3"],
        },
        {
            "memory_key": "decision:cache",
            "scenario": "cache size",
            "moving": ["r4"],
            "staying": [],
            "rederive": [],
        },
        {
            "memory_key": "decision:payroll",
            "scenario": "",
            "moving": [],
            "staying": ["r5"],
            "rederive": ["r5"],
        },
    ][: min(n, 3)]
    decisions = {"move": 0, "retire": 0, "affected": listed, "affected_total": n}
    return {"switch": "narrow", "preview_sha256": "", "decisions": decisions}


@pytest.mark.parametrize("tty", [False, True])
@pytest.mark.parametrize(
    ("total", "more"),
    [(103, "100 more kept decisions"), (4, "1 more kept decision")],
    ids=["many past the list", "one past the list"],
)
def test_a_narrowing_that_moves_kept_decisions_lists_them_and_changes_nothing(
    server: _Server,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    tty: bool,
    total: int,
    more: str,
) -> None:
    """Fails when a narrowing whose preview lists kept decisions is sent without
    `--move-decisions`, at a terminal or not, or does not print each decision with its key
    and record ids (a sensitive one's with no scenario and no stray space), the line for
    those past the list, singular for one, the move line and that nothing was changed, and
    exit 2."""
    monkeypatch.setattr("sys.stdin.isatty", lambda: tty)
    server.previewed = _affected(total)
    assert run_source([*ASSIGN, "--access", "mirrored"]) == 2
    assert [op for op, _ in server.requests] == ["knowledge.source.worker_assign_preview"]
    assert capsys.readouterr().err.splitlines() == [
        "decision:storage storage retries: moving r1, r2; staying r3; re-derived r3",
        "decision:cache cache size: moving r4; staying none; re-derived none",
        "decision:payroll: moving none; staying r5; re-derived r5",
        f"…and {more} whose versions move or are stated again.",
        "These versions move to decisions only each document's readers see, or are stated again "
        "from the collection's other sources. Run it again with --move-decisions to apply it.",
        "Nothing was changed.",
    ]


def test_move_decisions_applies_the_narrowing_without_a_preview(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when `--move-decisions` does not send the assignment or previews first."""
    server.previewed = _affected(1)
    server.answer = {"switch": "narrow"}
    assert run_source([*ASSIGN, "--access", "mirrored", "--move-decisions"]) == 0
    [(op, _sent)] = server.requests
    assert op == "knowledge.source.worker_assign"


def test_a_narrowing_that_moves_no_kept_decision_applies_at_once(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a narrowing whose preview lists no kept decision is held back."""
    server.previewed = _affected(0)
    server.answer = {"switch": "narrow"}
    assert run_source([*ASSIGN, "--access", "mirrored"]) == 0
    assert [op for op, _ in server.requests] == [
        "knowledge.source.worker_assign_preview",
        "knowledge.source.worker_assign",
    ]


def test_a_dry_run_prints_the_switch_and_its_hash(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a dry run of a widening does not name it, its counts and its hash, or
    does not exit 0; and when an assign without --access sends one."""
    assert run_source([*ASSIGN, "--access", "namespace", "--dry-run"]) == 0
    out = capsys.readouterr().out
    assert "This widens who reads the copies" in out
    assert f"preview_sha256: {HASH}" in out
    assert "--preview-sha256" in out and "Nothing was written." in out
    assert run_source([*ASSIGN, "--dry-run"]) == 0
    assert "access" not in server.requests[-1][1]


def test_a_narrowing_names_who_loses_reach_and_the_decisions_it_keeps() -> None:
    """Fails when a narrowing's preview prints no line of the grant subjects who lose
    reach, does not say when more do than it names, or leaves out the decisions it keeps;
    or when an older server's answer, which carries neither, is printed as one where no
    subject loses reach."""
    narrow = {"switch": "narrow", "copies": 7, "decisions": {"move": 2}}
    lines = cli._switch_lines(
        {**narrow, "losing_reach": ["group:eng", "person:ann"], "losing_reach_truncated": True},
        "docs",
    )
    assert lines[2] == (
        "Loses reach: group:eng, person:ann and others you cannot see. Each then reads only "
        "the items whose list names them."
    )
    assert lines[3] == "Decisions kept: 2."
    none = {"switch": "narrow", "losing_reach": [], "decisions": {"move": 0}}
    assert cli._switch_lines(none, "docs")[2:] == [
        "Loses reach: no grant subject you can see. Each then reads only the items whose "
        "list names them.",
        "Decisions kept: 0.",
    ]
    assert cli._switch_lines({"switch": "narrow", "copies": 7}, "docs")[2:] == []


def test_the_identity_options_are_sent_only_when_given(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when `--identity-stream` or `--identity-kind` is not sent to the assignment
    and its preview, when an assign without them sends either (an assigned source keeps
    its own), or when a confirming command drops them."""
    assert run_source([*ASSIGN, "--identity-stream", "--identity-kind", "staff"]) == 0
    assert server.requests[-1][1]["identity_stream"] is True
    assert server.requests[-1][1]["identity_kind"] == "staff"
    assert run_source([*ASSIGN, "--no-identity-stream", "--dry-run"]) == 0
    assert server.requests[-1][0] == "knowledge.source.worker_assign_preview"
    assert server.requests[-1][1]["identity_stream"] is False
    assert "identity_kind" not in server.requests[-1][1]
    assert run_source(ASSIGN) == 0
    assert {"identity_stream", "identity_kind"}.isdisjoint(server.requests[-1][1])
    capsys.readouterr()
    assert run_source([*ASSIGN, "--access", "namespace", "--identity-stream", "--dry-run"]) == 0
    (confirm,) = [
        line for line in capsys.readouterr().out.splitlines() if line.startswith("To confirm: ")
    ]
    assert "--identity-stream" in shlex.split(confirm.removeprefix("To confirm: "))


def test_the_owner_fields_are_sent_only_when_given(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a run without --owner-webhook or --derived sends either, which would
    clear what the source's card holds, when one with them sends other values, or when
    the confirming command a dry run prints leaves them out."""
    assert run_source([*ASSIGN, "--dry-run"]) == 0
    assert not {"owner_webhook", "derived"} & set(server.requests[-1][1])
    sent = [*ASSIGN, "--owner-webhook", "", "--derived", "true", "--access", "namespace"]
    assert run_source([*sent, "--dry-run"]) == 0
    assert (server.requests[-1][1]["owner_webhook"], server.requests[-1][1]["derived"]) == (
        "",
        True,
    )
    confirm = [
        line for line in capsys.readouterr().out.splitlines() if line.startswith("To confirm: ")
    ][-1]
    words = shlex.split(confirm.removeprefix("To confirm: "))
    assert words[words.index("--owner-webhook") + 1] == ""
    assert words[words.index("--derived") + 1] == "true"


# A new mail source every reader of the namespace would read: no switch and no copy.
WIDE_MAIL = {**PREVIEW, "created": True, "switch": "", "copies": 0, "access_stale": 0}
SENDERS = ["--external-senders", "exclude", "--sender-exclusion", "@vendor.example"]
SENDERS += ["--sender-exclusion", "bot@example.net", "--automated-senders", "include"]
SENDERS += ["--attachment-names", "off"]
MAIL = ["--shape", "email_thread", "--mailbox", "help@example.com", "--access", "namespace"]


def _confirm(text: str) -> list[str]:
    """The words of the one confirming command `text` prints."""
    (line,) = [line for line in text.splitlines() if line.startswith("To confirm: ")]
    return shlex.split(line.removeprefix("To confirm: "))


def test_a_refused_namespace_mail_source_prints_its_readers_and_keeps_its_sender_options(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a new mail source every reader of the namespace would read is refused
    without saying that it widens who reads its threads and how many people then read
    them, or when the confirming command sends other than the refused call:
    a dropped sender option would store the source with the defaults and none of the
    exclusions, read by every reader of the namespace."""
    server.preview = WIDE_MAIL
    server.refusal = {
        "code": "PRECONDITION_FAILED",
        "message": "widening needs a preview",
        "reason": "preview_required",
    }
    assert run_source([*ASSIGN, *MAIL, *SENDERS]) == 2
    refused = server.requests[0][1]
    lines = capsys.readouterr().err.splitlines()
    assert lines[:2] == [
        "This widens who reads the copies: every reader of docs reads each thread, not only "
        "its mailbox's delegates or members, once you confirm.",
        "Readers then: 3 people, through grants on the namespace and the collections above it.",
    ]
    assert not [line for line in lines if line.startswith("Copies now")]
    words = _confirm("\n".join(lines))
    server.refusal = None
    assert run_source(words[3:]) == 0
    assert server.requests[-1] == (
        "knowledge.source.worker_assign",
        refused | {"preview_sha256": HASH},
    )


@pytest.mark.parametrize("created", [True, False])
def test_a_dry_run_of_a_namespace_mail_source_prints_its_readers_and_a_clear(
    server: _Server, capsys: pytest.CaptureFixture[str], created: bool
) -> None:
    """Fails when a dry run of a mail source every reader of the namespace would read, a
    new one or an assigned namespace source it makes one, does not say so with the people
    who then read it, or its confirming command drops a clear of the sender exclusions."""
    server.preview = {**WIDE_MAIL, "created": created}
    assert run_source([*ASSIGN, *MAIL, "--clear-sender-exclusions", "--dry-run"]) == 0
    out = capsys.readouterr().out
    assert "This widens who reads the copies: every reader of docs reads each thread" in out
    readers = (
        "Readers then: 3 people, through grants on the namespace and the collections above it."
    )
    assert readers in out.splitlines()
    assert "--clear-sender-exclusions" in _confirm(out)


def test_the_access_lines_name_each_non_zero_count() -> None:
    """Fails when a line names a zero or absent count, or a source with none."""
    sources = [
        {"name": "notes", "access_stale": 4, "access_missing": 2, "withheld_n1": 1},
        {"name": "decks", "access_stale": 0, "access_missing": 3, "withheld_n1": 0},
        {"name": "wiki", "access_stale": 0, "access_missing": 0, "withheld_n1": 0},
        {"name": "plain"},
    ]
    assert cli._access_lines(sources) == [
        "notes: 4 copies withheld because their access list is older than its bound; "
        "2 documents not stored because they have no usable list; 1 kept back by the worker",
        "decks: 3 documents not stored because they have no usable list",
    ]
