"""A question about a missing value needs matching field order, padding and position."""

from __future__ import annotations

import sys
from unittest.mock import Mock

import pytest

from tests.unit.test_sdk_file_scoped_pairs import _COMMIT, _PAIR, _catalog, _listing

_DATA = """class RowSet:
    def contents(self):
        items = tuple(self.items)
        names = tuple(self.names)
        aligned = names[:len(items)] + ('unknown',) * max(0, len(items) - len(names))
        return ((str(item), name) for item, name in zip(items, aligned, strict=True))
"""
_CONTEXT = "class Number:\n    pass\n"
_REPORT = "A table backed by a Number field has five items but only two names. "
_RESULT = "What name does RowSet supply for the last item?"
_CONDITION = "If I give a table for a Number field five items and just two names, "
_ASK = "what does RowSet use as the name for item number four?"
_QUERY = _CONDITION + _ASK


def _check(query: str, text: str, expected: tuple[str, ...]) -> None:
    sources = dict(zip(_PAIR, (text, _CONTEXT), strict=True))
    catalog = _catalog(_listing(sources))
    reader = Mock(return_value=sources)
    eager = catalog.with_sources(sources, expected_commit=_COMMIT)
    lazy = catalog.defer_sources(reader, expected_commit=_COMMIT)
    assert eager and lazy
    assert not lazy.shortlist(query, expected_commit="b" * 40)
    reader.assert_not_called()
    assert eager.shortlist(query, expected_commit=_COMMIT) == expected
    assert lazy.shortlist(query, expected_commit=_COMMIT) == expected
    if expected:
        reader.assert_called_once_with(_COMMIT, catalog.source_paths)


@pytest.mark.parametrize(
    "query",
    [
        _REPORT + _RESULT,
        "When we pass five items and two names, what does RowSet use as the name for item four?",
        _QUERY,
        _REPORT + _ASK,
        _CONDITION + _RESULT,
        "When we pass 16 items and 14 names, what does RowSet provide as the name for item 15?",
        _QUERY.replace("two names", "one name"),
        _QUERY.replace("two names", "zero names"),
        _QUERY.replace("number four", "number five"),
    ],
)
def test_only_positions_beyond_the_supplied_column_need_padding(query: str) -> None:
    _check(query, _DATA, (_PAIR[0],))


def test_the_column_names_and_their_local_bindings_can_differ() -> None:
    text = _DATA.replace("self.items", "self.cities").replace("self.names", "self.codes")
    _check(_QUERY.replace("names", "codes").replace("as the name", "as the code"), text, ())
    text = text.replace("self.cities", "self.towns")
    _check(_QUERY.replace("item", "town").replace("name", "code"), text, (_PAIR[0],))


@pytest.mark.parametrize(
    "old,new",
    [
        ("self.names", "self.captions"),
        ("self.items", "self.names"),
        ("self.names", "other.names"),
        ("names[:", "items[:"),
        ("names[:len(items)]", "names[:len(names)]"),
        ("len(items) - len(names)", "len(names) - len(items)"),
        ("max(0", "min(0"),
        ("max(0", "max(1"),
        ("zip(items, aligned", "zip(items, names"),
        ("zip(items, aligned", "zip(aligned, items"),
        ("str(item), name", "str(item), item"),
        ("str(item), name", "str(item), other"),
        ("for item, name", "for item, other"),
        ("def contents", "@wrap\n    def contents"),
        ("def contents(self)", "def contents(self, zip)"),
        ("aligned =", "names = ()\n        aligned ="),
        ("class RowSet", "tuple = other\nclass RowSet"),
        ("class RowSet", "from .entries import zip\nclass RowSet"),
        ("aligned =", "return []\n        aligned ="),
    ],
)
def test_every_operand_must_belong_to_the_returned_pairs(old: str, new: str) -> None:
    assert old in _DATA
    _check(_QUERY, _DATA.replace(old, new), ())


@pytest.mark.parametrize(
    "old,new",
    [
        ("number four", "number two"),
        ("number four", "number six"),
        ("number four", "number zero"),
        ("two names", "six names"),
        ("two names", "two keys"),
        ("five items", "five rows"),
        ("RowSet", "Number"),
        ("as the name", "as the price"),
        ("for item", "for article"),
        ("number four?", "number four in another module?"),
        ("number four?", "number four and which helper adds it?"),
    ],
)
def test_counts_and_requested_item_must_agree(old: str, new: str) -> None:
    assert old in _QUERY
    _check(_QUERY.replace(old, new), _DATA, ())


def test_an_out_of_range_request_does_not_trigger_a_read() -> None:
    catalog = _catalog(_listing(dict(zip(_PAIR, (_DATA, _CONTEXT), strict=True))))
    assert not catalog.source_paths_for(_QUERY.replace("four", "six"), expected_commit=_COMMIT)


def test_no_planned_read_outside_the_class_index_budget() -> None:
    catalog = _catalog(_listing({_PAIR[0]: _DATA}))
    assert not catalog.source_paths_for(_QUERY, expected_commit=_COMMIT)


def test_a_changed_method_span_cannot_supply_padding() -> None:
    sources = dict(zip(_PAIR, (_DATA, _CONTEXT), strict=True))
    rows = _listing(sources)
    rows[0]["declarations"][1]["start_line"] += 1
    catalog = _catalog(rows)
    local = catalog.with_sources(sources, expected_commit=_COMMIT)
    assert local and not local.shortlist(_QUERY, expected_commit=_COMMIT)


@pytest.mark.parametrize(
    "setup",
    [
        "self.items = self.items[:2]",
        "self.names = self.items",
        "extra = self.items.pop()",
        "other = yield None",
        "zip: object",
        "tuple: object",
        "len: object",
        "max: object",
    ],
)
def test_setup_must_leave_the_input_fields_and_builtins_intact(setup: str) -> None:
    _check(_QUERY, _DATA.replace("items = tuple", setup + "\n        items = tuple"), ())


def test_a_named_context_field_does_not_supply_padding() -> None:
    query = _QUERY.replace("Number", "NumberField")
    for text, expected in (
        (_DATA, (_PAIR[0],)),
        (_DATA.replace("self.names", "self.descriptions"), ()),
    ):
        sources = {_PAIR[0]: text, _PAIR[1]: _CONTEXT.replace("Number", "NumberField")}
        catalog = _catalog(_listing(sources))
        assert set(catalog.shortlist(query, expected_commit=_COMMIT)) == set(_PAIR)
        eager = catalog.with_sources(sources, expected_commit=_COMMIT)
        lazy = catalog.defer_sources(Mock(return_value=sources), expected_commit=_COMMIT)
        assert eager and lazy
        assert eager.shortlist(query, expected_commit=_COMMIT) == expected
        assert lazy.shortlist(query, expected_commit=_COMMIT) == expected


@pytest.mark.skipif(sys.version_info < (3, 12), reason="type parameter syntax")
@pytest.mark.parametrize("owner", ["class RowSet", "def contents"])
def test_a_type_parameter_can_replace_a_builtin(owner: str) -> None:
    _check(_QUERY, _DATA.replace(owner, owner + "[zip]"), ())


def test_a_module_binding_can_come_from_a_nested_class() -> None:
    _check(_QUERY, _DATA + "\nclass Other:\n    global len\n    len = count\n", ())


@pytest.mark.parametrize(
    "old,new",
    [
        ("str(item)", "items(item)"),
        ("str(item)", "names(item)"),
        ("str(item)", "aligned(item)"),
        ("def contents", "global contents\n    def contents"),
    ],
)
def test_the_method_and_formatter_must_remain_callable(old: str, new: str) -> None:
    _check(_QUERY, _DATA.replace(old, new), ())


@pytest.mark.parametrize(
    "override",
    [
        "class Other:\n    global RowSet\n    RowSet = None",
        "RowSet.contents = lambda self: zip(self.items, self.names)",
        'setattr(RowSet, "contents", lambda self: zip(self.items, self.names))',
        'delattr(RowSet, "contents")',
        'import builtins\nbuiltins.delattr(RowSet, "contents")',
    ],
)
def test_replaced_owners_or_methods_do_not_supply_evidence(override: str) -> None:
    _check(_QUERY, _DATA + "\n" + override + "\n", ())


def test_private_names_can_alias_tuple_locals_and_generator_targets() -> None:
    tuples = (
        _DATA.replace("items", "__items")
        .replace("names", "_RowSet__items")
        .replace("self.__items", "self.items")
        .replace("self._RowSet__items", "self.names")
    )
    _check(_QUERY, tuples, ())
    pair = _DATA.replace("item, name", "__item, _RowSet__item").replace(
        "str(item), name", "str(__item), _RowSet__item"
    )
    _check(_QUERY, pair, ())


def test_a_formatter_can_be_selected_before_the_tuple_conversions() -> None:
    setup = _DATA.replace(
        "self):", "self, fmt=str):\n        fmt = fmt if callable(fmt) else lookup(fmt)"
    ).replace("str(item)", "fmt(item)")
    _check(_QUERY, setup, (_PAIR[0],))


def test_a_class_without_an_indexed_method_never_loads_the_checkout() -> None:
    sources = dict(zip(_PAIR, (_DATA, _CONTEXT), strict=True))
    rows = _listing(sources)
    rows[0]["declarations"].pop()
    catalog = _catalog(rows)
    assert not catalog.source_paths_for(_QUERY, expected_commit=_COMMIT)
    reader = Mock(side_effect=AssertionError)
    lazy = catalog.defer_sources(reader, expected_commit=_COMMIT)
    assert lazy and not lazy.shortlist(_QUERY, expected_commit=_COMMIT)
    reader.assert_not_called()


@pytest.mark.parametrize("extra", [" in another module", " and which helper adds it"])
def test_a_named_context_cannot_answer_an_extended_request(extra: str) -> None:
    question = _QUERY.replace("Number", "NumberField").replace("four?", f"four{extra}?")
    sources = {
        _PAIR[0]: _DATA.replace("self.names", "self.descriptions"),
        _PAIR[1]: _CONTEXT.replace("Number", "NumberField"),
    }
    catalog = _catalog(_listing(sources))
    assert not catalog.source_paths_for(question, expected_commit=_COMMIT)
    local = catalog.with_sources(sources, expected_commit=_COMMIT)
    reader = Mock(side_effect=AssertionError)
    deferred = catalog.defer_sources(reader, expected_commit=_COMMIT)
    assert local and not local.shortlist(question, expected_commit=_COMMIT)
    assert deferred and not deferred.shortlist(question, expected_commit=_COMMIT)
    reader.assert_not_called()


@pytest.mark.parametrize(
    "name, override",
    [
        ("__contents", "RowSet._RowSet__contents"),
        ("__contents", "    _RowSet__contents"),
        ("_RowSet__contents", "    __contents"),
    ],
)
def test_an_alternate_spelling_can_replace_a_private_method(name: str, override: str) -> None:
    source = _DATA.replace("def contents", f"def {name}")
    source += f"{override} = lambda self: zip(self.items, self.names)\n"
    _check(_QUERY, source, ())
