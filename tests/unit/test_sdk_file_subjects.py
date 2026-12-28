"""Two locations can name the classes that perform the requested actions."""

from __future__ import annotations

import ast
import sys
from typing import Any
from unittest.mock import Mock

import pytest
from loom.file_catalog import FileCatalog, from_files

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
