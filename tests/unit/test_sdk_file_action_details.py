"""Confirm two explicit class actions in separate Python files."""

from __future__ import annotations

from unittest.mock import Mock

import pytest

from tests.unit.test_sdk_file_scoped_pairs import _COMMIT, _PAIR, _catalog, _listing

_FIRST = """class Invoice:
    def inspect(self, line, price, charge_log):
        if price > line.maximum:
            charge_log.record(line, price)
"""
_SECOND = """class ChargeLog:
    def record(self, line, price):
        self.entries[line.index] = price
"""
_SOURCES = dict(zip(_PAIR, (_FIRST, _SECOND), strict=True))
_ASK = (
    "A price on one line shows up under that line number. "
    "Which code in Invoice flags the maximum price, and where does ChargeLog "
    "store the price under the index?"
)
_ITEMS = {
    _PAIR[0]: """class CategoryLoader:
    def expand(self, categories):
        for group in categories:
            for item in group.members:
                yield Product(item)
""",
    _PAIR[1]: """class Product:
    def prepare(self, units):
        return normalize(units)
""",
}
_BOTH = (
    "Two categories give me duplicate members with different units. "
    "Where does CategoryLoader expand the members without consolidation, "
    "and where does Product normalize units for comparison?"
)


@pytest.mark.parametrize("files,query", [(_SOURCES, _ASK), (_ITEMS, _BOTH)])
@pytest.mark.parametrize("deferred", [True, False])
def test_named_actions_can_identify_two_files(
    files: dict[str, str], query: str, deferred: bool
) -> None:
    c = _catalog(_listing(files))
    read = Mock(return_value=files)
    local = (
        c.defer_sources(read, expected_commit=_COMMIT)
        if deferred
        else c.with_sources(files, expected_commit=_COMMIT)
    )
    assert local
    assert not local.shortlist(query, expected_commit="b" * 40)
    read.assert_not_called()
    assert local.shortlist(query, expected_commit=_COMMIT) == _PAIR
    if deferred:
        read.assert_called_once_with(_COMMIT, c.source_paths)


@pytest.mark.parametrize(
    "files,query,path,before,after",
    [
        (_SOURCES, _ASK, 0, "maximum", "minimum"),
        (_SOURCES, _ASK, 0, "charge_log", "other"),
        (_SOURCES, _ASK, 1, "index", "size"),
        (_SOURCES, _ASK, 1, "price", "tax"),
        (_ITEMS, _BOTH, 0, "Product", "Other"),
        (_ITEMS, _BOTH, 0, "members", "items"),
        (_ITEMS, _BOTH, 1, "normalize", "print"),
        (_ITEMS, _BOTH, 1, "units", "count"),
    ],
)
def test_the_two_classes_need_local_evidence(
    files: dict[str, str], query: str, path: int, before: str, after: str
) -> None:
    changed = {**files, _PAIR[path]: files[_PAIR[path]].replace(before, after)}
    c = _catalog(_listing(changed))
    local = c.with_sources(changed, expected_commit=_COMMIT)
    assert local
    assert not local.shortlist(query, expected_commit=_COMMIT)


@pytest.mark.parametrize(
    "query",
    [
        _ASK.replace("under the index", "under billing"),
        _ASK.replace("under the index", "under the index directory"),
        _ASK.replace("one line", "one line in staging"),
        _ASK.replace("flags", "never flags"),
        _ASK.replace("Invoice", "Invoice in another branch"),
        _BOTH.replace("without consolidation", "without Product"),
        _BOTH.replace("without consolidation", "without documentation"),
        _BOTH.replace("without consolidation", "without the other implementation"),
        _BOTH.replace("without consolidation", "without installation files"),
        _BOTH.replace("without consolidation", "without conversion in staging"),
        _BOTH.replace("for comparison", "for the other branch"),
        _BOTH.replace("for comparison", "for comparison and print the label"),
        _BOTH.replace("categories give me", "files give me"),
        _BOTH.replace("Two categories give me", "Please find"),
    ],
)
def test_an_excluded_target_or_scope_is_not_part_of_the_data(query: str) -> None:
    files = _SOURCES if "Invoice" in query else _ITEMS
    c = _catalog(_listing(files))
    local = c.with_sources(files, expected_commit=_COMMIT)
    assert local
    assert local.shortlist(query, expected_commit=_COMMIT) != _PAIR


@pytest.mark.parametrize(
    "query",
    [
        _BOTH.replace("expand the members without consolidation", "run under members"),
        _BOTH.replace("expand the members without consolidation", "run in members"),
        _BOTH.replace("expand the members without consolidation", "run from members"),
        _BOTH.replace("expand the members without consolidation", "run on members"),
        _ASK.replace("flags the maximum price", "runs near price"),
        _ASK.replace("flags the maximum price", "runs inside price"),
        _ASK.replace("flags the maximum price", "runs using price"),
        "The definition of the price parser is required." + _ASK.split(".", 1)[1],
        "The source of the price object should be shown." + _ASK.split(".", 1)[1],
        "The price validator must be included." + _ASK.split(".", 1)[1],
        _ASK.replace("flags the maximum price", "flags price before"),
        _ASK.replace("flags the maximum price", "flags when price"),
        _BOTH.replace("for comparison", "daily"),
        _BOTH.replace("normalize units", "always normalize"),
        _BOTH.replace("where does Product normalize", "which branch of Product normalizes"),
        _ASK.replace("where does ChargeLog store", "which branch in ChargeLog stores"),
        _ASK.replace("Which code in Invoice", "Which branch in Invoice"),
        _BOTH.replace("Two categories", "Two codebases"),
        _BOTH.replace("Two categories give me", "The two git changesets produce"),
        _BOTH.replace("Two categories", "Two warehouses"),
        _BOTH.replace("Two categories", "Two branches"),
        _BOTH.replace("Two categories", "Multiple commits"),
        _BOTH.replace("Two categories", "Several revisions"),
        _BOTH.replace("Two categories", "Several modules"),
        "A price appears and my goal includes tracing the parser as well." + _ASK.split(".", 1)[1],
        "A price appears and the parser fails." + _ASK.split(".", 1)[1],
        "My task includes finding the price parser." + _ASK.split(".", 1)[1],
        "The scope includes the price parser." + _ASK.split(".", 1)[1],
        "The price appears across multiple releases." + _ASK.split(".", 1)[1],
        "The price appears across two git worktrees." + _ASK.split(".", 1)[1],
        "My question covers the price validator too." + _ASK.split(".", 1)[1],
        "A price appears and the request covers the validator." + _ASK.split(".", 1)[1],
        "The targets are the price validator and the parser." + _ASK.split(".", 1)[1],
        "The price callers are relevant." + _ASK.split(".", 1)[1],
        "The price callees are relevant." + _ASK.split(".", 1)[1],
        "The scope for the price issue covers all branches." + _ASK.split(".", 1)[1],
        "The price issue spans multiple revisions." + _ASK.split(".", 1)[1],
        "The price issue spans multiple commits." + _ASK.split(".", 1)[1],
        "A price parser is my first target." + _ASK.split(".", 1)[1],
        "A price is wrong and the caller is required." + _ASK.split(".", 1)[1],
        "The price and validation are both required." + _ASK.split(".", 1)[1],
    ],
)
def test_a_location_or_extra_target_cannot_become_an_operand(query: str) -> None:
    files = _SOURCES if "Invoice" in query else _ITEMS
    c = _catalog(_listing(files))
    read = Mock(return_value=files)
    local = c.defer_sources(read, expected_commit=_COMMIT)
    assert local
    assert local.shortlist(query, expected_commit=_COMMIT) != _PAIR
    read.assert_not_called()


def test_the_action_can_be_the_direct_method_name() -> None:
    files = {
        **_ITEMS,
        _PAIR[
            1
        ]: "class Product:\n    def normalize(self, units):\n        return units.strip().lower()\n",
    }
    c = _catalog(_listing(files))
    local = c.with_sources(files, expected_commit=_COMMIT)
    assert local
    assert local.shortlist(_BOTH, expected_commit=_COMMIT) == _PAIR


@pytest.mark.parametrize("operand", ["it", "x", "this", "self", "cls"])
def test_the_position_does_not_supply_a_missing_object(operand: str) -> None:
    files = {**_SOURCES, _PAIR[1]: _SECOND.replace("record", "store").replace("price", "tax")}
    c = _catalog(_listing(files))
    read = Mock(return_value=files)
    local = c.defer_sources(read, expected_commit=_COMMIT)
    assert local
    query = _ASK.replace("store the price", f"store {operand}")
    assert not local.shortlist(query, expected_commit=_COMMIT)
    read.assert_not_called()
