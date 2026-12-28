"""Two explicitly named classes can explain separate parts of a bug report."""

from __future__ import annotations

from unittest.mock import Mock

import pytest

from tests.unit.test_sdk_file_scoped_pairs import _COMMIT, _PAIR, _catalog, _listing

_FIRST = """class Invoice:
    def emit(self):
        return self.parcel.label + self.receipt
"""
_SECOND = """class Parcel:
    def show(self):
        return self.formatted
"""
_REPORT = "The receipt looks wrong. "
_A = "Where does Invoice add the receipt to the parcel label"
_B = "where does Parcel display the formatted address"
_QUERY = _REPORT + _A + " and " + _B + "?"


def _files(left: str = _FIRST, right: str = _SECOND) -> dict[str, str]:
    return dict(zip(_PAIR, (left, right), strict=True))


@pytest.mark.parametrize("defer", [True, False])
@pytest.mark.parametrize("reverse", [True, False])
def test_two_methods_can_supply_evidence_without_a_condition(defer: bool, reverse: bool) -> None:
    files = _files()
    catalog = _catalog(_listing(files))
    query = (
        _REPORT + _B.replace("where", "Where") + " and " + _A.replace("Where", "where") + "?"
        if reverse
        else _QUERY
    )
    order = _PAIR[::-1] if reverse else _PAIR
    assert catalog.source_paths_for(query, expected_commit=_COMMIT) == _PAIR
    read = Mock(return_value=files)
    local = (
        catalog.defer_sources(read, expected_commit=_COMMIT)
        if defer
        else catalog.with_sources(files, expected_commit=_COMMIT)
    )
    assert local and not local.shortlist(query, expected_commit="d" * 40)
    read.assert_not_called()
    assert local.shortlist(query, expected_commit=_COMMIT) == order
    if defer:
        read.assert_called_once_with(_COMMIT, catalog.source_paths)


@pytest.mark.parametrize(
    "body",
    [
        "return self.receipt",
        "return self.parcel.label",
        "return 'parcel receipt'",
        "return self.parcel.label  # receipt",
        "def child():\n            return self.receipt\n        return self.parcel",
        "class Child:\n            total = self.receipt\n        return self.parcel",
        "return self.receipt, lambda: self.parcel",
        "return self.parcel\n    def another(self):\n        return self.receipt",
        "pass",
    ],
)
def test_the_shared_name_and_reported_detail_must_meet_in_one_body(body: str) -> None:
    files = _files(left=_FIRST.replace("return self.parcel.label + self.receipt", body))
    catalog = _catalog(_listing(files))
    local = catalog.with_sources(files, expected_commit=_COMMIT)
    assert local
    assert not local.shortlist(_QUERY, expected_commit=_COMMIT)


@pytest.mark.parametrize(
    "body",
    [
        "return 'formatted'",
        "return self.parcel",
        "return self.receipt",
        "return self.other  # formatted",
        "raise NotImplementedError",
        "return lambda: self.formatted",
    ],
)
def test_the_other_body_needs_its_own_action_detail(body: str) -> None:
    files = _files(right=_SECOND.replace("return self.formatted", body))
    catalog = _catalog(_listing(files))
    local = catalog.with_sources(files, expected_commit=_COMMIT)
    assert local
    assert not local.shortlist(_QUERY, expected_commit=_COMMIT)


@pytest.mark.parametrize(
    "query",
    [
        _QUERY.replace("Parcel display", "Invoice display"),
        _QUERY.replace("Parcel display", "Mailbox display"),
        _QUERY.replace("looks wrong", "looks wrong under billing"),
        _QUERY.replace("receipt looks", "total looks"),
        _QUERY.replace("add the receipt", "never add the receipt"),
        _QUERY.replace("address?", "address and return the order?"),
        _QUERY.replace("address?", "address in docs?"),
        _QUERY.replace("address?", "address for another class?"),
        _QUERY.replace("receipt to the parcel", "balance to the parcel"),
        _QUERY.replace("parcel label", "shipping label"),
        _QUERY.replace("the receipt", "the formatted receipt"),
        _QUERY.replace("receipt looks", "receipt of PlainText looks"),
        _QUERY.replace("The receipt looks wrong.", "Display the receipt."),
        _QUERY.replace("the receipt to the parcel label", "the formatted address").replace(
            "display the formatted address", "display the receipt to the parcel label"
        ),
    ],
)
def test_a_missing_or_additional_request_cannot_supply_a_location(query: str) -> None:
    files = _files()
    catalog = _catalog(_listing(files))
    local = catalog.with_sources(files, expected_commit=_COMMIT)
    assert local
    assert not local.shortlist(query, expected_commit=_COMMIT)


@pytest.mark.parametrize("where", [0, 1])
@pytest.mark.parametrize("defect", ["missing", "short", "moved", "owner", "duplicate"])
def test_class_and_method_declarations_must_match_the_checkout(where: int, defect: str) -> None:
    files = _files()
    rows = _listing(files)
    declarations = rows[where]["declarations"]
    if defect == "missing":
        del declarations[1]
    elif defect == "short":
        declarations[1]["end_line"] -= 1
    elif defect == "moved":
        declarations[0]["end_line"] += 1
    elif defect == "owner":
        declarations[1]["qualified_name"] = declarations[1]["qualified_name"].replace(
            "::", "::Foreign::", 1
        )
    else:
        files["src/rival.py"] = files[_PAIR[where]]
        rows = _listing(files)
    catalog = _catalog(rows)
    local = catalog.with_sources(files, expected_commit=_COMMIT)
    assert local
    assert not local.shortlist(_QUERY, expected_commit=_COMMIT)


def test_a_class_can_share_its_name_with_an_enclosing_directory() -> None:
    first = _FIRST.replace("receipt", "list")
    left, right = "invoice/main.py", "invoice/parcel/service.py"
    files = {left: first, right: _SECOND}
    catalog = _catalog(_listing(files))
    query = _QUERY.replace(
        "The receipt looks wrong.", "A list looks wrong in verbose mode."
    ).replace("the receipt", "the list")
    local = catalog.with_sources(files, expected_commit=_COMMIT)
    assert local and local.shortlist(query, expected_commit=_COMMIT) == (left, right)
    assert not local.shortlist(query.replace("verbose mode", "billing"), expected_commit=_COMMIT)


def test_an_unrelated_directory_must_not_be_ignored() -> None:
    files = _files()
    files["billing/price.py"] = "class Price:\n    pass\n"
    catalog = _catalog(_listing(files))
    local = catalog.with_sources(files, expected_commit=_COMMIT)
    assert local and not local.shortlist(
        _QUERY.replace("The receipt", "The billing receipt"), expected_commit=_COMMIT
    )


@pytest.mark.parametrize(
    "query",
    [
        _QUERY.replace("where does Parcel display", "which branch in Parcel displays"),
        _QUERY.replace("Where does Invoice add", "Which branch in Invoice adds"),
        _QUERY.replace("address?", "address while you find the invoice loader?"),
        _QUERY.replace("address?", "address then fetch the bill?"),
        _QUERY.replace(
            "display the formatted address", "display the price if the address is formatted"
        ),
        _QUERY.replace("display the formatted address", "display the bill when it is formatted"),
        _QUERY.replace(
            "display the formatted address", "display the bill after checking the formatted address"
        ),
        _QUERY.replace(
            "display the formatted address", "display the bill before you format the address"
        ),
        _QUERY.replace(
            "display the formatted address", "display the bill while reading the formatted address"
        ),
    ],
)
def test_a_branch_or_an_extra_request_is_outside_the_direct_lookup(query: str) -> None:
    files = _files()
    catalog = _catalog(_listing(files))
    local = catalog.with_sources(files, expected_commit=_COMMIT)
    read = Mock(return_value=files)
    deferred = catalog.defer_sources(read, expected_commit=_COMMIT)
    assert local and deferred
    assert not local.shortlist(query, expected_commit=_COMMIT)
    assert not deferred.shortlist(query, expected_commit=_COMMIT)
    read.assert_not_called()


@pytest.mark.parametrize(
    "tail",
    [
        "display the bill after the address is formatted",
        "display the bill after successfully checking the formatted address",
        "display the bill by checking the formatted address",
        "display the bill that the sender formatted",
        "display the bill in the absence of a formatted address",
        "display the bill regardless of a formatted address",
        "always format the bill",
        "format the bill",
        "display the self portrait",
    ],
)
def test_only_a_direct_object_can_support_the_other_role(tail: str) -> None:
    query = _QUERY.replace("display the formatted address", tail)
    files = _files()
    catalog = _catalog(_listing(files))
    read = Mock(return_value=files)
    local = catalog.with_sources(files, expected_commit=_COMMIT)
    deferred = catalog.defer_sources(read, expected_commit=_COMMIT)
    assert local and deferred
    assert not local.shortlist(query, expected_commit=_COMMIT)
    assert not deferred.shortlist(query, expected_commit=_COMMIT)


@pytest.mark.parametrize(
    ("action", "operand"),
    [
        ("display the bill twice", "twice"),
        ("display the bill on payment failure", "failure"),
        ("display the bill by tomorrow", "tomorrow"),
        ("display the bill after the failure", "failure"),
        ("display the bill today", "today"),
        ("display the bill after payment fails", "payment"),
        ("display the bill before the address expires", "address"),
        ("display the bill before formatting", "formatting"),
        ("display the bill after the price changes", "price"),
    ],
)
def test_a_condition_or_adverb_cannot_supply_the_object(action: str, operand: str) -> None:
    files = _files(right=_SECOND.replace("self.formatted", "self." + operand))
    query = _QUERY.replace("display the formatted address", action)
    catalog = _catalog(_listing(files))
    local = catalog.with_sources(files, expected_commit=_COMMIT)
    read = Mock(return_value=files)
    deferred = catalog.defer_sources(read, expected_commit=_COMMIT)
    assert local and deferred
    assert not local.shortlist(query, expected_commit=_COMMIT)
    assert not deferred.shortlist(query, expected_commit=_COMMIT)
    read.assert_not_called()


def test_a_class_receiver_cannot_supply_the_object() -> None:
    files = _files(right=_SECOND.replace("self", "cls"))
    local = _catalog(_listing(files)).with_sources(files, expected_commit=_COMMIT)
    assert local
    assert local.shortlist(_QUERY, expected_commit=_COMMIT) == _PAIR
    query = _QUERY.replace("the formatted address", "the cls address")
    assert not local.shortlist(query, expected_commit=_COMMIT)


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ("return self.verbose", ()),
        ("if self.ready:\n            return self.verbose", ()),
        ("if self.verbose:\n            return self.label", _PAIR),
    ],
)
def test_a_decision_input_must_reach_a_condition(body: str, expected: tuple[str, ...]) -> None:
    files = _files(right=_SECOND.replace("return self.formatted", body))
    query = _QUERY.replace("the formatted address", "the bill based on verbose mode")
    catalog = _catalog(_listing(files))
    local = catalog.with_sources(files, expected_commit=_COMMIT)
    assert local and local.shortlist(query, expected_commit=_COMMIT) == expected


@pytest.mark.parametrize("complete", [True, False])
def test_both_bounds_must_appear_in_the_method(complete: bool) -> None:
    files = _files(left=_FIRST if complete else _FIRST.replace("self.parcel.label", "self.parcel"))
    query = _QUERY.replace(
        "add the receipt to the parcel label", "add the parcel after the receipt before the label"
    )
    local = _catalog(_listing(files)).with_sources(files, expected_commit=_COMMIT)
    assert local
    assert local.shortlist(query, expected_commit=_COMMIT) == (_PAIR if complete else ())


def test_a_returned_value_can_be_an_operand_but_its_source_cannot() -> None:
    query = _QUERY.replace("receipt to the", "receipt returned by a clerk to the")
    files = _files()
    local = _catalog(_listing(files)).with_sources(files, expected_commit=_COMMIT)
    assert local and local.shortlist(query, expected_commit=_COMMIT) == _PAIR
    files = _files(left=_FIRST.replace("self.receipt", "self.clerk"))
    local = _catalog(_listing(files)).with_sources(files, expected_commit=_COMMIT)
    assert local and not local.shortlist(
        query.replace("The receipt", "The clerk"), expected_commit=_COMMIT
    )
