"""A report can mention another class without requesting its source."""

from __future__ import annotations

from unittest.mock import AsyncMock, Mock

import pytest
from loom.code import CodeClient
from loom.file_selection import shortlist, tool_files

from tests.unit.test_sdk_file_preview_owners import (
    _ASK,
    _FILES,
    _ONE,
    _PIN,
    _TWO,
    _catalog,
    _evidence,
)

_DATA = {
    k: v.replace("Ticket", "TicketLog").replace("Account", "AccountData") for k, v in _FILES.items()
}
_REPORT = "The TicketLog shows an old balance after AccountData refreshes. "
_ACTION = "Where does AccountData load the balance?"
_SINGLE = _REPORT + _ACTION
_PAIR = _ASK.replace("Ticket", "TicketLog").replace("Account", "AccountData")


@pytest.mark.parametrize(
    "question",
    [
        _SINGLE,
        "TicketLog shows a stale balance. " + _ACTION,
        "The TicketLog and AccountData disagree. " + _ACTION,
        "TicketLog and AccountData disagree. " + _ACTION,
        "The TicketLog and AccountData classes disagree. " + _ACTION,
        "The TicketLog balance was stale. " + _ACTION,
        _REPORT.replace("TicketLog", "`TicketLog`") + _ACTION,
        "The TicketLog shows a stale balance. " + _ACTION,
        _REPORT + "Which method in AccountData loads the balance?",
        "The AccountData balance disagrees with TicketLog. Which method in AccountData loads the balance?",
        _REPORT + "Could you tell me where AccountData loads the balance?",
    ],
)
@pytest.mark.parametrize("reverse", [True, False])
async def test_one_explicit_action_can_match_a_single_verified_owner(
    question: str, reverse: bool
) -> None:
    rows, preview = _evidence(_DATA)
    if reverse:
        preview["results"].reverse()
    catalog = _catalog(rows)
    assert not catalog.shortlist(question, expected_commit=_PIN)
    assert not shortlist(question, "code-a", preview)
    assert tool_files(question, "code-a", preview) == (None, ())
    read = Mock(side_effect=AssertionError)
    eager = catalog.with_sources(_DATA, expected_commit=_PIN)
    deferred = catalog.defer_sources(read, expected_commit=_PIN)
    assert eager and deferred
    for local in eager, deferred:
        agent = Mock(org="org")
        post = agent.transport.post = AsyncMock(return_value=preview)
        reply = await CodeClient(agent).file_selection(question, namespace="code-a", sources=local)
        assert reply.shortlist == (_TWO,)
        assert reply.preview is preview
        post.assert_awaited_once()
    read.assert_not_called()


@pytest.mark.parametrize(
    "query",
    [
        "The AccountData class in the east module disagrees with TicketLog. " + _ACTION,
        "The AccountData class under billing disagrees with TicketLog. " + _ACTION,
        _REPORT + "Where does Mailbox route the notification?",
        _REPORT + "Where does AccountData balance the load?",
        _REPORT + "Where does AccountData load the balance in the tests?",
        _REPORT + "Where does AccountData load the balance under billing?",
        _REPORT + "Where does AccountData print the statement?",
        _REPORT + "Where does AccountData never load the balance?",
        _REPORT + "Which method in AccountData loads another balance?",
        "The TicketLog shows a stale balance. Where does OtherClass load the balance?",
    ],
)
async def test_a_conflict_or_another_action_cannot_confirm_a_class(query: str) -> None:
    rows, preview = _evidence(_DATA)
    catalog = _catalog(rows)
    read = Mock(side_effect=AssertionError)
    deferred = catalog.defer_sources(read, expected_commit=_PIN)
    assert deferred
    assert not catalog.shortlist(query, expected_commit=_PIN)
    assert not shortlist(query, "code-a", preview)
    assert not await deferred._check_preview(query, "org", "code-a", preview)
    read.assert_not_called()


@pytest.mark.parametrize(
    "bad",
    ["clip", "owner", "method", "rank", "stub", "range", "commit", "org", "namespace", "role"],
)
async def test_the_single_owner_must_have_a_complete_agreeing_preview(bad: str) -> None:
    rows, preview = _evidence(_DATA)
    row = next(r for r in preview["results"] if r["path"] == _TWO)
    if bad == "clip":
        row["body"] = row["body"].splitlines()[0] + "\n"
    if bad == "owner":
        row["symbol"] = row["symbol"].replace("AccountData", "OtherClass")
    if bad == "method":
        row["symbol"] = row["symbol"].replace("load_balance", "store_receipt")
    if bad == "rank":
        row["via"] = "lexical"
    if bad == "stub":
        row["body"] = row["body"].replace("return record.read()", "pass")
    if bad == "range":
        rows[1]["declarations"][1]["end_line"] += 1
    if bad == "commit":
        preview["as_of"]["commit"] = "b" * 40
        for hit in preview["results"]:
            hit["next"] = "code.read expected_commit=" + "b" * 40
    if bad == "role":
        row["kind"] = "class_skeleton"
    read = Mock(side_effect=AssertionError)
    local = _catalog(rows).defer_sources(read, expected_commit=_PIN)
    assert local
    assert not await local._check_preview(
        _SINGLE,
        "other" if bad == "org" else "org",
        "other" if bad == "namespace" else "code-a",
        preview,
    )
    read.assert_not_called()


@pytest.mark.parametrize("query", [_PAIR, _REPORT + _PAIR])
def test_two_explicitly_requested_classes_keep_both_locations(query: str) -> None:
    rows, preview = _evidence(_DATA)
    assert _catalog(rows).shortlist(query, expected_commit=_PIN) == (_ONE, _TWO)
    assert set(shortlist(query, "code-a", preview)) == {_ONE, _TWO}


@pytest.mark.parametrize(
    "lead",
    [
        "Show the",
        "Open",
        "Inspect the",
        "I require",
        "We request the",
        "I ask for",
        "We wish to see",
        "I need",
        "Review",
        "Read",
        "List",
    ],
)
def test_a_separate_request_for_the_first_class_preserves_both_paths(lead: str) -> None:
    rows, preview = _evidence(_DATA)
    query = f"{lead} TicketLog. " + _ACTION
    assert _catalog(rows).shortlist(query, expected_commit=_PIN) == (_ONE, _TWO)
    assert set(shortlist(query, "code-a", preview)) == {_ONE, _TWO}


@pytest.mark.parametrize(
    "question",
    [
        "Which method in AccountData doesn't load the balance?",
        "Where does AccountData load the balance under billing/v2?",
        "Where does AccountData load the balance and cache it?",
        "Where does `AccountData` load the balance?",
    ],
)
def test_a_complex_action_on_one_named_class_cannot_request_the_pair(question: str) -> None:
    rows, preview = _evidence(_DATA)
    query = _REPORT + question
    assert not _catalog(rows).shortlist(query, expected_commit=_PIN)
    assert not shortlist(query, "code-a", preview)
    assert tool_files(query, "code-a", preview) == (None, ())


@pytest.mark.parametrize(
    "report",
    [
        "The AccountData class from the billing checkout disagrees with TicketLog.",
        "The billing AccountData class disagrees with TicketLog.",
        "The AccountData class on main disagrees with TicketLog.",
        "The AccountData class on HEAD disagrees with TicketLog.",
        "The AccountData class as of HEAD disagrees with TicketLog.",
        "The AccountData class as of main disagrees with TicketLog.",
        "The AccountData class as  of main disagrees with TicketLog.",
        "The AccountData class as-of main disagrees with TicketLog.",
        "The AccountData class on the release branch disagrees with TicketLog.",
        "The AccountData class on another revision disagrees with TicketLog.",
        "The AccountData class from the missing tree disagrees with TicketLog.",
    ],
)
def test_another_directory_in_the_report_limits_the_answer(report: str) -> None:
    files = {"billing/east.py" if p == _ONE else p: body for p, body in _DATA.items()}
    rows, preview = _evidence(files)
    local = _catalog(rows).with_sources(files, expected_commit=_PIN)
    assert local
    assert not local._check_preview(report + " " + _ACTION, "org", "code-a", preview)


@pytest.mark.parametrize("name", ["TicketLog2", "Ticket_Log"])
def test_an_identifier_in_the_report_can_contain_digits_or_underscores(name: str) -> None:
    data = {p: s.replace("TicketLog", name) for p, s in _DATA.items()}
    rows, preview = _evidence(data)
    query = _SINGLE.replace("TicketLog", name)
    assert not _catalog(rows).shortlist(query, expected_commit=_PIN)
    assert not shortlist(query, "code-a", preview)
    assert tool_files(query, "code-a", preview) == (None, ())
    preview["results"] = [row for row in preview["results"] if row["path"] == _TWO]
    local = _catalog(rows).with_sources(data, expected_commit=_PIN)
    assert local and local._check_preview(query, "org", "code-a", preview) == (_TWO,)


@pytest.mark.parametrize("path", [_TWO, _ONE])
async def test_a_single_row_can_only_support_its_own_class(path: str) -> None:
    rows, preview = _evidence(_DATA)
    preview["results"] = [row for row in preview["results"] if row["path"] == path]
    catalog = _catalog(rows)
    read = Mock(side_effect=AssertionError)
    local = catalog.defer_sources(read, expected_commit=_PIN)
    assert local
    assert await local._check_preview(_SINGLE, "org", "code-a", preview) == (
        (_TWO,) if path == _TWO else ()
    )
    assert not await local._check_preview(_PAIR, "org", "code-a", preview)
    read.assert_not_called()


@pytest.mark.parametrize(
    "request_text",
    [
        "The TicketLog source must be included.",
        "The TicketLog source should be shown first.",
        "The TicketLog source is required.",
        "The declaration of TicketLog.",
        "The TicketLog declaration comes first.",
        "TicketLog first.",
        "The TicketLog code is a requirement.",
        "The TicketLog balance.",
        "The TicketLog.",
        "The TicketLog class.",
        "The TicketLog methods.",
        "The TicketLog fields.",
        "The TicketLog and AccountData classes.",
        "The TicketLog and the AccountData members.",
        "The TicketLog entries.",
        "The TicketLog status fields.",
        "The TicketLog reports page.",
        "The TicketLog printed entries.",
        "The TicketLog access methods.",
        "The TicketLog method that returns the receipt.",
        "The TicketLog which returns the receipt.",
        "The TicketLog that shows the balance.",
        "The TicketLog fields that showed the balance.",
        "The TicketLog and AccountData status fields.",
        "The TicketLog saved items.",
        "The TicketLog classes page.",
        "The TicketLog entries and the AccountData methods.",
        "The TicketLog entries, the AccountData methods.",
        "The TicketLog entries plus the AccountData methods.",
        "The TicketLog entries as well as the AccountData methods.",
        "The TicketLog entries followed by the AccountData methods.",
        "The TicketLog entries together with the AccountData methods.",
        "The TicketLog entries alongside the AccountData methods.",
        "The answer has to contain TicketLog.",
        "The reports have to cover TicketLog.",
        "The TicketLog class is to appear.",
        "The TicketLog class has to appear.",
        "The TicketLog and the AccountData.",
        "The TicketLog source has to be included.",
        "The TicketLog definition is to be shown first.",
        "TicketLog is to be provided too.",
        "TicketLog has to be listed.",
        "The TicketLog definition is needed too.",
    ],
)
def test_a_passive_request_still_asks_for_a_location(request_text: str) -> None:
    rows, preview = _evidence(_DATA)
    query = request_text + " " + _ACTION
    catalog = _catalog(rows)
    assert catalog.shortlist(query, expected_commit=_PIN) == (_ONE, _TWO)
    assert set(shortlist(query, "code-a", preview)) == {_ONE, _TWO}
    local = catalog.with_sources(_DATA, expected_commit=_PIN)
    assert local and not local._check_preview(query, "org", "code-a", preview)
