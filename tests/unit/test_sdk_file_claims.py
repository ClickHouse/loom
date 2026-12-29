"""Word ranking leaves a request to the strict check that recognizes it."""

from __future__ import annotations

from unittest.mock import Mock

import pytest
from loom import file_claims, file_passages
from loom.file_sources import _report_question, _terms

from tests.unit.test_sdk_file_passage_terms import _TEXT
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
    # A shared field with no parent to share it.
    "The wallet shares the balance with its sibling. Where is the pane attached and how are its "
    "columns and keys copied?",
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


@pytest.mark.parametrize("query", _REFUSED)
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
    ],
)
def test_an_ordinary_report_stays_with_the_ranking(query: str) -> None:
    assert file_passages.actions(query) or _report_question(query)
    catalog = _catalog(_FILES)
    assert not file_claims.claimed(catalog, query, _terms)
    assert catalog.source_paths_for(query, expected_commit=_COMMIT) == tuple(_FILES)


@pytest.mark.parametrize(
    ("statement", "limited"),
    [
        ("The receipt doesn't include the coupon.", False),
        ("The receipt doesn’t show the coupon.", False),
        ("The receipt did not include the coupon.", False),
        ("Don't include the receipt.", True),
        ("Do not open the receipt.", True),
        ("Never include the receipt.", True),
    ],
)
def test_a_missing_result_is_not_a_limit_on_the_search(statement: str, limited: bool) -> None:
    query = f"{statement} {_VALIDATE}, and {_CREDIT}"
    assert file_passages.restricted_report(query) is limited
