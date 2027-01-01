"""A report can mention another class without requesting its source."""

from __future__ import annotations

from unittest.mock import AsyncMock, Mock

import pytest
from loom.code import CodeClient
from loom.file_catalog import FileCatalog
from loom.file_selection import shortlist, tool_files

from tests.unit.test_sdk_file_java_conditions import _catalog as _java_catalog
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


_CONTRAST = "My TicketLog shows two entries, but the screen displays one. "


@pytest.mark.parametrize(
    "query",
    [
        _CONTRAST + _ACTION,
        "My TicketLog shows two entries in the list, but the screen displays one on a slow link. "
        "Where does AccountData load the balance before sending the response?",
        _CONTRAST + "Which method in AccountData loads the balance?",
        "My client sends bytes even for HEAD, but the balance is stale in my TicketLog test. "
        "Can you point me to the part of AccountData that loads the balance?",
        "My client sends the update over HTTP, but the balance is stale in my TicketLog test. "
        "Can you point me to the part of AccountData that loads the balance?",
    ],
)
def test_a_two_name_catalog_hit_can_describe_one_requested_class(query: str) -> None:
    rows, _ = _evidence(_DATA)
    catalog = _catalog(rows)
    assert catalog.shortlist(query, expected_commit=_PIN) == (_TWO,)
    assert catalog.shortlist(query, expected_commit="e" * 40) == ()
    assert catalog.source_paths_for(query, expected_commit=_PIN) == ()
    reader = Mock(side_effect=AssertionError)
    deferred = catalog.defer_sources(reader, expected_commit=_PIN)
    local = catalog.with_sources(_DATA, expected_commit=_PIN)
    assert deferred and local
    for source in (deferred, local):
        assert source.shortlist(query, expected_commit=_PIN) == (_TWO,)
    reader.assert_not_called()


@pytest.mark.parametrize(
    "lead",
    [
        "My TicketLog shows two entries, but the screen displays one "
        "so the TicketLog snippet belongs in your reply. ",
        "My TicketLog shows two entries, but the screen displays one so the log is vital. ",
        "The TicketLog writer belongs in the response as the entries differ only in price. ",
        "The TicketLog writer is vital as the entries differ only in price. ",
        "My TicketLog shows two entries on main, but the screen displays one. ",
        "My TicketLog shows two entries on HEAD, but the screen displays one. ",
        "My TicketLog shows one on main, but the screen displays one. ",
        "My TicketLog shows two entries on the latest commit, but the screen displays one. ",
        "My TicketLog shows two entries in the billing directory, but the screen displays one. ",
        "My TicketLog shows two entries for HEAD, but the screen displays one. ",
        "Two entries in a collection of TicketLog events differ only on main. ",
        "Two entries in a collection of TicketLog events differ only in package. ",
        "My request is for the TicketLog file, but the UI is optional. ",
        "My primary target is TicketLog, but the UI is optional. ",
        "My task is locating TicketLog, but the UI is out of scope. ",
        "The UI shows two entries, but the screen displays one so the TicketLog path is essential. ",
        "My TicketLog shows two entries, but the screen displays one so the first is essential. ",
        "My TicketLog shows two entries on a release branch, but the screen displays one. ",
        "The UI shows one entry, but my goal is locating TicketLog. ",
        "The TicketLog reports are needed. ",
        "The TicketLog reports are to be provided. ",
        "The TicketLog reports are required as well. ",
        "I want the TicketLog reports. ",
        "The TicketLog reports should be included too. ",
        "The TicketLog reports must appear. ",
        "Review the TicketLog reports. ",
        "The TicketLog shows two entries, but also include its file. ",
        "My TicketLog shows an error and I need the source. ",
    ],
)
def test_a_request_in_the_report_keeps_its_own_class(lead: str) -> None:
    rows, _ = _evidence(_DATA)
    assert _catalog(rows).shortlist(lead + _ACTION, expected_commit=_PIN) == (_ONE, _TWO)


@pytest.mark.parametrize(
    "question",
    [
        "Can you show me the part of AccountData that loads the balance "
        "before showing me the log writer?",
        "Can you show me the part of AccountData that loads the balance "
        "after you show me the log writer?",
        "Can you show me the part of AccountData that loads the balance "
        "followed immediately by the log writer?",
        "Can you show me the part of AccountData that loads the balance versus the log writer?",
        "Where does AccountData load the balance across revisions?",
        "Where does AccountData load the balance for the latest release?",
        "Where does AccountData load earlier releases?",
        "Can you show me the part of AccountData that loads the balance "
        "compared to the log writer?",
        "Can you show me the part of AccountData that loads the balance "
        "prior to showing the log writer?",
        "Where does AccountData load the balance before listing the log writer?",
        "Can you show me the part of AccountData that loads the balance "
        "before walking through the log writer?",
        "Can you show me the part of AccountData that loads the balance "
        "after explaining the log writer?",
        "Can you show me the part of AccountData that loads the balance "
        "before displaying the log writer?",
        "Can you show me both the part of AccountData that loads the balance "
        "as well as the log writer?",
        "Which file contains the AccountData balance check together with the log writer?",
        "Where does AccountData load the balance as well as the printer?",
        "Where does AccountData load the balance from the first class?",
        "Can you show me the part of AccountData that loads the balance "
        "next to the code for that log?",
        "Can you show me the part of AccountData that loads the balance "
        "as  well as the log writer?",
        "Where does AccountData load the balance in the billing folder?",
        "Where does AccountData load the balance on the billing branch?",
        "Can you show me the part of AccountData that loads the balance "
        "side by side with that logger?",
        "Can you show me the part of AccountData that loads the balance together with the first "
        "class?",
        "Which file contains the AccountData method and the previous class?",
        "Which file contains the AccountData method and its callers?",
        "Where does AccountData load the balance and where is it printed?",
        "Which method in AccountData decides to show both files?",
        "Which file contains the AccountData comparison or its caller?",
        "Where does AccountData load the balance from the other class?",
        "Which file contains the AccountData source and how can I find the first class?",
    ],
)
def test_an_extra_question_or_reference_cannot_narrow_the_pair(question: str) -> None:
    rows, _ = _evidence(_DATA)
    assert _catalog(rows).shortlist(_CONTRAST + question, expected_commit=_PIN) == (_ONE, _TWO)


@pytest.mark.parametrize("index", [0, 1])
def test_both_catalog_entries_must_name_classes(index: int) -> None:
    rows, _ = _evidence(_DATA)
    rows[index]["declarations"][0]["kind"] = "function"
    assert _catalog(rows).shortlist(_CONTRAST + _ACTION, expected_commit=_PIN) == (_ONE, _TWO)


def test_a_class_request_that_needs_a_source_check_keeps_that_check() -> None:
    rows, _ = _evidence(_DATA)
    query = (
        "My client sends the update, but the balance stays stale in my TicketLog test. "
        "Can you point me to the part of AccountData that loads the balance?"
    )
    assert not _catalog(rows).shortlist(query, expected_commit=_PIN)


_LOG, _ACCOUNT = "src/TicketLog.java", "src/AccountData.java"


def _accounts(member: str, extra: str = "") -> FileCatalog:
    return _java_catalog(
        {
            _LOG: """class TicketLog {
    TicketLog() {}
    boolean same(AccountData a, AccountData b) { return a.id == b.id; }
}""",
            _ACCOUNT: """class AccountData {
    int id;
    AccountData() {}
    int loadBalance() { return id; }
"""
            + member
            + "\n}\n"
            + extra,
        }
    )


@pytest.mark.parametrize("kind", ["constructor", "conflict"])
def test_a_constructor_can_share_the_only_class_name(kind: str) -> None:
    extra = "class Other { void AccountData() {} }" if kind == "conflict" else ""
    catalog = _accounts("", extra)
    choice = catalog.shortlist(_CONTRAST + _ACTION, expected_commit=catalog.commit)
    assert choice == ((_ACCOUNT,) if kind == "constructor" else (_LOG, _ACCOUNT))


@pytest.mark.parametrize(
    "question",
    [
        "Which file contains the AccountData import?",
        "Which file contains the AccountData call site that loads the balance?",
        "Where does AccountData get instantiated?",
        "Where does AccountData instantiation occur?",
        "Where does AccountData type checking happen?",
        "Where does AccountData creation take place?",
        "Where does AccountData first get imported?",
        "Can you show me where AccountData instances are created?",
        "Can you show me where AccountData imports occur?",
        "Which file contains the AccountData check that the log writer performs?",
        "Which file contains the AccountData check that the log performs?",
        "Where does AccountData as an import appear?",
        "Where does AccountData as a parameter appear?",
        "Where does AccountData fail the type check?",
        "Where does AccountData trigger the exception?",
        "Which file contains the AccountData check that returns the receipt?",
        "Which file contains the AccountData validation that rejects invalid receipts?",
        "Can you show me where AccountData is imported?",
        "Can you show me where AccountData was called?",
    ],
)
def test_a_reference_in_the_other_file_is_not_an_operation_by_the_class(question: str) -> None:
    src = {
        **_DATA,
        _ONE: """class TicketLog:
    def store_receipt(self, receipt):
        from .west import AccountData
        if isinstance(receipt, AccountData):
            return receipt
        return AccountData().load_balance(receipt)
""",
    }
    rows, _ = _evidence(src)
    catalog = _catalog(rows)
    local = catalog.with_sources(src, expected_commit=_PIN)
    assert local
    for obj in (catalog, local):
        assert obj.shortlist(_CONTRAST + question, expected_commit=_PIN) == (_ONE, _TWO)


@pytest.mark.parametrize("method", ["__eq__", "load_balance", "other", "outside", "duplicate"])
def test_a_comparison_needs_the_class_equality_method(method: str) -> None:
    src = {
        **_DATA,
        _TWO: """class AccountData:
    def __eq__(self, other):
        return self.id == other.id
""",
    }
    if method == "load_balance":
        src = dict(_DATA)
    rows, _ = _evidence(src)
    owner, member = rows[1]["declarations"]
    if method == "other":
        member["qualified_name"] = "src.west::Other::__eq__"
    elif method == "outside":
        owner["end_line"] = member["start_line"]
    elif method == "duplicate":
        rows[1]["declarations"].append(member.copy())
    query = (
        "Two entries in a collection of TicketLog events differ only in price. "
        "Which file contains the AccountData comparison that treats them as equal?"
    )
    catalog = _catalog(rows)
    local = catalog.with_sources(src, expected_commit=_PIN)
    assert local
    read = Mock(side_effect=AssertionError)
    deferred = catalog.defer_sources(read, expected_commit=_PIN)
    assert deferred
    for target in (catalog, local, deferred):
        assert target.shortlist(query, expected_commit=_PIN) == (
            (_TWO,) if method == "__eq__" else (_ONE, _TWO)
        )
        assert not target.shortlist(query, expected_commit="e" * 40)
    read.assert_not_called()


_COMPARISON = (
    "Two entries in a collection of TicketLog events differ only in price. "
    "Which file contains the AccountData comparison that can treat them as equal?"
)
_EQUALS = "public boolean equals(Object o) { return o instanceof AccountData a && id == a.id; }"


@pytest.mark.parametrize("member", [_EQUALS, "", _EQUALS.replace("equals", "consistent")])
def test_an_equality_method_can_use_java_member_names(member: str) -> None:
    catalog = _accounts(member)
    paths = catalog.shortlist(_COMPARISON, expected_commit=catalog.commit)
    assert paths == ((_ACCOUNT,) if member == _EQUALS else (_LOG, _ACCOUNT))


@pytest.mark.parametrize(
    "member",
    [
        "Object token() {\nreturn new Object() {\n" + _EQUALS + "\n};\n}",
        "class Token {\n" + _EQUALS + "\n}",
        "Object token() {\nclass Token {\n" + _EQUALS + "\n}\nreturn new Token();\n}",
    ],
)
def test_an_enclosing_declaration_rules_out_a_direct_equality_method(member: str) -> None:
    catalog = _accounts(member)
    assert catalog.shortlist(_COMPARISON, expected_commit=catalog.commit) == (_LOG, _ACCOUNT)


@pytest.mark.parametrize("path", ["src/west.py", "src/west.java"])
def test_a_class_qualified_under_another_module_cannot_narrow_the_pair(path: str) -> None:
    rows, _ = _evidence(_DATA)
    rows[1]["path"] = path
    owner, member = rows[1]["declarations"]
    owner["qualified_name"] = "src.east::AccountData"
    separator = "." if path.endswith(".java") else "::"
    member["qualified_name"] = owner["qualified_name"] + separator + member["name"]
    assert _catalog(rows).shortlist(_CONTRAST + _ACTION, expected_commit=_PIN) == (_ONE, path)
