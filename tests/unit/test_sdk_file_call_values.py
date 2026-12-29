"""A call and the value that actually crosses its file boundary."""

from __future__ import annotations

from unittest.mock import Mock

import pytest

from tests.unit.test_sdk_file_handoffs import _REV, _catalog, _check

_A = "lib/builder.py"
_B = "lib/process.py"
_PAIR = (_A, _B)
_WRAP = (
    "Where is the feed iterator wrapped and how does it enter the context before the first item?"
)
_WRAP_SOURCE = {
    _A: """\
from .process import open_context
def export(feed):
    def rows():
        yield from feed.events()
    return open_context(rows())
""",
    _B: """\
import typing as tp
@tp.overload
def open_context(data: list): ...
@tp.overload
def open_context(data: tuple): ...
def open_context(data):
    items = iter(data)
    def entered():
        session = current()
        with session:
            yield None
            yield from items
    result = entered()
    next(result)
    return result
""",
}
_LINK = ((0, 0, 1, 2),)
_MEMBER = ((0, 1, 1, 0),)


def test_a_local_generator_and_an_overloaded_import() -> None:
    _check(_WRAP_SOURCE, _WRAP, _PAIR, links=_LINK)
    direct = (
        _WRAP_SOURCE[_B]
        .replace("import typing as tp", "from typing import overload")
        .replace("tp.overload", "overload")
    )
    _check({_A: _WRAP_SOURCE[_A], _B: direct}, _WRAP, _PAIR, links=_LINK)


@pytest.mark.parametrize(
    ("path", "before", "after"),
    [
        (_A, "open_context(rows())", "open_context(other())"),
        (_A, "yield from feed", "yield from copy"),
        (_A, "    def rows", "    yield None\n    def rows"),
        (_B, "with session:", "with session as items:"),
        (_A, ".process", ".view"),
        (_A, "    def rows", "    open_context = other\n    def rows"),
        (_B, "tp.overload", "other.overload"),
        (_B, "import typing", "import other"),
        (_B, "tuple): ...", "tuple): return 1"),
        (_B, "next(result)", "next(items)"),
        (_B, "return result", "return items"),
        (_B, "yield None", "yield 'later'"),
        (_B, "from items", "from data"),
        (_B, "iter(data)", "iter(other)"),
        (_B, "with session", "with outer"),
        (_B, "import typing", "next = advance\nimport typing"),
        (_B, "return result", "return result\nopen_context = replace"),
    ],
)
def test_a_prime_must_reach_the_returned_wrapper(path: str, before: str, after: str) -> None:
    assert before in _WRAP_SOURCE[path]
    _check(
        {**_WRAP_SOURCE, path: _WRAP_SOURCE[path].replace(before, after)}, _WRAP, (), links=_LINK
    )


def test_an_explicit_link_must_point_to_the_implementation() -> None:
    for links in [(), ((0, 0, 1, 0),), ((1, 2, 0, 0),)]:
        _check(_WRAP_SOURCE, _WRAP, (), links=links)
    _check(_WRAP_SOURCE, _WRAP, (), links=_LINK, kind="inherits")


_READ = (
    "I read a Packet again. A block size of zero gives me the entire payload. "
    "Where does the reader switch to cached chunks and what sets the chunk length?"
)
_SLICES = {
    _A: """\
from .process import partition
class Packet:
    def send(self,block_size):
        def generate():
            yield self.read()
        cached = partition(self._payload, block_size)
        live = generate()
        chosen = cached if self._payload_cached else live
        return chosen
""",
    _B: """\
def partition(data,unit):
    n = 0
    if unit == 0:
        unit = len(data)
    while n < len(data):
        yield data[n:n+unit]
        n += unit
""",
}


def test_a_condition_selects_the_slice_iterator() -> None:
    _check(_SLICES, _READ, _PAIR, links=_MEMBER)
    decode = _SLICES[_A].replace(
        "return chosen", "if decode:\n            chosen = decode(chosen)\n        return chosen"
    )
    width = _SLICES[_B].replace("unit == 0", "unit is None or unit <= 0")
    _check({_A: decode, _B: width}, _READ, _PAIR, links=_MEMBER)


@pytest.mark.parametrize(
    ("path", "before", "after"),
    [
        (_A, "cached if", "live if"),
        (_A, "self._payload_cached", "self._other_cached"),
        (_A, "return chosen", "return live"),
        (_A, "_payload, block_size", "_payload, length"),
        (_A, "partition(self", "other(self"),
        (_A, "chosen =", "block_size = 1\n        chosen ="),
        (_B, "unit == 0", "unit < 0"),
        (_B, "unit = len(data)", "unit = len(empty)"),
        (_B, "yield data", "yield archive"),
        (_B, "n += unit", "n += 1"),
        (_B, "n = 0", "n = 1"),
        (_B, "def partition", "len = other\ndef partition"),
    ],
)
def test_slice_checks_receiver_guard_width_and_step(path: str, before: str, after: str) -> None:
    assert before in _SLICES[path]
    _check({**_SLICES, path: _SLICES[path].replace(before, after)}, _READ, (), links=_MEMBER)


_STORE = (
    "A column has an alias in a nested record. "
    "How does Mapper pick the key and which helper splits the slashes?"
)
_NESTED = {
    _A: """\
from .process import insert
class Mapper:
    def convert(self, columns):
        result = {}
        for entry in columns:
            def read():
                return entry.get()
            label = entry.alias or name
            insert(result, label, data)
        return result
""",
    _B: """\
def insert(mapping, path, item):
    if "/" in path:
        k, suffix = path.split("/", 1)
        sub = mapping.setdefault(k,{})
        insert(sub,suffix,item)
    else:
        mapping[path] = item
""",
}


def test_recursive_assignment_uses_the_selected_field() -> None:
    _check(_NESTED, _STORE, _PAIR, links=_MEMBER)
    _check(
        {_A: _NESTED[_A], _B: _NESTED[_B].replace('"/"', '"."')},
        _STORE.replace("slashes", "dots"),
        _PAIR,
        links=_MEMBER,
    )


@pytest.mark.parametrize(
    ("path", "before", "after"),
    [
        (_A, "alias", "other"),
        (_A, "result, label", "result, name"),
        (_A, "insert(result", "insert(other"),
        (_A, "return result", "result = {}\n        return result"),
        (_B, 'split("/", 1)', 'split(".", 1)'),
        (_B, "insert(sub,suffix", "insert(sub,k"),
        (_B, "insert(sub,suffix", "insert(mapping,suffix"),
        (_B, "mapping[path]", "mapping[other]"),
        (_B, "mapping[path] = item", "mapping[path] = None"),
    ],
)
def test_an_unrelated_write_cannot_supply_the_second_file(
    path: str, before: str, after: str
) -> None:
    assert before in _NESTED[path]
    _check({**_NESTED, path: _NESTED[path].replace(before, after)}, _STORE, (), links=_MEMBER)


def test_two_callers_demand_a_live_search() -> None:
    _check({**_NESTED, "lib/duplicate.py": _NESTED[_A]}, _STORE, (), links=(*_MEMBER, (2, 1, 1, 0)))


@pytest.mark.parametrize(
    "query",
    [
        _STORE.replace("Mapper", "Projector"),
        _STORE.replace("alias", "tag"),
        _STORE.replace("slashes", "dots"),
        _STORE.replace("pick", "not pick"),
        _STORE.replace("nested", "flat"),
        "Read the guide. " + _STORE,
        _STORE[:-1] + " and where are its tests?",
        _STORE.replace("Mapper", "mapper"),
        _STORE.replace("Mapper", "Mapper or Collector"),
    ],
)
def test_unmatched_inputs_do_not_force_a_pair(query: str) -> None:
    _check(_NESTED, query, (), links=_MEMBER)


def test_a_missing_link_does_not_force_the_deferred_reader() -> None:
    catalog = _catalog(_SLICES, links=())
    reader = Mock(return_value=_SLICES)
    lazy = catalog.defer_sources(reader, expected_commit=_REV)
    assert lazy and not lazy.shortlist(_READ, expected_commit=_REV)
    reader.assert_not_called()


def test_an_explicit_subject_cannot_come_from_an_unrelated_report() -> None:
    _check(
        _NESTED,
        _STORE.replace("A column", "A Mapper column").replace("does Mapper", "does Projector"),
        (),
        links=_MEMBER,
    )
    _check(_SLICES, _READ.replace("the reader", "Projector"), (), links=_MEMBER)
    _check(
        _WRAP_SOURCE,
        "The feed works. " + _WRAP.replace("feed iterator", "backup iterator"),
        (),
        links=_LINK,
    )
    for query in (
        _STORE.replace("which helper", "which function in legacy.py"),
        _STORE.replace("pick", "avoid picking"),
        _STORE.replace("slashes", "slashes and removes duplicates"),
    ):
        _check(_NESTED, query, (), links=_MEMBER)


def test_the_other_source_must_be_a_different_generator() -> None:
    for updated in ("partition(self._payload, block_size)", "other()", "cached"):
        _check(
            {**_SLICES, _A: _SLICES[_A].replace("live = generate()", "live = " + updated)},
            _READ,
            (),
            links=_MEMBER,
        )


def test_reassigning_the_dictionary_from_a_closure_changes_the_result() -> None:
    changed = _NESTED[_A].replace(
        "return result",
        "def reset():\n            nonlocal result\n            result = {}\n        reset()\n        return result",
    )
    _check({**_NESTED, _A: changed}, _STORE, (), links=_MEMBER)


def test_generator_defaults_and_context_setup_can_suspend_the_caller() -> None:
    changed = _NESTED[_A].replace("def read():", "def read(arg=(yield 1)):")
    _check({**_NESTED, _A: changed}, _STORE, (), links=_MEMBER)
    setup = _WRAP_SOURCE[_B].replace("session = current()", "session = current((yield None))")
    _check({**_WRAP_SOURCE, _B: setup}, _WRAP, (), links=_LINK)


def test_the_width_and_the_read_have_to_describe_the_same_choice() -> None:
    for query in (
        _READ.replace("block size of zero", "non-zero block size"),
        _READ.replace("of zero", "above zero"),
        _READ.replace("switch", "refuse to switch"),
        _READ.replace("block size", "payload size"),
    ):
        _check(_SLICES, query, (), links=_MEMBER)
    for text in ("yield from cached", "yield from self._payload"):
        _check(
            {**_SLICES, _A: _SLICES[_A].replace("yield self.read()", text)},
            _READ,
            (),
            links=_MEMBER,
        )


def test_incidental_words_cannot_replace_the_attribute_or_the_dictionary() -> None:
    for other in ("key", "column", "record", "mapper"):
        _check(
            {**_NESTED, _A: _NESTED[_A].replace("entry.alias", "entry." + other)},
            _STORE,
            (),
            links=_MEMBER,
        )
    _check(
        {**_NESTED, _A: _NESTED[_A].replace("result = {}", "result = []")},
        _STORE,
        (),
        links=_MEMBER,
    )
    constructed = (
        _NESTED[_A]
        .replace("class Mapper:", "class Mapper:\n    maker = dict")
        .replace("result = {}", "result = self.maker()")
    )
    _check({**_NESTED, _A: constructed}, _STORE, _PAIR, links=_MEMBER)
    _check(
        {**_NESTED, _A: constructed.replace("maker = dict", "maker = list")},
        _STORE,
        (),
        links=_MEMBER,
    )


def test_replaced_factory_no_longer_produces_a_dictionary() -> None:
    constructed = (
        _NESTED[_A]
        .replace("class Mapper:", "class Mapper:\n    maker = dict")
        .replace("result = {}", "result = self.maker()")
    )
    for patch in ("Mapper.maker = list\n", "    def __init__(self):\n        self.maker=list\n"):
        _check({**_NESTED, _A: constructed + patch}, _STORE, (), links=_MEMBER)


def test_an_unused_read_does_not_supply_the_live_iterator() -> None:
    for body in (
        "def unrelated():\n                return self.read()\n            yield None",
        "self.read()\n            yield None",
    ):
        _check(
            {**_SLICES, _A: _SLICES[_A].replace("yield self.read()", body)},
            _READ,
            (),
            links=_MEMBER,
        )
