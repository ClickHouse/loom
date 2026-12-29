"""Word ranking leaves a request to the strict check that recognizes it."""

from __future__ import annotations

import ast
import inspect
import json
import textwrap
from collections.abc import Callable
from typing import Any
from unittest.mock import Mock

import pytest
from loom import file_claims, file_passages, file_sources
from loom.file_sources import SourceCatalog, _aligned_question, _report_question, _terms

from tests.unit import test_sdk_file_aligned_reports as aligned
from tests.unit import test_sdk_file_ordering as ordering
from tests.unit import test_sdk_file_rust as rust
from tests.unit import test_sdk_file_stage_links as rust_package
from tests.unit.test_sdk_file_passage_terms import _REPORT, _TEXT
from tests.unit.test_sdk_file_sources import _COMMIT, _catalog

_FILES = {**_TEXT, "src/vault.py": "def Vault(coupon):\n    return coupon.seal\n"}
_VALIDATE = "Where does checkout validate the coupon expiration"
_CREDIT = "where does the wallet apply the loyalty credit to the account balance?"

# Each request fits the form of one check and breaks one of its operands.
_REFUSED = [
    # A guard after the conversion.
    "A coupon import fails on the first row of the batch. Which converter rejects null values "
    "after scaling the input to grams?",
    # A sequence check with an unrelated report.
    "The wallet accepts a coupon from an expired order. Which check decides whether the input is "
    "a sequence, and where does the wallet use the result to record a bulk type error?",
    # A consumer that iterates something the report never mentions.
    "A coupon callback returns a replacement with new credits. Where does a callback's return "
    "value replace the coupon, and where does the wallet iterate those orders to collect totals?",
    # A stream for one kind of entry and a size for another.
    "We upload a stream as an avatar. Where is the stream length measured and the cursor "
    "restored, and where is the byte count added to the rendered labels to size the image entry?",
    # A repeated form key with a report that shows no form.
    "My form drops every second value. Where are booleans and nulls converted to text, and where "
    "does the form encoder repeat the key for each item?",
    # An alias without the two versions it links.
    "The wallet list has a stale entry. Where is the legacy alias emitted, and where are the "
    "tags included in the coupon tag list?",
    # Names that belong to a declaration, indexed or not.
    f"The Vault keeps an expired coupon after checkout. {_VALIDATE}, and {_CREDIT}",
    f"An expired coupon still earns a credit. {_VALIDATE}, and where does Vault apply the credit?",
    f"An expired coupon still earns a credit. {_VALIDATE}, and where does Ledger apply the credit?",
    f"A field marked with @Expires(5) still earns a loyalty credit. {_VALIDATE}, and {_CREDIT}",
]
# The single-file check can read the checkout for these before the strict check declines them.
_REFUSED_AFTER_READING = [
    # A save and a filter in the wrong order.
    "Our wallet groups kinds of coupon entries at checkout. Where is the full list saved for "
    "reuse after a kind filter limits the result?",
    # A join that never states which operand is the root.
    "The coupon folder is missing after an upgrade. Where does the wallet combine the local "
    "folder with the order label to get the default coupon directory?",
]


@pytest.mark.parametrize("query", _REFUSED_AFTER_READING)
def test_a_recognized_request_gets_no_ranked_answer(
    query: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert _report_question(query)
    local = _catalog(_FILES).with_sources(_FILES, expected_commit=_COMMIT)
    assert local
    ranked = Mock(side_effect=AssertionError("ranked a claimed request"))
    monkeypatch.setattr(file_passages, "ranked", ranked)
    assert not local.shortlist(query, expected_commit=_COMMIT)


def _longer(query: str) -> str:
    """The same request after a report of two sentences."""
    report, _, questions = query.partition(". ")
    return f"{report}. It started after the last release. {questions}"


# A named class or a strict pair of operations is recognized after a longer report too.
_LONGER = [_longer(q) for q in _REFUSED if file_passages.actions(q)]


@pytest.mark.parametrize("query", _REFUSED + _LONGER)
def test_a_recognized_request_never_reaches_the_ranking(query: str) -> None:
    assert file_passages.actions(query) or _report_question(query)
    catalog = _catalog(_FILES)
    assert file_claims.claimed(catalog, query, _terms)
    read = Mock(return_value=_FILES)
    deferred = catalog.defer_sources(read, expected_commit=_COMMIT)
    eager = catalog.with_sources(_FILES, expected_commit=_COMMIT)
    assert deferred and eager
    assert not deferred.shortlist(query, expected_commit=_COMMIT)
    read.assert_not_called()
    assert not eager.shortlist(query, expected_commit=_COMMIT)


@pytest.mark.parametrize(
    "query",
    [
        f"An expired coupon still earns a loyalty credit. {_VALIDATE}, and {_CREDIT}",
        # A lowercase word is prose even when a function has the same name.
        f"The deposit appears twice after a process restarts. {_VALIDATE}, and {_CREDIT}",
        # A capital at the start of a sentence is not a class name.
        f"Vault doors stay open after an expired coupon. {_VALIDATE}, and {_CREDIT}",
        # A name with no declaration can still describe the symptom.
        f"Setting retry_limit too low drops a loyalty credit. {_VALIDATE}, and {_CREDIT}",
        "A paused plan is still billed. Where does billing select the active plans, and where "
        "does the account record a pause?",
        "Customers see the old price after we change it. Where does the storefront refresh the "
        "cached price list?",
        "The invoice is off by one cent with a discount. Where does the invoice round the "
        "discount before adding the tax?",
        # The words of a strict form, split between the symptom and the question.
        "Checkout rejects zero totals after converting the currency. Where does the application "
        "round the converted amount before showing the total?",
        "The default export folder is empty after an upgrade. Where does the application merge "
        "the saved settings with the new ones?",
        "The dashboard forgets my choices when I come back the next day. Where are the choices "
        "saved after I change a filter?",
        # The words of a strict form, split between two questions.
        "Shoppers see removed products after a price change. Where are the results cached, and "
        "where is the index refreshed before the price filter narrows the list?",
        "Exports land in the wrong place after an upgrade. Where does the app merge the saved "
        "settings with the new ones for each user, and where is the default export folder created?",
        # A conversion of an object, not of a unit.
        "Empty carts still reach the warehouse on busy days. Which check rejects zero quantities "
        "before converting the cart to an order?",
        # The handle of a team.
        "A comment that mentions @support sends two emails. Where does the notifier collect the "
        "recipients, and where does the mailer send the message?",
    ],
)
def test_an_ordinary_report_stays_with_the_ranking(query: str) -> None:
    assert file_passages.actions(query) or _report_question(query)
    catalog = _catalog(_FILES)
    assert not file_claims.claimed(catalog, query, _terms)
    assert catalog.source_paths_for(query, expected_commit=_COMMIT) == tuple(_FILES)


def test_a_spelling_report_that_nothing_verifies_is_not_ranked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    local = _catalog(_FILES).with_sources(_FILES, expected_commit=_COMMIT)
    assert local and not local._spellings
    monkeypatch.setattr(SourceCatalog, "_action_paths", Mock(side_effect=AssertionError))
    query = (
        "Our coupon form accepts Red_Box but rejects Red_Box_. Which rule forbids the trailing "
        "underscore, and why does the accepted coupon keep its case?"
    )
    assert file_passages.actions(query)
    assert not local.shortlist(query, expected_commit=_COMMIT)


def test_a_claimed_symptom_and_action_get_no_passage_match() -> None:
    """The same report without the name is answered (`test_sdk_file_aligned_reports.py`)."""
    query = f"{aligned._OBS.replace('stream', 'FrameBuffer')} {aligned._ASK}"
    files = {**aligned._TEXT, "src/buffer.py": "def FrameBuffer():\n    return None\n"}
    assert _aligned_question(query) and not _report_question(query)
    catalog = _catalog(files)
    read = Mock(return_value=files)
    deferred = catalog.defer_sources(read, expected_commit=_COMMIT)
    eager = catalog.with_sources(files, expected_commit=_COMMIT)
    assert deferred and eager
    assert not deferred.shortlist(query, expected_commit=_COMMIT)
    read.assert_not_called()
    assert not eager.shortlist(query, expected_commit=_COMMIT)


@pytest.mark.parametrize(
    ("statement", "limited"),
    [
        ("The receipt doesn't include the coupon.", False),
        ("The receipt doesn’t show the coupon.", False),
        ("The receipt did not include the coupon.", False),
        ("The receipts don't include the coupon.", False),
        ("The receipts do not show the coupon.", False),
        ("The coupon is accepted, but the receipt does not list the coupon.", False),
        ("The answer does not need the wallet.", True),
        ("The answers don't need the wallet.", True),
        ("The results do not include the wallet.", True),
        ("In all cases don't include the wallet.", True),
        ("I want an answer that does not include the wallet.", True),
        ("An answer that doesn't mention the wallet is enough.", True),
        ("An answer which does not show the wallet is enough.", True),
        ("The answer here does not include the wallet.", True),
        ("The part you do not mention is the wallet.", True),
        ("The scope doesn't mention the wallet.", True),
        ("The scope does not include the wallet.", True),
        ("The files do not include the wallet.", True),
        ("My team does not want files from the wallet.", True),
        ("My reviewers do not want files from the wallet.", True),
        ("The response does not need the wallet.", True),
        ("I read the cart code, but the answer does not include the wallet.", True),
        ("The files you list do not include the wallet.", True),
        ("As you answer this do not open the wallet.", True),
        ("Don't include the receipt.", True),
        ("Do not open the receipt.", True),
        ("Never include the receipt.", True),
        ("Make sure the answer does not include the wallet.", True),
        ("Make sure the reply doesn’t mention the wallet.", True),
        ("Make sure it does not include the wallet.", True),
        ("Please ensure the response doesn't show the wallet.", True),
        ("The result does not include the wallet.", True),
        ("The search doesn't include the wallet.", True),
    ],
)
def test_a_missing_result_is_not_a_limit_on_the_search(statement: str, limited: bool) -> None:
    query = f"{statement} {_VALIDATE}, and {_CREDIT}"
    assert file_passages.restricted_report(query) is limited


_SHARED = (
    # A shared field with no parent to share it.
    "The wallet shares the balance with its sibling. Where is the pane attached and how are its "
    "columns and keys copied?"
)
_GO = {"src/pane.go": "attach(", "src/keys.go": "copyKeys("}


def test_a_shared_field_belongs_to_the_go_check_only_with_go_in_the_catalog() -> None:
    assert file_claims.claimed(_catalog(_GO), _SHARED, _terms)
    assert not file_claims.claimed(_catalog(_FILES), _SHARED, _terms)


@pytest.mark.parametrize("files", [_FILES, _GO])
@pytest.mark.parametrize("verb", ["applied", "validated"])
def test_two_people_sharing_a_thing_is_not_an_inherited_field(
    files: dict[str, str], verb: str
) -> None:
    query = (
        "A guest order shares a coupon with the member order, so the discount doubles. "
        f"Where is the coupon stored, and where is the discount {verb}?"
    )
    assert file_passages.actions(query)
    assert not file_claims.claimed(_catalog(files), query, _terms)


@pytest.mark.parametrize("relative", ["An open source build", "A parent account"])
def test_a_shared_key_that_nothing_copies_is_not_an_inherited_field(relative: str) -> None:
    query = (
        f"{relative} uses the same cache key as the paid build. Where is the key created, and "
        "where is the cached page refreshed?"
    )
    assert file_passages.actions(query)
    assert not file_claims.claimed(_catalog(_GO), query, _terms)


def test_a_copy_of_something_else_is_not_an_inherited_field() -> None:
    query = (
        "Backups overwrite each other because staging shares a bucket with production. Where is "
        "the archive stored, and where are the snapshots copied?"
    )
    assert file_passages.actions(query)
    assert not file_claims.claimed(_catalog(_GO), query, _terms)


@pytest.mark.parametrize(
    "question",
    [
        "Which converter rejects null values after scaling the input to grams? Where does the "
        "wallet record the total?",
        "Which converter, after scaling the input to grams, rejects null values?",
        "Which converter rejects null values before converting the weight to grams?",
    ],
)
def test_a_guard_around_a_unit_conversion_is_claimed_in_any_order(question: str) -> None:
    query = f"A coupon import fails on the first row of the batch. {question}"
    assert file_claims.claimed(_catalog(_FILES), query, _terms)


@pytest.mark.parametrize(
    "marked",
    [
        "The @lru_cache decorator keeps",
        "The @cached decorator keeps",
        "A field marked with @once has",
        "The @useGuards method keeps",
    ],
)
def test_a_decorator_that_opens_in_lowercase_names_code(marked: str) -> None:
    query = f"{marked} an old loyalty credit. {_VALIDATE}, and {_CREDIT}"
    assert file_claims.claimed(_catalog(_FILES), query, _terms)


@pytest.mark.parametrize("name", ["A", "I", "JSON", "CSV"])
@pytest.mark.parametrize(
    "query",
    [
        _REPORT.replace("An expired", "@ expired"),
        _REPORT.replace("on my online order", "in the @ order"),
        _REPORT.replace("An expired", "Today @ see that an expired"),
        _REPORT.replace("does the wallet", "does @"),
    ],
)
def test_capitals_in_prose_name_no_declaration(name: str, query: str) -> None:
    files = {**_TEXT, "src/short.py": f"def {name}(value):\n    return value\n"}
    assert not file_claims.claimed(_catalog(files), query.replace("@", name), _terms)


def test_a_constant_in_capitals_is_a_declaration() -> None:
    files = {**_TEXT, "src/short.py": "def MAX_CREDIT(value):\n    return value\n"}
    query = _REPORT.replace("on my online order", "above MAX_CREDIT")
    assert file_claims.claimed(_catalog(files), query, _terms)


def _refuse_ranking(monkeypatch: pytest.MonkeyPatch) -> None:
    refuse = Mock(side_effect=AssertionError("ranked a claimed request"))
    monkeypatch.setattr(file_passages, "ranked", refuse)
    monkeypatch.setattr(SourceCatalog, "_action_paths", refuse)


def test_a_direction_the_comparison_contradicts_is_not_ranked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = (
        ordering._SOURCE.replace(".urgent", ".is_empty()")
        .replace("Ordering::Less", "@")
        .replace("Ordering::Greater", "Ordering::Less")
        .replace("@", "Ordering::Greater")
    )
    rows, texts = ordering._rows(source)
    # Both names have a different length, so the recorded sizes change with them.
    texts = {p: t.replace("TaskRank", "VersionNumber") for p, t in texts.items()}
    rows = json.loads(json.dumps(rows).replace("TaskRank", "VersionNumber"))
    for row in rows:
        row["size_bytes"] = len(texts[row["path"]].encode())
    local = ordering._listing(rows).with_sources(texts, expected_commit=ordering._COMMIT)
    assert local
    query = (
        "When I sort version number values, an empty value comes @ others. "
        "Which code compares them?"
    )
    _refuse_ranking(monkeypatch)
    last = query.replace("@", "after")
    assert local.shortlist(last, expected_commit=ordering._COMMIT) == (ordering._PATH,)
    assert not local.shortlist(query.replace("@", "before"), expected_commit=ordering._COMMIT)


def test_an_unchecked_decimal_parser_is_not_ranked() -> None:
    texts = rust._BASE | {
        rust._PATH: "fn parse_balance(account: &str) -> Result<u64, Fault> {\n"
        "    let balance = account.parse::<u64>().map_err(|_| Fault::Reject)?;\n"
        "    let parser = reject(value, balance, decimal, digits);\n"
        "    Ok(balance)\n}\n"
    }
    local = rust_package._catalog(texts).with_sources(texts, expected_commit=rust_package._HEAD)
    assert local and not local.shortlist(
        "My account balance consists of valid decimal digits but it cannot fit into u64 when it "
        "is parsed. Where does the parser reject the value?",
        expected_commit=rust_package._HEAD,
    )


def test_an_ambiguous_lookup_without_links_does_not_open_the_checkout() -> None:
    query = (
        "After I imported another plugin with its own red, board.Registry('red') raises "
        "LookupError. Where does the registry look up a color by name, and where is the "
        "ambiguity detected?"
    )
    assert file_passages.actions(query)
    read = Mock(return_value=_TEXT)
    deferred = _catalog(_TEXT).defer_sources(read, expected_commit=_COMMIT)
    assert deferred and not deferred.shortlist(query, expected_commit=_COMMIT)
    read.assert_not_called()


def test_a_question_without_a_report_can_still_find_its_words() -> None:
    """The single-file check compares whole files and does not depend on a strict check."""
    texts = {
        **_TEXT,
        "src/grams.py": "def converter(value):\n    if value is null:\n"
        "        reject(null, value)\n    return scaling_grams(input, value)\n",
    }
    query = "Which converter rejects null values after scaling the input to grams?"
    catalog = _catalog(texts)
    assert file_claims.claimed(catalog, query, _terms) and not _report_question(query)
    local = catalog.with_sources(texts, expected_commit=_COMMIT)
    assert local and local.shortlist(query, expected_commit=_COMMIT) == ("src/grams.py",)


# Text helpers and the rankings themselves. file_handoffs sends a query to other parsers, which
# are followed. Its own parser takes any two operations with an object each, so it cannot tell
# a request of its own from an ordinary report.
_NOT_CHECKS = {
    "file_claims",
    "file_handoffs",
    "file_intent",
    "file_passage_terms",
    "file_passages",
    "file_selection",
    "file_sources",
}


_DISPATCHERS = ("loom.file_sources", "loom.file_handoffs", "loom.file_result_uses")


def _asked(function: Callable[..., Any], seen: set[Callable[..., Any]]) -> None:
    """Collect every module function that receives the query, or its two questions, through
    the dispatchers."""
    names = inspect.unwrap(function).__globals__
    for call in ast.walk(ast.parse(textwrap.dedent(inspect.getsource(function)))):
        if not isinstance(call, ast.Call) or not any(
            isinstance(arg, ast.Name) and arg.id in ("query", "pair") for arg in call.args
        ):
            continue
        match call.func:
            case ast.Name(name):
                target = names.get(name)
            case ast.Attribute(ast.Name("self"), name):
                target = inspect.unwrap(getattr(SourceCatalog, name))
            case ast.Attribute(ast.Name(module), name):
                target = getattr(names.get(module), name, None)
            case _:
                continue
        if (
            inspect.isfunction(target)
            and target.__module__.startswith("loom.file_")
            and target not in seen
        ):
            seen.add(target)
            if target.__module__ in _DISPATCHERS:
                _asked(target, seen)


def test_every_check_of_the_search_is_listed_or_ends_it() -> None:
    seen: set[Callable[..., Any]] = set()
    _asked(SourceCatalog.shortlist, seen)
    checks = {f.__module__.removeprefix("loom.") for f in seen} - _NOT_CHECKS
    groups = (
        file_claims._BY_QUERY,
        file_claims._BY_QUESTIONS,
        file_claims._BY_TERMS,
        file_claims._BY_CATALOG,
        file_claims._BY_CATALOG_TERMS,
        file_claims._BY_VALUE,
        file_claims._BY_QUERY_FIRST,
    )
    listed = {parse.__module__.removeprefix("loom.") for group in groups for parse in group}
    assert len(checks) > 40
    assert not checks - listed - file_claims.ENDS_SEARCH
    assert not file_claims.ENDS_SEARCH - checks
    assert not file_claims.ENDS_SEARCH & listed
    # These are inside file_sources: the limit check, which _claimed asks itself, and wrappers
    # and text helpers that lead to a check above.
    own = {f.__qualname__ for f in seen if f.__module__ == file_sources.__name__}
    methods = {name for name in own if name.startswith("SourceCatalog.")}
    assert "SourceCatalog._report_paths" in methods
    assert own - methods == {
        "_aligned_question",
        "_claimed",
        "_clauses",
        "_limit_request",
        "_limit_roles",
        "_ordering",
        "_parts",
        "_question",
        "_repeated_action",
        "_report_question",
        "_rust_report",
        "_slice_query",
        "_source_query",
        "_terms",
    }
