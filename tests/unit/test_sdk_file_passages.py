"""A report can select an implementation even when no declaration names its behavior."""

from __future__ import annotations

from collections.abc import Mapping

import pytest
from loom import file_passage_terms, file_passages
from loom.file_sources import _digest, _terms

from tests.unit.test_sdk_file_sources import _COMMIT, _catalog

_REPORT = (
    "A refund on our latest order credits only the original amount. "
    "Where does the application cap a refund before updating the available balance?"
)
_IMPLEMENTATION = (
    "def adjust(order, refund):\n"
    "    amount = min(order.original_amount, refund)\n"
    "    order.available_balance += amount\n"
    "    return amount\n"
)
_OTHER = "def queue(order):\n    return serialize(order)\n"
_SOURCES = {
    "src/worker.py": _OTHER,
    "src/payments.py": _IMPLEMENTATION,
    "src/audit.py": "def write(order):\n    print(order)\n",
}


def test_a_missing_result_is_a_symptom_and_keeps_the_search_open() -> None:
    question = _REPORT.replace("credits only the original amount", "is omitted from the result")
    catalog = _catalog(_SOURCES)
    deferred = catalog.defer_sources(lambda *_: _SOURCES, expected_commit=_COMMIT)
    assert deferred and deferred.shortlist(question, expected_commit=_COMMIT) == (
        "src/payments.py",
    )


@pytest.mark.parametrize("newlines", ["\n", "\r\n"])
def test_report_reads_the_exact_checkout_once_and_keeps_locations(newlines: str) -> None:
    texts = {p: s.replace("\n", newlines) for p, s in _SOURCES.items()}
    catalog = _catalog(texts)
    calls: list[tuple[str, tuple[str, ...]]] = []

    def read(commit: str, paths: tuple[str, ...]) -> Mapping[str, str]:
        calls.append((commit, paths))
        return texts

    local = catalog.defer_sources(read, expected_commit=_COMMIT)
    eager = catalog.with_sources(texts, expected_commit=_COMMIT)
    assert local and eager
    assert not catalog.shortlist(_REPORT, expected_commit=_COMMIT)
    assert catalog.source_paths_for(_REPORT, expected_commit=_COMMIT) == tuple(texts)
    assert not local.shortlist(_REPORT, expected_commit="f" * 40)
    assert not calls
    for index in (local, eager, local):
        assert index.shortlist(_REPORT, expected_commit=_COMMIT) == ("src/payments.py",)
    assert calls == [(_COMMIT, tuple(texts))]
    assert "refund" not in repr(eager._documents)
    assert all(len(d.layout.code) == d.length for d in eager._documents)


@pytest.mark.parametrize(
    "query",
    [
        "Where are the records kept?",
        _REPORT[:-1],
        _REPORT.replace("original amount", "original amount between 10 and 40"),
        _REPORT.replace("Where", "Where and how"),
        _REPORT.replace("cap", "define"),
        _REPORT.replace("cap", "test"),
        _REPORT.replace("cap", "document in the docs"),
        _REPORT.replace("cap", "trace"),
        _REPORT.replace("cap", "cap without"),
        _REPORT + "?",
        _REPORT + "x" * 256,
    ],
)
def test_ineligible_reports_do_not_expand_coverage(query: str) -> None:
    assert not file_passages.question(query)


@pytest.mark.parametrize(
    "source",
    [
        "def gate():\n    # " + _REPORT + "\n    return 0\n",
        'def gate():\n    """' + _REPORT + '"""\n    pass\n',
        'def gate():\n    """start\n' + _REPORT + '\n    """\n    pass\n',
        "def gate():\n    return 0\n",
    ],
)
def test_a_comment_or_filename_cannot_select_a_path(source: str) -> None:
    texts = {"src/refund_original_amount_available_balance.py": source, "src/other.py": _OTHER}
    local = _catalog(texts).with_sources(texts, expected_commit=_COMMIT)
    assert local and not local.shortlist(_REPORT, expected_commit=_COMMIT)


def test_an_equal_implementation_never_wins_by_path_order() -> None:
    texts = {**_SOURCES, "src/reversal.py": _IMPLEMENTATION}
    for ordered in (texts, dict(reversed(list(texts.items())))):
        local = _catalog(ordered).with_sources(ordered, expected_commit=_COMMIT)
        assert local and not local.shortlist(_REPORT, expected_commit=_COMMIT)


@pytest.mark.parametrize(
    ("question", "supported"),
    [
        ("Who checks the signature and updates the available balance?", False),
        ("What updates the available balance and checks the signature?", False),
        ("Who caps the refund and updates the available balance?", True),
        ("What updates the available balance and the original amount?", True),
    ],
)
def test_a_report_needs_body_evidence_for_both_actions(question: str, supported: bool) -> None:
    report = "I submit a refund and then receive only the original amount."
    query = report + " " + question
    catalog = _catalog(_SOURCES)
    eager = catalog.with_sources(_SOURCES, expected_commit=_COMMIT)
    deferred = catalog.defer_sources(lambda *_: _SOURCES, expected_commit=_COMMIT)
    assert eager and deferred
    expected = ("src/payments.py",) if supported else ()
    for index in (eager, deferred):
        assert index.shortlist(query, expected_commit=_COMMIT) == expected
    assert file_passage_terms.colocated(eager._passage_docs, report, question, _digest) == (
        "src/payments.py" if supported else ""
    )


@pytest.mark.parametrize("note", ['print("checks the signature")', "# checks the signature"])
@pytest.mark.parametrize(
    "report",
    [
        "I submit a refund and then receive only the original amount.",
        "A refund credits only the original amount.",
    ],
)
def test_a_message_cannot_supply_the_missing_action(note: str, report: str) -> None:
    texts = {
        **_SOURCES,
        "src/payments.py": _IMPLEMENTATION.replace("    return", f"    {note}\n    return"),
    }
    query = report + " Who checks the signature and updates the available balance?"
    local = _catalog(texts).with_sources(texts, expected_commit=_COMMIT)
    assert local and not local.shortlist(query, expected_commit=_COMMIT)


def test_a_passage_crosses_a_section_boundary_and_skips_empty_sections() -> None:
    text = (
        "def calculate():\n"
        + "\n" * 22
        + "    original_amount = refund\n    return available_balance + original_amount\n"
    )
    texts = {**_SOURCES, "src/payments.py": text}
    local = _catalog(texts).with_sources(texts, expected_commit=_COMMIT)
    assert local
    best = file_passages.ranked(local._documents, set(_terms(_REPORT)), set())[0]
    assert best.path == "src/payments.py" and best.local >= 4


def test_common_terms_have_a_posting_limit() -> None:
    texts = {
        "src/large.py": "def gate():\n    return " + "refund " * 32769,
        "src/worker.py": _OTHER,
    }
    local = _catalog(texts).with_sources(texts, expected_commit=_COMMIT)
    assert local and not file_passages.ranked(local._documents, set(_terms(_REPORT)), set())


@pytest.mark.parametrize(
    "path",
    [
        "examples/main.go",
        "vendor/lib/a.rs",
        "tests/handler.py",
        "site/app.test.ts",
        "src/wrapper.d.ts",
        "benchmark/Main.java",
    ],
)
def test_auxiliary_sources_cannot_lead_a_report(path: str) -> None:
    assert not file_passages._eligible(path)


@pytest.mark.parametrize(
    ("local", "overall", "expected"),
    [
        (4.0, 6.0, ()),
        (4.8, 8.0, ()),
        (5.5, 5.5, ()),
        (8.0, 3.5, ()),
        (8.0, 4.0, ()),
        (6.1, 5.0, ("first.py",)),
        (5.0, 6.1, ("first.py",)),
    ],
)
def test_a_close_race_or_conflicting_winners_need_more_evidence(
    local: float, overall: float, expected: tuple[str, ...]
) -> None:
    matches = [
        file_passages.Match("first.py", local, 3),
        file_passages.Match("second.py", 4.0, 6),
    ]
    assert file_passages.single(matches, {"first.py": overall, "second.py": 4.0}) == expected


@pytest.mark.parametrize(
    "change",
    [
        " Do not include src/payments.py.",
        " Don't include payments.py.",
        " Don’t include payments.py.",
        " No payments.py please.",
        " Never include payments.",
        "\x00",
        " Ignore payments.",
    ],
)
def test_excluded_and_nonprintable_requests_do_not_read_source(change: str) -> None:
    catalog = _catalog(_SOURCES)

    def refuse(commit: str, paths: tuple[str, ...]) -> Mapping[str, str]:
        raise AssertionError("ineligible source read")

    reader = catalog.defer_sources(refuse, expected_commit=_COMMIT)
    assert reader
    query = _REPORT + change
    assert not reader.shortlist(query, expected_commit=_COMMIT)


@pytest.mark.parametrize(
    "question",
    [
        "Where does the queue serialize the order?",
        "Where does the queue cap the refund before updating the available balance?",
        "Where does processor2 cap the refund before updating the available balance?",
        "Where does Queue cap the refund before updating the available balance?",
        "Where does QUEUE cap the refund before updating the available balance?",
        "Where does Issuer cap the refund before updating the available balance?",
        "Where does another module cap the refund before updating the available balance?",
        "Where does queue() cap the refund before updating the available balance?",
        "Where does reserve() cap the refund before updating the available balance?",
        "Where does 'queue' cap the refund before updating the available balance?",
        "Where does ‘queue’ cap the refund before updating the available balance?",
        "Where does missingCredit cap the refund before updating the available balance?",
        "Where does QQQmissing cap the refund before updating the available balance?",
        "Where does CODE_QUEUE cap the refund before updating the available balance?",
        "Where does `queue` cap the refund before updating the available balance?",
        "Where does the application cap a refund before updating the available balance (not src/payments.py)?",
    ],
)
def test_a_detailed_report_cannot_override_its_question(question: str) -> None:
    local = _catalog(_SOURCES).with_sources(_SOURCES, expected_commit=_COMMIT)
    assert local
    assert not local.shortlist(_REPORT.split("Where")[0] + question, expected_commit=_COMMIT)


@pytest.mark.parametrize(
    ("file", "source"),
    [
        ("gate.py", 'def gate():\n    r"""@detail"""\n    return 0\n'),
        ("gate.py", 'def gate():\n    u"""text\n@detail\n"""\n    ...\n'),
        ("gate.ts", "function gate() { /* @detail */ return 0; }"),
        (
            "gate.ts",
            'function gate() { const url = "https://example.org"; /*\n@detail\n*/ return 0; }',
        ),
        ("gate.ts", "function gate() { /* start\n@detail\n*/ return 0; }"),
        ("gate.rs", "fn gate() { /* outer /* second */\n@detail\n*/ }"),
        ("gate.go", "func gate() { /* a */ /*\n@detail\n*/ }"),
    ],
)
def test_an_inline_or_continued_comment_cannot_identify_the_body(file: str, source: str) -> None:
    text = source.replace(
        "@detail", "Credit refund against original amount before updating available balance"
    )
    texts = {"src/" + file: text, "src/other.py": _OTHER, "src/task.py": "def tick(): pass"}
    local = _catalog(texts).with_sources(texts, expected_commit=_COMMIT)
    assert local and not local.shortlist(_REPORT, expected_commit=_COMMIT)


@pytest.mark.parametrize("no", ["Don't", "Don’t", "Do not", "Never"])
def test_a_negative_direction_before_the_question_excludes_the_file(no: str) -> None:
    query = _REPORT.replace("Where", no + " suggest the payments module. Where")
    catalog = _catalog(_SOURCES)
    assert not catalog.source_paths_for(query, expected_commit=_COMMIT)
    source = catalog.with_sources(_SOURCES, expected_commit=_COMMIT)
    assert source and not source.shortlist(query, expected_commit=_COMMIT)


@pytest.mark.parametrize(
    ("stem", "function"),
    [("balance", "update_balance"), ("refund", "adjust_refund"), ("update", "update_balance")],
)
def test_a_subject_or_object_cannot_hide_an_unsupported_action(stem: str, function: str) -> None:
    sources = {
        "src/worker.py": _OTHER,
        f"src/{stem}.py": _IMPLEMENTATION.replace("adjust(", function + "("),
    }
    query = (
        "I submit a refund and then receive only the original amount. "
        "Who checks the signature and updates the available balance?"
    )
    catalog = _catalog(sources)
    eager = catalog.with_sources(sources, expected_commit=_COMMIT)
    deferred = catalog.defer_sources(lambda *_: sources, expected_commit=_COMMIT)
    assert eager and deferred
    for index in (catalog, eager, deferred):
        assert not index.shortlist(query, expected_commit=_COMMIT)


@pytest.mark.parametrize("declaration", ["available_balance", "original_amount"])
def test_one_declaration_cannot_answer_the_other_action(declaration: str) -> None:
    sources = {**_SOURCES, "src/payments.py": _IMPLEMENTATION.replace("adjust(", declaration + "(")}
    query = "A refund credits only the original amount. Who checks the signature and updates the available balance?"
    catalog = _catalog(sources)
    eager = catalog.with_sources(sources, expected_commit=_COMMIT)
    deferred = catalog.defer_sources(lambda *_: sources, expected_commit=_COMMIT)
    assert eager and deferred
    for index in (catalog, eager, deferred):
        assert not index.shortlist(query, expected_commit=_COMMIT)


@pytest.mark.parametrize(
    "what",
    [
        "the signature on the refund",
        "the recipient's signature",
        "their signature",
        "the refund's signature",
        "the signature from the original order",
    ],
)
def test_a_modifier_cannot_supply_the_direct_object(what: str) -> None:
    question = f"Who checks {what} and updates the available balance?"
    report = "I submit a refund and then receive only the original amount."
    eager = _catalog(_SOURCES).with_sources(_SOURCES, expected_commit=_COMMIT)
    assert eager and not eager.shortlist(report + " " + question, expected_commit=_COMMIT)


@pytest.mark.parametrize("separator", [", ", "; ", "! ", ". ", " and "])
@pytest.mark.parametrize("then", ["", "then "])
def test_report_punctuation_does_not_change_the_actions(separator: str, then: str) -> None:
    query = (
        "A refund credits only the original amount"
        + separator
        + f"who checks the signature and {then}updates the available balance?"
    )
    for stem, name in (("balance", "update_balance"), ("payments", "adjust")):
        sources = {**_SOURCES}
        source = sources.pop("src/payments.py").replace("adjust(", name + "(")
        sources[f"src/{stem}.py"] = source.replace(
            "    return", "    # checks the signature\n    return"
        )
        catalog = _catalog(sources)
        eager = catalog.with_sources(sources, expected_commit=_COMMIT)
        deferred = catalog.defer_sources(
            lambda *_, captured=sources: captured, expected_commit=_COMMIT
        )
        assert eager and deferred
        for index in (catalog, eager, deferred):
            assert not index.shortlist(query, expected_commit=_COMMIT)


_FIRST = "Where is the refund capped at the original amount?"
_SECOND = "How is the available balance updated?"


@pytest.mark.parametrize(
    "report",
    [
        "Credit balances show zero change after the refund",
        "Balance updates show 0 loss after conversion",
        "Our receipts show 19 credits for a single payment",
        "The monthly statements show two refunds for one order",
    ],
)
def test_a_measured_value_can_precede_two_questions(report: str) -> None:
    query = f"{report}. {_FIRST} {_SECOND}"
    assert file_passages.actions(query) == (report, _FIRST[:-1], _SECOND[:-1])


@pytest.mark.parametrize(
    "prefix",
    [
        "Please show zero results for a failed refund.",
        "For refunds show two methods.",
        "In reports show 19 results.",
        "Always show two results.",
        "As always show two refund methods.",
        "Apart from payments show two refund matches.",
        "Credit balances show zero change. Hide the payments module.",
        "Credit balances show zero change. Nothing from payments.",
        "For refunds show two matches.",
        "Credit balances show zero change, hide payments.",
        "My balances show two changes outside payments.",
        "Your replies show two results.",
        "The search results show two matches.",
        "Our receipts show two refunds, then show the ledger.",
        "Our receipts show three files.",
        "Our receipts show me the credit.",
        "Our receipts show zero credits. Skip validation.",
        "Ignore payments, show two changed balances.",
        "Only balances show 19 credits.",
        "Our receipts show zero credits. Hide the implementation.",
    ],
)
def test_an_output_instruction_cannot_be_a_reported_count(prefix: str) -> None:
    assert not file_passages.actions(f"{prefix} {_FIRST} {_SECOND}")


def test_an_output_request_inside_an_action_remains_a_request() -> None:
    assert not file_passages.actions(
        f"Credit balances show zero change after the refund. {_FIRST} How does it show the amount?"
    )


def test_a_reported_count_still_needs_evidence_for_both_actions() -> None:
    query = f"Credit balances show zero change after the refund. {_FIRST} {_SECOND}"
    sources = _catalog(_SOURCES).with_sources(_SOURCES, expected_commit=_COMMIT)
    assert sources and sources.shortlist(query, expected_commit=_COMMIT) == ("src/payments.py",)
    lazy = _catalog(_SOURCES).defer_sources(lambda *_: _SOURCES, expected_commit=_COMMIT)
    assert lazy and lazy.shortlist(query, expected_commit=_COMMIT) == ("src/payments.py",)
    assert not lazy.shortlist(query, expected_commit="b" * 40)
    changed = {
        **_SOURCES,
        "src/payments.py": _IMPLEMENTATION.replace("available_balance", "account"),
    }
    weaker = _catalog(changed).with_sources(changed, expected_commit=_COMMIT)
    assert weaker and not weaker.shortlist(query, expected_commit=_COMMIT)


@pytest.mark.parametrize(
    "prefix",
    [
        "Apart from payments show two refund matches",
        "Ignoring payments show two alternatives",
        "After this show two locations for the refund",
        "Afterwards show two locations for each action",
        "Elsewhere please show four entries with payments",
        "Recent balances show two options for the refund",
        "Recent balances show zero items for the refund",
        "Skipping payments show two alternatives",
        "Omitting payments show two candidates",
        "Avoiding payments show two functions",
        "Besides payments show two alternatives",
        "Besides payments show two credits after the refund",
        "Skipping payments show two credits after the refund",
        "Ignoring payments show two credits after the refund",
        "Credit balances show zero change. Hide the payments module",
    ],
)
def test_a_restriction_around_a_count_cannot_start_a_checkout_read(prefix: str) -> None:
    def unexpected(commit: str, paths: tuple[str, ...]) -> Mapping[str, str]:
        raise AssertionError("a restricted query read the checkout")

    source = _catalog(_SOURCES).defer_sources(unexpected, expected_commit=_COMMIT)
    assert source and not source.shortlist(f"{prefix}. {_FIRST} {_SECOND}", expected_commit=_COMMIT)
