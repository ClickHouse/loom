"""A shared report cannot stand in for either requested operation."""

from __future__ import annotations

from itertools import permutations
from typing import Any
from unittest.mock import Mock

import pytest

from tests.unit.test_sdk_file_sources import _COMMIT, _catalog, _preview, _select

_REPORT = "The nightly invoice reconciliation fails. "
_FIRST = "Where does the service reject duplicate orders"
_SECOND = "where does it store delivery receipts?"
_BOTH = _FIRST + " and " + _SECOND
_QUERY = _REPORT + _BOTH


def _files(language: str) -> dict[str, str]:
    if language == "py":
        return {
            "src/guards.py": "def reject_duplicate_orders(orders):\n    if len(set(orders)) != len(orders):\n        raise ValueError()",
            "src/storage.py": "def store_delivery_receipts(receipts):\n    return delivery.store(receipts)",
            "src/outbound.py": "def nightly_invoice_reconciliation():\n    return render(nightly_invoice)",
        }
    return {
        "src/guards.ts": "function rejectDuplicateOrders(orders:string[]){if (new Set(orders).size !== orders.length) throw Error()}",
        "src/storage.ts": "function storeDeliveryReceipts(receipts:string[]){ return delivery.store(receipts) }",
        "src/outbound.ts": "function nightlyInvoiceReconciliation(){ return render(nightlyInvoice) }",
    }


def _page(files: dict[str, str], paths: tuple[str, ...]) -> dict[str, Any]:
    preview = _preview(paths, sources=files)
    for row in preview["results"]:
        lines = files[row["path"]].splitlines()
        row["body"] = "".join(f"{i}\t{line}\n" for i, line in enumerate(lines[:3], 1))
        row["end_line"] = len(lines)
    return preview


@pytest.mark.parametrize("language", ["py", "ts"])
@pytest.mark.parametrize("order", list(permutations(range(3))))
async def test_only_the_two_requested_functions_survive_in_live_order(
    language: str, order: tuple[int, ...]
) -> None:
    files = _files(language)
    paths = tuple(tuple(files)[x] for x in order)
    actions = set(tuple(files)[:2])
    expected = tuple(p for p in paths if p in actions)
    page = _page(files, paths)
    assert await _select(page, _QUERY, files) == expected
    catalog = _catalog(files)
    read = Mock(return_value=files)
    deferred = catalog.defer_sources(read, expected_commit=_COMMIT)
    assert deferred
    assert await deferred._check_preview(_QUERY, "org", "code-a", page) == expected
    read.assert_called_once_with(_COMMIT, catalog.source_paths)


@pytest.mark.parametrize("language", ["py", "ts"])
async def test_the_report_cannot_replace_a_missing_first_action(language: str) -> None:
    files = _files(language)
    a, b, c = files
    for paths in ((b, c), (c, b), (a, c), (c, a)):
        assert not await _select(_page(files, paths), _QUERY, files)


@pytest.mark.parametrize("language", ["py", "ts"])
@pytest.mark.parametrize(
    "change",
    [
        {"via": "lexical"},
        {"symbol": "src.other::reject_duplicate_orders"},
        {"end_line": 7},
        {"body": "1\tdef another(orders):\n"},
        {"elided": True},
        {"kind": "class_skeleton"},
    ],
)
async def test_an_unverified_third_result_cannot_replace_a_live_candidate(
    language: str, change: dict[str, Any]
) -> None:
    files = _files(language)
    a, b, c = files
    page = _page(files, (b, c, a))
    page["results"][2].update(change)
    assert not await _select(page, _QUERY, files)


@pytest.mark.parametrize(
    "query",
    [
        _BOTH,
        "Inspect the nightly invoice reconciliation. " + _BOTH,
        _QUERY.replace("duplicate orders", "duplicate orders in billing"),
        _QUERY.replace("store delivery receipts", "store delivery receipts and send notices"),
        _QUERY.replace("reject", "never reject"),
        _QUERY.replace("delivery receipts", "receipts for delivery"),
        _QUERY.replace("the service", "InvoiceRunner"),
        _QUERY.replace("it store", "it delete"),
    ],
)
async def test_a_third_row_needs_two_complete_actions_and_a_simple_report(query: str) -> None:
    files = _files("py")
    a, b, c = files
    assert not await _select(_page(files, (b, c, a)), query, files)


@pytest.mark.parametrize("language", ["py", "ts"])
async def test_a_rival_outside_the_preview_can_prevent_the_choice(language: str) -> None:
    files = _files(language)
    a, b, c = files
    page = _page(files, (b, c, a))
    files["src/extra." + language] = files[a]
    assert not await _select(page, _QUERY, files)


async def test_a_numbered_python_stub_is_insufficient() -> None:
    files = _files("py")
    a, b, c = files
    files[a] = "def reject_duplicate_orders(orders):\n    pass"
    assert not await _select(_page(files, (b, c, a)), _QUERY, files)


@pytest.mark.parametrize(
    "body",
    [
        "if dup(orders) { reject(orders) }",
        "/* TODO */ ;",
        'panic("not implemented")',
        'panic ("TODO")',
        "return nil",
        "return reject(orders)",
    ],
)
def test_go_package_functions_can_span_the_first_and_last_files(body: str) -> None:
    from loom.file_catalog import from_files

    from tests.unit.test_sdk_file_sources import _row

    result = " error" if body.startswith("return") else ""
    sources = {
        "src/guards.go": "package shop\nfunc RejectDuplicateOrders(orders []Order)"
        + result
        + " { "
        + body
        + " }",
        "src/storage.go": "package shop\nfunc StoreDeliveryReceipts(receipts []Receipt) { delivery.Store(receipts) }",
        "src/outbound.go": "package shop\nfunc NightlyInvoiceReconciliation() { render(nightlyInvoice) }",
    }
    a, b, c = sources
    page = _page(sources, (b, c, a))
    rows = []
    for item in page["results"]:
        path = item["path"]
        text = sources[path]
        line = text.splitlines()[1]
        name = line.split("(", 1)[0].split()[1]
        entry = _row(path, text)
        symbol = "src.shop::" + name
        entry["declarations"][0].update(name=name, qualified_name=symbol, start_line=2)
        rows.append(entry)
        item.update(symbol=symbol, start_line=2, body="2\t" + line + "\n")
    catalog = from_files(
        "org", "code-a", dict(files=rows, total=len(rows), truncated=False, as_of=page["as_of"])
    )
    assert catalog
    local = catalog.with_sources(sources, expected_commit=_COMMIT)
    assert local
    expected = (b, a) if body.startswith(("if", "return reject")) else ()
    assert local._check_preview(_QUERY, "org", "code-a", page) == expected


@pytest.mark.parametrize("language", ["py", "ts"])
@pytest.mark.parametrize("mismatch", ["stub", "clipped", "comment", "unavailable", "stale"])
async def test_do_not_add_a_third_file_without_visible_implementation(
    language: str, mismatch: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sys

    files = _files(language)
    a, b, c = files
    if mismatch == "stub":
        files[a] = (
            "def reject_duplicate_orders(orders):\n    raise NotImplementedError"
            if language == "py"
            else "function rejectDuplicateOrders(orders:string[]) {}"
        )
    if mismatch == "comment":
        files[a] = (
            "def reject_duplicate_orders(orders):\n    # not implemented"
            if language == "py"
            else "function rejectDuplicateOrders(orders:string[]) { /* not implemented */ }"
        )
    page = _page(files, (b, c, a))
    if mismatch == "clipped":
        row = page["results"][2]
        row["body"] = (
            row["body"].partition("\n")[0] + "\n" if language == "py" else row["body"][:-2] + "\n"
        )
    if mismatch == "stale":
        page["as_of"]["commit"] = "f" * 40
        for row in page["results"]:
            row["next"] = "code.read expected_commit=" + "f" * 40
    if mismatch == "unavailable":
        monkeypatch.setitem(
            sys.modules,
            "tree_sitter_python" if language == "py" else "tree_sitter_typescript",
            None,
        )
    assert not await _select(page, _QUERY, files)


@pytest.mark.parametrize("arg", ["service", "orders", "duplicate"])
async def test_one_incidental_word_cannot_turn_the_report_into_a_request(arg: str) -> None:
    files = _files("py")
    a, b, c = files
    files[c] = f"def nightly_invoice_reconciliation({arg}):\n    return render({arg})"
    page = _page(files, (b, c))
    assert not await _select(page, _QUERY, files)


def test_the_prose_report_need_not_supply_the_method_name() -> None:
    files = _files("py")
    a, b, c = files
    query = "The import fails on the monthly statements. " + _BOTH
    page = _page(files, (b, c, a))
    local = _catalog(files).with_sources(files, expected_commit=_COMMIT)
    assert local
    assert local._check_preview(query, "org", "code-a", page) == (b, a)


@pytest.mark.parametrize(
    "question",
    [
        _BOTH.replace("duplicate", "the duplicate"),
        _BOTH.replace("delivery", "the delivery"),
        _BOTH.replace("duplicate orders", "a duplicate order").replace(
            "delivery receipts", "a delivery receipt"
        ),
    ],
)
async def test_articles_do_not_change_the_requested_operations(question: str) -> None:
    files = _files("py")
    a, b, c = files
    assert await _select(_page(files, (c, b, a)), _REPORT + question, files) == (b, a)


@pytest.mark.parametrize("operation", ["store delivery receipts", "reject duplicate orders"])
async def test_a_report_may_repeat_either_operation(operation: str) -> None:
    files = _files("py")
    a, b, c = files
    query = f"The nightly invoice reconciliation fails to {operation}. " + _BOTH
    assert _catalog(files).source_paths_for(query, expected_commit=_COMMIT) == tuple(files)
    assert await _select(_page(files, (b, c, a)), query, files) == (b, a)
    assert not await _select(_page(files, (b, c, a)), query.replace("fails", "never fails"), files)


@pytest.mark.parametrize(
    "question",
    [_BOTH.replace("reject", "approve"), _BOTH.replace("store", "delete")],
)
async def test_objects_alone_cannot_confirm_a_different_verb(question: str) -> None:
    files = _files("py")
    query = "The import fails on the monthly statements. " + question
    assert not await _select(_page(files, tuple(files)), query, files)


async def test_a_generic_subject_and_a_noun_cannot_confirm_the_second_action() -> None:
    files = _files("py")
    a, _, c = files
    files[c] = (
        "def nightly_invoice_reconciliation(service, delivery):\n    return render(service, delivery)"
    )
    query = (
        _REPORT
        + "Where does it reject duplicate orders and where does the service store delivery receipts?"
    )
    assert not await _select(_page(files, (a, c)), query, files)


@pytest.mark.parametrize(
    "clause",
    [
        "our service reject duplicate orders",
        "the service retry",
        "the service reject duplicate-orders",
        "the service retry now",
    ],
)
async def test_the_report_and_subject_alone_are_insufficient(clause: str) -> None:
    files = _files("py")
    _, b, c = files
    files[c] = "def nightly_invoice_reconciliation(service):\n    return render(service)"
    query = _QUERY.replace("the service reject duplicate orders", clause)
    assert not await _select(_page(files, (b, c)), query, files)


@pytest.mark.parametrize(
    "body", ['"TODO";', 'throw new Error("Not implemented")', "/*later*/ ;", "return;"]
)
async def test_a_placeholder_is_not_an_implementation(body: str) -> None:
    files = _files("ts")
    a, b, c = files
    files[a] = "function rejectDuplicateOrders(orders:string[]){ " + body + " }"
    assert not await _select(_page(files, (b, c, a)), _QUERY, files)


@pytest.mark.parametrize(
    "change",
    [
        {
            "body": "1\tdef reject_duplicate_orders(orders):\n2\t    raise NotImplementedError\n3\tprint('top-level')\n"
        },
        {"kind": "method"},
        {
            "body": "1\tdef reject_duplicate_orders(orders):\n3\t    a = len(orders)\n3\t    return a\n"
        },
        {"body": "1\tdef reject_duplicate_orders(orders):\n2\t    reject(orders)\n3\t# comment\n"},
    ],
)
async def test_kind_and_extent_need_to_agree_with_the_opening(change: dict[str, str]) -> None:
    files = _files("py")
    a, b, c = files
    page = _page(files, (b, c, a))
    page["results"][2].update(change)
    assert not await _select(page, _QUERY, files)


@pytest.mark.parametrize("verb", ["get", "find", "use"])
async def test_an_unindexed_verb_needs_the_matching_declaration(verb: str) -> None:
    files = _files("py")
    a, b, _ = files
    files[b] = (
        f"def {verb}_delivery_receipts(receipts):\n    if receipts:\n        return delivery.get(receipts)\n    return []"
    )
    q = "The import fails on the monthly statements. " + _BOTH.replace("store", verb)
    page = _page(files, (b, a))
    assert await _select(page, q, files) == (b, a)
    assert not await _select(page, q.replace(f"{verb} delivery", "delete delivery"), files)


@pytest.mark.parametrize(
    "query",
    [
        _QUERY.replace(". Where", ", where"),
        "The job fails. The queue stalls. " + _QUERY,
        _QUERY.replace(". Where", " where"),
    ],
)
async def test_ordered_actions_keep_their_own_evidence_with_any_preface(query: str) -> None:
    files = _files("py")
    _, b, c = files
    assert not await _select(_page(files, (b, c)), query, files)


@pytest.mark.parametrize("name", ["reject_duplicate_orders_2", "reject_2_duplicate_orders"])
async def test_numeric_qualifiers_prevent_an_exact_action_match(name: str) -> None:
    files = _files("py")
    a, b, c = files
    files[a] = files[a].replace("reject_duplicate_orders", name)
    assert not await _select(_page(files, (b, c, a)), _QUERY, files)


@pytest.mark.parametrize(
    ("language", "body"),
    [
        ("py", "def reject_duplicate_orders(orders):\n    return ..."),
        ("py", "def reject_duplicate_orders(orders):\n    if orders:\n        pass"),
        ("ts", "function rejectDuplicateOrders(orders:string[]){ { /* TODO */ } }"),
        ("ts", "function rejectDuplicateOrders(orders:string[]){ if (orders) { } }"),
    ],
)
async def test_a_compound_placeholder_cannot_justify_the_third_match(
    language: str, body: str
) -> None:
    files = _files(language)
    a, b, c = files
    files[a] = body
    assert not await _select(_page(files, (b, c, a)), _QUERY, files)


@pytest.mark.parametrize("name", ["Client", "the Client", "our Client"])
async def test_a_capitalized_subject_can_be_a_named_declaration(name: str) -> None:
    files = _files("py")
    a, b, _ = files
    files[b] = "def Client(delivery):\n    return delivery.receipts()[0]"
    page = _page(files, (b, a))
    query = f"When delivery stalls, where does the service reject duplicate orders and where does {name} choose delivery receipts?"
    assert await _select(page, query, files) == (b, a)


@pytest.mark.parametrize(
    ("subject", "arg"),
    [
        ("does that service", "service"),
        ("can the service", "service"),
        ("does the application", "application"),
        ("will our application", "application"),
        ("should a worker", "worker"),
    ],
)
async def test_a_subject_only_hit_cannot_supply_the_first_action(subject: str, arg: str) -> None:
    files = _files("py")
    _, b, c = files
    files[c] = f"def nightly_invoice_reconciliation({arg}):\n    return render({arg})"
    question = _QUERY.replace("does the service", subject)
    assert not await _select(_page(files, (b, c)), question, files)


@pytest.mark.parametrize(
    "stub",
    [
        "_ = orders",
        "unused = orders",
        "return orders",
        "return NotImplemented",
        "return builtins.NotImplemented",
        "if orders: raise NotImplementedError",
        "if orders: raise builtins.NotImplementedError()",
    ],
)
async def test_an_explicit_python_placeholder_cannot_support_a_match(stub: str) -> None:
    files = _files("py")
    a, b, c = files
    files[a] = "def reject_duplicate_orders(orders):\n    " + stub
    assert not await _select(_page(files, (b, c, a)), _QUERY, files)


async def test_a_generic_subject_cannot_resolve_competing_implementations() -> None:
    files = _files("py")
    a, b, c = files
    files[a] = "def reject_duplicate_orders(service):\n    service.reject()"
    files["src/alternate.py"] = "def reject_duplicate_order(orders):\n    reject(orders)"
    page = _page(files, (b, c, a))
    assert not await _select(page, _QUERY, files)
    assert not await _select(page, _QUERY.replace("the service", "it"), files)


async def test_a_command_can_name_a_cross_cutting_operation_but_a_report_cannot() -> None:
    files = _files("py")
    a, b, _ = files
    page = _page(files, (a, b))
    ask = "Where is the order inspected and where does it store delivery receipts?"
    assert await _select(page, "Find both ends of duplicate processing. " + ask, files) == (a, b)
    assert not await _select(page, "The duplicate processing fails. " + ask, files)


@pytest.mark.parametrize("subject", ["that service", "the application", "a worker", "the queue"])
async def test_an_unbound_subject_and_one_modifier_do_not_confirm_an_action(subject: str) -> None:
    files = _files("py")
    _, b, c = files
    word = subject.split()[-1]
    files[c] = (
        f"def nightly_invoice_reconciliation({word}, duplicate):\n    return render({word}, duplicate)"
    )
    query = _QUERY.replace("the service", subject)
    assert not await _select(_page(files, (b, c)), query, files)


@pytest.mark.parametrize(
    "message",
    ["Not implemented", "Not yet implemented", "TODO", "not-implemented", "unimplemented"],
)
async def test_a_guarded_typescript_placeholder_is_not_an_implementation(message: str) -> None:
    files = _files("ts")
    a, b, c = files
    files[a] = (
        'function rejectDuplicateOrders(orders:string[]){if (orders) throw new Error("'
        + message
        + '")}'
    )
    assert not await _select(_page(files, (b, c, a)), _QUERY, files)


@pytest.mark.parametrize(
    "report",
    [
        "The duplicate report fails to show invoices. ",
        "The duplicate check cannot find anything. ",
        "The duplicate check fails to find invoices. ",
    ],
)
async def test_a_command_word_inside_a_report_cannot_supply_an_operation(report: str) -> None:
    files = _files("py")
    a, b, _ = files
    ask = "Where is the order inspected and where does it store delivery receipts?"
    assert not await _select(_page(files, (a, b)), report + ask, files)


@pytest.mark.parametrize("order", list(permutations(range(3))))
async def test_no_phrase_can_span_the_two_questions(order: tuple[int, ...]) -> None:
    files = _files("py")
    a, b, c = files
    files["src/extra.py"] = (
        "def delivery_receipts_reject_duplicate(invoice):\n    return render(invoice)"
    )
    paths = tuple((a, b, c)[idx] for idx in order)
    assert await _select(_page(files, paths), _QUERY, files) == tuple(p for p in paths if p != c)


@pytest.mark.parametrize(
    ("language", "body"),
    [
        (
            "py",
            "def reject_duplicate_orders(orders):\n    _ = orders\n    raise NotImplementedError",
        ),
        ("py", "def reject_duplicate_orders(orders):\n    log(orders)\n    return NotImplemented"),
        (
            "ts",
            'function rejectDuplicateOrders(orders:string[]){ console.log(orders); throw new Error("Not implemented") }',
        ),
    ],
)
async def test_an_earlier_statement_cannot_hide_a_placeholder(language: str, body: str) -> None:
    files = _files(language)
    a, b, c = files
    files[a] = body
    assert not await _select(_page(files, (b, c, a)), _QUERY, files)


async def test_a_modified_generic_subject_does_not_supply_a_verb() -> None:
    files = _files("py")
    _, b, c = files
    files[c] = (
        "def nightly_invoice_reconciliation(service, duplicate):\n    return render(service, duplicate)"
    )
    query = _QUERY.replace("the service", "the checkout service")
    assert not await _select(_page(files, (b, c)), query, files)


@pytest.mark.parametrize("damage", ["absent", "clipped", "lexical"])
@pytest.mark.parametrize(
    "lead", [_REPORT, "The nightly invoice reconciliation fails to store delivery receipts. "]
)
@pytest.mark.parametrize("noun", ["orders", "purchase orders", "pending purchase orders"])
async def test_a_report_cannot_turn_a_different_object_into_a_match(
    damage: str, lead: str, noun: str
) -> None:
    files = _files("py")
    a, b, c = files
    files[c] = (
        "def reject_duplicate_invoices(invoice):\n    return nightly_invoice_reconciliation.reject(invoice)"
    )
    page = _page(files, (b, c) if damage == "absent" else (b, c, a))
    if damage == "clipped":
        row = page["results"][2]
        row["body"] = row["body"].splitlines()[0] + "\n"
    if damage == "lexical":
        page["results"][2]["via"] = "lexical"
    assert not await _select(page, lead + _BOTH.replace("orders", noun), files)
