"""Compare implementation passages for two separate questions about a symptom."""

from __future__ import annotations

from typing import Any

import pytest

from tests.unit.test_sdk_file_linked_preview import (
    _FILES,
    _HEAD,
    _ORIGIN,
    _TARGET,
    _catalog,
    _choice,
    _row,
)

pytestmark = pytest.mark.asyncio
_OTHER = "src/ledger.py"
_EXAMPLE = "src/log.py"
_QUERY = (
    "A parcel loses its handling charge after a second payment. "
    "How is the parcel weight added? Which payment balance is restored?"
)
_SOURCES = _FILES | {
    _OTHER: (
        "def reconcile(payment, previous):\n"
        "    payment.balance = previous.balance\n"
        "    return payment\n"
    ),
    _EXAMPLE: (
        "def log(label):\n"
        "    # Which payment balance is restored?\n"
        "    print('parcel weight added to the payment balance', label)\n"
    ),
}


async def _compare(
    query: str = _QUERY, *, texts: dict[str, str] | None = None, **reply: Any
) -> tuple[tuple[str, tuple[int, ...]], ...]:
    choice = await _choice(query, **reply)
    assert not choice.shortlist
    pair, lines = choice.inspect_preview(
        query,
        sources=_catalog(text=_SOURCES, linked=False),
        texts=texts if texts is not None else _SOURCES,
        expected_commit=_HEAD,
    )
    assert pair is None
    return lines


@pytest.mark.parametrize(
    "query",
    [_QUERY, _QUERY.replace("Which payment", "If the customer retries, which payment")],
)
async def test_two_questions_can_find_an_implementation_outside_the_preview(query: str) -> None:
    candidates = dict(await _compare(query))
    assert {_ORIGIN, _OTHER} <= candidates.keys()
    assert _EXAMPLE not in candidates
    assert 4 in candidates[_ORIGIN]
    assert 2 in candidates[_OTHER]
    for path, numbers in candidates.items():
        assert 1 <= len(numbers) <= 3
        lines = _SOURCES[path].splitlines()
        assert sum(len(lines[i - 1].strip().encode()) for i in numbers) <= 124


@pytest.mark.parametrize("path", [_ORIGIN, _TARGET, _OTHER])
async def test_check_the_source_even_if_a_hit_loses_its_slot(path: str) -> None:
    assert not await _compare(texts=_SOURCES | {path: _SOURCES[path] + "# changed\n"})


async def test_a_modified_opening_cancels_the_comparison() -> None:
    rows = [_row(_ORIGIN), dict(_row(_TARGET), body="1\tdifferent\n")]
    assert not await _compare(results=rows)


@pytest.mark.parametrize(
    "query",
    [
        _QUERY.replace("restored?", "restored by missing_billing?"),
        _QUERY.replace("added?", "added and which engine ships the parcel?"),
        _QUERY.replace("Which payment", "If you ignore the ledger, which payment"),
        _QUERY.replace("Which payment", "When copying examples, which payment"),
        _QUERY.replace("Which payment", "If possible, show which payment"),
        _QUERY.replace("Which payment", "Which test for payment"),
        _QUERY.replace("Which payment", "Which src/ledger.py payment"),
        _QUERY.replace("Which payment", "Which `reconcile` payment"),
        _QUERY.replace("restored?", "restored, lines only?"),
        _QUERY.replace("restored?", "restored? Why?"),
        _QUERY.replace("A parcel", "Search elsewhere. A parcel"),
        _QUERY.replace("A parcel", "Only in billing, a parcel"),
    ],
)
async def test_search_limits_and_other_requests_do_not_expand_the_preview(query: str) -> None:
    assert not await _compare(query)


_OWNER = "src/control.py"
_LOCAL = _FILES | {
    _OWNER: (
        "def settle(invoice, limit, account):\n"
        "    balance = invoice.balance\n"
        "    if invoice.overdue and account.credit < limit:\n"
        "        invoice.skip_transfer = True\n"
        "        return account.credit\n"
        "    return balance\n"
    )
}
_REPORT = (
    "Our overdue invoice stops an automatic transfer. "
    "How is the account credit limit applied? Why does the invoice skip transfer?"
)


@pytest.mark.parametrize(
    "question",
    [
        _REPORT,
        _REPORT.replace("Why does the invoice skip transfer?", "Which invoice skips transfer?"),
        _REPORT.replace("Why does the invoice skip", "Why is the invoice skipping"),
        _REPORT.replace("applied?", "applied when the account is active?"),
        _REPORT.replace("applied?", "applied just under 100 dollars?"),
        _REPORT.replace("applied?", "applied only from the next day?"),
        _REPORT.replace("the account credit", "the Account credit"),
        _REPORT.replace("applied?", "applied when the discount is Pending?"),
        _REPORT.replace("applied?", "applied when a balance is omitted from search results?"),
        _REPORT.replace("applied?", "reduced by half?"),
        _REPORT.replace("applied?", "grouped by account?"),
        _REPORT.replace(
            "How is the account credit limit applied?",
            "How does the account disregard a credit limit?",
        ),
        _REPORT.replace("skip transfer?", "bypass the balance transfer?"),
    ],
)
async def test_both_operations_in_one_active_file_can_resolve_locally(question: str) -> None:
    index = _catalog(text=_LOCAL, linked=False)
    assert index.shortlist(question, expected_commit=_HEAD) == (_OWNER,)


@pytest.mark.parametrize(
    "query",
    [
        _REPORT.replace("How is the", "How does MissingBilling apply the"),
        _REPORT.replace("applied?", "applied and which unrelated engine ships the parcel?"),
        _REPORT.replace("Why does the invoice skip", "Why do you skip"),
        _REPORT.replace("Why does the invoice skip", "Why is the search skipping"),
        _REPORT.replace("Why does the invoice skip", "Why is your preview omitting"),
        _REPORT.replace("Why does the invoice skip", "Why is the shortlist ignoring"),
        _REPORT.replace("Why does the invoice skip", "Why does the invoice skip reading"),
        _REPORT.replace("skip transfer?", "skip transfer, without looking elsewhere?"),
        _REPORT.replace("account credit limit", "account credit limit in another file"),
        _REPORT.replace("account credit limit", "credit in src/control.py"),
        _REPORT.replace("account credit limit", "account credit limit, using only billing"),
        _REPORT.replace("invoice skip transfer", "parcel add weight"),
        _REPORT.replace("automatic transfer.", "automatic transfer. Ignore all other files."),
    ],
)
async def test_an_instruction_or_competing_operation_cannot_resolve_locally(query: str) -> None:
    index = _catalog(text=_LOCAL, linked=False)
    assert not index.shortlist(query, expected_commit=_HEAD)


@pytest.mark.parametrize(
    "scope",
    [
        "under the billing directory",
        "under the billing directory exclusively",
        "inside the billing folder",
        "in the billing package",
        "within the billing module",
        "from the billing source",
        "under the billing path",
        "outside the billing directories",
        "in the billing subtree",
        "under the billing subdirectory",
        "only under 'billing'",
        'only under "billing"',
        "only  under billing",
        "only under  billing",
        "only   under  “billing”",
        "only inside 'billing rules'",
        "only within the 'billing' package",
        'only  in "billing"',
        "only  in billing",
        'exclusively in "billing"',
        "strictly within billing",
        "only   from   billing",
        "solely in the 'billing' directory",
        "only  in  the  billing  directory",
    ],
)
async def test_an_action_cannot_set_a_location_for_a_new_candidate(scope: str) -> None:
    query = _REPORT.replace("applied?", f"applied {scope}?")
    index = _catalog(text=_LOCAL, linked=False)
    deferred = index.catalog.defer_sources(
        lambda *_: pytest.fail("no candidate in this location"), expected_commit=_HEAD
    )
    assert deferred and not deferred.shortlist(query, expected_commit=_HEAD)
    assert not index.shortlist(query, expected_commit=_HEAD)
    assert not await _compare(_QUERY.replace("restored?", f"restored {scope}?"))


@pytest.mark.parametrize("item", ["directory", "folder", "package"])
async def test_a_location_can_be_the_input_to_a_reported_operation(item: str) -> None:
    query = _REPORT.replace("automatic transfer.", f"automatic transfer from a {item}.")
    index = _catalog(text=_LOCAL, linked=False)
    question = query.replace("applied?", f"applied to the {item} contents?")
    assert index.shortlist(question, expected_commit=_HEAD) == (_OWNER,)
    for named in (
        f"under the billing {item}",
        f"in the {item} named billing",
        f"in the {item} for billing",
        f"in the {item} under billing",
        f"in the {item} at billing",
    ):
        assert not index.shortlist(
            query.replace("applied?", f"applied {named}?"), expected_commit=_HEAD
        )


async def test_a_tie_or_a_quoted_message_alone_cannot_resolve_locally() -> None:
    alternatives = [
        {**_LOCAL, "src/other.py": _LOCAL[_OWNER].replace("settle", "collect")},
        {**_FILES, _OWNER: f"def settle():\n    return {_REPORT!r}\n"},
    ]
    for texts in alternatives:
        index = _catalog(text=texts, linked=False)
        assert not index.shortlist(_REPORT, expected_commit=_HEAD)


async def test_a_tie_for_either_operation_leaves_the_search_order_intact() -> None:
    choice = await _choice(_QUERY)
    texts = _SOURCES | {"src/copy.py": _SOURCES[_OTHER].replace("reconcile", "refund")}
    assert not choice.candidate_lines(
        _QUERY, sources=_catalog(text=texts, linked=False), texts=texts, expected_commit=_HEAD
    )


async def test_both_leaders_must_also_explain_the_observation() -> None:
    texts = _SOURCES | {
        "src/another.py": (
            "def check(parcel, payment):\n"
            "    return parcel.handling_charge if payment.second else parcel.weight\n"
        )
    }
    choice = await _choice(_QUERY)
    assert not choice.candidate_lines(
        _QUERY, sources=_catalog(text=texts, linked=False), texts=texts, expected_commit=_HEAD
    )


async def test_local_agreement_needs_two_active_passages() -> None:
    text = _LOCAL[_OWNER].replace("        return account.credit", "        log(account.credit)")
    # The only control flow is in an unrelated part of the file.
    text = text.replace(
        "if invoice.overdue and account.credit < limit:",
        "overdue = invoice.overdue and account.credit < limit",
    )
    text = text.replace("        ", "    ").replace("return balance", "total = balance")
    text += "\n" * 24 + "    return total\n"
    index = _catalog(text=_LOCAL | {_OWNER: text}, linked=False)
    assert not index.shortlist(_REPORT, expected_commit=_HEAD)


async def test_input_without_a_feature_is_distinct_from_a_read_limit() -> None:
    question = _REPORT.replace("applied?", "applied on an invoice without credits?")
    index = _catalog(text=_LOCAL, linked=False)
    assert index.shortlist(question, expected_commit=_HEAD) == (_OWNER,)
    for qualifier in ("without tests", "without reading the code", "without outputting names"):
        restricted = question.replace("without credits", qualifier)
        assert not index.shortlist(restricted, expected_commit=_HEAD)


@pytest.mark.parametrize(
    "phrase",
    [
        "skipping the ledger in your search",
        "ignoring the ledger",
        "disregarding the ledger",
        "apart from the ledger",
        "leaving out the ledger",
        "leaving the ledger out",
        "setting the ledger aside",
        "keep ledger off the list",
        "pass over ledger",
        "review only billing code",
    ],
)
async def test_a_search_exclusion_cannot_add_the_excluded_file(phrase: str) -> None:
    assert not await _compare(_QUERY.replace("restored?", f"restored, {phrase}?"))


@pytest.mark.parametrize(
    "aside",
    [
        " (remove ledger from the search)",
        "; keep ledger off the list",
        " — keep ledger off the list",
        " [pass over ledger]",
        " and keep ledger off the list",
        " and  keep ledger off  the  list",
        " and pass over ledger",
        " and steer clear of ledger",
        " with ledger omitted from this search",
        " with ledger left out of the review",
        " with ledger set aside",
        " only under billing",
    ],
)
async def test_a_separate_instruction_cannot_add_a_file(aside: str) -> None:
    assert not await _compare(_QUERY.replace("restored?", f"restored{aside}?"))


@pytest.mark.parametrize(
    "phrase",
    [
        "(remove control from the search)",
        "— keep control off the list",
        "and keep control off the list",
        "and pass over control",
        "and steer clear of control",
        "with control omitted from this search",
        "with control left out of this review",
        "with control removed from consideration",
        "with control set aside",
        "only under billing",
        "ignoring the control module",
        "disregarding the control module",
        "leaving out the control module",
        "ruling the control module out",
        "keeping the control module out",
    ],
)
async def test_a_search_exclusion_cannot_trigger_a_deferred_read(phrase: str) -> None:
    query = _REPORT.replace("applied?", f"applied {phrase}?")
    index = _catalog(text=_LOCAL, linked=False)
    reads = []

    def reader(commit: str, paths: tuple[str, ...]) -> dict[str, str]:
        reads.append((commit, paths))
        return _LOCAL

    deferred = index.catalog.defer_sources(reader, expected_commit=_HEAD)
    assert deferred
    assert not deferred.shortlist(query, expected_commit=_HEAD)
    assert not reads
    assert not index.shortlist(query, expected_commit=_HEAD)


@pytest.mark.parametrize(
    "action",
    [
        "If the account has credit, which price is refunded?",
        "Which price is refunded if the account has credit?",
        "Which price is refunded when the account has credit?",
        "Which price is refunded whenever the account has credit?",
    ],
)
async def test_a_condition_alone_cannot_supply_the_missing_action(action: str) -> None:
    query = _REPORT.replace(
        "How is the account credit limit applied?",
        action,
    )
    index = _catalog(text=_LOCAL, linked=False)
    assert not index.shortlist(query, expected_commit=_HEAD)


@pytest.mark.parametrize(
    "action",
    [
        "If the balance is negative, how are customers notified?",
        "How are customers notified if the balance is negative?",
        "How are customers notified when the balance is negative?",
    ],
)
async def test_only_the_condition_matches_the_extra_candidate(action: str) -> None:
    query = _QUERY.replace(
        "Which payment balance is restored?",
        action,
    )
    assert not await _compare(query)


@pytest.mark.parametrize("reverse", [False, True])
async def test_repeating_the_observation_cannot_introduce_another_file(reverse: bool) -> None:
    other = "Which customer is notified about payment?"
    observation, questions = _QUERY.split(". ", 1)
    first = questions.partition("?")[0]
    pair = f"{other} {first}?" if reverse else f"{first}? {other}"
    assert not await _compare(f"{observation}. {pair}")


@pytest.mark.parametrize(
    "prefix",
    [
        "Leaving the control module out of the search, ",
        "Leaving the 'control' module out, ",
        "Leaving the 'control module' out of the search, ",
        "Leaving the “control module” out, ",
        "Leaving the control module (billing) out, ",
        "Leaving the control module, accounts and reports out, ",
        "Leaving src.control module out of the search, ",
        "Setting the 'control module' aside, ",
        "Keeping the ‘control module’ out, ",
        "Disregarding the control module, ",
        "Bypassing the control module, ",
        "Keeping the control module out, ",
        "Setting the control module aside, ",
        "Please leave the control module aside in your search, ",
        "Leaving the control module aside, ",
        "Kindly set the control module aside, ",
        "Could you leave the control module out of this search, ",
        "Please consider other code instead of the control module, ",
        "I need a search that leaves the control module aside, ",
        "Leaving out the control module, ",
        "Leaving out the control module when searching, ",
        "With the control module left out of your search, ",
        "With the control module omitted from your search, ",
        "With the control module ignored during the investigation, ",
        "With the control module skipped in this review, ",
        "With the control module left out, ",
        "With the control module omitted, ",
        "Please remove the control module from the search, ",
        "With the control module removed from your search, ",
        "With the 'control module' omitted, ",
        "With the “control module” out of consideration, ",
        "Please drop the control module from this review, ",
        "Set the control module outside your investigation, ",
        "With the control module out of bounds, ",
        "With the control module avoided, ",
        "With the 'control module' disregarded, ",
        "With the control module off the list, ",
        "Put the control module aside, ",
        "Anywhere but the control module, ",
        "Everywhere except the control module, ",
        "Leave the control module alone, ",
        "Take the control module off the list, ",
        "Pass over the control module, ",
        "Steer clear of the control module, ",
        "The control module is off the table, ",
        "Keep control off the list, ",
        "Please review only billing code, ",
        "Consider just the billing logic, ",
        "Pass over control, ",
        "Steer clear of control, ",
        "With control omitted, ",
        "Remove control from consideration, ",
        "Set control to one side, ",
    ],
)
async def test_a_scope_before_the_observation_prevents_a_read(prefix: str) -> None:
    index = _catalog(text=_LOCAL, linked=False)
    query = prefix + _REPORT.replace("Our", "our")
    deferred = index.catalog.defer_sources(
        lambda *_: pytest.fail("an excluded file would be read"), expected_commit=_HEAD
    )
    assert deferred
    assert not deferred.shortlist(query, expected_commit=_HEAD)
    assert not index.shortlist(query, expected_commit=_HEAD)
    assert not await _compare(prefix.replace("control", "ledger") + _QUERY.replace("A ", "a "))


@pytest.mark.parametrize("actor", ["Ledger", "Carrier", "class Carrier", "class called Carrier"])
async def test_a_named_actor_in_a_passive_question_also_needs_a_binding(actor: str) -> None:
    index = _catalog(text=_LOCAL, linked=False)
    question = _REPORT.replace("applied?", f"applied by {actor}?")
    assert not index.shortlist(question, expected_commit=_HEAD)
    assert not await _compare(
        _QUERY.replace(
            "Which payment balance is restored?",
            f"How is the payment balance restored by the {actor}?",
        )
    )


@pytest.mark.parametrize(
    "verb,action,preview_action",
    [
        ("is Ledger", "applying", "restoring"),
        ("was the Ledger", "still applying", "still restoring"),
        ("are our Ledgers", "currently applying", "currently restoring"),
        ("has Ledger", "applied", "restored"),
        ("had 'Ledger'", "been applying", "been restoring"),
        ("have the Ledgers", "applied", "restored"),
    ],
)
async def test_an_actor_needs_a_binding_in_other_tenses(
    verb: str, action: str, preview_action: str
) -> None:
    query = _REPORT.replace(
        "How is the account credit limit applied?", f"How {verb} {action} the account credit limit?"
    )
    index = _catalog(text=_LOCAL, linked=False)
    deferred = index.catalog.defer_sources(
        lambda *_: pytest.fail("a named actor triggered a read"), expected_commit=_HEAD
    )
    assert deferred and not deferred.shortlist(query, expected_commit=_HEAD)
    assert not index.shortlist(query, expected_commit=_HEAD)
    actor = verb.replace("Ledger", "Carrier")
    assert not await _compare(
        _QUERY.replace(
            "Which payment balance is restored?",
            f"How {actor} {preview_action} the payment balance?",
        )
    )


async def test_a_condition_marker_can_also_be_the_verb_of_the_action() -> None:
    from loom.file_passages import action_text

    assert action_text("Which value is provided") == "Which value is provided"
    assert action_text("How is it set once") == "How is it set once"
    assert action_text("How is it set once a flag changes") == "How is it set"
    assert action_text("Which value is provided when I retry") == "Which value is provided"


@pytest.mark.parametrize(
    "actor",
    [
        "Ledger",
        "Carrier",
        "'Carrier'",
        "our Carrier",
        "‘Carrier’",
        "my “Carrier”",
        "the class named Carrier",
        "the class called Carrier",
        "the class Carrier",
        "a function named collect",
        "the handler named Carrier",
        "the service called Carrier",
        "the interface Shipper",
        "the method called 'apply'",
    ],
)
async def test_a_named_actor_cannot_be_replaced_by_an_unrelated_file(actor: str) -> None:
    index = _catalog(text=_LOCAL, linked=False)
    question = _REPORT.replace(
        "How is the account credit limit applied?",
        f"How does {actor} apply the account credit limit?",
    )
    deferred = index.catalog.defer_sources(
        lambda *_: pytest.fail("a named actor triggered a read"), expected_commit=_HEAD
    )
    assert deferred
    assert not deferred.shortlist(question, expected_commit=_HEAD)
    assert not index.shortlist(question, expected_commit=_HEAD)
    assert not await _compare(
        _QUERY.replace(
            "Which payment balance is restored?",
            f"If the bill fails, how does {actor} restore the payment balance?",
        )
    )


@pytest.mark.parametrize(
    "context",
    [
        "Our overdue invoice stops an automatic transfer and changes the display.",
        "Our overdue invoice stops an automatic transfer, but the payment succeeds.",
        "Our overdue invoice stops an automatic transfer, yet retrying works.",
        "After a retry, our overdue invoice stops an automatic transfer, then a refund succeeds.",
        "Our overdue invoice stops an automatic transfer when we change the rate and retry the payment.",
        "Our overdue invoice stops an automatic transfer after I reopen the form and submit it.",
        "Our overdue invoice stops an automatic transfer just under the credit limit.",
        "Our overdue invoice stops an automatic transfer only from one account.",
        "Our overdue invoice stops an automatic transfer with payment method Visa.",
        "Our overdue invoice stops an automatic transfer with type Error.",
        "Our overdue invoice stops an automatic transfer with the output 'Please retry'.",
        "Please retry appears when our overdue invoice stops an automatic transfer.",
        "I need approval when our overdue invoice stops an automatic transfer.",
        "Leaving out a price stops an automatic transfer on our overdue invoice.",
        "Our overdue invoice stops an automatic transfer after leaving out a price.",
        "Our overdue invoice stops an automatic transfer with a price left out.",
        "Our overdue invoice stops an automatic transfer omitted from the result.",
        "Setting a value out of range stops an automatic transfer on our overdue invoice.",
    ],
)
async def test_a_report_can_describe_missing_input_or_displayed_text(context: str) -> None:
    index = _catalog(text=_LOCAL, linked=False)
    query = context + " " + _REPORT.partition(". ")[2]
    assert index.shortlist(query, expected_commit=_HEAD) == (_OWNER,)


@pytest.mark.parametrize(
    "phrase",
    ["missing from search results", "absent in the search", "omitted from search results"],
)
async def test_a_problem_in_search_is_not_a_search_directive(phrase: str) -> None:
    query = (
        f"The overdue invoice is {phrase}. "
        "How is the account credit limit applied? Which invoice skips transfer?"
    )
    index = _catalog(text=_LOCAL, linked=False)
    local = index.catalog.defer_sources(lambda *_: _LOCAL, expected_commit=_HEAD)
    assert local and local.shortlist(query, expected_commit=_HEAD) == (_OWNER,)


@pytest.mark.parametrize(
    "condition",
    [
        "With search enabled",
        "After a search",
        "With a module enabled",
        "In our code",
        "A customer entered a postal code",
        "With the discount code removed",
        "In the latest module",
        "The module was updated",
    ],
)
@pytest.mark.parametrize(
    "second", ["Which invoice skips transfer?", "Why does the invoice skip transfer?"]
)
async def test_a_runtime_condition_keeps_the_existing_lookup(condition: str, second: str) -> None:
    query = (
        f"{condition}, our overdue invoice stops an automatic transfer. "
        f"How is the account credit limit applied? {second}"
    )
    index = _catalog(text=_LOCAL, linked=False)
    local = index.catalog.defer_sources(lambda *_: _LOCAL, expected_commit=_HEAD)
    assert local and local.shortlist(query, expected_commit=_HEAD) == (_OWNER,)


@pytest.mark.parametrize(
    "instruction",
    [
        ", but steer clear of the NAME module",
        ", but keep NAME off the list",
        ", then pass over NAME",
        ", and kindly skip NAME",
        ", yet do not touch NAME",
        ", but consider only billing",
        " but keep NAME off the list",
        " and steer clear of NAME",
        ", and the display changes, but steer clear of NAME",
        " after I reopen a form, and steer clear of NAME",
    ],
)
async def test_a_trailing_instruction_in_the_observation_stops_the_read(instruction: str) -> None:
    def restricted(query: str, stem: str) -> str:
        return query.replace(". ", instruction.replace("NAME", stem) + ". ", 1)

    local = _catalog(text=_LOCAL, linked=False)
    deferred = local.catalog.defer_sources(
        lambda *_: pytest.fail("a trailing exclusion triggered a read"), expected_commit=_HEAD
    )
    question = restricted(_REPORT, "control")
    assert deferred and not deferred.shortlist(question, expected_commit=_HEAD)
    assert not local.shortlist(question, expected_commit=_HEAD)
    assert not await _compare(restricted(_QUERY, "ledger"))


async def test_a_condition_can_describe_an_operation_that_the_subject_skips() -> None:
    index = _catalog(text=_LOCAL, linked=False)
    query = _REPORT.replace("Why does the invoice", "If credit is low, why does the invoice")
    assert index.shortlist(query, expected_commit=_HEAD) == (_OWNER,)
    for restricted in (
        "If you skip the control module",
        "If the invoice skips transfer, skip reading",
    ):
        assert not index.shortlist(
            query.replace("If credit is low", restricted), expected_commit=_HEAD
        )


async def test_two_questions_can_identify_one_location_without_an_explicit_count() -> None:
    index = _catalog(text=_LOCAL, linked=False)
    query = _REPORT.replace("How is", "Where is").replace("Why does", "Where does")
    assert index.shortlist(query, expected_commit=_HEAD) == (_OWNER,)
    assert not index.shortlist(
        query.replace("Where is", "In which two files is"), expected_commit=_HEAD
    )


@pytest.mark.parametrize(
    "body",
    ["raise NotImplementedError", "pass", "return None", "return invoice", "return account.credit"],
)
@pytest.mark.parametrize("prefix", ["", "_", "__"])
async def test_declarations_alone_cannot_establish_an_implementation(
    body: str, prefix: str
) -> None:
    body = body.replace("account.credit", f"{prefix}account.credit")
    text = (
        f"def {prefix}skip_transfer(\n"
        f"    invoice, {prefix}account, {prefix}credit, {prefix}limit\n):\n    {body}\n"
    )
    index = _catalog(text=_LOCAL | {_OWNER: text}, linked=False)
    assert not index.shortlist(_REPORT, expected_commit=_HEAD)
    alternate = _REPORT.replace("Why does the invoice skip", "Which invoice skips")
    assert not index.shortlist(alternate, expected_commit=_HEAD)

    choice = await _choice(_QUERY)
    empty = body.replace("invoice", "payment").replace(f"{prefix}account.credit", "payment")
    sources = _SOURCES | {_OTHER: f"def {prefix}restore_payment_balance(payment):\n    {empty}\n"}
    assert not choice.candidate_lines(
        _QUERY, sources=_catalog(text=sources, linked=False), texts=sources, expected_commit=_HEAD
    )


@pytest.mark.parametrize(
    ("prefix", "word"),
    [
        ("async ", "async"),
        ("async \\\n", "async"),
        ("@billing\n", "billing"),
        ("@register(\n    billing,\n)\n", "billing"),
        ("from orders import billing\n", "billing"),
        ("import billing\n", "billing"),
        ("if TYPE_CHECKING: import billing\n", "billing"),
        ("if TYPE_CHECKING: from billing import submit\n", "billing"),
        ("try: import billing\nexcept ImportError: pass\n", "billing"),
    ],
)
async def test_a_declaration_modifier_cannot_supply_a_missing_action(
    prefix: str, word: str
) -> None:
    query = _QUERY.replace("Which payment", f"Which {word} payment")
    sources = _SOURCES | {_OTHER: prefix + "def restore_payment_balance(payment):\n    pass\n"}
    choice = await _choice(query)
    assert not choice.candidate_lines(
        query, sources=_catalog(text=sources, linked=False), texts=sources, expected_commit=_HEAD
    )
    definition = (
        "def settle(invoice, limit, account):\n"
        "    if invoice.overdue:\n"
        "        invoice.skip_transfer = True\n"
        "    return invoice\n"
    )
    index = _catalog(text=_LOCAL | {_OWNER: prefix + definition}, linked=False)
    report = _REPORT.replace("account credit", f"{word} account credit")
    assert not index.shortlist(report, expected_commit=_HEAD)


async def test_a_visible_stub_cannot_anchor_a_comparison() -> None:
    stub = "def submit(parcel, weight):\n    pass\n"
    rows = [
        dict(_row(_ORIGIN), body="1\tdef submit(parcel, weight):\n2\t    pass\n", end_line=2),
        _row(_TARGET),
    ]
    sources = _SOURCES | {_ORIGIN: stub}
    choice = await _choice(_QUERY, results=rows)
    assert not choice.candidate_lines(
        _QUERY, sources=_catalog(text=sources, linked=False), texts=sources, expected_commit=_HEAD
    )


async def test_a_scope_prefix_also_applies_after_questions_are_joined() -> None:
    question = _REPORT.replace("Why does the invoice skip", "Which invoice skips")
    index = _catalog(text=_LOCAL, linked=False)
    deferred = index.catalog.defer_sources(
        lambda *_: pytest.fail("an excluded file would be read"), expected_commit=_HEAD
    )
    assert deferred
    for prefix in ("Ignoring the control module, ", "Leaving the control module out, "):
        query = prefix + question.replace("Our", "our")
        assert not deferred.shortlist(query, expected_commit=_HEAD)
        assert not index.shortlist(query, expected_commit=_HEAD)


async def test_an_observed_name_can_be_checked_in_the_winning_implementation() -> None:
    query = _REPORT.replace("Our overdue invoice", "Our overdue invoice with overdue_balance set")
    index = _catalog(
        text=_LOCAL
        | {_OWNER: _LOCAL[_OWNER].replace("invoice.balance", "invoice.overdue_balance")},
        linked=False,
    )
    assert index.shortlist(query, expected_commit=_HEAD) == (_OWNER,)
    assert not index.shortlist(
        query.replace("overdue_balance", "old_balance"), expected_commit=_HEAD
    )


async def test_a_dotted_observation_needs_the_member_access_in_code() -> None:
    query = _REPORT.replace("Our overdue invoice", "Our overdue invoice with invoice.balance set")
    index = _catalog(text=_LOCAL, linked=False)
    assert index.shortlist(query, expected_commit=_HEAD) == (_OWNER,)
    for spelling in (
        "account.balance",
        "invoice.credit",
        "balance.invoice",
        "other.invoice.balance",
    ):
        missing = query.replace("invoice.balance", spelling)
        assert not index.shortlist(missing, expected_commit=_HEAD)
    no_access = _LOCAL[_OWNER].replace("invoice.balance", "get_balance(invoice) # invoice.balance")
    other = _catalog(text=_LOCAL | {_OWNER: no_access}, linked=False)
    assert not other.shortlist(query, expected_commit=_HEAD)


async def test_field_checks_do_not_reweight_unrelated_questions() -> None:
    access = _catalog(text=_LOCAL, linked=False)
    expression = _LOCAL[_OWNER].replace("invoice.balance", "invoice + balance")
    other = _catalog(text=_LOCAL | {_OWNER: expression}, linked=False)
    original = next(d for d in access._passage_docs if d.path == _OWNER)
    changed = next(d for d in other._passage_docs if d.path == _OWNER)
    assert original.layout == changed.layout
    assert original.positions == changed.positions
