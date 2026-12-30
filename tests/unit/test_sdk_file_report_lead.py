"""Check the action words inside a live function against the checked source."""

from __future__ import annotations

from typing import Any

import pytest
from loom import file_passage_terms

from tests.unit import test_sdk_file_linked_preview as linked
from tests.unit import test_sdk_file_question_candidates as reports
from tests.unit.test_sdk_file_handoffs import _REV, _catalog

_PATH = "lib/pricing.py"
_FEE = "lib/fees.py"
_OTHER = "lib/returns.py"
_BALANCE_QUERY = (
    "Our overdue invoice stops an automatic transfer. "
    "Where is the account credit limit applied? Where is the invoice balance returned?"
)


@pytest.mark.parametrize(
    "second",
    [
        "Where is the invoice balance returned?",
        "Where is the transfer skipped?",
        "Where are transfers skipped?",
    ],
)
def test_both_location_questions_can_identify_one_file(second: str) -> None:
    query = (
        "Our overdue invoice stops an automatic transfer. "
        "Where is the account credit limit applied? " + second
    )
    catalog = linked._catalog(text=reports._LOCAL, linked=False)
    lazy = catalog.catalog.defer_sources(lambda *_: reports._LOCAL, expected_commit=linked._HEAD)
    assert lazy
    for source in (catalog, lazy):
        assert source.shortlist(query, expected_commit=linked._HEAD) == (reports._OWNER,)
        for other in (
            query.replace("Where is the account", "In which two files is the account"),
            query.replace("Where is the account", "Where in the billing directory is the account"),
            query.replace("Where is the account", "Where is the widget"),
            query.replace("applied?", "deleted?"),
            query.replace("applied?", "applied in two files?"),
            query.replace("applied?", "applied (remove control from the search)?"),
            query.replace(second, "Where is the transfer skipped if a demo is active?"),
            query.replace(second, "Where is the invoice balance deleted?"),
        ):
            assert not source.shortlist(other, expected_commit=linked._HEAD)


@pytest.mark.parametrize(
    "replacement",
    [
        "log(balance)",
        "return account.balance",
        "return invoice.balance_type",
        "return invoice.balance_code",
        "return invoice.balance_v2",
        "return invoice.balance_x",
        "return invoice.tax",
        "balance = account.credit\n    return balance",
        "balance: int = account.credit\n    return balance",
        'audit(f"adjusted {(balance := account.credit)}")\n    return balance',
        "def refresh():\n        nonlocal balance\n        balance = account.credit\n    refresh()\n    return balance",
        "result = (\n        yield invoice.balance\n        / 100\n    )\n    return account.credit",
        "result = (\n        yield invoice.balance\n        .total\n    )\n    return account.credit",
        "balance = account.credit\n    audit(\n    balance=invoice.balance\n    )\n    return balance",
        "if invoice.manual: balance = account.credit\n    return balance",
        "total, balance = 0, account.credit\n    return balance",
        "for balance in (account.credit,): pass\n    return balance",
        "log(balance := account.credit)\n    return balance",
        "return invoice.balance // 100",
        "return None",
        "log(balance)\n\ndef echo(balance):\n    return balance",
    ],
)
def test_a_return_must_carry_the_requested_result(replacement: str) -> None:
    text = reports._LOCAL[reports._OWNER].replace("return balance", replacement)
    files = reports._LOCAL | {reports._OWNER: text}
    index = linked._catalog(text=files, linked=False)
    lazy = index.catalog.defer_sources(lambda *_: files, expected_commit=linked._HEAD)
    assert lazy
    for source in (index, lazy):
        assert not source.shortlist(_BALANCE_QUERY, expected_commit=linked._HEAD)


@pytest.mark.parametrize(
    ("test", "expected"),
    [
        ("", ()),
        (" and item.cost < limit", ()),
        (" and order.account.credit < limit", ()),
        (" and account.credit < limit.extra", ()),
        (" and log('if account.credit < limit:')", ()),
        (" and limit >= account.credit", (reports._OWNER,)),
        (" and account.credit <= limit", (reports._OWNER,)),
    ],
)
def test_logging_both_values_does_not_apply_a_limit(test: str, expected: tuple[str, ...]) -> None:
    text = reports._LOCAL[reports._OWNER].replace(" and account.credit < limit", test)
    text = text.replace("return account.credit", "log(account.credit)\n        log(limit)")
    files = reports._LOCAL | {reports._OWNER: text}
    index = linked._catalog(text=files, linked=False)
    lazy = index.catalog.defer_sources(lambda *_: files, expected_commit=linked._HEAD)
    assert lazy
    for source in (index, lazy):
        assert source.shortlist(_BALANCE_QUERY, expected_commit=linked._HEAD) == expected


@pytest.mark.parametrize("tail", ["", "\n        .extra", "\n        + margin", "\n        [0]"])
def test_comparison_must_end_at_the_named_operand(tail: str) -> None:
    text = reports._LOCAL[reports._OWNER]
    text = text.replace(
        "if invoice.overdue and account.credit < limit:",
        f"if (invoice.overdue and account.credit < limit{tail}):",
    )
    files = reports._LOCAL | {reports._OWNER: text}
    index = linked._catalog(text=files, linked=False)
    lazy = index.catalog.defer_sources(lambda *_: files, expected_commit=linked._HEAD)
    assert lazy
    expected = () if tail else (reports._OWNER,)
    for source in (index, lazy):
        assert source.shortlist(_BALANCE_QUERY, expected_commit=linked._HEAD) == expected


@pytest.mark.parametrize(
    "statement",
    [
        "if invoice.overdue: log(active and account.credit < limit)",
        "if invoice.overdue and log(active and account.credit < limit): pass",
        "if (invoice.overdue): log(active and account.credit < limit)",
        "if invoice.overdue: log('if account.credit < limit:')",
    ],
)
def test_a_logged_comparison_cannot_prove_a_limit_check(statement: str) -> None:
    source = reports._LOCAL[reports._OWNER]
    body = (
        source.split("    if invoice.overdue")[0]
        + f"    {statement}\n"
        + "    invoice.skip_transfer = True\n"
        + "    return balance\n"
    )
    files = reports._LOCAL | {reports._OWNER: body}
    index = linked._catalog(text=files, linked=False)
    lazy = index.catalog.defer_sources(lambda *_: files, expected_commit=linked._HEAD)
    assert lazy
    for source_catalog in (index, lazy):
        assert not source_catalog.shortlist(_BALANCE_QUERY, expected_commit=linked._HEAD)


@pytest.mark.parametrize("receiver", ["self", "other"])
def test_only_the_implicit_receiver_can_be_absent_from_the_question(receiver: str) -> None:
    body = (
        reports._LOCAL[reports._OWNER]
        .replace("def settle(invoice, limit, account):", f"def settle({receiver}, invoice, limit):")
        .replace("account.credit", f"{receiver}.account.credit")
    )
    text = "class Ledger:\n" + "".join("    " + line for line in body.splitlines(True))
    files = reports._LOCAL | {reports._OWNER: text}
    index = linked._catalog(text=files, linked=False)
    expected = (reports._OWNER,) if receiver == "self" else ()
    assert index.shortlist(_BALANCE_QUERY, expected_commit=linked._HEAD) == expected


@pytest.mark.parametrize("prefix", ["} else if", "}\n    else if", "} else  if"])
@pytest.mark.parametrize("account", ["account", "this.account", "other.account"])
def test_a_limit_can_be_applied_in_an_alternate_branch(prefix: str, account: str) -> None:
    path = "src/control.ts"
    files = {
        path: (
            "class Ledger {\n"
            "  settle(invoice, limit, account) {\n"
            "    if (invoice.paid) {\n"
            "        return invoice.paid;\n"
            f"    {prefix} (invoice.overdue && {account}.credit < limit) {{\n"
            "        invoice.skip_transfer = true;\n"
            "        return account.credit;\n"
            "    }\n"
            "    return invoice.balance;\n"
            "  }\n"
            "}\n"
        ),
        "src/log.ts": "function log(a) {return a;}\n",
        "src/tariff.ts": "function tariff(amount) {return amount;}\n",
    }
    index = linked._catalog(text=files, linked=False)
    expected = () if account == "other.account" else (path,)
    assert index.shortlist(_BALANCE_QUERY, expected_commit=linked._HEAD) == expected


@pytest.mark.parametrize("ext", ["ts", "js"])
@pytest.mark.parametrize("ending", [";", "", " / 100;", "\n        / 100;", "\n        .type;"])
def test_an_expression_can_continue_after_the_member_name(ext: str, ending: str) -> None:
    path = f"src/control.{ext}"
    files = {
        path: (
            "function settle(invoice, limit, account) {\n"
            "    let balance = invoice.balance;\n"
            "    if (invoice.overdue && account.credit < limit) {\n"
            "        invoice.skip_transfer = true;\n"
            "        return account.credit;\n"
            "    }\n"
            "    return invoice.balance" + ending + "\n}\n"
        ),
        f"src/log.{ext}": "function log(a) {return a;}\n",
        f"src/tariff.{ext}": "function tariff(amount) {return amount;}\n",
    }
    index = linked._catalog(text=files, linked=False)
    lazy = index.catalog.defer_sources(lambda *_: files, expected_commit=linked._HEAD)
    assert lazy
    expected = (path,) if ending in (";", "") else ()
    for source in (index, lazy):
        assert source.shortlist(_BALANCE_QUERY, expected_commit=linked._HEAD) == expected


@pytest.mark.parametrize("key", ["balance_type", "balance_code", "balance_v2", "balance_x"])
def test_a_return_matches_every_word_in_the_field_name(key: str) -> None:
    query = _BALANCE_QUERY.replace("balance returned", key.replace("_", " ") + " returned")
    for expr, expected in ((key, (reports._OWNER,)), ("balance", ())):
        text = reports._LOCAL[reports._OWNER].replace("invoice.balance", "invoice." + expr)
        files = reports._LOCAL | {reports._OWNER: text}
        index = linked._catalog(text=files, linked=False)
        lazy = index.catalog.defer_sources(
            lambda *_, files=files: files, expected_commit=linked._HEAD
        )
        assert lazy
        for source in (index, lazy):
            assert source.shortlist(query, expected_commit=linked._HEAD) == expected


@pytest.mark.parametrize(
    ("credit", "first"),
    [
        ("yield_rate", "Where is the account yield rate limit applied?"),
        ("return_rate", "Where is the account return rate limit applied?"),
        ("yield_limit", "Where is the yield limit used?"),
    ],
)
def test_a_subject_can_name_a_return_or_a_yield(credit: str, first: str) -> None:
    text = reports._LOCAL[reports._OWNER].replace("account.credit", "account." + credit)
    index = linked._catalog(text=reports._LOCAL | {reports._OWNER: text}, linked=False)
    query = _BALANCE_QUERY.replace("Where is the account credit limit applied?", first)
    assert index.shortlist(query, expected_commit=linked._HEAD) == (reports._OWNER,)


@pytest.mark.parametrize(
    "second",
    [
        "Where is the invoice yield balance returned?",
        "Where do we return the invoice yield balance?",
    ],
)
def test_verify_the_actual_result_when_the_name_contains_yield(second: str) -> None:
    query = _BALANCE_QUERY.replace("Where is the invoice balance returned?", second)
    for returned, expected in (("balance", (reports._OWNER,)), ("account.credit", ())):
        text = (
            reports._LOCAL[reports._OWNER]
            .replace("invoice.balance", "invoice.yield_balance")
            .replace("return balance", "return " + returned)
        )
        index = linked._catalog(text=reports._LOCAL | {reports._OWNER: text}, linked=False)
        assert index.shortlist(query, expected_commit=linked._HEAD) == expected


@pytest.mark.parametrize(
    "second",
    [
        "Where do we return the invoice balance?",
        "Where does the method return the invoice balance?",
    ],
)
def test_active_voice_also_needs_the_returned_value(second: str) -> None:
    query = _BALANCE_QUERY.split("Where is the invoice")[0] + second
    for statement, paths in (("return balance", (reports._OWNER,)), ("log(balance)", ())):
        text = reports._LOCAL[reports._OWNER].replace("return balance", statement)
        files = reports._LOCAL | {reports._OWNER: text}
        index = linked._catalog(text=files, linked=False)
        lazy = index.catalog.defer_sources(
            lambda *_, files=files: files, expected_commit=linked._HEAD
        )
        assert lazy
        for source in (index, lazy):
            assert source.shortlist(query, expected_commit=linked._HEAD) == paths


@pytest.mark.parametrize("extra", ["", "\n" * 48 + "def echo(value):\n    return value\n"])
def test_only_a_nearby_return_can_explain_a_requested_result(extra: str) -> None:
    text = reports._LOCAL[reports._OWNER].replace("return account.credit", "log(account.credit)")
    text = text.replace("return balance", "log(balance)") + extra
    index = linked._catalog(text=reports._LOCAL | {reports._OWNER: text}, linked=False)
    assert not index.shortlist(_BALANCE_QUERY, expected_commit=linked._HEAD)


@pytest.mark.parametrize(
    "suite",
    [
        "if ready:\n        pass\n    else:\n        return invoice.balance",
        "try:\n        log(invoice)\n    except KeyError:\n        return invoice.balance",
        "try:\n        log(invoice)\n    finally:\n        return invoice.balance",
        "match invoice:\n        case _:\n            return invoice.balance",
        "with lock:\n        for invoice in invoices:\n            return invoice.balance",
        "value = (\n        yield invoice.balance\n    )",
    ],
)
def test_nested_statements_keep_the_returned_field(suite: str) -> None:
    text = f"def transfer(invoice):\n    {suite}\n"
    line = next(i for i, row in enumerate(text.splitlines()) if "invoice.balance" in row)
    assert file_passage_terms._python_results(_PATH, {_PATH: text}, {}) == {line: (line, None)}


@pytest.mark.parametrize(
    "suite",
    [
        "return invoice",
        "return invoice.balance()",
        "total = invoice.balance()\n    yield total",
        "total = invoice.balance + 1\n    return total",
        "invoice.refresh()\n    return invoice",
    ],
)
def test_results_without_a_field_or_alias_need_no_syntax_tree(suite: str) -> None:
    text = f"def transfer(invoice):\n    {suite}\n"
    trees = {}
    assert not file_passage_terms._python_results(_PATH, {_PATH: text}, trees)
    assert not trees


@pytest.mark.parametrize(
    "assignment",
    [
        "total = invoice.balance",
        "total: int = ((invoice) . balance)  # amount",
        "record(); total = invoice.balance; log(total)",
        "total = invoice.balance \\\r\n    ; log(total)",
    ],
)
@pytest.mark.parametrize("keyword", ["return", "yield"])
def test_a_local_can_be_the_only_reference_to_a_returned_field(
    assignment: str, keyword: str
) -> None:
    text = f"def transfer(invoice):\r\n    {assignment}\r\n    {keyword} total\r\n"
    assert file_passage_terms._python_results(_PATH, {_PATH: text}, {}) == {
        2 + assignment.count("\n"): (1, "invoice.balance")
    }


def test_a_yield_can_start_at_column_zero_inside_parentheses() -> None:
    text = (
        "def settle(invoice, limit, account):\n"
        "    if invoice.overdue and account.credit < limit:\n"
        "        invoice.skip_transfer = True\n"
        "        return None\n"
        "    result = (\n"
        "yield invoice.balance\n"
        "    )\n"
        "    return result\n"
    )
    files = reports._LOCAL | {reports._OWNER: text}
    index = linked._catalog(text=files, linked=False)
    lazy = index.catalog.defer_sources(lambda *_: files, expected_commit=linked._HEAD)
    assert lazy
    for source in (index, lazy):
        assert source.shortlist(_BALANCE_QUERY, expected_commit=linked._HEAD) == (reports._OWNER,)


def test_the_parser_normalizes_the_field_name_in_an_alias() -> None:
    text = "def transfer(invoice):\n    total = invoice.balance\uff3fdue\n    return total\n"
    assert file_passage_terms._python_results(_PATH, {_PATH: text}, {}) == {
        2: (1, "invoice.balance_due")
    }


@pytest.mark.parametrize("declaration", ["balance", "balance: int"])
@pytest.mark.parametrize(
    "other",
    [
        "log.balance = account.credit",
        "log([balance for balance in account.credits])",
        "log(lambda balance: balance)",
        "balance: int",
    ],
)
def test_unrelated_writes_leave_the_returned_local_unambiguous(
    declaration: str, other: str
) -> None:
    text = reports._LOCAL[reports._OWNER].replace("balance =", declaration + " =")
    text = text.replace("return balance", f"{other}\n    return balance")
    files = reports._LOCAL | {reports._OWNER: text}
    index = linked._catalog(text=files, linked=False)
    lazy = index.catalog.defer_sources(lambda *_: files, expected_commit=linked._HEAD)
    assert lazy
    for source in (index, lazy):
        assert source.shortlist(_BALANCE_QUERY, expected_commit=linked._HEAD) == (reports._OWNER,)


@pytest.mark.parametrize(
    "other",
    [
        "log([(balance := x) for x in account.credits])",
        "log(lambda value=(balance := account.credit): value)",
        "balance: int = account.credit",
        "del balance",
    ],
)
def test_a_write_to_the_returned_local_blocks_the_suggestion(other: str) -> None:
    text = reports._LOCAL[reports._OWNER].replace("balance =", "balance: int =")
    text = text.replace("return balance", f"{other}\n    return balance")
    files = reports._LOCAL | {reports._OWNER: text}
    index = linked._catalog(text=files, linked=False)
    assert not index.shortlist(_BALANCE_QUERY, expected_commit=linked._HEAD)


@pytest.mark.parametrize("result", ["return invoice.balance", "yield balance", "return total"])
def test_the_return_can_use_a_member_or_a_local_value(result: str) -> None:
    text = reports._LOCAL[reports._OWNER].replace("return balance", result)
    if result == "return total":
        text = text.replace("balance = invoice.balance", "total = invoice.balance")
    index = linked._catalog(text=reports._LOCAL | {reports._OWNER: text}, linked=False)
    assert index.shortlist(_BALANCE_QUERY, expected_commit=linked._HEAD) == (reports._OWNER,)


@pytest.mark.parametrize(
    "expression, matched",
    [
        ("self.invoice_balance", True),
        ("self.invoice.balance", True),
        ("self.invoice_balance_type", False),
        ("other.invoice_balance", False),
    ],
)
def test_only_a_leading_receiver_can_be_implicit_in_a_return(
    expression: str, matched: bool
) -> None:
    body = reports._LOCAL[reports._OWNER].replace("settle(", "settle(self, ")
    body = body.replace("return balance", f"return {expression}")
    text = "class Ledger:\n" + "".join("    " + line for line in body.splitlines(True))
    index = linked._catalog(text=reports._LOCAL | {reports._OWNER: text}, linked=False)
    expected = (reports._OWNER,) if matched else ()
    assert index.shortlist(_BALANCE_QUERY, expected_commit=linked._HEAD) == expected


_FILES = {
    _PATH: (
        "def calculate_discounts(order):\n"
        "    from .fees import Rule\n"
        "    rate = Rule(order)\n"
        "    if not rate:\n"
        "        return None\n"
        "    result = []\n"
        "    amount = 0\n"
        "    subtotal = 0\n"
        "    # Correct the widget surcharge after a refund.\n"
        "    for item in order.items:\n"
        "        if item.widget:\n"
        "            amount += item.surcharge\n"
        "        if item.coupon:\n"
        "            rate.check_again()\n"
        "    order.discounts = rate.calculate(amount)\n"
        "    return order.discounts\n"
    ),
    _FEE: "class Rule:\n    pass\n",
    _OTHER: "def refund(widget, coupon):\n    return widget.surcharge if coupon.check else 0\n",
}
_QUERY = (
    "Calculating discounts twice leaves the shipment total unchanged. "
    "How is the widget surcharge corrected? Why does a coupon trigger another check?"
)


def _row(path: str, symbol: str) -> dict[str, Any]:
    lines = _FILES[path].splitlines()
    return dict(
        path=path,
        symbol=path[:-3].replace("/", ".") + "::" + symbol,
        kind="function",
        start_line=1,
        end_line=len(lines),
        body="".join(f"{i}\t{v}\n" for i, v in enumerate(lines[:3], 1)),
        via="both",
        next=f"code.read expected_commit={_REV}",
        granularity="preview",
        elided=False,
    )


def _reply(**changes: Any) -> dict[str, Any]:
    return dict(
        as_of={"commit": _REV, "status": "fresh"},
        retrieval_risk="low",
        results=[dict(_row(_PATH, "calculate_discounts"), **changes), _row(_OTHER, "refund")],
    )


@pytest.mark.asyncio
async def test_link_the_live_leader_to_one_checked_body() -> None:
    catalog = _catalog(_FILES)
    local = catalog.with_sources(_FILES, expected_commit=_REV)
    lazy = catalog.defer_sources(lambda *_: _FILES, expected_commit=_REV)
    assert local and lazy
    assert "lib.pricing::calculate_discounts" in local._declaration_sites
    args = (_QUERY, "main", "code-parcel", _reply())
    assert local._check_preview(*args) == (_PATH,)
    assert await lazy._check_preview(*args) == (_PATH,)


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ("rate.log_invoice_charge_warning()", ()),
        ("rate.charge_invoice(); rate.log_warning()", (_PATH,)),
        ("rate.charge_invoice().log_warning()", (_PATH,)),
        ("rate.charge_invoice(); rate.log_invoice_charge_warning()", (_PATH,)),
    ],
)
@pytest.mark.asyncio
async def test_each_question_needs_a_distinct_operation(
    body: str, expected: tuple[str, ...], reverse: bool
) -> None:
    files = _FILES | {_PATH: _FILES[_PATH].replace("rate.check_again()", body)}
    catalog = _catalog(files)
    local = catalog.with_sources(files, expected_commit=_REV)
    lazy = catalog.defer_sources(lambda *_: files, expected_commit=_REV)
    assert local and lazy
    first = "How does a rule charge the invoice?"
    second = "Why does a coupon trigger another warning?"
    questions = (second, first) if reverse else (first, second)
    query = " ".join(
        ("Calculating discounts twice leaves the shipment total unchanged.", *questions)
    )
    args = (query, "main", "code-parcel", _reply())
    assert local._check_preview(*args) == expected
    assert await lazy._check_preview(*args) == expected


@pytest.mark.parametrize("offset", range(8))
def test_a_short_function_can_span_partial_sections(offset: int) -> None:
    lines = [
        "def calculate_discounts(order):",
        "    from .fees import Rule",
        "    rate = Rule(order)",
        "    for item in order.items:",
        "        if item.widget: order.discounts += item.surcharge  # Correct the widget surcharge",
        "        if item.coupon:",
        "            rate.check_again()",
        "    return rate.calculate(order.discounts)",
    ]
    reply = _reply(
        start_line=offset + 1,
        end_line=offset + len(lines),
        body="".join(f"{offset + i}\t{line}\n" for i, line in enumerate(lines[:3], 1)),
    )
    source = "\n" * offset + "\n".join(lines) + "\n"
    for text, expected in (
        (source, (_PATH,)),
        (source.replace("rate.calculate", "rate.apply") + "calculate(order.discounts)\n", ()),
        (source.replace("item.surcharge", "item.fee") + "log(item.surcharge)\n", ()),
    ):
        files = _FILES | {_PATH: text}
        local = _catalog(files).with_sources(files, expected_commit=_REV)
        assert local and local._check_preview(_QUERY, "main", "code-parcel", reply) == expected


@pytest.mark.parametrize(
    "query",
    [
        "Calculating discounts twice leaves the shipment total unchanged. "
        "How does a rule update the widget surcharge? Why does a member get a receipt?",
        "Calculating discounts twice leaves the widget surcharge unchanged. "
        "How does a rule update the widget metadata? Why does a member get a receipt?",
    ],
)
@pytest.mark.parametrize(
    "statement",
    [
        "widget.surcharge = amount",
        "widget.surcharge: int = amount",
        "widget.surcharge += amount",
        "setattr(widget, 'surcharge', amount)",
    ],
)
def test_a_write_and_a_call_can_explain_separate_operations(statement: str, query: str) -> None:
    source = (
        _FILES[_PATH]
        .replace("for item in", "for widget in")
        .replace("if item.widget:", "if widget.active:")
        .replace("amount += item.surcharge", statement)
        .replace("item.coupon", "widget.member")
        .replace("rate.check_again()", "rate.get_receipt(widget.member)")
    )
    for text, expected in (
        (source, (_PATH,)),
        (source.replace(statement, "log(widget.surcharge)"), ()),
        (source.replace(statement, "widget.surcharge: int"), ()),
        (source.replace(statement, "log_setattr(widget, 'surcharge', amount)"), ()),
        (source.replace(statement, "log.setattr(widget, 'surcharge', amount)"), ()),
        (
            source.replace(
                statement, "[setattr(widget, 'surcharge', amount) for setattr in [print]]"
            ),
            (),
        ),
        (
            source.replace(statement, "setattr(widget, 'surcharge', amount)").replace(
                "subtotal = 0", "setattr = report"
            ),
            (),
        ),
        (source.replace("get_receipt", "get_quote"), ()),
        (
            source.replace("get_receipt", "get_quote").replace("subtotal = 0", "receipt = None"),
            (),
        ),
        (
            source.replace("get_receipt", "get_quote").replace(
                "subtotal = 0", "rate.send_receipt(order)"
            ),
            (),
        ),
        (source.replace(statement, "setattr(widget, 'color', amount)"), ()),
        (source.replace(statement, "setattr(other, 'surcharge', widget.surcharge)"), ()),
        (source.replace(statement, "widget.color = widget.surcharge"), ()),
        (
            source.replace(statement, "setattr(widget, 'color', widget.surcharge)").replace(
                "# Correct the widget surcharge after a refund.", ""
            ),
            (),
        ),
    ):
        files = _FILES | {_PATH: text}
        local = _catalog(files).with_sources(files, expected_commit=_REV)
        assert local and local._check_preview(query, "main", "code-parcel", _reply()) == expected
    other = query.replace("a rule", "a payment processor")
    for text in (source, source.replace("subtotal = 0", "# Ask a payment processor")):
        files = _FILES | {_PATH: text}
        local = _catalog(files).with_sources(files, expected_commit=_REV)
        assert local and not local._check_preview(other, "main", "code-parcel", _reply())


@pytest.mark.parametrize(
    ("binding", "accepted"),
    [
        ("apply = object.__setattr__", True),
        ("apply = proxy.__setattr__", False),
        ("apply = object.__setattr__\napply = log", False),
        ("object = proxy\napply = object.__setattr__", False),
        ("apply = object.__getattribute__", False),
    ],
)
def test_verify_an_imported_setter_at_its_definition(binding: str, accepted: bool) -> None:
    source = (
        _FILES[_PATH]
        .replace("for item in", "for widget in")
        .replace("if item.widget:", "if widget.active:")
        .replace("amount += item.surcharge", "apply(widget, 'surcharge', amount)")
        .replace("item.coupon", "widget.member")
        .replace("rate.check_again()", "rate.get_receipt(widget.member)")
    )
    query = (
        "Calculating discounts twice leaves the shipment total unchanged. "
        "How does a rule update the widget surcharge? Why does a member get a receipt?"
    )
    for other, expected in (
        ("", (_PATH,) if accepted else ()),
        ("apply = report\n", ()),
        ("from .elsewhere import apply\n", ()),
    ):
        files = _FILES | {
            _PATH: source + "\nfrom .fees import apply\n" + other,
            _FEE: _FILES[_FEE] + binding + "\n",
        }
        local = _catalog(files).with_sources(files, expected_commit=_REV)
        assert local and local._check_preview(query, "main", "code-parcel", _reply()) == expected
        if expected:
            files[_PATH] = files[_PATH].replace(
                "apply(widget, 'surcharge', amount)",
                "[apply(widget, 'surcharge', amount) for apply in [print]]",
            )
            local = _catalog(files).with_sources(files, expected_commit=_REV)
            assert local and not local._check_preview(query, "main", "code-parcel", _reply())


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "count, size",
    [(62, 1), (6, 175 * 1024)],
    ids=["file count", "total bytes"],
)
async def test_a_catalog_outside_the_declaration_budget_needs_no_read(
    count: int,
    size: int,
) -> None:
    extra = {f"lib/entry{i}.py": "#" + "a" * size + "\n" for i in range(count)}
    catalog = _catalog(_FILES | extra)
    lazy = catalog.defer_sources(
        lambda *_: pytest.fail("unusable declaration sites"), expected_commit=_REV
    )
    assert lazy
    assert not await lazy._check_preview(_QUERY, "main", "code-parcel", _reply())


@pytest.mark.parametrize(
    "change",
    [
        dict(symbol="lib.pricing::calculate_rebates"),
        dict(via="lexical"),
        dict(end_line=15),
        dict(start_line=2),
        dict(kind="method"),
        dict(body="1\tdef calculate_discounts(shipment):\n"),
        dict(body="1\tdef calculate_discounts(order):\n2\t    from .other import Rule\n"),
        dict(body="1\tdef calculate_discounts(order):"),
        dict(body="2\t    from .fees import Rule\n"),
    ],
)
def test_a_different_declaration_cannot_support_a_direct_result(change: dict[str, Any]) -> None:
    local = _catalog(_FILES).with_sources(_FILES, expected_commit=_REV)
    assert local
    assert not local._check_preview(_QUERY, "main", "code-parcel", _reply(**change))


@pytest.mark.parametrize(
    "before, after",
    [
        ("item.widget", "item.description"),
        ("item.surcharge", "item.fee"),
        ("rate.calculate", "rate.apply"),
        ("order.discounts", "order.total"),
        ("item.coupon", "item.voucher"),
        ("rate.check_again()", "rate.inspect()"),
        ("rate.check_again()", "print('rate.check_again()')"),
        ("rate.check_again()", "pass  # rate.check_again()"),
        ("if item.coupon:", "if item.get('coupon'):"),
        ("if item.coupon:", "if item.description:  # coupon"),
        ("if item.coupon:", "if not item.coupon:"),
        (
            "if item.coupon:\n            rate.check_again()",
            "coupon = item.coupon\n        rate.check_again()",
        ),
        ("rate.check_again()", "print(item.coupon)  # check"),
        ("if item.widget:", "if item.surcharge:"),
        ("rate.check_again()", "lambda: rate.check_again()"),
        ("rate.check_again()", "def nested(): rate.check_again()"),
        ("rate.check_again()", "class Inner: rate.check_again()"),
    ],
)
def test_stale_or_missing_evidence_declines(before: str, after: str) -> None:
    files = _FILES | {_PATH: _FILES[_PATH].replace(before, after)}
    local = _catalog(files).with_sources(files, expected_commit=_REV)
    assert local
    assert not local._check_preview(_QUERY, "main", "code-parcel", _reply())


@pytest.mark.parametrize("verb", ["delete", "update", "correct"])
@pytest.mark.parametrize(
    "statement", ["print(item.surcharge)", "amount = item.surcharge", "amount += other.surcharge"]
)
def test_a_comment_and_two_reads_cannot_establish_an_action(verb: str, statement: str) -> None:
    text = (
        _FILES[_PATH]
        .replace("# Correct", "# " + verb.title())
        .replace("amount += item.surcharge", statement)
    )
    files = _FILES | {_PATH: text}
    local = _catalog(files).with_sources(files, expected_commit=_REV)
    query = _QUERY.replace("corrected?", verb.removesuffix("e") + "ed?")
    assert local and not local._check_preview(query, "main", "code-parcel", _reply())


@pytest.mark.parametrize(
    "query",
    [
        _QUERY.replace("shipment total", "old_total"),
        _QUERY.replace("Why does a coupon", "Why does Carrier"),
        _QUERY.replace("How is", "How is only"),
        _QUERY.replace("corrected?", "deleted?"),
        _QUERY.replace("corrected?", "rounded down?"),
        _QUERY.replace("trigger another check", "cancel another check"),
        _QUERY.replace("trigger another check", "trigger a fraud check"),
        _QUERY.replace("trigger another check", "check the badge"),
        _QUERY.replace("corrected?", "corrected, ignoring pricing?"),
        _QUERY.replace(
            "How is the widget surcharge corrected?",
            "How is it held if a widget surcharge is corrected?",
        ),
    ],
)
def test_competing_terms_and_conditions_leave_the_choice_open(query: str) -> None:
    local = _catalog(_FILES).with_sources(_FILES, expected_commit=_REV)
    assert local and not local._check_preview(query, "main", "code-parcel", _reply())


@pytest.mark.parametrize(
    "key,value",
    [
        ("as_of", dict(commit="b" * 40, status="fresh")),
        ("retrieval_risk", "high"),
        ("partial_reason", "deadline"),
        ("degraded", ["preview unavailable"]),
    ],
)
def test_unverified_response_cannot_confirm_a_leader(key: str, value: Any) -> None:
    local = _catalog(_FILES).with_sources(_FILES, expected_commit=_REV)
    assert local and not local._check_preview(
        _QUERY, "main", "code-parcel", _reply() | {key: value}
    )


@pytest.mark.parametrize("name", ["calculate_discounts", "shipment_total"])
def test_a_second_declaration_also_matches_the_report(name: str) -> None:
    files = _FILES | {"lib/other.py": f"def {name}(batch):\n    return batch\n"}
    local = _catalog(files).with_sources(files, expected_commit=_REV)
    assert local and not local._check_preview(_QUERY, "main", "code-parcel", _reply())


@pytest.mark.parametrize("flag", ["ambiguous", "abstain_code", "has_more", "next_cursor"])
def test_an_incomplete_preview_cannot_supply_a_leader(flag: str) -> None:
    local = _catalog(_FILES).with_sources(_FILES, expected_commit=_REV)
    assert local and not local._check_preview(
        _QUERY, "main", "code-parcel", _reply() | {flag: True}
    )
