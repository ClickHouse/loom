"""Two locations can name the classes that perform the requested actions."""

from __future__ import annotations

import ast
import sys
from textwrap import indent
from typing import Any
from unittest.mock import Mock

import pytest
from loom.file_catalog import FileCatalog, from_files
from loom.file_subjects import _scope

_COMMIT = "a" * 40
_REQUEST = (
    "Show me where Courier dispatches the transfer payload "
    "and where Ledger stores the invoice balance."
)
_FIRST = """from .accounts import Ledger

class Courier:
    def dispatch(self, transfer):
        return Ledger(transfer.payload)
"""
_SECOND = """class Ledger:
    def store(self, invoice):
        return self.write(invoice.balance)
"""


def _files(first: str, second: str) -> dict[str, str]:
    return {"src/jobs.py": first, "src/accounts.py": second}


def _listing(first: str = _FIRST, second: str = _SECOND) -> list[dict[str, Any]]:
    files: list[dict[str, Any]] = []
    for path, text in _files(first, second).items():
        declarations = []
        module = path[:-3].replace("/", ".")
        if path.endswith("jobs.py"):
            names = ("Courier", "dispatch")
        else:
            names = ("Ledger", "store")
        for kind, name in zip(("class", "method"), names, strict=True):
            opening = "class " if kind == "class" else "def "
            declarations.append(
                {
                    "name": name,
                    "qualified_name": module
                    + "::"
                    + (names[0] + "::" if kind == "method" else "")
                    + name,
                    "kind": kind,
                    "start_line": next(
                        i for i, line in enumerate(text.splitlines(), 1) if opening + name in line
                    ),
                    "end_line": len(text.splitlines()),
                    "tier": "treesitter",
                }
            )
        files.append(
            {
                "path": path,
                "loc": text.count("\n") + 1,
                "size_bytes": len(text.encode()),
                "indexed_commit": _COMMIT,
                "declarations": declarations,
                "links": [[1, 1, 0, "calls"]] if path.endswith("jobs.py") else [],
            }
        )
    return files


def _catalog(files: list[dict[str, Any]]) -> FileCatalog:
    result = from_files(
        "org",
        "code-a",
        {
            "files": files,
            "total": len(files),
            "truncated": False,
            "as_of": {"status": "fresh", "stale": False, "commit": _COMMIT},
        },
        include_links=True,
    )
    assert result is not None
    return result


@pytest.mark.parametrize("deferred", [False, True])
@pytest.mark.parametrize(
    "query",
    [
        _REQUEST,
        "Where does Courier dispatch the transfer payload and where does Ledger store the invoice balance?",
    ],
)
def test_actions_in_both_named_classes(deferred: bool, query: str) -> None:
    files = _files(_FIRST, _SECOND)
    catalog = _catalog(_listing())
    assert not catalog.shortlist(query, expected_commit=_COMMIT)
    assert catalog.source_paths_for(query, expected_commit=_COMMIT) == catalog.source_paths
    read = Mock(return_value=files)
    local = (
        catalog.defer_sources(read, expected_commit=_COMMIT)
        if deferred
        else catalog.with_sources(files, expected_commit=_COMMIT)
    )
    assert local is not None
    assert not local.shortlist(query, expected_commit="b" * 40)
    read.assert_not_called()
    for _ in range(2):
        assert local.shortlist(query, expected_commit=_COMMIT) == tuple(files)
    if deferred:
        read.assert_called_once_with(_COMMIT, catalog.source_paths)


@pytest.mark.parametrize(
    "object_name", ["order payload", "ordered items", "round trip ticket", "resort tickets"]
)
def test_a_business_order_in_one_class_and_a_formatter_in_another_do_not_imply_sorting(
    object_name: str,
) -> None:
    first = _FIRST.replace("transfer.payload", "transfer." + object_name.replace(" ", "_"))
    second = _SECOND.replace("balance", "formatter")
    query = f"Where does Courier dispatch the {object_name} and where does Ledger store the invoice formatter?"
    files = _files(first, second)
    catalog = _catalog(_listing(first, second))
    reader = Mock(return_value=files)
    for local in (
        catalog.with_sources(files, expected_commit=_COMMIT),
        catalog.defer_sources(reader, expected_commit=_COMMIT),
    ):
        assert local
        assert local.shortlist(query, expected_commit=_COMMIT) == tuple(files)
    reader.assert_called_once_with(_COMMIT, catalog.source_paths)


@pytest.mark.parametrize(
    "object_name", ["customer orders", "ordered items", "round trip tickets", "resort tickets"]
)
def test_a_source_pair_can_select_a_formatter_for_a_business_object(object_name: str) -> None:
    second = _SECOND.replace(
        "self.write(invoice.balance)",
        f"self.select(invoice.formatter, invoice.{object_name.replace(' ', '_')})",
    )
    query = (
        "Where does Courier dispatch the transfer payload "
        f"and where does Ledger select a formatter for {object_name}?"
    )
    files = _files(_FIRST, second)
    catalog = _catalog(_listing(_FIRST, second))
    assert not catalog.shortlist(query, expected_commit=_COMMIT)
    reader = Mock(return_value=files)
    for local in (
        catalog.with_sources(files, expected_commit=_COMMIT),
        catalog.defer_sources(reader, expected_commit=_COMMIT),
    ):
        assert local
        assert local.shortlist(query, expected_commit=_COMMIT) == tuple(files)
        assert not local.shortlist(query[:-1] + " that sorts labels?", expected_commit=_COMMIT)
    reader.assert_called_once_with(_COMMIT, catalog.source_paths)


def test_a_qualified_subject_can_refer_to_a_different_class() -> None:
    first = _FIRST.replace("Courier:", "Courier(Worker):")
    local = _catalog(_listing(first)).with_sources(_files(first, _SECOND), expected_commit=_COMMIT)
    assert local is not None
    for description in ("the Courier worker", "the Courier manager"):
        result = local.shortlist(_REQUEST.replace("Courier", description), expected_commit=_COMMIT)
        assert not result


@pytest.mark.parametrize(
    "question",
    [
        _REQUEST.replace("Courier dispatches", "does the Courier manager dispatch"),
        _REQUEST.replace("Ledger stores", "does the Ledger client store"),
        _REQUEST.replace("invoice", "invoice as well  as refund"),
        _REQUEST.replace("balance", "balance together  with the refund"),
        _REQUEST.replace("dispatches", "cannot dispatch"),
        _REQUEST.replace("stores", "doesn't store"),
        _REQUEST.replace("stores", "doesn’t store"),
        _REQUEST.replace("stores", "never stores"),
        _REQUEST.replace("stores", "stores or drops"),
        _REQUEST.replace("stores", "stores and deletes"),
        _REQUEST.replace("balance.", "balance as it deletes the receipts."),
        _REQUEST.replace("balance.", "balance since it received a payment."),
        _REQUEST.replace("balance.", "balance once it sends the receipt."),
        _REQUEST.replace("balance.", "balance that it erases."),
        _REQUEST.replace("balance.", "balance because it dispatches receipts."),
        _REQUEST.replace("dispatches", "dispatches and cancels"),
        _REQUEST.replace("stores", "stores while deleting"),
        _REQUEST.replace("stores", "stores before deleting"),
        _REQUEST.replace("stores", "stores after erasing"),
        _REQUEST.replace("stores", "stores to delete"),
        _REQUEST.replace("stores", "stores and deletes invoices and"),
        _REQUEST.replace("balance", "balance and"),
        _REQUEST.replace("balance", "balance after deleting records"),
        _REQUEST.replace("the invoice", "tests for the invoice"),
        _REQUEST.replace("Courier dispatches", "a handler uses Courier to dispatch"),
        _REQUEST.replace("Courier dispatches", "Courier is stored with"),
        _REQUEST.replace("Courier", "courier"),
        _REQUEST.replace("Ledger", "Courier"),
        _REQUEST.replace("the transfer", "'missing' transfer"),
        _REQUEST.replace("dispatches", "calls dispatchPayload to process"),
        _REQUEST.replace("invoice", "invoice and the shipment"),
        _REQUEST.replace("invoice", "invoice as well as refund"),
        _REQUEST.replace("invoice", "invoice together with the refund"),
        _REQUEST.replace("invoice balance", "invoice invoice"),
        _REQUEST + " Show the archive too.",
    ],
)
def test_unclear_subjects_leave_sources_unread(question: str) -> None:
    read = Mock(side_effect=AssertionError("no checkout needed"))
    local = _catalog(_listing()).defer_sources(read, expected_commit=_COMMIT)
    assert local is not None
    assert not local.shortlist(question, expected_commit=_COMMIT)
    read.assert_not_called()


@pytest.mark.parametrize(
    ("first", "second"),
    [
        (_FIRST.replace("Ledger(transfer.payload)", "record(transfer.payload)"), _SECOND),
        (_FIRST.replace(".accounts", ".elsewhere"), _SECOND),
        (_FIRST.replace("self, transfer", "self, transfer, Ledger"), _SECOND),
        (_FIRST.replace("transfer.payload", "transfer.value  # payload\n    "), _SECOND),
        (_FIRST.replace("transfer.payload", "'transfer payload'"), _SECOND),
        (_FIRST.replace("transfer.payload", "record"), _SECOND),
        (
            _FIRST.replace(
                "return Ledger(transfer.payload)",
                "payload: Ledger(transfer.payload)\n        return 0",
            ),
            _SECOND,
        ),
        (
            _FIRST.replace(
                "return Ledger(transfer.payload)",
                "unused: TransferPayload\n        return Ledger(0)",
            ),
            _SECOND,
        ),
        (
            _FIRST,
            _SECOND.replace(
                "return self.write(invoice.balance)", "result: InvoiceBalance\n        return 0"
            ),
        ),
        (
            _FIRST.replace(
                "return Ledger(transfer.payload)",
                "if False:\n            return Ledger(transfer.payload)\n        return 0",
            ),
            _SECOND,
        ),
        (_FIRST, _SECOND.replace("invoice.balance", "invoice.date")),
        (_FIRST, _SECOND.replace("invoice.balance", "'invoice balance'")),
        (
            _FIRST,
            _SECOND.replace(
                "return self.write(invoice.balance)",
                "def hidden():\n            return self.write(invoice.balance)\n        return 0",
            ),
        ),
        (
            _FIRST,
            _SECOND.replace(
                "return self.write(invoice.balance)", "return invoice\n        return balance"
            ),
        ),
    ],
)
def test_both_operations_need_independent_source_evidence(first: str, second: str) -> None:
    catalog = _catalog(_listing(first, second))
    local = catalog.with_sources(_files(first, second), expected_commit=_COMMIT)
    assert local is not None
    assert not local.shortlist(_REQUEST, expected_commit=_COMMIT)


@pytest.mark.parametrize(
    "change",
    ["no link", "wrong caller", "wrong target", "shifted method", "other owner", "duplicate class"],
)
def test_the_index_must_record_a_call_between_the_named_classes(change: str) -> None:
    files = _listing()
    if change == "no link":
        files[0]["links"] = []
    elif change == "wrong caller":
        files[0]["declarations"][1]["qualified_name"] = "src.jobs::Other::dispatch"
    elif change == "wrong target":
        files[0]["links"] = [[1, 1, 1, "calls"]]
    elif change == "shifted method":
        files[0]["declarations"][1]["start_line"] += 1
    elif change == "other owner":
        files[1]["declarations"][1]["qualified_name"] = "src.accounts::Other::store"
    else:
        files[0]["declarations"].append(
            {**files[0]["declarations"][0], "name": "Ledger", "qualified_name": "src.jobs::Ledger"}
        )
    local = _catalog(files).with_sources(_files(_FIRST, _SECOND), expected_commit=_COMMIT)
    assert local is not None
    assert not local.shortlist(_REQUEST, expected_commit=_COMMIT)


@pytest.mark.parametrize("problem", ["too large", "no methods", "not owned", "caller outside"])
def test_unusable_class_catalog_does_not_open_checkout(problem: str) -> None:
    files = _listing()
    if problem == "too large":
        for file in files:
            file["size_bytes"] += 135_002
            file["loc"] += 1
    elif problem == "caller outside":
        files[0]["declarations"][0]["end_line"] = 3
    elif problem == "no methods":
        files[1]["declarations"].pop()
    else:
        files[1]["declarations"][1]["qualified_name"] = "src.accounts::Another::store"
    read = Mock(side_effect=AssertionError("no checkout needed"))
    local = _catalog(files).defer_sources(read, expected_commit=_COMMIT)
    assert local is not None
    assert not local.shortlist(_REQUEST, expected_commit=_COMMIT)
    read.assert_not_called()


def test_a_qualifier_cannot_also_supply_an_action_term() -> None:
    first = _FIRST.replace("Courier:", "Courier(Worker):").replace(
        "transfer.payload", "self.worker.transfer"
    )
    local = _catalog(_listing(first)).with_sources(_files(first, _SECOND), expected_commit=_COMMIT)
    assert local is not None
    assert not local.shortlist(
        _REQUEST.replace("Courier", "the Courier worker"), expected_commit=_COMMIT
    )


def test_a_fixture_cannot_supply_a_constructor_link() -> None:
    files = _listing()
    files[0]["declarations"][1]["kind"] = "fixture"
    local = _catalog(files).with_sources(_files(_FIRST, _SECOND), expected_commit=_COMMIT)
    assert local is not None
    assert not local.shortlist(_REQUEST, expected_commit=_COMMIT)


@pytest.mark.parametrize(
    "first",
    [
        _FIRST.replace(
            "return Ledger(transfer.payload)",
            "match self.config:\n            case {**Ledger}:\n                return Ledger(transfer.payload)",
        ),
        _FIRST.replace(
            "return Ledger(transfer.payload)",
            "if TYPE_CHECKING:\n            return Ledger(transfer.payload)\n        return 0",
        ),
        pytest.param(
            _FIRST.replace("dispatch(", "dispatch[Ledger]("),
            marks=pytest.mark.skipif(sys.version_info < (3, 12), reason="type parameter syntax"),
        ),
        pytest.param(
            _FIRST.replace("Courier:", "Courier[Ledger]:"),
            marks=pytest.mark.skipif(sys.version_info < (3, 12), reason="type parameter syntax"),
        ),
        pytest.param(
            _FIRST.replace(
                "return Ledger(transfer.payload)",
                "type Result = Ledger(transfer.payload)\n        return 0",
            ),
            marks=pytest.mark.skipif(sys.version_info < (3, 12), reason="type alias syntax"),
        ),
    ],
)
def test_a_shadowed_or_type_only_call_cannot_name_a_second_file(first: str) -> None:
    ast.parse(first)
    local = _catalog(_listing(first)).with_sources(_files(first, _SECOND), expected_commit=_COMMIT)
    assert local is not None
    assert not local.shortlist(_REQUEST, expected_commit=_COMMIT)


def test_a_python_type_check_counts_once_for_each_spelling() -> None:
    first = _FIRST.replace(
        "return Ledger(transfer.payload)",
        "if isinstance(transfer,dict):\n            return Ledger(transfer)",
    )
    local = _catalog(_listing(first)).with_sources(_files(first, _SECOND), expected_commit=_COMMIT)
    assert local is not None
    question = _REQUEST.replace("dispatches the transfer payload", "checks a dictionary transfer")
    assert local.shortlist(question, expected_commit=_COMMIT) == tuple(_files(first, _SECOND))
    question = _REQUEST.replace("dispatches the transfer payload", "checks a dictionary dict")
    assert not local.shortlist(question, expected_commit=_COMMIT)


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("dispatches", "collects"),
        ("dispatches", "cancels"),
        ("dispatches", "prevents"),
        ("dispatches", "sends a billing report using"),
        ("stores", "deletes"),
        ("invoice", "renewal invoice"),
        ("balance", "balance in a file"),
        ("payload", "payload file"),
        ("invoice", "invoice code"),
        ("payload", "payload when empty"),
        ("invoice", "invoice cancelled"),
        ("invoice", "invoice red"),
        ("invoice", "invoice shipment"),
        ("balance", "balance erased"),
        ("payload", "payload remitting the invoice"),
        ("stores", "removes"),
        ("stores", "ignores"),
        ("stores", "avoids"),
    ],
)
def test_matching_objects_do_not_establish_the_operation(old: str, new: str) -> None:
    local = _catalog(_listing()).with_sources(_files(_FIRST, _SECOND), expected_commit=_COMMIT)
    assert local is not None
    assert not local.shortlist(_REQUEST.replace(old, new), expected_commit=_COMMIT)


def test_a_merge_call_can_combine_two_values_in_an_indexed_method() -> None:
    first = _FIRST.replace(
        "Ledger(transfer.payload)", "Ledger(merge_payload(transfer.payload, self.pending))"
    )
    local = _catalog(_listing(first)).with_sources(_files(first, _SECOND), expected_commit=_COMMIT)
    assert local is not None
    assert local.shortlist(
        _REQUEST.replace("dispatches", "combines"), expected_commit=_COMMIT
    ) == tuple(_files(first, _SECOND))


@pytest.mark.parametrize(
    "branch",
    [
        "return Ledger(transfer.payload) if TYPE_CHECKING else None",
        "return Ledger(transfer.payload) if False else None",
        "if TYPE_CHECKING and transfer:\n            return Ledger(transfer.payload)",
        "return False and Ledger(transfer.payload)",
    ],
)
def test_a_type_guard_or_constant_cannot_supply_a_constructor(branch: str) -> None:
    first = "from typing import TYPE_CHECKING\n" + _FIRST.replace(
        "return Ledger(transfer.payload)", branch
    )
    ast.parse(first)
    local = _catalog(_listing(first)).with_sources(_files(first, _SECOND), expected_commit=_COMMIT)
    assert local is not None
    assert not local.shortlist(_REQUEST, expected_commit=_COMMIT)


@pytest.mark.parametrize(
    ("module", "target", "rival"),
    [
        (".accounts", "src/accounts.py", "src/accounts/__init__.py"),
        ("accounts", "src/accounts.py", "accounts.py"),
        ("accounts", "src/accounts.py", "accounts/__init__.py"),
        ("accounts", "accounts.py", "src/accounts.py"),
        ("accounts", "accounts.py", "src/accounts/__init__.py"),
    ],
)
def test_an_import_with_a_competing_module_cannot_support_the_call(
    module: str, target: str, rival: str
) -> None:
    first = _FIRST.replace(".accounts", module)
    files = _listing(first)
    sources = _files(first, _SECOND)
    if target != files[1]["path"]:
        sources[target] = sources.pop(files[1]["path"])
        files[1]["path"] = target
        for row in files[1]["declarations"]:
            row["qualified_name"] = row["qualified_name"].removeprefix("src.")
        sole = _catalog(files).with_sources(sources, expected_commit=_COMMIT)
        assert sole and sole.shortlist(_REQUEST, expected_commit=_COMMIT) == ("src/jobs.py", target)
    sources[rival] = "Ledger = dict\n"
    files.append(
        {
            "path": rival,
            "loc": 2,
            "indexed_commit": _COMMIT,
            "size_bytes": len(sources[rival]),
            "declarations": [],
            "links": [],
        }
    )
    local = _catalog(files).with_sources(sources, expected_commit=_COMMIT)
    assert local is not None
    assert not local.shortlist(_REQUEST, expected_commit=_COMMIT)


@pytest.mark.parametrize(
    "statement",
    [
        "class Alias:\n    global Ledger\n    Ledger = dict",
        "class Alias:\n    class Nested:\n        global Ledger\n        Ledger = dict",
        "def factory(arg: (Ledger := dict)):\n    pass",
        "def factory() -> (Ledger := dict):\n    pass",
        "def factory(*, name: (Ledger := dict)):\n    pass",
        "def factory(cls=(Ledger := dict)):\n    return cls",
        "@decorate(Ledger := object)\ndef factory():\n    pass",
        "class Other((Ledger := dict)):\n    pass",
    ],
)
def test_an_expression_evaluated_at_definition_can_hide_an_import(statement: str) -> None:
    first = _FIRST.replace("class Courier:", statement + "\n\nclass Courier:")
    ast.parse(first)
    local = _catalog(_listing(first)).with_sources(_files(first, _SECOND), expected_commit=_COMMIT)
    assert local is not None
    assert not local.shortlist(_REQUEST, expected_commit=_COMMIT)


def test_constructor_checks_count_each_class_once_per_checkout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from loom import file_subjects
    from loom.file_validators import _bindings

    second = _SECOND + "\n    def update(self,invoice):\n        return self.store(invoice)\n"
    files = _listing(_FIRST, second)
    owner, method = files[1]["declarations"]
    method["end_line"] = 3
    files[1]["declarations"].append(
        {
            **method,
            "start_line": 5,
            "end_line": 6,
            "name": "update",
            "qualified_name": owner["qualified_name"] + "::update",
        }
    )
    catalog = _catalog(files)
    check = Mock(wraps=_bindings)
    monkeypatch.setattr(file_subjects, "_bindings", check)
    for round_number in range(1, 3):
        local = catalog.with_sources(_files(_FIRST, second), expected_commit=_COMMIT)
        assert local and local.shortlist(_REQUEST, expected_commit=_COMMIT)
        inspected = [call.args[0] for call in check.call_args_list]
        assert sum(isinstance(node, ast.Module) for node in inspected) == 2 * round_number
        assert (
            sum(isinstance(node, ast.ClassDef) and node.name == "Ledger" for node in inspected)
            == round_number
        )


@pytest.mark.parametrize("caller", [True, False])
@pytest.mark.parametrize("local_import", [True, False])
def test_aliased_type_guards_are_not_runtime_evidence(caller: bool, local_import: bool) -> None:
    def guarded(text: str) -> str:
        statement = "from typing import TYPE_CHECKING as TC\n"
        if local_import:
            start = "        " + statement
        else:
            text = statement + text
            start = ""
        return text.replace("        return ", start + "        if TC:\n            return ")

    first = guarded(_FIRST) if caller else _FIRST
    second = _SECOND if caller else guarded(_SECOND)
    ast.parse(first)
    ast.parse(second)
    local = _catalog(_listing(first, second)).with_sources(
        _files(first, second), expected_commit=_COMMIT
    )
    assert local is not None
    assert not local.shortlist(_REQUEST, expected_commit=_COMMIT)


def test_filter_operands_must_occur_in_conditions() -> None:
    second = _SECOND.replace(
        "return self.write",
        "if invoice.region == self.region and invoice.month == self.month:\n            return self.write",
    )
    local = _catalog(_listing(_FIRST, second)).with_sources(
        _files(_FIRST, second), expected_commit=_COMMIT
    )
    assert local is not None
    question = _REQUEST.replace("balance.", "balance after filtering by region and month.")
    assert local.shortlist(question, expected_commit=_COMMIT) == tuple(_files(_FIRST, second))
    assert not local.shortlist(question.replace("month", "balance"), expected_commit=_COMMIT)
    assert not local.shortlist(
        question.replace("invoice balance", "shipping label"), expected_commit=_COMMIT
    )


@pytest.mark.parametrize("deferred", [False, True])
def test_warm_questions_use_verified_sites_without_rebuilding_candidates(
    monkeypatch: pytest.MonkeyPatch, deferred: bool
) -> None:
    from loom import file_subjects

    catalog = _catalog(_listing())
    files = _files(_FIRST, _SECOND)
    local = (
        catalog.defer_sources(lambda *_: files, expected_commit=_COMMIT)
        if deferred
        else catalog.with_sources(files, expected_commit=_COMMIT)
    )
    assert local and local.shortlist(_REQUEST, expected_commit=_COMMIT) == tuple(files)
    check = Mock(wraps=file_subjects._candidates)
    monkeypatch.setattr(file_subjects, "_candidates", check)
    assert local.shortlist(_REQUEST, expected_commit=_COMMIT) == tuple(files)
    assert not local.shortlist(_REQUEST.replace("stores", "deletes"), expected_commit=_COMMIT)
    check.assert_not_called()


@pytest.mark.parametrize("module", [".payments.accounts", "payments.accounts"])
@pytest.mark.parametrize("problem", ["hidden package", "literal dot", "regular package"])
def test_imports_need_matching_unshadowed_components(module: str, problem: str) -> None:
    first = _FIRST.replace(".accounts", module)
    files = _listing(first)
    target = "src/payments.accounts.py" if problem == "literal dot" else "src/payments/accounts.py"
    files[1]["path"] = target
    for row in files[1]["declarations"]:
        row["qualified_name"] = row["qualified_name"].replace(
            "src.accounts", "src.payments.accounts"
        )
    sources = {"src/jobs.py": first, target: _SECOND}
    if problem != "literal dot":
        extra = "src/payments.py" if problem == "hidden package" else "src/payments/__init__.py"
        sources[extra] = "marker=True\n"
        files.append(
            dict(
                path=extra,
                loc=2,
                indexed_commit=_COMMIT,
                size_bytes=len(sources[extra]),
                declarations=[],
                links=[],
            )
        )
    catalog = _catalog(files)
    assert catalog._links
    local = catalog.with_sources(sources, expected_commit=_COMMIT)
    assert local is not None
    expected = ("src/jobs.py", target) if problem == "regular package" else ()
    assert local.shortlist(_REQUEST, expected_commit=_COMMIT) == expected


def test_a_single_identifier_cannot_prove_two_filter_operands() -> None:
    second = _SECOND.replace(
        "return self.write", "if self.region_month == 3:\n            return self.write"
    )
    local = _catalog(_listing(_FIRST, second)).with_sources(
        _files(_FIRST, second), expected_commit=_COMMIT
    )
    assert local is not None
    question = _REQUEST.replace("balance.", "balance after filtering by region and month.")
    assert not local.shortlist(question, expected_commit=_COMMIT)


def test_an_object_qualified_by_its_source_requires_both_names() -> None:
    local = _catalog(_listing()).with_sources(_files(_FIRST, _SECOND), expected_commit=_COMMIT)
    assert local is not None
    query = _REQUEST.replace("invoice balance", "balance with those imported from the invoice")
    assert local.shortlist(query, expected_commit=_COMMIT) == tuple(_files(_FIRST, _SECOND))
    assert not local.shortlist(query.replace("invoice", "shipment"), expected_commit=_COMMIT)


@pytest.mark.parametrize(
    "read", ["is_delete_allowed", "get_deleted_items", "canDelete", "should_delete"]
)
def test_a_query_about_permission_is_not_the_operation(read: str) -> None:
    second = _SECOND.replace("self.write", "self." + read)
    local = _catalog(_listing(_FIRST, second)).with_sources(
        _files(_FIRST, second), expected_commit=_COMMIT
    )
    assert local is not None
    assert not local.shortlist(_REQUEST.replace("stores", "deletes"), expected_commit=_COMMIT)


def test_a_file_as_an_object_needs_evidence_from_the_method() -> None:
    second = _SECOND.replace("invoice.balance", "invoice.balance.file")
    local = _catalog(_listing(_FIRST, second)).with_sources(
        _files(_FIRST, second), expected_commit=_COMMIT
    )
    assert local is not None
    question = _REQUEST.replace("balance.", "balance in a file.")
    assert local.shortlist(question, expected_commit=_COMMIT) == tuple(_files(_FIRST, second))


def test_a_method_bound_outside_the_class_cannot_support_the_second_action() -> None:
    second = _SECOND.replace("    def store", "    global store\n    def store")
    local = _catalog(_listing(_FIRST, second)).with_sources(
        _files(_FIRST, second), expected_commit=_COMMIT
    )
    assert local is not None
    assert not local.shortlist(_REQUEST, expected_commit=_COMMIT)


_COLLECT = """from .accounts import Ledger

class Courier(Worker):
    def dispatch(self, tasks):
        receipts: list = []
        for task in tasks:
            try:
                task()
            except Ledger as issue:
                if isinstance(issue.entries, list):
                    receipts.append(issue.entries)
                else:
                    receipts.extend(issue.entries)
        if receipts:
            raise Ledger(receipts)
"""
_WRAP = """class Ledger(Exception):
    def store(self):
        if self.batch_number is None and isinstance(self.entries, list):
            return self.entries
        return {self.batch_number: self.entries}
"""
_BOTH = (
    "Where does the Courier worker keep a list of receipts intact when collecting exceptions "
    "and where does Ledger decide whether to wrap entries under a batch number?"
)


@pytest.mark.parametrize(
    "query",
    [
        _BOTH,
        "Where Courier preserves a list of receipts while combining failures, "
        "and where Ledger decides whether to wrap entries under the batch number.",
    ],
)
def test_collection_and_conditional_wrapping_use_the_guarded_operands(query: str) -> None:
    files = _files(_COLLECT, _WRAP)
    catalog = _catalog(_listing(_COLLECT, _WRAP))
    assert not catalog.shortlist(query, expected_commit=_COMMIT)
    read = Mock(return_value=files)
    local = catalog.defer_sources(read, expected_commit=_COMMIT)
    assert local
    assert not local.shortlist(query, expected_commit="b" * 40)
    read.assert_not_called()
    for _ in range(2):
        assert local.shortlist(query, expected_commit=_COMMIT) == tuple(files)
    read.assert_called_once_with(_COMMIT, catalog.source_paths)


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("worker", "agent"),
        ("list", "dictionary"),
        ("list", "listing"),
        ("receipts", "entries"),
        ("keep", "flatten"),
        ("collecting", "suppressing"),
        ("exceptions", "orders"),
        ("wrap entries", "unwrap entries"),
        ("wrap entries under a batch number", "wrap batch number under entries"),
        ("batch number", "number"),
        ("whether", "never"),
    ],
)
def test_only_the_requested_operation_type_and_operands_count(old: str, new: str) -> None:
    local = _catalog(_listing(_COLLECT, _WRAP)).with_sources(
        _files(_COLLECT, _WRAP), expected_commit=_COMMIT
    )
    assert local and not local.shortlist(_BOTH.replace(old, new), expected_commit=_COMMIT)


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("Worker", "Manager"),
        ("receipts: list = []", "global receipts\n        receipts = []"),
        ("receipts: list = []", "self = other\n        receipts = []"),
        (
            "receipts: list = []",
            "if tasks:\n            return None\n        else:\n            return {}\n        receipts = []",
        ),
        ("self.batch_number is None", "(self := other).batch_number is None"),
        ("def store(self):", "def store(self):\n        list = None"),
        ("def store(self):", "def store(self, isinstance):"),
        ("class Ledger(", "isinstance = None\nclass Ledger("),
        ("class Ledger(", "class Ledger[list]("),
        ("self.batch_number is None", "any(self.batch_number for self in items)"),
        ("receipts", "receipts2"),
        ("batch_number", "batch_number2"),
        ("self.entries", "self.entries2"),
        (
            "if receipts:\n            raise Ledger(receipts)",
            "if receipts:\n            return None\n        raise Ledger(receipts)",
        ),
        ("raise Ledger(receipts)", "raise Ledger(receipts, reset(receipts))"),
        ("        if receipts:", "            return None\n        if receipts:"),
        (".accounts", ".billing"),
        ("except Ledger", "except Exception"),
        ("task()", "pass"),
        ("for task in tasks:", "for task in []:"),
        ("for task in tasks:", "for task in range(0):"),
        (
            "except Ledger as issue:",
            "except Ledger:\n                pass\n            except Ledger as issue:",
        ),
        (
            "except Ledger as issue:",
            "except Exception:\n                pass\n            except Ledger as issue:",
        ),
        ("issue.entries, list", "issue.items, list"),
        ("append", "extend"),
        ("extend", "append"),
        ("receipts.extend", "pending.extend"),
        ("extend(issue.entries)", "extend(issue.other)"),
        ("raise Ledger(receipts)", "raise Ledger(tasks)"),
        ("raise Ledger(receipts)", "reserved: Ledger(receipts)\n            raise Ledger(tasks)"),
        ("raise Ledger(receipts)", "receipts.clear()\n            raise Ledger(receipts)"),
        ("raise Ledger(receipts)", "receipts = []\n            raise Ledger(receipts)"),
        ("receipts: list = []", "list = custom\n        receipts = []"),
        ("receipts: list = []", "receipts = bucket()"),
        ("tasks):", "tasks, isinstance):"),
        ("Courier(Worker)", "Courier[list](Worker)"),
        ("dispatch(", "dispatch[isinstance]("),
        ("return self.entries", "return self.batch_number"),
        ("self.batch_number: self.entries", "self.entries: self.batch_number"),
        ("self.batch_number: self.entries", "self.batch_number: self.entries, 1: 2"),
        ("self.batch_number is None and isinstance(self.entries, list)", "self.active"),
        ("self.batch_number is None and isinstance(self.entries, list)", "self.entries or True"),
    ],
)
def test_similar_calls_and_returns_can_use_other_values(old: str, new: str) -> None:
    first, second = _COLLECT.replace(old, new), _WRAP.replace(old, new)
    catalog = _catalog(_listing(first, second))
    local = catalog.with_sources(_files(first, second), expected_commit=_COMMIT)
    assert local and not local.shortlist(_BOTH, expected_commit=_COMMIT)


def test_a_competing_owner_can_also_match_the_qualified_subject() -> None:
    first = _COLLECT.replace("class Courier(", "class CourierWorker: pass\nclass Courier(")
    files = _listing(first, _WRAP)
    owner = files[0]["declarations"][0]
    owner["start_line"] += 1
    files[0]["declarations"].append(
        {
            **owner,
            "name": "CourierWorker",
            "qualified_name": "src.jobs::CourierWorker",
            "start_line": 3,
            "end_line": 3,
        }
    )
    local = _catalog(files).with_sources(_files(first, _WRAP), expected_commit=_COMMIT)
    assert local and not local.shortlist(_BOTH, expected_commit=_COMMIT)


@pytest.mark.parametrize(
    "outcome",
    [
        "return Ledger(receipts)",
        "return Ledger(records=receipts)",
        "return Ledger(receipts, **options)",
        "raise Ledger(receipts)",
    ],
)
@pytest.mark.parametrize(
    "branches",
    [
        "if self.batch_number:\n            return {self.batch_number: self.entries}\n        return self.entries",
        "if self.batch_number is None:\n            return self.entries\n        else:\n            return {self.batch_number: self.entries}",
    ],
)
def test_the_constructor_and_return_order_can_vary(outcome: str, branches: str) -> None:
    first = _COLLECT.split("        if receipts:")[0] + "        " + outcome + "\n"
    first = first.replace("        for task", "        options = {}\n        for task")
    second = _WRAP.split("        if self.batch_number")[0] + "        " + branches + "\n"
    files = _files(first, second)
    local = _catalog(_listing(first, second)).with_sources(files, expected_commit=_COMMIT)
    assert local and local.shortlist(_BOTH, expected_commit=_COMMIT) == tuple(files)


def test_collecting_ordinary_records_cannot_answer_a_question_about_exceptions() -> None:
    first = """from .accounts import Ledger

class Courier(Worker):
    def dispatch(self, transfer):
        receipts = []
        if isinstance(transfer.items, dict):
            receipts.append(transfer.items)
        else:
            receipts.extend(transfer.items)
        return Ledger(receipts)
"""
    files = _files(first, _WRAP)
    local = _catalog(_listing(first, _WRAP)).with_sources(files, expected_commit=_COMMIT)
    question = _BOTH.replace("list", "dictionary")
    assert local and not local.shortlist(question, expected_commit=_COMMIT)
    assert local.shortlist(
        question.replace(" when collecting exceptions", ""), expected_commit=_COMMIT
    ) == tuple(files)


@pytest.mark.parametrize(
    "guard",
    [
        "if not receipts:",
        "if receipts and False:",
        "if tasks:",
        "if receipts:\n            return None\n        else:",
        "if receipts:\n            return None\n        if not receipts:",
    ],
)
def test_the_constructor_must_receive_the_collected_items(guard: str) -> None:
    first = _COLLECT.replace("if receipts:", guard)
    local = _catalog(_listing(first, _WRAP)).with_sources(
        _files(first, _WRAP), expected_commit=_COMMIT
    )
    assert local and not local.shortlist(_BOTH, expected_commit=_COMMIT)


def test_opposite_branches_cannot_connect_collection_to_construction() -> None:
    start, loop = _COLLECT.split("        for task")
    body, finish = loop.split("        if receipts:")
    first = (
        start
        + "        if tasks:\n"
        + indent("        for task" + body, "    ")
        + "        else:"
        + finish
    )
    local = _catalog(_listing(first, _WRAP)).with_sources(
        _files(first, _WRAP), expected_commit=_COMMIT
    )
    assert local and not local.shortlist(_BOTH, expected_commit=_COMMIT)


@pytest.mark.parametrize(
    "step",
    [
        "del receipts[:]",
        "receipts[:] = []",
        "receipts[0] = other",
        "alias = receipts\nalias.clear()",
        "reset(receipts)",
        "self.pending = receipts\nself.pending.pop()",
        "list.clear(receipts)",
    ],
)
@pytest.mark.parametrize("inside_loop", [False, True])
def test_the_local_list_cannot_be_mutated_or_aliased_before_construction(
    step: str, inside_loop: bool
) -> None:
    at = "        if receipts:" if inside_loop else "            raise Ledger(receipts)"
    first = _COLLECT.replace(at, indent(step, " " * 12) + "\n" + at)
    ast.parse(first)
    local = _catalog(_listing(first, _WRAP)).with_sources(
        _files(first, _WRAP), expected_commit=_COMMIT
    )
    assert local and not local.shortlist(_BOTH, expected_commit=_COMMIT)


@pytest.mark.parametrize(
    "prefix",
    [
        "if self.active:\n    return None\nelse:\n    return {}",
        "while True:\n    pass",
        "assert False",
        "self = other",
        "del self",
        "self.entries = None",
    ],
)
def test_the_return_choice_must_be_reachable_on_the_original_receiver(prefix: str) -> None:
    at = "        if self.batch_number"
    second = _WRAP.replace(at, indent(prefix, " " * 8) + "\n" + at)
    ast.parse(second)
    local = _catalog(_listing(_COLLECT, second)).with_sources(
        _files(_COLLECT, second), expected_commit=_COMMIT
    )
    assert local and not local.shortlist(_BOTH, expected_commit=_COMMIT)


@pytest.mark.parametrize(
    "args",
    [
        "**receipts",
        "*receipts",
        "receipts, *tasks",
        "records=receipts, records=tasks",
        "receipts, records=receipts",
        "receipts, **receipts",
    ],
)
def test_only_a_direct_unambiguous_argument_can_carry_the_list(args: str) -> None:
    first = _COLLECT.replace("Ledger(receipts)", f"Ledger({args})")
    local = _catalog(_listing(first, _WRAP)).with_sources(
        _files(first, _WRAP), expected_commit=_COMMIT
    )
    assert local and not local.shortlist(_BOTH, expected_commit=_COMMIT)


@pytest.mark.parametrize(
    ("value", "key"),
    [("packed_labels", "packing_label"), ("batch_entries", "batch_entry")],
)
def test_wrapping_roles_are_distinct_even_when_the_words_share_roots(value: str, key: str) -> None:
    second = _WRAP.replace("self.entries", "self." + value).replace("batch_number", key)
    local = _catalog(_listing(_COLLECT, second)).with_sources(
        _files(_COLLECT, second), expected_commit=_COMMIT
    )
    operation = "entries under a batch number"
    item, field = value.replace("_", " "), key.replace("_", " ")
    assert local
    assert local.shortlist(
        _BOTH.replace(operation, f"{item} under a {field}"), expected_commit=_COMMIT
    ) == tuple(_files(_COLLECT, second))
    assert not local.shortlist(
        _BOTH.replace(operation, f"{field} under {item}"), expected_commit=_COMMIT
    )


@pytest.mark.parametrize(
    ("first", "second"),
    [
        (
            "decide whether to wrap entries under a batch number",
            "keep a list of receipts intact when collecting exceptions",
        ),
        ("decide whether to wrap entries under a batch number", "store the invoice balance"),
        ("dispatch the transfer payload", "keep a list of receipts intact"),
        (
            "dispatch the transfer payload",
            "keep a list of receipts intact when collecting exceptions",
        ),
    ],
)
def test_unavailable_guarded_roles_do_not_read_the_checkout(first: str, second: str) -> None:
    read = Mock(return_value=_files(_COLLECT, _WRAP))
    local = _catalog(_listing(_COLLECT, _WRAP)).defer_sources(read, expected_commit=_COMMIT)
    question = f"Where does Courier {first} and where does Ledger {second}?"
    assert local and not local.shortlist(question, expected_commit=_COMMIT)
    read.assert_not_called()


@pytest.mark.parametrize(
    "setup",
    ["pending = []", "pending = {}", "pending = ''", "pending = []\n        tasks = pending"],
)
def test_a_local_empty_iterable_cannot_supply_a_collection(setup: str) -> None:
    name = "tasks" if "tasks =" in setup else "pending"
    first = _COLLECT.replace("for task in tasks:", f"{setup}\n        for task in {name}:")
    ast.parse(first)
    local = _catalog(_listing(first, _WRAP)).with_sources(
        _files(first, _WRAP), expected_commit=_COMMIT
    )
    assert local and not local.shortlist(_BOTH, expected_commit=_COMMIT)


@pytest.mark.parametrize(
    "condition",
    [
        "(self.entries for item in ())",
        "(self.batch_number,)",
        "[self.entries]",
        "self.entries or (self.batch_number,)",
        "self.entries is self.entries",
        "self.batch_number or not self.batch_number",
    ],
)
def test_an_attribute_alone_cannot_make_a_constant_condition_a_decision(condition: str) -> None:
    second = _WRAP.replace(
        "self.batch_number is None and isinstance(self.entries, list)", condition
    )
    ast.parse(second)
    local = _catalog(_listing(_COLLECT, second)).with_sources(
        _files(_COLLECT, second), expected_commit=_COMMIT
    )
    assert local and not local.shortlist(_BOTH, expected_commit=_COMMIT)


@pytest.mark.parametrize("collect", [False, True])
def test_a_guarded_operation_can_pair_with_an_ordinary_action(collect: bool) -> None:
    if collect:
        first, second = _COLLECT, _SECOND
        question = (
            _BOTH.split(" and where")[0] + " and where does Ledger store the invoice balance?"
        )
    else:
        first, second = _FIRST, _WRAP
        question = (
            "Where does Courier dispatch the transfer payload and where "
            + _BOTH.split(" and where ")[1]
        )
    files = _files(first, second)
    local = _catalog(_listing(first, second)).with_sources(files, expected_commit=_COMMIT)
    assert local and local.shortlist(question, expected_commit=_COMMIT) == tuple(files)


def test_a_discounted_collection_name_cannot_turn_its_modifier_into_an_operand() -> None:
    second = """class Ledger(Exception):
    def store(self, batch):
        return keep(self.intact, list(batch.receipts))
"""
    read = Mock(return_value=_files(_COLLECT, second))
    local = _catalog(_listing(_COLLECT, second)).defer_sources(read, expected_commit=_COMMIT)
    assert local
    first = _BOTH.split(" and where")[0]
    for name in ("ledgers", "entries", "lists"):
        question = f"{first} and where does Ledger keep a list of {name} intact?"
        assert not local.shortlist(question, expected_commit=_COMMIT)
    read.assert_not_called()


@pytest.mark.parametrize(
    ("verb", "phrase"),
    [
        ("keep", "a list of transfer receipts intact"),
        ("preserve", "the list of transfer receipts together"),
        ("retain", "a listing of receipts intact"),
        ("keep", "a list of couriers intact"),
        ("preserve", "a list of receipts intact after filtering by invoice"),
    ],
)
def test_a_rejected_collection_cannot_match_an_ordinary_call(verb: str, phrase: str) -> None:
    first = _FIRST.replace(
        "return Ledger(transfer.payload)",
        f"intact = together = False\n        return Ledger({verb}(list(transfer.receipts), intact, together))",
    )
    read = Mock(return_value=_files(first, _WRAP))
    local = _catalog(_listing(first, _WRAP)).defer_sources(read, expected_commit=_COMMIT)
    second = _BOTH.split(" and where ")[1]
    question = f"Where does Courier {verb} {phrase} and where {second}"
    assert local and not local.shortlist(question, expected_commit=_COMMIT)
    read.assert_not_called()


@pytest.mark.parametrize("verb", ["keep", "retain", "preserve"])
def test_the_same_verb_can_name_an_ordinary_call(verb: str) -> None:
    first = _FIRST.replace("transfer.payload", f"{verb}(transfer.payload)")
    files = _files(first, _WRAP)
    local = _catalog(_listing(first, _WRAP)).with_sources(files, expected_commit=_COMMIT)
    second = _BOTH.split(" and where ")[1]
    question = f"Where does Courier {verb} the transfer payload and where {second}"
    assert local and local.shortlist(question, expected_commit=_COMMIT) == tuple(files)


@pytest.mark.parametrize("word", ["intact", "together", "collecting", "combining", "when", "the"])
def test_a_modifier_cannot_replace_the_missing_collection_name(word: str) -> None:
    question = _BOTH.replace("receipts intact", word)
    for first in (_COLLECT, _COLLECT.replace("receipts", word)):
        catalog = _catalog(_listing(first, _WRAP))
        files = _files(first, _WRAP)
        read = Mock(return_value=files)
        for local in (
            catalog.defer_sources(read, expected_commit=_COMMIT),
            catalog.with_sources(files, expected_commit=_COMMIT),
        ):
            assert local and not local.shortlist(question, expected_commit=_COMMIT)
        read.assert_not_called()


@pytest.mark.parametrize("key", ["a", "the", "under", "together", "entry"])
def test_a_missing_key_or_one_word_root_leaves_the_checkout_unread(key: str) -> None:
    second = _WRAP.replace("batch_number", key)
    read = Mock(return_value=_files(_COLLECT, second))
    local = _catalog(_listing(_COLLECT, second)).defer_sources(read, expected_commit=_COMMIT)
    question = _BOTH.replace("a batch number", key)
    assert local and not local.shortlist(question, expected_commit=_COMMIT)
    read.assert_not_called()


def test_a_compound_field_can_include_a_preposition() -> None:
    second = _WRAP.replace("batch_number", "recorded_at")
    files = _files(_COLLECT, second)
    local = _catalog(_listing(_COLLECT, second)).with_sources(files, expected_commit=_COMMIT)
    question = _BOTH.replace("a batch number", "recorded at")
    assert local and local.shortlist(question, expected_commit=_COMMIT) == tuple(files)


@pytest.mark.parametrize("article", ["a ", "the ", ""])
def test_the_same_field_cannot_be_the_wrapped_value_and_the_key(article: str) -> None:
    read = Mock(return_value=_files(_COLLECT, _WRAP))
    local = _catalog(_listing(_COLLECT, _WRAP)).defer_sources(read, expected_commit=_COMMIT)
    question = _BOTH.replace("wrap entries under a ", f"wrap batch number under {article}")
    assert local and not local.shortlist(question, expected_commit=_COMMIT)
    read.assert_not_called()


@pytest.mark.parametrize(
    "head",
    [
        "if cond:\n    pass\nelse:",
        "while cond:\n    pass\nelse:",
        "for item in items:\n    pass\nelse:",
        "with resource:",
        "class Owner:",
        "def build():",
        "async def load():",
        "try:\n    pass\nexcept Error:",
        "try:\n    pass\nexcept* Error:",
        "try:\n    pass\nexcept Error:\n    pass\nelse:",
        "try:\n    pass\nfinally:",
        "match subject:\n    case 1:",
    ],
)
def test_scope_collects_imports_and_redirects_in_nested_suites(head: str) -> None:
    body = (
        "class Nested:\n"
        "    global Ledger, Courier\n"
        "    from typing import TYPE_CHECKING as TC, Any as Other\n"
        "    import TYPE_CHECKING as Guard"
    )
    prefix = "        " if head.startswith("match ") else "    "
    tree = ast.parse(head + "\n" + indent(body, prefix))
    names = _scope(tree)
    assert names.guards == {"TYPE_CHECKING", "TC", "Guard"}
    assert names.redirected == {"Ledger", "Courier"}
