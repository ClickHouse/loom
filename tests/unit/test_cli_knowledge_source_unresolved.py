"""`loom knowledge source list --unresolved [--json]`: each source's unresolved references
in words, or the answer as JSON, against a fake server; nothing on standard output for an
answer that did not apply `unresolved` or that holds no report for the caller."""

from __future__ import annotations

import copy
import json
from typing import Any

import pytest

from server.cli._client import not_applied_line
from tests.unit.cli_notes import NOTED, NOTES
from tests.unit.knowledge_source_cli import answer_every_call, run_source

LIST = ["list", "--namespace", "eng", "--org", "acme"]
UNRESOLVED = [*LIST, "--unresolved"]


def _source(name: str, **report: Any) -> dict[str, Any]:
    """A source's entry with its report: one checked link that resolves, unless `report`
    says otherwise."""
    held = {"links": 1, "unresolved": 0, "unresolvable": 0, "groups": [], "truncated": False}
    return {"name": name, "unresolved": held | {"checked_at": None, "complete": True} | report}


# A source with five links to one missing issue and thirty to a scheme it declares
# unresolvable, as a namespace admin is answered once the links were walked.
TRACKER = _source(
    "tracker_b",
    links=35,
    unresolved=5,
    unresolvable=30,
    groups=[
        {
            "relation": "fixed_by",
            "scheme": "issue",
            "container": "issue://example/app",
            "links": 5,
            "unresolved": 5,
            "unresolvable": 0,
            "samples": ["issue://example/app/99"],
        },
        {
            "relation": "mentions",
            "scheme": "legacy",
            "container": "legacy://archive",
            "links": 30,
            "unresolved": 0,
            "unresolvable": 30,
            "samples": [],
        },
    ],
    checked_at="2026-12-17T10:04:00Z",
)
ANSWER: dict[str, Any] = {"sources": [TRACKER], "applied": []}
REPORT = [
    "tracker_b: 5 unresolved of 35 links; 30 to schemes declared unresolvable, counted apart "
    "(checked 2026-12-17 10:04 UTC)",
    "  fixed_by · issue · issue://example/app: 5 unresolved",
    "    issue://example/app/99",
    "  mentions · legacy · legacy://archive: 0 unresolved, 30 declared unresolvable",
]
# What a namespace's writer is answered: the plain list, with the field named in `applied`.
NOT_ADMIN: dict[str, Any] = {
    "sources": [{"name": "tracker_b"}],
    "applied": [
        {"field": "unresolved", "requested": True, "served": False, "reason": "admin_only"}
    ],
}


def test_the_report_prints_in_words_and_the_list_sends_the_field(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when the flag does not send `unresolved: true`, or a count, group or sample of
    the answer is not printed as served."""
    sent = answer_every_call(monkeypatch, 200, ANSWER)
    assert run_source(UNRESOLVED) == 0
    assert sent == [
        {"op": "knowledge.source.list", "org": "acme", "namespace": "eng", "unresolved": True}
    ]
    printed = capsys.readouterr()
    assert printed.out.splitlines() == REPORT
    assert printed.err == ""


def test_json_prints_the_answer(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    answer_every_call(monkeypatch, 200, ANSWER)
    assert run_source([*UNRESOLVED, "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == ANSWER


@pytest.mark.parametrize("as_json", [False, True], ids=["words", "json"])
def test_an_older_server_prints_nothing_and_exits_1(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], as_json: bool
) -> None:
    """Fails when the plain list of a server that ignored the field reads as sources with
    nothing unresolved on standard output."""
    answer_every_call(
        monkeypatch, 200, {"sources": [{"name": "tracker_b"}], "ignored_args": ["unresolved"]}
    )
    assert run_source([*UNRESOLVED, "--json"] if as_json else UNRESOLVED) == 1
    printed = capsys.readouterr()
    assert printed.out == ""
    assert printed.err.splitlines() == [not_applied_line(["unresolved"])]


@pytest.mark.parametrize("as_json", [False, True], ids=["words", "json"])
def test_a_caller_answered_no_report_is_told_only_admins_read_it(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], as_json: bool
) -> None:
    answer_every_call(monkeypatch, 200, NOT_ADMIN)
    assert run_source([*UNRESOLVED, "--json"] if as_json else UNRESOLVED) == 1
    printed = capsys.readouterr()
    assert printed.out == ""
    assert printed.err.splitlines() == [
        "only a namespace admin reads unresolved references: the server answered none for "
        "this caller"
    ]


def test_a_refusal_prints_one_line_and_a_bad_flag_exits_2(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    answer_every_call(
        monkeypatch, 403, {"detail": {"code": "AUTH_INSUFFICIENT", "message": "refused"}}
    )
    assert run_source(UNRESOLVED) == 1
    printed = capsys.readouterr()
    assert printed.out == ""
    assert len(printed.err.splitlines()) == 1
    assert printed.err.startswith("knowledge.source.list → ")
    with pytest.raises(SystemExit) as refused:
        run_source([*UNRESOLVED, "--zz-no-such-flag"])
    assert refused.value.code == 2


@pytest.mark.parametrize("view", ["--progress", "--unread", "--presentable"])
def test_another_table_beside_the_flag_exits_2_before_any_call(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], view: str
) -> None:
    """Fails when `--unresolved` beside `--progress`, `--unread` or `--presentable` prints
    one of them and drops the other."""
    sent = answer_every_call(monkeypatch, 200, ANSWER)
    assert run_source([*UNRESOLVED, view]) == 2
    assert sent == []
    printed = capsys.readouterr()
    assert printed.out == ""
    assert printed.err.splitlines() == [
        "--unresolved goes without --progress, --unread or --presentable"
    ]


def test_server_strings_print_on_their_own_line(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a name, a group's words, a sample or a count can break its line or move
    the cursor: a count that is not a non-negative int reads 0."""
    tracker = copy.deepcopy(TRACKER)
    tracker["name"] = "tracker\nb"
    tracker["unresolved"]["unresolved"] = "\x1b]52;c;eA==\x07"
    group = tracker["unresolved"]["groups"][0]
    group["container"] = "issue://example/\x1bapp"
    group["samples"] = ["issue://example/app/99\nforged: 0 unresolved", "issue://\x1b[2Jx"]
    group["unresolved"], group["unresolvable"] = None, -3
    answer_every_call(monkeypatch, 200, {"sources": [tracker]})
    assert run_source(UNRESOLVED) == 0
    out = capsys.readouterr().out
    assert "\x1b" not in out
    assert "\x07" not in out
    lines = out.splitlines()
    assert lines[0].startswith("tracker b: 0 unresolved of 35 links; 30 to schemes")
    assert lines[1:4] == [
        "  fixed_by · issue · issue://example/ app: 0 unresolved",
        "    issue://example/app/99 forged: 0 unresolved",
        "    issue:// [2Jx",
    ]


def test_an_empty_scheme_or_container_prints_in_words(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a group whose addresses have no scheme or no container prints an empty
    field between two separators."""
    tracker = copy.deepcopy(TRACKER)
    group = tracker["unresolved"]["groups"][0]
    group["scheme"], group["container"], group["samples"] = "", "", ["/99"]
    answer_every_call(monkeypatch, 200, {"sources": [tracker]})
    assert run_source(UNRESOLVED) == 0
    assert capsys.readouterr().out.splitlines()[1:3] == [
        "  fixed_by · (no scheme) · (no container): 5 unresolved",
        "    /99",
    ]


@pytest.mark.parametrize("flags", [[], ["--json"]], ids=["plain", "json"])
def test_without_the_flag_the_list_is_the_answer_as_json(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], flags: list[str]
) -> None:
    answer = {"sources": [{"name": "tracker_b", "kind": "linear"}]}
    sent = answer_every_call(monkeypatch, 200, answer)
    assert run_source([*LIST, *flags]) == 0
    assert sent == [{"op": "knowledge.source.list", "org": "acme", "namespace": "eng"}]
    assert json.loads(capsys.readouterr().out) == answer


def test_the_answers_notes_follow_the_words_once(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    answer_every_call(monkeypatch, 200, ANSWER | NOTED)
    assert run_source(UNRESOLVED) == 0
    printed = capsys.readouterr()
    assert printed.out.splitlines() == REPORT
    assert printed.err == NOTES


@pytest.mark.parametrize(
    ("entry", "line"),
    [
        # A source whose links are not checked is answered without a report.
        ({"name": "chat"}, "chat: not reported"),
        (_source("wiki", links=0, checked_at="2026-12-17T10:04:00Z"), "wiki: no checked links"),
        (_source("wiki", links=0, complete=False), "wiki: no links checked yet"),
        # A count that is not a non-negative int reads 0.
        (_source("wiki", links=None, unresolved=None), "wiki: no checked links"),
        # Checked links with no lap of the rechecks ended yet: a result with no time.
        (_source("wiki"), "wiki: 0 unresolved of 1 link"),
        (
            _source("wiki", links=12, unresolved=2, complete=False),
            "wiki: 2 unresolved of 12 links; still checking, links not checked yet are in no count",
        ),
    ],
    ids=["not-reported", "no-checked-links", "none-checked-yet", "null-count", "no-lap", "walking"],
)
def test_each_report_state_has_its_head_line(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    entry: dict[str, Any],
    line: str,
) -> None:
    """Fails when a source with no report, no checked link, links not walked yet or no check
    time reads as one whose checked links all resolve at a time."""
    answer_every_call(monkeypatch, 200, {"sources": [entry], "applied": []})
    assert run_source(UNRESOLVED) == 0
    assert capsys.readouterr().out.splitlines() == [line]


def test_more_groups_than_listed_say_so(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    tracker = copy.deepcopy(TRACKER)
    tracker["unresolved"]["truncated"] = True
    answer_every_call(monkeypatch, 200, {"sources": [tracker]})
    assert run_source(UNRESOLVED) == 0
    assert capsys.readouterr().out.splitlines() == [
        *REPORT,
        "  more groups than shown: the largest are listed",
    ]


def test_a_namespace_with_no_source_says_so(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    answer_every_call(monkeypatch, 200, {"sources": [], "applied": []})
    assert run_source(UNRESOLVED) == 0
    assert capsys.readouterr().out == "no sources in eng\n"
