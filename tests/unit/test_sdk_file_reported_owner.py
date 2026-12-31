"""A second class in a problem statement need not supply a second answer."""

from __future__ import annotations

from unittest.mock import Mock

import pytest

from tests.unit.test_sdk_file_scoped_pairs import _COMMIT, _PAIR, _catalog, _listing

_CONTEXT = """class OrderPage:
    def submit(self, basket):
        return basket.submit()
"""
_OWNER = """class TaxService:
    def full_amount(self, bill):
        if bill.coupons:
            return self.amount - bill.discount
        return self.amount
"""
_CACHE = """class TaxService:
    def load_balance(self):
        if self.balance is not None:
            return self.balance
        return self.read_balance()
"""
_CHECK = """class TaxService:
    def check(self, payload):
        return isinstance(payload, dict) and len(payload) == 1 and next(iter(payload)) in self.names
    def export(self, payload):
        key = next(iter(payload))
        return {key:self.name(payload[key])}
"""
_REPORT = "OrderPage wraps my TaxService during billing and the charge changes. "
_ASK = "How does TaxService compute the full amount when I supply a discount coupon?"
_QUERY = _REPORT + _ASK
_SAVED = "Our OrderPage test reuses one TaxService and the balance stays fixed. What does TaxService return when the page requests the balance again?"
_CONTAINER = "I noticed a change in the serialized contents of an OrderPage. How does TaxService preserve a one-item dictionary whose only key matches a registered name?"


def _files(owner: str = _OWNER) -> dict[str, str]:
    return {_PAIR[0]: _CONTEXT, _PAIR[1]: owner}


@pytest.mark.parametrize(
    ("query", "owner"),
    [
        (_QUERY, _OWNER),
        (_QUERY.replace("a discount coupon", "discount tags"), _OWNER.replace("coupons", "tags")),
        (_SAVED, _CACHE),
        (_CONTAINER, _CHECK),
        (
            _CONTAINER.replace("registered name", "registered tag"),
            _CHECK.replace("self.name", "self.tag"),
        ),
        (_QUERY.replace("OrderPage wraps my TaxService", "TaxService wraps my OrderPage"), _OWNER),
    ],
)
def test_one_requested_class_in_a_two_class_report(query: str, owner: str) -> None:
    data = _files(owner)
    c = _catalog(_listing(data))
    read = Mock(return_value=data)
    assert not c.shortlist(query, expected_commit=_COMMIT)
    assert c.source_paths_for(query, expected_commit=_COMMIT) == _PAIR
    for local in (
        c.defer_sources(read, expected_commit=_COMMIT),
        c.with_sources(data, expected_commit=_COMMIT),
    ):
        assert local
        assert not local.shortlist(query, expected_commit="d" * 40)
        assert local.shortlist(query, expected_commit=_COMMIT) == (_PAIR[1],)
    read.assert_called_once()


@pytest.mark.parametrize(
    ("query", "owner"),
    [
        (_QUERY, _OWNER.replace("amount", "price")),
        (_QUERY, _OWNER.replace("coupons", "vouchers")),
        (_QUERY, _OWNER.replace("discount", "offer")),
        (
            _QUERY,
            _OWNER.replace("bill.coupons", "bill.valid").replace(
                "bill.discount", "bill.coupons.discount"
            ),
        ),
        (_SAVED, _CACHE.replace("if self.balance", "if self.loaded")),
        (_SAVED, _CACHE.replace("load_balance", "read")),
        (
            _CONTAINER,
            _CHECK.replace("self.names", "self.aliases").replace("self.name", "self.alias"),
        ),
        (_CONTAINER, _CHECK.replace("dict", "tuple")),
        (_CONTAINER, _CHECK.replace("== 1", "== 2")),
        (_CONTAINER, _CHECK.replace("len(payload)", "len(self.names)")),
        (_SAVED, _CACHE.replace("return self.balance", "return self.prior")),
        (_SAVED, _CACHE.replace("is not None", "is None")),
    ],
)
def test_the_requested_operation_needs_evidence_inside_the_class(query: str, owner: str) -> None:
    data = _files(owner)
    local = _catalog(_listing(data)).with_sources(data, expected_commit=_COMMIT)
    assert local and not local.shortlist(query, expected_commit=_COMMIT)


@pytest.mark.parametrize("where", [0, 1])
def test_an_unverified_class_or_method_cannot_confirm_the_answer(where: int) -> None:
    data = _files()
    rows = _listing(data)
    rows[1]["declarations"][where]["end_line"] -= 1
    c = _catalog(rows)
    local = c.with_sources(data, expected_commit=_COMMIT)
    assert local and local.shortlist(_QUERY, expected_commit=_COMMIT) != (_PAIR[1],)


@pytest.mark.parametrize(
    "query",
    [
        "Locate OrderPage. " + _ASK,
        "The OrderPage source must also be included. " + _ASK,
        "The OrderPage class under billing is wrong. " + _ASK,
        "Our OrderPage lists changes in a different branch. " + _ASK,
        _REPORT + "How does TaxService compute the full amount in the tests?",
        _QUERY.replace("when", "and where does OrderPage calculate the fee when"),
        _QUERY.replace("coupon?", "coupon and save the invoice?"),
        _QUERY.replace("coupon?", "coupon in another directory?"),
        _QUERY.replace("compute", "never compute"),
        _QUERY.replace("compute", "compute the total or compute"),
        _QUERY.replace("How does", "Which helpers call"),
    ],
)
def test_other_request_forms_cannot_be_reduced_to_one_named_subject(query: str) -> None:
    data = _files()
    c = _catalog(_listing(data))
    local = c.with_sources(data, expected_commit=_COMMIT)
    assert local
    assert local.shortlist(query, expected_commit=_COMMIT) != (_PAIR[1],)


def test_two_requested_owners_keep_both_paths() -> None:
    query = "How does OrderPage submit a basket and where does TaxService compute the full amount?"
    c = _catalog(_listing(_files()))
    assert c.shortlist(query, expected_commit=_COMMIT) == _PAIR


@pytest.mark.parametrize(
    "lead",
    [
        "OrderPage is requested too.",
        "OrderPage is my first target.",
        "OrderPage is mandatory.",
        "The OrderPage status fields.",
        "The OrderPage entries and the TaxService methods.",
        "OrderPage uses TaxService as of the release branch.",
        "OrderPage uses TaxService as of HEAD.",
    ],
)
def test_an_extra_request_or_revision_cannot_be_reduced_to_the_second_class(lead: str) -> None:
    data = _files()
    catalog = _catalog(_listing(data))
    local = catalog.with_sources(data, expected_commit=_COMMIT)
    assert local
    query = lead + " " + _ASK
    for reader in (catalog, local):
        assert reader.shortlist(query, expected_commit=_COMMIT) == _PAIR


@pytest.mark.parametrize(
    ("question", "body"),
    [
        (
            _QUERY,
            _OWNER.replace("full_amount", "log_amount")
            .replace("return self.amount - bill.discount", "self.logger.info(bill.discount)")
            .replace("return self.amount", "return None"),
        ),
        (
            _QUERY,
            _OWNER.replace(
                "return self.amount - bill.discount", "self.logger.info(bill.discount)"
            ).replace("return self.amount", "return None"),
        ),
        (_QUERY, _OWNER.replace("full_amount", "other_amount")),
        (_SAVED, _CACHE.replace("balance", "page")),
        (
            _CONTAINER,
            _CHECK.replace("next(iter(payload)) in self.names", "self.key_name is not None").split(
                "    def export"
            )[0],
        ),
        (
            _CONTAINER,
            _CHECK.replace(
                "next(iter(payload)) in self.names", "next(iter(self.items)) in self.names"
            ),
        ),
        (
            _CONTAINER,
            _CHECK.replace(
                "next(iter(payload)) in self.names", "next(iter(payload)) not in self.names"
            ),
        ),
        (_CONTAINER, _CHECK.replace("and len", "or len")),
        (_CONTAINER, _CHECK.replace("self.names", "self.aliases")),
    ],
)
def test_unrelated_values_and_actions_do_not_establish_the_requested_operation(
    question: str, body: str
) -> None:
    data = _files(body)
    local = _catalog(_listing(data)).with_sources(data, expected_commit=_COMMIT)
    assert local and not local.shortlist(question, expected_commit=_COMMIT)


@pytest.mark.parametrize(
    "question",
    [
        "OrderPage uses TaxService and the OrderPage code is necessary. " + _ASK,
        "OrderPage calls TaxService and I require OrderPage. " + _ASK,
        _SAVED.replace("the page requests", "the page at HEAD requests"),
        _QUERY.replace("a discount", "no discount"),
    ],
)
def test_do_not_narrow_a_second_request_revision_or_negation(question: str) -> None:
    data = _files(_CACHE if "HEAD" in question else _OWNER)
    cat = _catalog(_listing(data))
    local = cat.with_sources(data, expected_commit=_COMMIT)
    assert local
    for source in (cat, local):
        assert source.shortlist(question, expected_commit=_COMMIT) != (_PAIR[1],)


@pytest.mark.parametrize(
    ("question", "owner"),
    [
        (_QUERY, _OWNER.replace("if bill.coupons:", "if bill.coupons is None:")),
        (
            _QUERY,
            _OWNER.replace(
                "if bill.coupons:",
                "if bill.vip:\n            return self.amount - bill.fee\n        if bill.coupons:",
            ).replace("self.amount - bill.discount", "bill.discount"),
        ),
        (
            _CONTAINER,
            _CHECK.split("    def export")[0]
            + "    def recognizes(self, key): return key in self.names",
        ),
        (_CONTAINER, _CHECK.replace("payload[key]", "self.values[key]")),
        (_CONTAINER, _CHECK.replace("return {key:", "return {'fixed':")),
    ],
)
def test_the_checked_value_must_reach_the_requested_result(question: str, owner: str) -> None:
    data = _files(owner)
    local = _catalog(_listing(data)).with_sources(data, expected_commit=_COMMIT)
    assert local and not local.shortlist(question, expected_commit=_COMMIT)


@pytest.mark.parametrize(
    "lead",
    [
        "OrderPage uses TaxService and my request includes the OrderPage class.",
        "OrderPage calls TaxService and the answer includes OrderPage.",
        "OrderPage invokes TaxService and the OrderPage details matter too.",
    ],
)
def test_an_additional_target_in_a_later_clause_keeps_the_pair(lead: str) -> None:
    data = _files()
    c = _catalog(_listing(data))
    local = c.with_sources(data, expected_commit=_COMMIT)
    assert local
    for source in c, local:
        assert source.shortlist(lead + " " + _ASK, expected_commit=_COMMIT) == _PAIR


@pytest.mark.parametrize("key", ['"active"  # coupons', '"active", bill.coupons', '"active"'])
def test_comments_and_defaults_do_not_establish_the_checked_key(key: str) -> None:
    owner = _OWNER.replace(
        "if bill.coupons:", f"if self.config.get(\n            {key}\n        ):"
    ).replace("bill.discount", "bill.coupons.discount")
    data = _files(owner)
    local = _catalog(_listing(data)).with_sources(data, expected_commit=_COMMIT)
    assert local and not local.shortlist(_QUERY, expected_commit=_COMMIT)


@pytest.mark.parametrize(
    "lead",
    [
        "OrderPage wraps TaxService but my question covers OrderPage as well.",
        "OrderPage wraps TaxService - examine each class.",
        "OrderPage wraps TaxService- discuss the wrapper as well.",
        "OrderPage wraps TaxService -- examine each class.",
        "OrderPage wraps TaxService please examine each class.",
        "OrderPage uses TaxService -cover the wrapper as well.",
        "OrderPage wraps TaxService and my question covers the two classes.",
        "OrderPage wraps TaxService but my question covers the wrapper as well.",
        "OrderPage wraps TaxService, the question covers the pair.",
        "OrderPage wraps TaxService and the wrapper matters too.",
        "OrderPage wraps TaxService, my question covers OrderPage as well.",
        "OrderPage wraps the TaxService beneath legacy.",
        "OrderPage wraps the TaxService below legacy.",
        "OrderPage wraps the TaxService underneath legacy.",
    ],
)
def test_another_target_or_location_in_the_lead_keeps_the_pair(lead: str) -> None:
    data = _files()
    c = _catalog(_listing(data))
    local = c.with_sources(data, expected_commit=_COMMIT)
    assert local
    for source in c, local:
        assert source.shortlist(lead + " " + _ASK, expected_commit=_COMMIT) == _PAIR


@pytest.mark.parametrize(
    ("expression", "expected"),
    [("1 + 1", False), ("1 + 1  # discount", False), ("self.amount - bill.discount", True)],
)
def test_the_guard_and_its_value_supply_the_inputs(expression: str, expected: bool) -> None:
    body = _OWNER.replace("bill.coupons", "bill.get('coupons')").replace(
        "self.amount - bill.discount", expression + "\n        self.audit = bill.discount"
    )
    data = _files(body)
    local = _catalog(_listing(data)).with_sources(data, expected_commit=_COMMIT)
    assert local
    assert local.shortlist(_QUERY, expected_commit=_COMMIT) == ((_PAIR[1],) if expected else ())
    data = _files(body.replace("bill.get('coupons')", "bill.coupons"))
    local = _catalog(_listing(data)).with_sources(data, expected_commit=_COMMIT)
    assert local and local.shortlist(_QUERY, expected_commit=_COMMIT) == (
        (_PAIR[1],) if expected else ()
    )


@pytest.mark.parametrize(
    ("assignment", "expected"),
    [
        ("value = bill.discount", True),
        ("value = bill.fee  # discount", False),
        ("discount = bill.fee", False),
        ("value = bill.fee\n        audit = bill.discount", False),
    ],
)
def test_the_guarded_call_must_use_the_computed_input(assignment: str, expected: bool) -> None:
    result = (
        "class TaxService:\n"
        "    def full_amount(self, bill):\n"
        "        if not bill.coupons:\n"
        "            return self.amount\n"
        f"        {assignment}\n"
        "        return invoice(self.amount, value)\n"
    )
    data = _files(result)
    local = _catalog(_listing(data)).with_sources(data, expected_commit=_COMMIT)
    assert local
    assert local.shortlist(_QUERY.replace("compute", "build"), expected_commit=_COMMIT) == (
        (_PAIR[1],) if expected else ()
    )
