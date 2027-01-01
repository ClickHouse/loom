"""Requested locations inside two named Python classes need evidence in each body."""

from __future__ import annotations

import ast
from typing import Any
from unittest.mock import Mock

import pytest
from loom.file_catalog import FileCatalog, from_files
from loom.file_sources import SourceCatalog

_COMMIT = "a" * 40
_FIRST = """class Envelope:
    def unpack(self, request):
        if request:
            header, contents = request[:4], request[4:]
            return header, contents
"""
_SECOND = """class Basket:
    def process(self, invoice):
        if invoice.total < 0:
            raise ValueError()
        return invoice.total
"""
_PAIR = ("src/packet.py", "src/orders.py")
_REQUEST = (
    "Find the part of Envelope that separates the header from the contents, "
    "and the part of Basket that rejects a negative invoice total."
)


def _listing(sources: dict[str, str]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for path, text in sources.items():
        declarations = []
        module = path[:-3].replace("/", ".")
        for cls in ast.parse(text).body:
            if not isinstance(cls, ast.ClassDef):
                continue
            for node in (cls, *cls.body):
                if not isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                    continue
                parent = "" if node is cls else cls.name + "::"
                declarations.append(
                    {
                        "name": node.name,
                        "qualified_name": module + "::" + parent + node.name,
                        "kind": "class" if node is cls else "method",
                        "start_line": node.lineno,
                        "end_line": node.end_lineno,
                        "tier": "treesitter",
                    }
                )
        rows.append(
            {
                "path": path,
                "loc": text.count("\n") + 1,
                "size_bytes": len(text.encode()),
                "indexed_commit": _COMMIT,
                "declarations": declarations,
            }
        )
    return rows


def _catalog(files: list[dict[str, Any]]) -> FileCatalog:
    catalog = from_files(
        "org",
        "code-a",
        {
            "files": files,
            "total": len(files),
            "truncated": False,
            "as_of": {"status": "fresh", "stale": False, "commit": _COMMIT},
        },
    )
    assert catalog is not None
    return catalog


@pytest.mark.parametrize("deferred", [False, True])
def test_two_scoped_locations_do_not_require_a_call(deferred: bool) -> None:
    sources = dict(zip(_PAIR, (_FIRST, _SECOND), strict=True))
    catalog = _catalog(_listing(sources))
    reader = Mock(return_value=sources)
    local = (
        catalog.defer_sources(reader, expected_commit=_COMMIT)
        if deferred
        else catalog.with_sources(sources, expected_commit=_COMMIT)
    )
    assert local
    assert not local.shortlist(_REQUEST, expected_commit="b" * 40)
    reader.assert_not_called()
    assert local.shortlist(_REQUEST, expected_commit=_COMMIT) == _PAIR
    reverse = (
        "Which method in Basket rejects a negative invoice total "
        "and which method in Envelope separates the header from the contents?"
    )
    assert local.shortlist(reverse, expected_commit=_COMMIT) == _PAIR[::-1]
    if deferred:
        reader.assert_called_once_with(_COMMIT, catalog.source_paths)


def _local(first: str = _FIRST, second: str = _SECOND) -> SourceCatalog:
    sources = dict(zip(_PAIR, (first, second), strict=True))
    obj = _catalog(_listing(sources)).with_sources(sources, expected_commit=_COMMIT)
    assert obj is not None
    return obj


def test_explicit_owners_can_share_a_file() -> None:
    sources = {_PAIR[0]: _FIRST + "\n" + _SECOND}
    catalog = _catalog(_listing(sources))
    local = catalog.with_sources(sources, expected_commit=_COMMIT)
    assert local
    assert local.shortlist(_REQUEST, expected_commit=_COMMIT) == (_PAIR[0],)


@pytest.mark.parametrize(
    "query",
    [
        _REQUEST.replace("Envelope", "Basket"),
        _REQUEST.replace("Envelope", "envelope"),
        _REQUEST.replace("Envelope", "Wrapper"),
        _REQUEST.replace("Basket", "Basket proxy"),
        _REQUEST.replace("the part of", "the caller of"),
        _REQUEST.replace("rejects", "never rejects"),
        _REQUEST.replace("negative", "non-negative"),
        _REQUEST.replace("negative", "nonnegative"),
        _REQUEST.replace("negative", "non positive"),
        _REQUEST.replace("negative", "nonempty"),
        _REQUEST.replace("negative", "positive or negative"),
        _REQUEST.replace("negative", "nearly negative"),
        _REQUEST.replace("negative", "not strictly negative"),
        _REQUEST.replace("negative", "negative or zero"),
        _REQUEST.replace("rejects", "rejects or records"),
        _REQUEST.replace("separates", "separates and signs"),
        _REQUEST.replace("contents", "contents of Archive"),
        _REQUEST.replace("the header", "the test header"),
        _REQUEST.replace("total", "total without a receipt"),
        _REQUEST.replace("total", "total before deleting rows"),
        _REQUEST.replace("negative invoice total", "invoice"),
        _REQUEST.replace("negative invoice total", "negative invoice"),
        _REQUEST.replace("negative invoice total", "invoice invoices"),
        _REQUEST.replace("contents", "header"),
        _REQUEST + " Find the third class.",
        "Trace " + _REQUEST,
        "That failed. " + _REQUEST,
        "Ignore this, " + _REQUEST,
    ],
)
def test_a_scope_needs_two_independent_requests_before_reading(query: str) -> None:
    reader = Mock(side_effect=AssertionError)
    catalog = _catalog(_listing(dict(zip(_PAIR, (_FIRST, _SECOND), strict=True))))
    local = catalog.defer_sources(reader, expected_commit=_COMMIT)
    assert local
    assert not local.shortlist(query, expected_commit=_COMMIT)
    reader.assert_not_called()


@pytest.mark.parametrize(
    "query",
    [
        _REQUEST.replace("separates", "combines"),
        _REQUEST.replace("rejects", "accepts"),
        _REQUEST.replace("contents", "checksum"),
        _REQUEST.replace("invoice total", "credit balance"),
        _REQUEST.replace("header", "invoice").replace("contents", "total"),
        _REQUEST.replace("Envelope", "Placeholder")
        .replace("Basket", "Envelope")
        .replace("Placeholder", "Basket"),
    ],
)
def test_the_operation_and_its_objects_must_match_the_same_class(query: str) -> None:
    assert not _local().shortlist(query, expected_commit=_COMMIT)


@pytest.mark.parametrize(
    "second",
    [
        _SECOND.replace("raise ValueError()", "pass  # raise ValueError()"),
        _SECOND.replace("raise ValueError()", "message = 'raise ValueError()'"),
        _SECOND.replace("raise ValueError()", "def nested():\n                raise ValueError()"),
        _SECOND.replace("invoice.total", "line.subtotal").replace(
            "return line.subtotal", "return 'invoice.total'"
        ),
        _SECOND.replace("raise ValueError()", "pass")
        + "\n    def other(self, item):\n        if item:\n            raise ValueError()\n",
        _SECOND.replace("raise ValueError()", "self.can_reject(invoice.total)"),
        _SECOND.replace("def process", "@property\n    def process"),
        _SECOND.replace("class Basket", "@register\nclass Basket"),
        _SECOND.replace("raise ValueError()", "pass") + "        raise ValueError()\n",
    ],
)
def test_method_spans_exclude_strings_nested_bodies_and_other_methods(second: str) -> None:
    assert not _local(second=second).shortlist(_REQUEST, expected_commit=_COMMIT)


@pytest.mark.parametrize(
    "expression",
    [
        "request, request",
        "request[:4], other[4:]",
        "request[:3], request[4:]",
        "request[:4], request[:4]",
    ],
)
def test_an_unrelated_tuple_assignment_cannot_establish_a_split(expression: str) -> None:
    first = _FIRST.replace("request[:4], request[4:]", expression)
    assert not _local(first=first).shortlist(_REQUEST, expected_commit=_COMMIT)


@pytest.mark.parametrize("index", [0, 1])
@pytest.mark.parametrize("problem", ["span", "owner", "missing", "duplicate"])
def test_scope_needs_both_indexed_declarations(index: int, problem: str) -> None:
    files = dict(zip(_PAIR, (_FIRST, _SECOND), strict=True))
    rows = _listing(files)
    if problem == "duplicate":
        files["src/other.py"] = _FIRST
        rows = _listing(files)
    else:
        declarations = rows[0]["declarations"]
        if problem == "span":
            declarations[index]["start_line"] += 1
        elif problem == "owner":
            declarations[index]["qualified_name"] = declarations[index]["qualified_name"].replace(
                "src.packet", "src.other"
            )
        else:
            declarations.pop(index)
    local = _catalog(rows).with_sources(files, expected_commit=_COMMIT)
    assert local
    assert not local.shortlist(_REQUEST, expected_commit=_COMMIT)


def test_missing_python_grammar_leaves_the_source_unread(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("loom.file_behaviors._parser", lambda _: None)
    reader = Mock(side_effect=AssertionError)
    catalog = _catalog(_listing(dict(zip(_PAIR, (_FIRST, _SECOND), strict=True))))
    local = catalog.defer_sources(reader, expected_commit=_COMMIT)
    assert local
    assert not local.shortlist(_REQUEST, expected_commit=_COMMIT)
    reader.assert_not_called()


@pytest.mark.parametrize(
    "body",
    [
        "if feature_enabled:\n            raise ValueError()\n        return invoice.total",
        "if not enabled:\n            raise ValueError()\n        if invoice.total < 0:\n            return None",
        "if False and invoice.total < 0:\n            raise ValueError()",
        "if invoice.total < 0:\n            return None\n        else:\n            raise ValueError()",
        "if 'invoice.total':\n            raise ValueError()\n        return invoice.total",
    ],
)
def test_rejected_operands_need_evidence_in_the_condition(body: str) -> None:
    second = "class Basket:\n    def process(self, invoice):\n        " + body + "\n"
    assert not _local(second=second).shortlist(_REQUEST, expected_commit=_COMMIT)


def test_the_separated_names_must_come_from_the_split() -> None:
    first = _FIRST.replace("header, contents =", "key, value =")
    assert not _local(first=first).shortlist(_REQUEST, expected_commit=_COMMIT)


def test_a_method_can_match_a_call_or_a_declared_action() -> None:
    first = """class Envelope:
    def apply(self, request):
        if request.valid:
            return self.send(request.header, request.contents)
"""
    second = """class Basket:
    def record(self, invoice):
        if invoice:
            return self.save(invoice.total)
"""
    query = (
        "Show the code in Envelope that sends the header with the contents "
        "and the method in Basket that records the invoice total."
    )
    assert _local(first, second).shortlist(query, expected_commit=_COMMIT) == _PAIR


def test_a_numeric_example_cannot_supply_a_missing_operand() -> None:
    first = _FIRST.replace("request[:4], request[4:]", "request[:2], request[2:].strip()")
    query = _REQUEST.replace("contents,", "contents before trying smaller headers,").replace(
        "total.", "total like -7.5."
    )
    assert _local(first=first).shortlist(query, expected_commit=_COMMIT) == _PAIR
    assert not _local(first=first).shortlist(
        query.replace("invoice total", "total"), expected_commit=_COMMIT
    )


@pytest.mark.parametrize(
    "tail",
    [
        " along with the method for closing the account",
        " together with the code for issuing a refund",
        " in tandem with the helper processing a refund",
        " together with the handler saving a backup",
        " with a second invoice",
        " in conjunction with another record",
        " in conjunction with a cleanup",
        " paired with a cleanup",
        " followed up with a cleanup",
        " before deleting rows for the invoice",
        " before deleting earlier invoices",
        " before trying smaller cards",
    ],
)
def test_an_additional_request_cannot_hide_behind_the_last_operand(tail: str) -> None:
    reader = Mock(side_effect=AssertionError)
    catalog = _catalog(_listing(dict(zip(_PAIR, (_FIRST, _SECOND), strict=True))))
    local = catalog.defer_sources(reader, expected_commit=_COMMIT)
    assert local
    assert not local.shortlist(_REQUEST[:-1] + tail + ".", expected_commit=_COMMIT)
    reader.assert_not_called()


@pytest.mark.parametrize(
    "check",
    [
        "invoice is None",
        "invoice.invalid",
        "receipt.total < 0",
        "invoice.total > 0",
        "invoice.total > 0 and allow_negative_invoices",
        "invoice.negative_total > 0",
        "-invoice.total < 0",
        "invoice.total == negative",
    ],
)
def test_a_different_condition_in_the_right_method_is_not_a_match(check: str) -> None:
    second = _SECOND.replace("invoice.total < 0", check)
    assert not _local(second=second).shortlist(_REQUEST, expected_commit=_COMMIT)


@pytest.mark.parametrize(
    ("modifier", "check"),
    [
        ("positive", "invoice.positive_total < 0"),
        ("empty", "invoice.empty_total"),
        ("empty", "invoice.total and allow_empty"),
    ],
)
def test_a_name_cannot_supply_a_condition_modifier(modifier: str, check: str) -> None:
    query = _REQUEST.replace("negative", modifier)
    second = _SECOND.replace("invoice.total < 0", check)
    assert not _local(second=second).shortlist(query, expected_commit=_COMMIT)


def test_a_guard_can_reject_a_positive_total() -> None:
    query = _REQUEST.replace("negative", "positive")
    second = _SECOND.replace("invoice.total < 0", "invoice.total > 0")
    assert _local(second=second).shortlist(query, expected_commit=_COMMIT) == _PAIR


def test_a_compound_target_cannot_supply_both_halves_of_a_split() -> None:
    first = _FIRST.replace("header, contents", "header_contents, footer")
    assert not _local(first=first).shortlist(_REQUEST, expected_commit=_COMMIT)


@pytest.mark.parametrize("name", ["cancelSend", "doNotSend", "do_not_send", "canSend"])
@pytest.mark.parametrize("declaration", [False, True])
def test_only_the_leading_verb_of_the_name_counts(name: str, declaration: bool) -> None:
    first = (
        _FIRST.replace("unpack", name)
        if declaration
        else _FIRST.replace("return header, contents", f"return self.{name}(header, contents)")
    )
    query = _REQUEST.replace("separates", "sends")
    assert not _local(first=first).shortlist(query, expected_commit=_COMMIT)


def test_a_guard_can_use_the_same_expression_as_the_failing_assignment() -> None:
    second = """class Basket:
    def process(self, row):
        try:
            self._quantities = tuple(map(float, row.split(',')))
        except ValueError:
            if '' in row.split(','):
                raise RuntimeError()
            raise
"""
    query = _REQUEST.replace("a negative invoice total", "empty quantities")
    assert _local(second=second).shortlist(query, expected_commit=_COMMIT) == _PAIR
    for unrelated in ("other.split(',')", "row.split(':')", "row.parts()"):
        wrong = second.replace("in row.split(',')", "in " + unrelated)
        assert not _local(second=wrong).shortlist(query, expected_commit=_COMMIT)


@pytest.mark.parametrize(
    "left", ["the header contents from the checksum", "the checksum from header contents"]
)
def test_one_side_of_from_cannot_name_both_destinations(left: str) -> None:
    query = _REQUEST.replace("the header from the contents", left)
    assert not _local().shortlist(query, expected_commit=_COMMIT)


@pytest.mark.parametrize(
    "join", ["in conjunction with", "paired with", "combined with", "including"]
)
@pytest.mark.parametrize("noun", ["method", "helper", "handler", "component"])
def test_a_third_location_in_the_object_prevents_a_read(join: str, noun: str) -> None:
    reader = Mock(side_effect=AssertionError)
    sources = dict(zip(_PAIR, (_FIRST, _SECOND), strict=True))
    catalog = _catalog(_listing(sources))
    local = catalog.defer_sources(reader, expected_commit=_COMMIT)
    assert local
    query = _REQUEST[:-1] + f" {join} the {noun} for closing the account."
    assert not catalog.source_paths_for(query, expected_commit=_COMMIT)
    assert not local.shortlist(query, expected_commit=_COMMIT)
    reader.assert_not_called()


def test_a_handler_does_not_scan_an_unbounded_assignment_for_each_check() -> None:
    args = ", ".join(["float(row)"] * 100 + ["row.split(',')"])
    body = "\n".join(
        ["            if '' in row.split(','):\n                raise ValueError()"] * 10
    )
    second = f"""class Basket:
    def process(self, row):
        try:
            self._quantities = collect({args})
        except TypeError:
{body}
"""
    assert not _local(second=second).shortlist(
        _REQUEST.replace("a negative invoice total", "empty quantities"), expected_commit=_COMMIT
    )


@pytest.mark.parametrize("noun", ["product names", "price codes", "discounted price"])
def test_emptiness_alone_cannot_supply_a_second_name(noun: str) -> None:
    query = _REQUEST.replace("a negative invoice total", "empty " + noun)
    second = _SECOND.replace("invoice.total < 0", "'' in product.prices")
    assert not _local(second=second).shortlist(query, expected_commit=_COMMIT)
    positive = _REQUEST.replace("a negative invoice total", "empty product prices")
    assert _local(second=second).shortlist(positive, expected_commit=_COMMIT) == _PAIR


@pytest.mark.parametrize("index", [0, 1])
@pytest.mark.parametrize("problem", ["method", "class", "span", "nested", "duplicate"])
def test_missing_direct_methods_prevent_reads(index: int, problem: str) -> None:
    rows = _listing(dict(zip(_PAIR, (_FIRST, _SECOND), strict=True)))
    decls = rows[index]["declarations"]
    if problem == "method":
        decls.pop()
    elif problem == "class":
        decls[0]["qualified_name"] = "other::" + decls[0]["name"]
    elif problem == "span":
        decls[1]["start_line"] = decls[0]["start_line"]
    elif problem == "nested":
        decls[1]["qualified_name"] = decls[0]["qualified_name"] + "::helper::" + decls[1]["name"]
    else:
        decls.append(decls[1].copy())
    catalog = _catalog(rows)
    reader = Mock(side_effect=AssertionError)
    local = catalog.defer_sources(reader, expected_commit=_COMMIT)
    assert local
    assert not catalog.source_paths_for(_REQUEST, expected_commit=_COMMIT)
    assert not local.shortlist(_REQUEST, expected_commit=_COMMIT)
    reader.assert_not_called()


def test_split_components_need_a_split_operation() -> None:
    query = _REQUEST.replace(
        "a negative invoice total", "an empty row component in a value like 3..4"
    )
    body = _SECOND.replace("invoice.total < 0", "'' in row.split('.')")
    assert _local(second=body).shortlist(query, expected_commit=_COMMIT) == _PAIR
    wrong = body.replace("split", "split_name")
    assert not _local(second=wrong).shortlist(query, expected_commit=_COMMIT)
    assert not _local(second=body).shortlist(
        query.replace("row component", "index component"), expected_commit=_COMMIT
    )


@pytest.mark.parametrize(
    "operands",
    [
        "the checksum of the header from the signature of the contents",
        "the signed header from the contents",
        "the header from the encrypted contents",
        "the three-character header from the contents",
        "the four-character contents from the header",
        "the four-character prefix from the contents",
        "the four-character header from the two-character contents",
    ],
)
def test_modifiers_cannot_supply_the_requested_split_names(operands: str) -> None:
    query = _REQUEST.replace("the header from the contents", operands)
    assert not _local().shortlist(query, expected_commit=_COMMIT)


def test_split_width_is_evidence_only_for_the_prefix() -> None:
    query = _REQUEST.replace("the header", "the four-character header")
    assert _local().shortlist(query, expected_commit=_COMMIT) == _PAIR
    dynamic = _FIRST.replace("[:4]", "[:n]").replace("[4:]", "[n:]")
    assert not _local(first=dynamic).shortlist(query, expected_commit=_COMMIT)
    assert _local(first=dynamic).shortlist(_REQUEST, expected_commit=_COMMIT) == _PAIR
    reverse = _REQUEST.replace("the header from the contents", "the contents from the header")
    assert _local().shortlist(reverse, expected_commit=_COMMIT) == _PAIR


def test_both_split_names_can_share_one_qualifier() -> None:
    query = _REQUEST.replace(
        "the header from the contents", "the packet header from the packet contents"
    )
    assert not _local().shortlist(query, expected_commit=_COMMIT)
    packet = _FIRST.replace("header, contents", "packet_header, packet_contents")
    assert _local(first=packet).shortlist(query, expected_commit=_COMMIT) == _PAIR


@pytest.mark.parametrize("modifier", ["positive", "negative", "empty"])
def test_an_ordinary_call_cannot_establish_a_comparison(modifier: str) -> None:
    second = f"""class Basket:
    def process(self, invoice):
        if invoice.total > 0:
            return self.accept(invoice.total)
        raise {modifier.title()}InvoiceError()
"""
    query = _REQUEST.replace("rejects", "accepts").replace("negative", modifier)
    assert not _local(second=second).shortlist(query, expected_commit=_COMMIT)
    reader = Mock(side_effect=AssertionError)
    sources = dict(zip(_PAIR, (_FIRST, second), strict=True))
    local = _catalog(_listing(sources)).defer_sources(reader, expected_commit=_COMMIT)
    assert local
    assert not local.shortlist(query, expected_commit=_COMMIT)
    reader.assert_not_called()


@pytest.mark.parametrize(
    ("modifier", "check"),
    [
        ("negative", "invoice.total > 0"),
        ("positive", "invoice.total < 0"),
        ("empty", "invoice.total"),
    ],
)
def test_a_class_name_cannot_remove_a_required_modifier(modifier: str, check: str) -> None:
    name = modifier.title() + "Guard"
    second = _SECOND.replace("Basket", name).replace("invoice.total < 0", check)
    query = _REQUEST.replace("Basket", name).replace("negative", modifier)
    assert not _local(second=second).shortlist(query, expected_commit=_COMMIT)
    if modifier == "negative":
        assert (
            _local(second=_SECOND.replace("Basket", name)).shortlist(query, expected_commit=_COMMIT)
            == _PAIR
        )


_SHARED = "A damaged manifest arrived. Where does Ticket check the receipt and where does Account restore the balance?"
_STORES = """class Ticket:
    def accept(self, data):
        if data.manifest:
            return data.receipt

class Account:
    def apply(self, data):
        if data.manifest:
            return data.balance
"""
_OTHER_FILE = """class Warehouse:
    def update(self, order):
        if order.scheduled:
            return order.address
"""


def _files(body: str = _STORES, other: str = _OTHER_FILE) -> dict[str, str]:
    return dict(zip(_PAIR, (body, other), strict=True))


@pytest.mark.parametrize("defer", [False, True])
@pytest.mark.parametrize(
    "query",
    [
        _SHARED,
        _SHARED.replace("A damaged manifest arrived.", "I lost a manifest."),
        _SHARED.replace("A damaged manifest arrived.", "I’ve lost a manifest."),
        _SHARED.replace("A damaged manifest arrived.", "We're missing a manifest."),
        _SHARED.replace("A damaged manifest arrived.", "After a restart, the manifest failed."),
        _SHARED.replace("Where does Ticket check", "Which method in Ticket checks"),
        _SHARED.replace("check the receipt", "check the receipt before charging").replace(
            "restore the balance", "restore the balance after charging"
        ),
    ],
)
def test_a_report_can_point_to_two_methods_in_one_file(query: str, defer: bool) -> None:
    files = _files()
    catalog = _catalog(_listing(files))
    assert not catalog.shortlist(query, expected_commit=_COMMIT)
    reader = Mock(return_value=files)
    local = (
        catalog.defer_sources(reader, expected_commit=_COMMIT)
        if defer
        else catalog.with_sources(files, expected_commit=_COMMIT)
    )
    assert local
    assert not local.shortlist(query, expected_commit="f" * 40)
    reader.assert_not_called()
    assert catalog.source_paths_for(query, expected_commit=_COMMIT) == catalog.source_paths
    assert local.shortlist(query, expected_commit=_COMMIT) == (_PAIR[0],)
    if defer:
        reader.assert_called_once_with(_COMMIT, catalog.source_paths)


@pytest.mark.parametrize(
    "replacement",
    [
        "return data.total # receipt",
        "return data.check(data.total)",
        "return 'receipt'",
        "def helper(): return data.receipt",
        "return data.total\n\n    def check(self, data):\n        if data.ready:\n            return data.receipt",
    ],
)
def test_a_report_and_its_detail_must_meet_in_one_method(replacement: str) -> None:
    files = _files(_STORES.replace("return data.receipt", replacement))
    local = _catalog(_listing(files)).with_sources(files, expected_commit=_COMMIT)
    assert local
    assert not local.shortlist(_SHARED, expected_commit=_COMMIT)


@pytest.mark.parametrize(
    "body",
    [
        _STORES.replace("data.manifest", "data.archive", 1),
        _STORES.replace(
            "if data.manifest:\n            return data.receipt", "return data.manifest.receipt"
        ),
        _STORES.replace("data.balance", "data.total"),
        _STORES.replace("data.balance", "data.receipt"),
        _STORES.replace("def apply(", "def balance(").replace("data.balance", "data.other"),
        _STORES.replace("data.balance", "data.placeholder")
        .replace("data.receipt", "data.balance")
        .replace("data.placeholder", "data.receipt"),
    ],
)
def test_independent_evidence_cannot_cross_the_class_boundary(body: str) -> None:
    files = _files(body)
    local = _catalog(_listing(files)).with_sources(files, expected_commit=_COMMIT)
    assert local
    assert not local.shortlist(_SHARED, expected_commit=_COMMIT)


@pytest.mark.parametrize(
    "query",
    [
        _SHARED.replace("manifest", "parcel"),
        _SHARED.replace("manifest", "receipt"),
        _SHARED.replace("check the receipt", "check the parcel before reading the receipt"),
        _SHARED.replace("Account", "Mailbox"),
        _SHARED.replace("restore", "never restore"),
        _SHARED.replace("restore", "avoid calling"),
        _SHARED.replace("damaged manifest", "damaged manifest from Warehouse"),
        _SHARED.replace("balance?", "balance and where does Warehouse update the order?"),
        _SHARED.replace("balance?", "balance in tests?"),
    ],
)
def test_a_requested_target_or_report_cannot_be_ignored(query: str) -> None:
    files = _files()
    local = _catalog(_listing(files)).with_sources(files, expected_commit=_COMMIT)
    assert local
    assert not local.shortlist(query, expected_commit=_COMMIT)


def test_a_competing_source_match_keeps_the_lookup_open() -> None:
    other = _STORES.replace("Ticket", "Backup").replace("Account", "Ledger")
    other = other.replace("accept(", "check_receipt(").replace("apply(", "restore_balance(")
    other = other.replace("data", "ticket_account_manifest")
    files = _files(other=other)
    catalog = _catalog(_listing(files))
    local = catalog.with_sources(files, expected_commit=_COMMIT)
    assert local
    assert not local.shortlist(_SHARED, expected_commit=_COMMIT)


def test_a_single_module_still_needs_both_bodies() -> None:
    for code, expected in [
        (_STORES, (_PAIR[0],)),
        (_STORES.replace("data.receipt", "data.total"), ()),
    ]:
        files = {_PAIR[0]: code}
        reader = Mock(return_value=files)
        local = _catalog(_listing(files)).defer_sources(reader, expected_commit=_COMMIT)
        assert local
        assert local.shortlist(_SHARED, expected_commit=_COMMIT) == expected
        reader.assert_called_once()


@pytest.mark.parametrize("cause", ["grammar", "missing", "overlap", "duplicate", "size"])
def test_both_classes_need_verifiable_declarations_before_a_read(
    cause: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    rows = _listing(_files())
    declarations = rows[0]["declarations"]
    if cause == "grammar":
        monkeypatch.setattr("loom.file_behaviors._parser", lambda _: None)
    elif cause == "missing":
        declarations.pop()
    elif cause == "overlap":
        declarations[0]["end_line"] = declarations[2]["start_line"]
    elif cause == "duplicate":
        rows = _listing(_files(other=_STORES))
    else:
        # Each file fits, but the catalog exceeds the syntax budget.
        large = {f"src/extra{i}.py": "#" * (256 * 1024 - 1) for i in range(4)}
        rows = _listing({**_files(), **large})
    reader = Mock(side_effect=AssertionError)
    local = _catalog(rows).defer_sources(reader, expected_commit=_COMMIT)
    assert local
    assert not local.shortlist(_SHARED, expected_commit=_COMMIT)
    reader.assert_not_called()


def test_different_parts_of_a_report_do_not_link_the_classes() -> None:
    files = _files(_STORES.replace("data.manifest", "data.archive", 1))
    local = _catalog(_listing(files)).with_sources(files, expected_commit=_COMMIT)
    assert local
    query = _SHARED.replace("damaged manifest", "damaged manifest archive")
    assert not local.shortlist(query, expected_commit=_COMMIT)


@pytest.mark.parametrize("label", ["check_receipt", "check_manifest", "manifest_receipt"])
def test_method_names_do_not_erase_terms_used_in_the_body(label: str) -> None:
    local = _local(first=_STORES.replace("def accept", "def " + label), second=_OTHER_FILE)
    assert local.shortlist(_SHARED, expected_commit=_COMMIT) == (_PAIR[0],)
    missing = _STORES.replace("def accept", "def " + label).replace("data.receipt", "data.total")
    assert not _local(first=missing, second=_OTHER_FILE).shortlist(_SHARED, expected_commit=_COMMIT)


@pytest.mark.parametrize(
    "qualifier",
    [
        "when reading",
        "once it reads",
        "if missing",
        "while reading",
        "because it lost",
        "by reading",
        "after checking",
    ],
)
def test_a_condition_cannot_supply_the_object_of_an_action(qualifier: str) -> None:
    query = _SHARED.replace("check the receipt", f"check a parcel {qualifier} the receipt")
    assert not _local(first=_STORES, second=_OTHER_FILE).shortlist(query, expected_commit=_COMMIT)


@pytest.mark.parametrize(
    "adverb", ["always", "still", "carefully", "already carefully", "now", "even", "regularly"]
)
def test_a_qualified_verb_alone_cannot_supply_a_detail(adverb: str) -> None:
    query = _SHARED.replace("check the", f"{adverb} check the")
    code = _STORES.replace("return data.receipt", "return data.check(data.total)")
    assert not _local(first=code, second=_OTHER_FILE).shortlist(query, expected_commit=_COMMIT)


@pytest.mark.parametrize(
    "query",
    [
        _SHARED.replace("A damaged manifest arrived.", "Search for the manifest loader."),
        _SHARED.replace("A damaged manifest arrived.", "Track down the manifest loader."),
        _SHARED.replace("A damaged manifest arrived.", "Pinpoint the manifest loader."),
        _SHARED.replace("A damaged manifest arrived.", "Get the manifest loader."),
        _SHARED.replace("A damaged manifest arrived.", "Bring me the manifest loader."),
        _SHARED.replace("A damaged manifest arrived.", "Read the manifest parser."),
        _SHARED.replace(
            "A damaged manifest arrived.", "A damaged manifest arrived; follow the reader."
        ),
        _SHARED.replace("A damaged manifest arrived.", "Name the manifest parser."),
        _SHARED.replace("A damaged manifest arrived.", "Please inspect the manifest."),
        _SHARED.replace("balance?", "balance together with the method for saving a backup?"),
        _SHARED.replace("balance?", "balance as well as the function to fetch an invoice?"),
        _SHARED.replace("balance?", "balance with a second invoice?"),
        _SHARED.replace("receipt and", "receipt along with the handler for a refund and"),
    ],
)
def test_a_third_request_keeps_the_shared_source_unread(query: str) -> None:
    reader = Mock(side_effect=AssertionError)
    local = _catalog(_listing(_files())).defer_sources(reader, expected_commit=_COMMIT)
    assert local
    assert not local.shortlist(query, expected_commit=_COMMIT)
    reader.assert_not_called()


@pytest.mark.parametrize("verb", ["apply", "supply", "multiply"])
def test_a_verb_ending_in_ly_can_introduce_an_object(verb: str) -> None:
    query = _SHARED.replace("restore the balance", verb + " the balance")
    assert _local(first=_STORES, second=_OTHER_FILE).shortlist(query, expected_commit=_COMMIT) == (
        _PAIR[0],
    )


@pytest.mark.parametrize(
    "condition", ["in case of", "in the event of", "as soon as", "on condition of"]
)
def test_the_object_of_a_subordinate_condition_is_not_a_detail(condition: str) -> None:
    query = _SHARED.replace(
        "restore the balance", f"check the invoice {condition} a missing balance"
    )
    assert not _local(first=_STORES, second=_OTHER_FILE).shortlist(query, expected_commit=_COMMIT)


@pytest.mark.parametrize(
    "predicate",
    ["regularly check receipts", "routinely check every receipt", "check damaged receipts"],
)
def test_a_modifier_cannot_supply_an_object_without_an_article(predicate: str) -> None:
    query = _SHARED.replace("check the receipt", predicate)
    assert _local(first=_STORES, second=_OTHER_FILE).shortlist(query, expected_commit=_COMMIT) == (
        _PAIR[0],
    )
    for replacement in ("data.check(data.total)", "data.damaged"):
        body = _STORES.replace("data.receipt", replacement)
        assert not _local(first=body, second=_OTHER_FILE).shortlist(query, expected_commit=_COMMIT)


@pytest.mark.parametrize(
    "tail",
    [
        "against the invoice",
        "in the absence of an invoice",
        "from the invoice",
        "with a pending invoice",
    ],
)
def test_a_later_article_cannot_displace_the_direct_object(tail: str) -> None:
    query = _SHARED.replace("check the receipt", "check receipts " + tail)
    assert _local(first=_STORES, second=_OTHER_FILE).shortlist(query, expected_commit=_COMMIT) == (
        _PAIR[0],
    )
    body = _STORES.replace("data.receipt", "data.invoice")
    assert not _local(first=body, second=_OTHER_FILE).shortlist(query, expected_commit=_COMMIT)


@pytest.mark.parametrize("noun", ["endpoint", "checkpoint"])
def test_a_command_suffix_in_the_report_is_not_a_request(noun: str) -> None:
    query = _SHARED.replace("A damaged manifest arrived.", f"A manifest {noun} failed.")
    assert _local(first=_STORES, second=_OTHER_FILE).shortlist(query, expected_commit=_COMMIT) == (
        _PAIR[0],
    )


@pytest.mark.parametrize(
    "tail",
    [
        "followed by saving an invoice",
        "besides saving an invoice",
        "followed up with a refund",
        "while you find the invoice loader",
        "while you enumerate all invoices",
        "after you inspect the manifest",
        "then identify the invoice loader",
    ],
)
def test_a_trailing_step_is_a_separate_request(tail: str) -> None:
    query = _SHARED.replace("balance?", "balance " + tail + "?")
    reader = Mock(side_effect=AssertionError)
    local = _catalog(_listing(_files())).defer_sources(reader, expected_commit=_COMMIT)
    assert local
    assert not local.shortlist(query, expected_commit=_COMMIT)
    reader.assert_not_called()


@pytest.mark.parametrize(
    ("action", "identifier"),
    [
        ("check the invoice daily", "daily_total"),
        ("check the invoice upfront", "upfront_payment"),
        ("check the invoice afterwards", "afterwards"),
        ("check the invoice locally", "locally_cached"),
        ("check the invoice twice", "twice"),
        ("check the delivery-receipt", "delivery"),
        ("check the delivery-receipt", "receipt"),
    ],
)
def test_an_ambiguous_ending_cannot_supply_the_object(action: str, identifier: str) -> None:
    files = _files(_STORES.replace("data.receipt", "data." + identifier))
    query = _SHARED.replace("check the receipt", action)
    reader = Mock(side_effect=AssertionError)
    catalog = _catalog(_listing(files))
    deferred = catalog.defer_sources(reader, expected_commit=_COMMIT)
    eager = catalog.with_sources(files, expected_commit=_COMMIT)
    assert deferred and eager
    assert not deferred.shortlist(query, expected_commit=_COMMIT)
    reader.assert_not_called()
    assert not eager.shortlist(query, expected_commit=_COMMIT)


def test_equal_scores_on_another_module_leave_the_decision_open() -> None:
    other = _STORES.replace("Ticket", "ticket").replace("Account", "account")
    local = _local(first=_STORES, second=other)
    assert not local.shortlist(_SHARED, expected_commit=_COMMIT)


@pytest.mark.parametrize(
    "query",
    [
        _SHARED.replace("check the receipt", "check the invoice regardless of a receipt"),
        _SHARED.replace("check the receipt", "check the invoice following receipt"),
        _SHARED.replace("check the receipt", "automatically retry"),
        _SHARED.replace("check the receipt", "always retry"),
        _SHARED.replace("check the receipt", "check the invoice offline"),
        _SHARED.replace("check the receipt", "check the invoice online"),
        _SHARED.replace("check the receipt", "check the invoice overnight"),
        _SHARED.replace("check the receipt", "check the invoice late"),
        _SHARED.replace("check the receipt", "check the invoice next"),
        _SHARED.replace("balance?", "balance as  well as save an invoice?"),
        _SHARED.replace("A damaged manifest arrived.", "Look  up the manifest parser."),
        _SHARED.replace("A damaged manifest arrived.", "Display the manifest parser."),
        _SHARED.replace("A damaged manifest arrived.", "I need the manifest parser."),
    ],
)
def test_extra_clauses_and_incomplete_predicates_are_not_simple_requests(query: str) -> None:
    files = _files(
        _STORES.replace(
            "data.receipt",
            "data.retry() or data.receipt or data.offline or data.online or data.late or data.next or data.overnight",
        )
    )
    reader = Mock(side_effect=AssertionError)
    catalog = _catalog(_listing(files))
    deferred = catalog.defer_sources(reader, expected_commit=_COMMIT)
    eager = catalog.with_sources(files, expected_commit=_COMMIT)
    assert deferred and eager
    assert not deferred.shortlist(query, expected_commit=_COMMIT)
    reader.assert_not_called()
    assert not eager.shortlist(query, expected_commit=_COMMIT)


def test_a_modifier_outside_the_report_requires_local_support() -> None:
    query = _SHARED.replace("check the receipt", "check the archived receipt")
    assert not _local(first=_STORES, second=_OTHER_FILE).shortlist(query, expected_commit=_COMMIT)
    body = _STORES.replace("data.receipt", "data.archived_receipt")
    assert _local(first=body, second=_OTHER_FILE).shortlist(query, expected_commit=_COMMIT) == (
        _PAIR[0],
    )


@pytest.mark.parametrize(
    "phrase",
    [
        "in a separate file",
        "in a different file",
        "in a different module",
        "at a second path",
        "elsewhere",
        "in another directory",
        "in a distinct package",
    ],
)
def test_a_separate_target_cannot_collapse_to_one_module(phrase: str) -> None:
    query = _SHARED.replace("balance?", f"balance {phrase}?")
    reader = Mock(side_effect=AssertionError)
    files = _files()
    catalog = _catalog(_listing(files))
    deferred = catalog.defer_sources(reader, expected_commit=_COMMIT)
    eager = catalog.with_sources(files, expected_commit=_COMMIT)
    assert deferred and eager
    assert not deferred.shortlist(query, expected_commit=_COMMIT)
    reader.assert_not_called()
    assert not eager.shortlist(query, expected_commit=_COMMIT)


@pytest.mark.parametrize(
    "action", ["check the receipt from the manifest", "check the manifest receipt"]
)
def test_a_shared_word_in_the_question_cannot_also_link_the_report(action: str) -> None:
    query = _SHARED.replace("check the receipt", action)
    assert not _local(first=_STORES, second=_OTHER_FILE).shortlist(query, expected_commit=_COMMIT)


@pytest.mark.parametrize("frame", ["part", "branch"])
def test_a_word_in_the_question_opening_cannot_link_the_methods(frame: str) -> None:
    source = _STORES.replace("data.manifest", "data." + frame + "_flag")
    query = _SHARED.replace("manifest", frame).replace(
        "Where does Ticket check", f"Which {frame} in Ticket checks"
    )
    local = _local(first=source, second=_OTHER_FILE)
    assert not local.shortlist(query, expected_commit=_COMMIT)


@pytest.mark.parametrize(
    "report",
    [
        "I'm looking for the manifest parser.",
        "I am looking for the manifest parser.",
        "We would like the manifest parser.",
        "We’re after the manifest parser.",
        "I'm requesting the manifest parser.",
        "I’d like the manifest parser.",
        "Report every manifest access.",
        "Look for manifest parsing.",
        "A damaged manifest arrived, look for its parser.",
        "After a failure, look for the manifest parser.",
        "After a failure look for the manifest parser.",
        "After a failure bring me the manifest parser.",
        "After a failure enumerate all manifest accesses.",
        "After a failure, enumerate all manifest accesses.",
        "In billing/ only, a damaged manifest arrived.",
        "After a failure, bring me the manifest parser.",
        "A manifest arrived and fetch its parser.",
        "A manifest arrived, then enumerate its attributes.",
        "A manifest arrived and enumerate its attributes.",
        "A manifest arrived so bring me the manifest parser.",
        "A manifest arrived so enumerate all manifest accesses.",
        "A manifest arrived but enumerate all manifest accesses.",
        "A manifest arrived therefore enumerate all manifest accesses.",
        "Describe manifest processing.",
        "After a failure, report every manifest access.",
        "This is why I am looking for the manifest parser.",
    ],
)
def test_a_request_for_another_location_cannot_supply_the_common_input(report: str) -> None:
    query = _SHARED.replace("A damaged manifest arrived.", report)
    files = _files(
        other="class Loader:\n    def parse_manifest(self, stream):\n        return stream.read()\n"
    )
    reader = Mock(side_effect=AssertionError)
    catalog = _catalog(_listing(files))
    eager = catalog.with_sources(files, expected_commit=_COMMIT)
    deferred = catalog.defer_sources(reader, expected_commit=_COMMIT)
    assert eager and deferred
    assert not eager.shortlist(query, expected_commit=_COMMIT)
    assert not deferred.shortlist(query, expected_commit=_COMMIT)
    reader.assert_not_called()


@pytest.mark.parametrize(
    "scope",
    [
        "in the billing " + unit
        for unit in (
            "folder",
            "subfolder",
            "directory",
            "subdirectory",
            "folders",
            "subdirectories",
            "dir",
            "subdir",
            "source tree",
        )
    ]
    + ["under billing", "within the accounts source tree", "in the accounts dir", "in billing"],
)
def test_a_different_source_folder_cannot_be_ignored(scope: str) -> None:
    query = _SHARED.replace("balance?", f"balance {scope}?")
    files = {_PAIR[0]: _STORES, "billing/orders.py": _OTHER_FILE}
    reader = Mock(side_effect=AssertionError)
    catalog = _catalog(_listing(files))
    eager = catalog.with_sources(files, expected_commit=_COMMIT)
    deferred = catalog.defer_sources(reader, expected_commit=_COMMIT)
    assert eager and deferred
    assert not eager.shortlist(query, expected_commit=_COMMIT)
    assert not deferred.shortlist(query, expected_commit=_COMMIT)
    reader.assert_not_called()


@pytest.mark.parametrize(
    "scope",
    [
        "under billing only",
        "under billing",
        "in billing",
        "within the billing area",
        "from billing",
        "inside billing",
        "beneath billing",
    ],
)
def test_a_location_can_be_absent_from_the_listed_subtree(scope: str) -> None:
    files = _files()
    query = _SHARED.replace("balance?", f"balance {scope}?")
    catalog = _catalog(_listing(files))
    reader = Mock(side_effect=AssertionError)
    eager = catalog.with_sources(files, expected_commit=_COMMIT)
    deferred = catalog.defer_sources(reader, expected_commit=_COMMIT)
    assert eager and deferred
    assert not eager.shortlist(query, expected_commit=_COMMIT)
    assert not deferred.shortlist(query, expected_commit=_COMMIT)
    reader.assert_not_called()
