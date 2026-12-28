"""Separate a filename in the report from the operation a question asks for."""

from __future__ import annotations

from unittest.mock import AsyncMock, Mock

import pytest
from loom.code import CodeClient
from loom.file_selection import shortlist, tool_files

from tests.unit.test_sdk_file_sources import _COMMIT, _catalog, _preview, _row, _select

_REPORT = "The nightly invoice reconciliation fails. "
_ASK = "Where does the service reject duplicate orders?"


def _files(language: str) -> dict[str, str]:
    if language == "py":
        return {
            "src/invoice.py": "def nightly_invoice_reconciliation():\n    return render(nightly_invoice)\n",
            "src/guards.py": 'def reject(orders):\n    if len(set(orders)) != len(orders):\n        raise ValueError("duplicate orders")\n',
        }
    return {
        "src/invoice.ts": "function nightlyInvoiceReconciliation(){ return render(nightlyInvoice); }\n",
        "src/guards.ts": 'function reject(orders:string[]){if (new Set(orders).size !== orders.length) throw Error("duplicate orders")}\n',
    }


@pytest.mark.parametrize("language", ["py", "ts"])
@pytest.mark.parametrize(
    ("question", "competitor"),
    [
        (_ASK, "reject"),
        ("Which function rejects duplicate orders?", "reject"),
        ("Find the method that rejects duplicate orders.", "reject"),
        ("Show me the method that rejects duplicate orders.", "reject"),
        ("Point me to the function that rejects duplicate orders.", "reject"),
        ("Could you show me  the function that rejects duplicate orders?", "reject"),
        (_ASK, "_reject"),
        ("Which function logs duplicate orders?", "log"),
        ("Which function retries failed orders?", "retry"),
        ("Which function fixes invalid orders?", "fix"),
        ("Where does the service log duplicate orders?", "log"),
        ("Is there a function that rejects duplicate orders?", "reject"),
        ("Where is there a check to reject duplicate orders?", "reject"),
    ],
)
async def test_a_competing_filename_must_support_the_question_itself(
    language: str, question: str, competitor: str
) -> None:
    files = _files(language)
    guard = "src/guards." + language
    files[guard] = files[guard].replace("reject", competitor)
    await _check_competing_action(files, _REPORT + question)


@pytest.mark.parametrize("language", ["py", "ts"])
async def test_a_report_can_start_with_the_noun_list(language: str) -> None:
    await _check_competing_action(_files(language), "List rendering for invoices fails. " + _ASK)


@pytest.mark.parametrize(
    "request_text", ["List the functions.", "List code that fails.", "List all crashes."]
)
async def test_a_cache_question_cannot_hide_a_list_request(request_text: str) -> None:
    query = request_text + " Where is the invoice saved before a tag filter limits the output?"
    await _check_competing_action(_files("py"), query)


@pytest.mark.parametrize("language", ["py", "ts"])
def test_a_list_report_keeps_the_file_named_by_the_cache_question(language: str) -> None:
    files = _files(language)
    query = (
        "List rendering for invoices fails. "
        "Where is the invoice saved before a tag filter limits the output?"
    )
    expected = ("src/invoice." + language,)
    assert _catalog(files).shortlist(query, expected_commit=_COMMIT) == expected
    page = _preview(tuple(files), sources=files)
    assert shortlist(query, "code-a", page) == expected
    assert tool_files(query, "code-a", page)[1] == expected


async def _check_competing_action(files: dict[str, str], query: str) -> None:
    catalog = _catalog(files)
    eager = catalog.with_sources(files, expected_commit=_COMMIT)
    deferred = catalog.defer_sources(lambda *_: files, expected_commit=_COMMIT)
    assert eager and deferred
    for local in catalog, eager, deferred:
        assert not local.shortlist(query, expected_commit=_COMMIT)
    for paths in (tuple(files), tuple(reversed(files))):
        page = _preview(paths, sources=files)
        assert not shortlist(query, "code-a", page)
        assert tool_files(query, "code-a", page) == (None, ())
        assert not await _select(page, query, files)


@pytest.mark.parametrize("language", ["py", "ts"])
@pytest.mark.parametrize(
    "question",
    [
        "Where does the service reconcile the invoice?",
        "Where does the service run nightly reconciliation?",
        "Where does it render billing output?",
        "Where does the service render its output?",
        "Where does the service render that report?",
        "Where does the service render those reports?",
        "Which method renders this report?",
    ],
)
async def test_the_action_can_name_the_file_or_refer_to_the_report(
    language: str, question: str
) -> None:
    files = _files(language)
    files["src/guards." + language] = (
        "def render(label):\n    return str(label)\n"
        if language == "py"
        else "function render(label:string){ return label }\n"
    )
    catalog = _catalog(files)
    page = _preview(tuple(files), sources=files)
    query = _REPORT + question
    expected = (next(iter(files)),)
    assert catalog.shortlist(query, expected_commit=_COMMIT) == expected
    assert shortlist(query, "code-a", page) == expected
    assert await _select(page, query, files) == expected


@pytest.mark.parametrize("language", ["py", "ts"])
@pytest.mark.parametrize(
    "replacement", ["count", "reject_monthly_batch", "order", "service", "duplicate"]
)
def test_an_unrelated_declaration_is_not_a_competing_action(
    language: str, replacement: str
) -> None:
    files = _files(language)
    path = "src/guards." + language
    if language == "ts":
        replacement = "rejectMonthlyBatch" if replacement.startswith("reject") else replacement
    files[path] = (
        f"def {replacement}(batch):\n    return len(batch)\n"
        if language == "py"
        else f"function {replacement}(batch:string[]){{return batch.length}}\n"
    )
    # This module also handles duplicate orders. Its name alone only describes the report.
    invoice = "src/invoice." + language
    if language == "py":
        files[invoice] = (
            "def nightly_invoice_reconciliation():\n    return reconcile(reject_duplicates=True)\n"
        )
    else:
        files[invoice] = (
            "function nightlyInvoiceReconciliation(){ return reconcile({rejectDuplicates:true}); }\n"
        )
    query = _REPORT + _ASK
    catalog = _catalog(files)
    assert catalog.shortlist(query, expected_commit=_COMMIT) == (invoice,)
    assert shortlist(query, "code-a", _preview(tuple(files), sources=files)) == (invoice,)


@pytest.mark.parametrize("language", ["py", "ts"])
async def test_a_shared_actor_cannot_supply_the_missing_action(language: str) -> None:
    files = _files(language)
    name = "src/invoice." + language
    files[name] = (
        files[name]
        .replace("nightly_invoice_reconciliation", "invoice_service")
        .replace("nightlyInvoiceReconciliation", "invoiceService")
    )
    page = _preview(tuple(files), sources=files)
    query = _REPORT + _ASK
    assert not _catalog(files).shortlist(query, expected_commit=_COMMIT)
    assert not shortlist(query, "code-a", page)
    assert not await _select(page, query, files)


@pytest.mark.parametrize(
    "source",
    [
        "def reject(orders): return remove_duplicates(orders)\n",
        "def reject(\n    orders,\n):\n    return remove_duplicates(orders)\n",
        "async def reject(\n    orders,\n):\n    return await remove_duplicates(orders)\n",
    ],
)
async def test_a_different_signature_layout_still_competes(source: str) -> None:
    files = _files("py")
    path = "src/guards.py"
    files[path] = source
    query = _REPORT + _ASK
    declarations = _row(path, source.removeprefix("async "))["declarations"]
    catalog = _catalog({path: source, **files}, declarations=declarations)
    assert not catalog.shortlist(query, expected_commit=_COMMIT)
    local = catalog.with_sources(files, expected_commit=_COMMIT)
    assert local
    for paths in tuple(files), tuple(reversed(files)):
        page = _preview(paths, sources=files)
        row = next(r for r in page["results"] if r["path"] == path)
        row["symbol"] = declarations[0]["qualified_name"]
        lines = source.splitlines()
        row["end_line"] = len(lines)
        row["body"] = "".join(f"{n}\t{line}\n" for n, line in enumerate(lines[:3], 1))
        assert not shortlist(query, "code-a", page)
        assert tool_files(query, "code-a", page) == (None, ())
        agent = Mock(org="org")
        agent.transport.post = AsyncMock(return_value=page)
        decision = await CodeClient(agent).file_selection(query, namespace="code-a", sources=local)
        assert not decision.shortlist
        agent.transport.post.assert_awaited_once()


def test_a_matching_action_on_the_winner_can_keep_the_filename() -> None:
    files = _files("py")
    invoice = "src/invoice.py"
    files[invoice] = "def retry_invoice(batch):\n    return resubmit(batch)\n"
    files["src/guards.py"] = "def retry(queue):\n    return queue.reset()\n"
    query = _REPORT + "Which function retries failed orders?"
    assert _catalog(files).shortlist(query, expected_commit=_COMMIT) == (invoice,)
    assert shortlist(query, "code-a", _preview(tuple(files), sources=files)) == (invoice,)


@pytest.mark.parametrize("language", ["py", "ts"])
def test_the_report_can_name_both_the_module_and_a_class(language: str) -> None:
    files = _files(language)
    name = "src/invoice." + language
    files[name] = (
        "class InvoiceReconciliation:\n    pass\n"
        if language == "py"
        else "class InvoiceReconciliation {}\n"
    )
    declaration = {
        "name": "InvoiceReconciliation",
        "qualified_name": "src.invoice::InvoiceReconciliation",
        "kind": "class",
        "start_line": 1,
        "end_line": len(files[name].splitlines()),
        "tier": "treesitter",
    }
    catalog = _catalog(files, declarations=[declaration])
    query = _REPORT + _ASK
    eager = catalog.with_sources(files, expected_commit=_COMMIT)
    deferred = catalog.defer_sources(lambda *_: files, expected_commit=_COMMIT)
    assert eager and deferred
    for local in catalog, eager, deferred:
        assert not local.shortlist(query, expected_commit=_COMMIT)


@pytest.mark.parametrize(
    "opening",
    [
        "    def reconcile_invoice(self, orders):\n        return check(orders)",
        "    def reconcile_invoice(self, orders): return check(orders)",
        "    def reconcile_invoice(\n        self, orders\n    ):\n        return check(orders)",
    ],
)
def test_the_winning_owner_can_support_the_action_across_signature_layouts(opening: str) -> None:
    files = _files("py")
    page = _preview(tuple(files), sources=files)
    row = page["results"][0]
    lines = opening.splitlines()
    row.update(
        symbol="src.invoice::OrderValidator::reconcile_invoice",
        kind="method",
        start_line=2,
        end_line=1 + len(lines),
        body="".join(f"{i}\t{line}\n" for i, line in enumerate(lines[:3], 2)),
    )
    query = _REPORT + _ASK
    assert shortlist(query, "code-a", page) == ("src/invoice.py",)
    assert tool_files(query, "code-a", page)[1] == ("src/invoice.py",)


@pytest.mark.parametrize("language", ["py", "ts"])
def test_a_preposition_does_not_establish_the_requested_object(language: str) -> None:
    files = _files(language)
    name = "src/invoice." + language
    files[name] = (
        files[name]
        .replace("nightly_invoice_reconciliation", "invoice_for_sender")
        .replace("nightlyInvoiceReconciliation", "invoiceForSender")
    )
    question = _REPORT + "Where does the service reject duplicate orders for customers?"
    assert not _catalog(files).shortlist(question, expected_commit=_COMMIT)
    assert not shortlist(question, "code-a", _preview(tuple(files), sources=files))


@pytest.mark.parametrize("language", ["py", "ts"])
@pytest.mark.parametrize(
    ("ask", "direct"),
    [
        ("Where is the full list saved before a tag filter limits the output?", False),
        ("Where does the server rotate keys after a session expires?", False),
        ("Find the function that rotates keys after a session expires.", False),
        ("Find code that rotates keys after a session expires.", False),
        ("List the function that rotates keys after a session expires.", False),
        ("Find the function that rotates its keys after a session expires.", True),
        ("Where is the invoice saved before a tag filter limits the output?", True),
        ("Where are its keys rotated after a session expires?", True),
    ],
)
@pytest.mark.parametrize("rival", [True, False])
def test_a_report_filename_alone_cannot_locate_ordered_actions(language, ask, direct, rival):
    files = _files(language)
    if not rival:
        files.pop("src/guards." + language)
    query = _REPORT + ask
    expected = (next(iter(files)),) if direct else ()
    assert _catalog(files).shortlist(query, expected_commit=_COMMIT) == expected
    page = _preview(tuple(files), sources=files)
    assert shortlist(query, "code-a", page) == expected
    assert tool_files(query, "code-a", page)[1] == expected


@pytest.mark.parametrize("language", ["py", "ts"])
def test_the_reported_actor_cannot_stand_in_for_an_operation(language):
    files = _files(language)
    files["src/invoice." + language] = (
        "def invoice_server_session(): return None"
        if language == "py"
        else "function invoiceServerSession(){ return null; }"
    )
    files["src/guards." + language] = (
        "def rotate(keys): return run(keys)"
        if language == "py"
        else "function rotate(keys){return run(keys);}"
    )
    query = _REPORT + "Where does the server rotate keys after a session expires?"
    assert not _catalog(files).shortlist(query, expected_commit=_COMMIT)
    page = _preview(tuple(files), sources=files)
    assert not shortlist(query, "code-a", page)
    assert not tool_files(query, "code-a", page)[1]
