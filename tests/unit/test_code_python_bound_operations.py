"""Keep the source for operations on one Python object in a behavior question."""

from __future__ import annotations

from dataclasses import asdict
from typing import Any, cast
from unittest.mock import AsyncMock, Mock

import pytest

from server.code.api.models_search import SEARCH_MAX_RESULTS
from server.code.app.search import public_import
from server.code.app.search.python_bound_operations import place_bound_operations
from server.code.app.search.serve import _serve_page
from server.code.app.search.state import _SearchState
from server.code.domain.deadline import Budget
from server.code.domain.extract.chunker import chunk_file
from server.code.domain.extract.lang_python import parse_python
from server.code.domain.units import CodeUnit, budget_units, estimate_unit_tokens, unit_from_chunk
from tests.unit.test_code_python_operations import _other, _type
from tests.unit.test_code_related_methods import _order, _state

_INDEX = (
    "With `data = [1, 2]`, I build `table = Table(parse(data), source=data)`. "
    "What does `table[0].fields['size']` contain? What does `table[3]` return?"
)
_DECORATOR = (
    "I use `@bus.register('emit', strict=True)` on a `Bus`. For `'bad'`, it raises `LookupError`. "
    "If I call `Client({'emit': True}, bus=bus).send()`, what happens? "
    "What does `bus.accepts('bad')` return?"
)
_PAIR = (
    "I make `bus = queue.Bus(['A', 'B'])`. What does `bus.accepts('a')` return? "
    "Which `.value` strings come from `bus.complete('b')`?"
)


async def _place(
    st: _SearchState, rows: list[CodeUnit], query: str, hidden: list[CodeUnit]
) -> list[CodeUnit]:
    return await place_bound_operations(Mock(spec_set=[]), "o", "ns", st, rows, query, hidden)


async def _serve(
    st: _SearchState, ranked: list[CodeUnit], query: str, *, top_k: int, cap: int
) -> None:
    await _serve_page(
        cast(Any, Mock(spec_set=[])),
        "o",
        "ns",
        st,
        ranked,
        top_k=top_k,
        bodies="auto",
        token_budget=cap,
        track_path="",
        embedder=None,
        question=query,
    )
    assert st.result.tokens_returned <= cap


def _named(name: str) -> _SearchState:
    st = _state()
    st.definition_rows = [
        {
            "chunk_id": name,
            "symbol_ids": [name],
            "kind": "function" if name == "other1" else "class_skeleton",
            "path": "util1.py" if name == "other1" else "src/queue.py",
            "scope": "util1::build" if name == "other1" else "src.queue::Bus",
        }
    ]
    st.work["named_definitions"] = 1
    return st


def _index() -> list[CodeUnit]:
    owner, init, get = _type(
        "Table",
        3,
        (
            "__init__",
            "(self, values, *, source):\n"
            "        self.items = {k: v for k, v in values}\n"
            "        self.source = source",
        ),
        ("__getitem__", "(self, key):\n        return self.items.get(key, self.source[key])"),
    )
    rows = _other(7)
    rows[0].via = "both"
    rows[0].symbol = "util0::parse"
    rows[1].symbol = "util1::build"
    return [*rows[:2], owner, *rows[2:4], init, *rows[4:], get]


def _bus() -> list[CodeUnit]:
    owner, init, register, check, accepts, complete = _type(
        "Bus",
        6,
        ("__init__", "(self, values=()): self.values = values"),
        (
            "register",
            "(self, name, strict=False):\n"
            "        def bind(fn):\n"
            "            self.handlers[name] = (strict, fn)\n"
            "            return fn\n"
            "        return bind",
        ),
        ("check", "(self, name): return name in self.values"),
        ("accepts", "(self, name): return self.check(name)"),
        ("complete", "(self, prefix): return (v for v in self.values if self.check(v))"),
    )
    init.body = "# The registry starts empty.\n" + init.body
    rows = _other(8)
    rows[1].symbol = "util1::emit"
    return [register, owner, rows[0], check, *rows[1:], accepts, init, complete]


def _chunks(path: str, source: str) -> list[CodeUnit]:
    rows = []
    for chunk in chunk_file(parse_python(path, source.encode())):
        unit = unit_from_chunk(asdict(chunk) | {"chunk_id": chunk.chunk_id("ns")})
        unit.via = "both"
        rows.append(unit)
    return rows


def _module_text(rows: list[CodeUnit], path: str) -> str:
    lines = ["\n"] * 40
    for row in rows:
        if row.path != path:
            continue
        if row.kind == "function":
            lines[row.start_line - 1 : row.end_line] = row.body.splitlines(keepends=True)[
                -(row.end_line - row.start_line + 1) :
            ]
        else:
            lines[row.start_line - 1] = row.body.partition("\n")[0] + "\n"
    return "".join(lines)


def _direct_export(monkeypatch: pytest.MonkeyPatch, path: str, source: str | None) -> None:
    async def resolve(
        _repo: Any, org: str, ns: str, state: _SearchState, plan: public_import.RankedSources
    ) -> str | None:
        assert not plan.packages and plan.modules == {path}
        paths = {"queue.py", "src/queue.py", "queue/__init__.py", "src/queue/__init__.py"}
        assert plan.shadows == paths - {path}
        return plan.match({path: source}) if source is not None else None

    monkeypatch.setattr(public_import, "_ranked_export", resolve)


@pytest.mark.parametrize("query", [_INDEX, _DECORATOR, _PAIR])
async def test_one_binding_supplies_the_missing_bodies_without_moving_named_results(
    query: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if query == _INDEX:
        rows, resolved = _index(), "other1"
        expected = ["other0", "other1", "Table", "Table.__init__", "Table.__getitem__"]
        pair = ("Table.__init__", "Table.__getitem__")
    elif query == _DECORATOR:
        rows, resolved = _bus(), "Bus"
        expected = ["Bus.register", "Bus", "Bus.accepts", "Bus.check", "other1"]
        pair = ("Bus.register", "Bus.accepts")
    else:
        rows, resolved = _bus(), ""
        _direct_export(monkeypatch, "src/queue.py", _module_text(rows, "src/queue.py"))
        rows[0], rows[1], rows[3], rows[-1] = rows[-1], rows[3], rows[0], rows[1]
        expected = ["Bus.complete", "Bus.check", "Bus.accepts", "other0", "Bus.register"]
        pair = ("Bus.complete", "Bus.accepts")
    for rank, unit in enumerate(rows, 1):
        unit.score = 1 / rank
        unit.vector_rank = rank
    original = [u.model_copy() for u in rows]
    order: list[str] = []
    for k in (1, 3, 5, 10):
        st = _named(resolved) if resolved else _state()
        ranked = await _order(st, rows, query, k=k)
        ids = [u.unit_id for u in ranked]
        assert ids[:5] == expected
        assert not order or ids == order
        order = ids
        assert st.body_group == pair
        assert st.direct_sources is not None
        assert set(pair) <= st.direct_sources[1]
        assert st.result.pool == ranked
        assert [u.score for u in ranked] == [u.score for u in rows]
        assert sorted(u.vector_rank for u in ranked) == list(range(1, len(rows) + 1))
    assert rows == original
    _, cap = budget_units(ranked[:5], 0)
    await _serve(st, ranked, query, top_k=5, cap=cap)
    assert all(u.body and not u.elided for u in st.result.units)
    assert [u.unit_id for u in st.result.units] == expected


@pytest.mark.parametrize(
    "query",
    [
        _INDEX.replace("table =", "table = other ="),
        _INDEX.replace("Table(", "other.Table("),
        _INDEX.replace("Table(", "make("),
        _INDEX.replace("source=data", "invalid=data"),
        _INDEX.replace(", source=data", ""),
        _INDEX.replace("table[3]", "table[3] = item"),
        _INDEX.replace("`table[3]` return", "`table[3]` = item do"),
        _INDEX.replace("does `table[3]` return", "happens when I delete `table[3]`"),
        _INDEX.replace("does `table[3]` return", "happens if I assign 42 to `table[3]`"),
        _INDEX.replace("does `table[3]` return", "happens if I overwrite `table[3]`"),
        _INDEX.replace("does `table[3]` return", "happens if `table[3]` is removed"),
        _INDEX.replace("does `table[3]` return", "does `table[3]` = 42 do"),
        _INDEX.replace("table[3]", "other[3]"),
        _INDEX.replace("table[3]", "'table[3]'"),
        _INDEX.replace("What does", "I reassign `table = other`. What does", 1),
        _INDEX.replace("What does", "I set table = other. What does", 1),
        _INDEX.replace("What does", "I change `Table.__getitem__`. What does", 1),
        _INDEX.replace("What does", "I set `table.__class__ = Other`. What does", 1),
        _INDEX.replace("What does", "I change `table`. What does", 1),
        _INDEX + " Who calls `parse`?",
        _INDEX + " Where is `Table` defined?",
        _DECORATOR.replace("bus.accepts", "other.accepts"),
        _DECORATOR.replace("bus.accepts('bad')", "bus.accepts()"),
        _DECORATOR.replace("strict=True", "other=True"),
        _DECORATOR.replace("on a", "beside a"),
        _DECORATOR.replace("bus=bus", "bus=(bus := other)"),
        _DECORATOR + " What does `another.accepts('bad')` return?",
    ],
)
async def test_unrelated_or_ambiguous_requests_keep_the_ranked_order(query: str) -> None:
    rows, st = (_index(), _named("other1")) if "table" in query else (_bus(), _named("Bus"))
    assert await _place(st, rows, query, []) is rows
    assert not st.body_group and not st.direct_sources


@pytest.mark.parametrize("implementation", ["plain", "decorated", "trailing stub"])
async def test_overload_stubs_must_precede_an_undecorated_implementation(
    implementation: str,
) -> None:
    source = """import typing
from functools import singledispatchmethod
from typing import overload

class Bus:
    @overload
    def __init__(self, values: list[str]): ...
    @overload
    def __init__(self): ...
    def __init__(self, values=()): self.values = values
    def register(self, name, strict=False): return lambda fn: fn
    @typing.overload
    def accepts(self, name: str) -> bool: ...
    @typing.overload
    def accepts(self, name: bytes) -> bool: ...
"""
    if implementation == "decorated":
        source += "    @singledispatchmethod\n"
    source += "    def accepts(self, name): return name in self.values\n"
    if implementation == "trailing stub":
        source += "    @overload\n    def accepts(self, name: int) -> bool: ...\n"
    chunks = _chunks("src/queue.py", source)
    parts = {u.symbol.rpartition("::")[2]: u for u in chunks}
    assert "@overload" in parts["Bus"].body and "@typing.overload" in parts["Bus"].body
    assert sum(u.kind == "function" for u in chunks) == 3
    assert parts["accepts"].body.startswith("    def accepts(self, name):")
    rows = [parts["register"], parts["Bus"], *_other(), parts["accepts"], parts["__init__"]]
    st = _state()
    ranked = await _place(st, rows, _DECORATOR, [])
    if implementation == "plain":
        assert ranked[2] is parts["accepts"]
    else:
        assert ranked is rows and not st.body_group


async def test_a_method_chunk_can_start_after_its_dispatch_decorator() -> None:
    source = """from functools import singledispatchmethod

class Bus:
    def __init__(self): self.handlers = {}
    def register(self, name, strict=False): return lambda fn: fn
    @singledispatchmethod
    def accepts(self, name): return False
    @accepts.register(str)
    def accept_string(self, name): return True
"""
    parts = {u.symbol.rpartition("::")[2]: u for u in _chunks("src/queue.py", source)}
    assert "@singledispatchmethod" in parts["Bus"].body
    assert parts["accepts"].body.lstrip().startswith("def accepts")
    rows = [
        parts["register"],
        parts["Bus"],
        *_other(),
        parts["accepts"],
        parts["__init__"],
        parts["accept_string"],
    ]
    st = _state()
    assert await _place(st, rows, _DECORATOR, []) is rows
    assert not st.body_group


@pytest.mark.parametrize(
    "binding",
    [
        "from other import Parent as Base",
        "from other import Parent\nBase = Parent",
        "from other import Parent as Root\nclass Base(Root): pass",
    ],
)
async def test_a_base_alias_can_hide_a_ranked_dispatch_hook(
    monkeypatch: pytest.MonkeyPatch, binding: str
) -> None:
    path = "src/queue.py"
    source = f"""{binding}

class Bus(Base):
    def __init__(self, values): self.values = values
    def accepts(self, name): return False
    def complete(self, prefix): return list(self.values)
"""
    parent = """class Parent:
    def __getattribute__(self, name):
        if name == "accepts":
            return lambda key: True
        return super().__getattribute__(name)
"""
    parts = {u.symbol.rpartition("::")[2]: u for u in _chunks(path, source)}
    rows = [
        parts["complete"],
        parts["Bus"],
        *_other(),
        parts["accepts"],
        parts["__init__"],
        *_chunks("src/other.py", parent),
    ]
    _direct_export(monkeypatch, path, source)
    st = _state()
    assert await _place(st, rows, _PAIR, []) is rows
    assert not st.body_group


@pytest.mark.parametrize("base", ["Base", "object"])
async def test_an_unqualified_constructor_cannot_prove_its_base(base: str) -> None:
    rows, st = _bus(), _state()
    rows[0], rows[-1] = rows[-1], rows[0]
    rows[1].body = rows[1].body.replace("class Bus:", f"class Bus({base}):")
    rows.extend(_chunks("src/queue.py", f"from other import Parent as {base}\n"))
    rows.extend(_chunks("src/other.py", "class Parent:\n    __getattribute__ = lookup\n"))
    query = _PAIR.replace("queue.Bus", "Bus")
    assert await _place(st, rows, query, []) is rows
    assert not st.body_group


@pytest.mark.parametrize(
    "setup", ["super().__init__()", "Base.__init__(self)", "self.install()", "self.values = values"]
)
async def test_only_local_initialization_can_supply_both_named_operations(
    setup: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    rows = _bus()
    rows[1].body = rows[1].body.replace("class Bus:", "class Bus(Base):")
    rows[-2].body = rows[-2].body.replace("self.values = values", setup)
    rows[0], rows[1], rows[3], rows[-1] = rows[-1], rows[3], rows[0], rows[1]
    st = _state()
    _direct_export(
        monkeypatch, "src/queue.py", "class Base: pass" + _module_text(rows, "src/queue.py")
    )
    ranked = await _place(st, rows, _PAIR, [])
    if setup == "self.values = values":
        assert ranked[2].unit_id == "Bus.accepts"
    else:
        assert ranked is rows and not st.body_group


@pytest.mark.parametrize("hidden", [False, True])
@pytest.mark.parametrize("hook", ["__getattribute__", "__new__", "__init_subclass__"])
async def test_a_base_dispatch_override_keeps_the_ordinary_order(hook: str, hidden: bool) -> None:
    rows, st = _bus(), _state()
    rows[1].body = rows[1].body.replace("class Bus:", "class Bus(Base):")
    rows[0], rows[1], rows[3], rows[-1] = rows[-1], rows[3], rows[0], rows[1]
    base = _type("Base", 100, (hook, "(self, key): return lookup(key)"))
    if not hidden:
        rows.extend(base)
    assert await _place(st, rows, _PAIR, base if hidden else []) is rows
    assert not st.body_group


async def test_a_visible_ancestor_can_intercept_the_call() -> None:
    rows, st = _bus(), _state()
    rows[1].body = rows[1].body.replace("class Bus:", "class Bus(Base):")
    rows[0], rows[1], rows[3], rows[-1] = rows[-1], rows[3], rows[0], rows[1]
    rows.extend(_type("Base", 100, ("run", "(self): pass"), base="Ancestor"))
    rows.extend(_type("Ancestor", 130, ("__getattribute__", "(self, name): return lookup(name)")))
    assert await _place(st, rows, _PAIR, []) is rows
    assert not st.body_group


async def test_a_visible_inherited_helper_can_assign_the_second_method() -> None:
    rows, st = _bus(), _state()
    rows[1].body = rows[1].body.replace("class Bus:", "class Bus(Base):")
    rows[-3].body = rows[-3].body.replace("return self.check", "self.setup(); return self.check")
    rows[0], rows[1], rows[3], rows[-1] = rows[-1], rows[3], rows[0], rows[1]
    rows.extend(_type("Base", 100, ("setup", "(self): self.complete = self.values.index")))
    assert await _place(st, rows, _PAIR, []) is rows
    assert not st.body_group


@pytest.mark.parametrize("qualifier", ["queue", "queue.legacy"])
async def test_a_nested_package_can_redirect_the_constructor(qualifier: str) -> None:
    rows, st = _bus(), _state()
    for row in rows:
        if row.path == "src/queue.py":
            row.path = "src/queue/legacy/__init__.py"
            row.symbol = row.symbol.replace("src.queue::", "src.queue.legacy.__init__::")
    rows[0], rows[1], rows[3], rows[-1] = rows[-1], rows[3], rows[0], rows[1]
    query = _PAIR.replace("queue.Bus", qualifier + ".Bus")
    assert await _place(st, rows, query, []) is rows
    assert not st.body_group


@pytest.mark.parametrize(
    ("source", "tail", "verified"),
    [
        (None, "", False),
        ("", "", False),
        ("from .current import Bus\n", "", False),
        ("from .legacy import Bus\n", None, False),
        ("from .legacy import Bus\n", "from .fast import Bus\n", False),
        ("from .legacy import Bus\n", "Bus.accepts = lambda self, name: False\n", False),
        ("from .legacy import Bus\n", "Bus.__init__ = lambda self, values: None\n", False),
        ("from .legacy import Bus\n", "Bus.__new__ = lambda cls, *args: object()\n", False),
        ("from .legacy import Bus\n", "Bus.__getattribute__ = lambda self, name: None\n", False),
        ("from .legacy import Bus\nfrom .fast import FastBus\nBus = FastBus\n", "", False),
        ("from .legacy import Bus\nfrom .fast import FastBus\n", "", True),
        ("from .legacy import Bus as Bus\n", "", True),
    ],
)
async def test_a_submodule_requires_the_full_package_export_and_matching_methods(
    monkeypatch: pytest.MonkeyPatch, source: str | None, tail: str | None, verified: bool
) -> None:
    rows, st = _bus(), _state()
    path = "src/queue/legacy.py"
    for row in rows:
        if row.path == "src/queue.py":
            row.path = path
            row.symbol = row.symbol.replace("src.queue::", "src.queue.legacy::")
    rows[0], rows[1], rows[3], rows[-1] = rows[-1], rows[3], rows[0], rows[1]
    entry = "src/queue/__init__.py"
    if source and "FastBus" in source:
        # The indexed import header ends before a later assignment.
        (header,) = chunk_file(parse_python(entry, source.encode()))
        init = unit_from_chunk(asdict(header) | {"chunk_id": header.chunk_id("ns")})
        assert init.end_line == 2 and "Bus = FastBus" not in init.body
        init.via = "both"
        rows.append(init)
    checked = []

    async def resolve(
        _repo: Any, org: str, ns: str, state: _SearchState, plan: public_import.RankedSources
    ) -> str | None:
        assert (org, ns) == ("o", "ns") and state is st
        assert plan.packages == {entry} and plan.modules == {path}
        assert {"queue.py", "src/queue.py", "src/queue/Bus.py"} <= plan.shadows
        checked.append(True)
        if source is None:
            return None
        module = _module_text(rows, path) + tail if tail is not None else "class Bus: pass\n"
        return plan.match({entry: source, path: module})

    monkeypatch.setattr(public_import, "_ranked_export", resolve)
    result = await _place(st, rows, _PAIR, [])
    assert checked == [True]
    if verified:
        assert result[2].unit_id == "Bus.accepts"
    else:
        assert result is rows and not st.body_group


@pytest.mark.parametrize("path", ["queue.py", "src/queue.py"])
@pytest.mark.parametrize(
    ("parent", "tail", "verified"),
    [
        ("", None, False),
        ("", "Bus = FastBus\n", False),
        ("", "Bus.complete = FastBus.complete\n", False),
        ("", "", True),
        ("class Base: pass", "", True),
        (
            "import typing as types\nfrom abc import ABC as Root\n"
            "T = types.TypeVar('T')\nclass Base(types.Generic[T], Root): pass",
            "",
            True,
        ),
        ("from other import ABC as Base", "", False),
        ("class Base:\n    def __getattribute__(self, name): return lookup(name)", "", False),
        ("class Base:\n    __new__ = factory", "", False),
        ("class Root:\n    __getattribute__ = lookup\nclass Base(Root): pass", "", False),
    ],
)
async def test_a_direct_module_must_still_bind_the_class_and_its_methods(
    monkeypatch: pytest.MonkeyPatch, path: str, parent: str, tail: str | None, verified: bool
) -> None:
    source = (
        "from fast import FastBus\n\n"
        f"{parent}\n\n"
        f"class Bus{'(Base)' if parent else ''}:\n"
        "    def __init__(self, values): self.values = values\n"
        "    def accepts(self, name): return name in self.values\n"
        "    def complete(self, prefix): return list(self.values)\n\n"
    ) + (tail or "")
    parts = {}
    for unit in _chunks(path, source):
        assert "Bus = FastBus" not in unit.body
        if unit.kind == "file_header" or "::Bus" in unit.symbol:
            parts[unit.symbol.rpartition("::")[2]] = unit
    rows = [
        parts["complete"],
        parts["Bus"],
        *_other(),
        parts["accepts"],
        parts["__init__"],
        parts[""],
    ]
    _direct_export(monkeypatch, path, source if tail is not None else None)
    st = _state()
    ranked = await _place(st, rows, _PAIR, [])
    if verified:
        assert ranked[2] is parts["accepts"]
    else:
        assert ranked is rows and not st.body_group


@pytest.mark.parametrize("path", ["src/queue.py", "lib/queue/__init__.py"])
async def test_the_qualifier_can_match_a_competing_module(path: str) -> None:
    rows, st = _bus(), _state()
    for row in rows:
        if row.path == "src/queue.py":
            row.path = "src/queue/legacy.py"
            row.symbol = row.symbol.replace("src.queue::", "src.queue.legacy::")
    rows[0], rows[1], rows[3], rows[-1] = rows[-1], rows[3], rows[0], rows[1]
    alternative = CodeUnit(
        unit_id="other-package",
        path=path,
        start_line=1,
        end_line=1,
        body="from current import Bus\n",
        via="both",
    )
    assert await _place(st, rows, _PAIR, [alternative]) is rows
    assert not st.body_group


async def test_a_costlier_initializer_cannot_move_ahead_of_a_ranked_getter() -> None:
    source = """class Table:
    def __init__(self, values, *, source):
        self.rows = tuple(values)
        self.source = source
    def __getitem__(self, key): return self.rows[key]
"""
    helpers = """def parse(data): return list(data)
def build(data): return data
def f(): pass
def g(): pass
"""
    chunks = _chunks("src/util.py", helpers) + _chunks("src/table.py", source)
    parts = {u.symbol.rpartition("::")[2]: u for u in chunks}
    getter, init = parts["__getitem__"], parts["__init__"]
    init.description = "Stores every row and retains the source list. " * 22
    rows = [parts["parse"], parts["build"], parts["Table"], parts["f"], parts["g"], getter, init]
    cap = 602
    assert budget_units(rows[:6], cap)[0][-1].body == getter.body
    assert len(budget_units([*rows[:3], init, getter], cap)[0]) == 4
    st = _state()
    ranked = await _place(st, rows, _INDEX, [])
    await _serve(st, ranked, _INDEX, top_k=6, cap=cap)
    assert any(u.unit_id == getter.unit_id and u.body == getter.body for u in st.result.units)
    assert st.body_group == (getter.unit_id, init.unit_id)


@pytest.mark.parametrize(("first", "second"), [("accepts", "complete"), ("complete", "accepts")])
async def test_either_named_call_can_lead_on_a_short_page(
    monkeypatch: pytest.MonkeyPatch, first: str, second: str
) -> None:
    bus = _bus()
    _direct_export(monkeypatch, "src/queue.py", _module_text(bus, "src/queue.py"))
    parts = {u.unit_id: u for u in bus}
    head, tail = parts["Bus." + first], parts["Bus." + second]
    tail.description = "A detailed description of the second operation. " * 20
    rows = [head, parts["Bus"], *_other(3), tail, parts["Bus.__init__"], parts["Bus.check"]]
    st = _state()
    ranked = await _place(st, rows, _PAIR, [])
    assert st.body_group == (head.unit_id, tail.unit_id)
    assert ranked[0] is head and ranked[2] is tail
    cap = max(budget_units(rows[:3], 0, bodies=mode)[1] for mode in ("none", "auto"))
    assert budget_units(rows[:3], cap)[0][0].body == head.body
    await _serve(st, ranked, _PAIR, top_k=3, cap=cap)
    assert st.result.units[0].body == head.body


@pytest.mark.parametrize("top_k", [3, 5, 6, SEARCH_MAX_RESULTS])
async def test_a_constructed_receiver_keeps_its_ranked_initializer(top_k: int) -> None:
    query = (
        "I make `bus = EventBus(['A', 'B'])`. What does the initializer store? "
        "What does `bus.accepts('a')` return? What does `bus.complete('b')` return?"
    )
    source = """class EventBus:
    def __init__(self, values): self.values = tuple(values)
    def accepts(self, name): return name in self.values
    def complete(self, prefix): return [v for v in self.values if v.startswith(prefix)]
"""
    parts = {u.symbol.rpartition("::")[2]: u for u in _chunks("src/queue.py", source)}
    init = parts["__init__"]
    others = _other(max(2, top_k - 3))
    if top_k > 5:
        # A cheaper replacement can keep the later result and still supply the method.
        others[-1].signature = "def format_row(default=" + repr("x" * 200) + ")"
    rows = [parts["complete"], parts["EventBus"], *others, parts["accepts"]]
    rows.insert(top_k - 1, init)
    st = _state()
    ranked = await _place(st, rows, query, [])
    assert ranked[top_k - 1] is init
    if top_k != 5:
        assert st.direct_sources and init.unit_id in st.direct_sources[1]
        assert parts["accepts"] in ranked[:5]
    cap = max(budget_units(rows[:top_k], 0, bodies=mode)[1] for mode in ("none", "auto"))
    assert budget_units(rows[:top_k], cap)[0][-1].body == init.body
    await _serve(st, ranked, query, top_k=top_k, cap=cap)
    assert st.result.units[top_k - 1].body == init.body


@pytest.mark.parametrize("left_ms", [40, 1_000])
async def test_a_full_prefix_never_spends_the_import_budget(
    monkeypatch: pytest.MonkeyPatch, left_ms: int
) -> None:
    rows, st = _bus(), _state()
    rows[0], rows[1], rows[4], rows[-1] = rows[-1], rows[4], rows[1], rows[0]
    assert rows[4].unit_id == "Bus" and rows[11].unit_id == "Bus.accepts"
    st.result.budget = Budget(ms=left_ms, started=0)
    monkeypatch.setattr(Budget, "left_ms", lambda _: left_ms)
    monkeypatch.setattr(public_import, "_remaining_seconds", lambda limit: limit)
    verify = AsyncMock(return_value=None)
    monkeypatch.setattr(public_import, "_verified_symbol", verify)
    assert await _place(st, rows, _PAIR, []) is rows
    assert not st.result.partial and not st.body_group
    verify.assert_not_awaited()


@pytest.mark.parametrize("top_k", [5, 6, SEARCH_MAX_RESULTS])
async def test_a_tight_budget_keeps_a_ranked_operation_or_later_explicit_call(top_k: int) -> None:
    rows, st = _index(), _named("other1")
    if top_k == 5:
        rows[4], rows[-1] = rows[-1], rows[4]
    else:
        rows = [rows[1], rows[2], *_other(top_k - 1)[2:], rows[0], rows[5], rows[-1]]
        rows[0].via = "both"
        assert rows[top_k - 1].symbol.endswith("::parse")
    _, cap = budget_units(rows[:top_k], 0, bodies="none")
    before, _ = budget_units(rows[:top_k], cap)
    assert all(u.body and not u.elided for u in before)
    ranked = await _place(st, rows, _INDEX, [])
    await _serve(st, ranked, _INDEX, top_k=top_k, cap=cap)
    assert st.result.units == before


@pytest.mark.parametrize("cheap_body", [True, False])
async def test_a_later_input_can_keep_its_body_when_the_new_cards_cost_less(
    cheap_body: bool,
) -> None:
    rows, st = _index(), _named("other1")
    rows = [rows[1], rows[2], *_other(5)[2:], rows[0], rows[5], rows[-1]]
    rows[0].via = "both"
    rows[3].symbol = "util3::" + "x" * 50
    rows[5].body = "def parse(data): return " + repr("x" * 150) + "\n"
    if not cheap_body:
        rows[3].body = "def work(): return " + repr("x" * 360) + "\n"
        rows[4].body = rows[3].body
    moved = [*rows[:2], *rows[-2:], rows[2], rows[5]]
    _, cap = budget_units(rows[:6], 0, bodies="none")
    assert budget_units(moved, 0, bodies="none")[1] < cap
    ranked = await _place(st, rows, _INDEX, [])
    if cheap_body:
        assert not budget_units(rows[:6], cap)[0][-1].elided
        assert budget_units(moved, cap, body_group=(0, 1, 5))[0][-1].elided
        assert ranked is rows
    else:
        assert ranked[:6] == moved


async def test_a_named_input_in_the_last_slot_keeps_the_full_prefix() -> None:
    rows, st = _index(), _named("other1")
    rows[:5] = [*rows[1:5], rows[0]]
    assert rows[4].symbol.endswith("::parse")
    assert await _place(st, rows, _INDEX, []) is rows
    assert not st.body_group


@pytest.mark.parametrize("hidden", [False, True])
@pytest.mark.parametrize(
    "source",
    [
        "from .current import Bus\n",
        "from .legacy import Bus\nBus.accepts = replacement\n",
        "from .legacy import Bus\nBus.__getattribute__ = lookup\n",
    ],
)
async def test_the_package_can_export_a_different_class(hidden: bool, source: str) -> None:
    rows, st = _bus(), _state()
    for row in rows:
        if row.path == "src/queue.py":
            row.path = "src/queue/legacy.py"
            row.symbol = row.symbol.replace("src.queue::", "src.queue.legacy::")
    rows[0], rows[1], rows[3], rows[-1] = rows[-1], rows[3], rows[0], rows[1]
    init = CodeUnit(
        unit_id="export",
        path="src/queue/__init__.py",
        start_line=1,
        end_line=len(source.splitlines()),
        body=source,
        via="both",
    )
    if not hidden:
        rows.insert(4, init)
    assert await _place(st, rows, _PAIR, [init] if hidden else []) is rows
    assert not st.body_group


@pytest.mark.parametrize("i", [2, 5, 9])
@pytest.mark.parametrize("hidden", [True, False])
async def test_competing_source_cannot_identify_a_binding(i: int, hidden: bool) -> None:
    rows, st = _index(), _named("other1")
    other = rows[i].model_copy(update={"unit_id": "duplicate"})
    if not hidden:
        rows.append(other)
    assert await _place(st, rows, _INDEX, [other] if hidden else []) is rows
    assert not st.body_group


@pytest.mark.parametrize(
    "part",
    ["owner", "factory", "header", "hook", "duplicate", "write", "prefix", "outside", "partial"],
)
async def test_conflicting_declarations_keep_the_order(part: str) -> None:
    rows, st = _bus(), _named("Bus")
    hidden: list[CodeUnit] = []
    if part in {"owner", "factory"}:
        hidden.append(
            rows[1].model_copy(
                update={
                    "unit_id": "replacement",
                    "symbol": "src.other::Bus",
                    "path": "src/other.py",
                    "kind": "function" if part == "factory" else "class_skeleton",
                }
            )
        )
    elif part == "header":
        rows[1].body = rows[1].body.replace("class Bus:", "class Bus(metaclass=Factory):")
    elif part == "hook":
        rows[1].body += "    def __getattribute__(self, name): pass\n"
        rows[1].end_line += 1
    elif part == "duplicate":
        hidden.append(
            rows[-3].model_copy(update={"unit_id": "replacement", "symbol": rows[-3].symbol + "#2"})
        )
    elif part == "write":
        rows[-2].body = rows[-2].body.replace("self.values =", "self.accepts =")
    elif part == "prefix":
        rows[-3].body = "    @staticmethod\n" + rows[-3].body
    elif part == "outside":
        rows[-3].end_line = rows[1].end_line + 1
    else:
        rows[-3].elided = True
    assert await _place(st, rows, _DECORATOR, hidden) is rows
    assert not st.body_group and not st.direct_sources


@pytest.mark.parametrize("available", [True, False])
async def test_an_expired_budget_leaves_the_page_untouched(available: bool) -> None:
    st, rows = _state(), _index()
    st.result.budget = Mock(
        partial=False, allows=Mock(return_value=available), left_ms=Mock(return_value=0)
    )
    assert await _place(st, rows, _INDEX, []) is rows
    assert not st.body_group and not st.direct_sources


async def test_a_short_page_keeps_the_earlier_source() -> None:
    rows, st = _index(), _named("other1")
    rows[0].body = "def parse(data): return " + repr("x" * 700) + "\n"
    ranked = await _place(st, rows, _INDEX, [])
    assert ranked is not rows
    cards, _ = budget_units(rows[:5], 0, bodies="none")
    cap = sum(map(estimate_unit_tokens, [rows[0], *cards[1:]]))
    assert budget_units(rows[:5], cap)[0][0].body
    assert budget_units(ranked[:5], cap, body_group=(3, 4))[0][0].elided
    await _serve(st, ranked, _INDEX, top_k=5, cap=cap)
    assert all(u.body for u in st.result.units[:3])
    assert [u.unit_id for u in st.result.units[:3]] == [u.unit_id for u in rows[:3]]


async def test_a_read_already_on_the_page_keeps_its_slot() -> None:
    st, rows = _state(), _index()
    rows[3], rows[-1] = rows[-1], rows[3]
    query = "With `values = Table([1, 2], source=data)`, what does `values[2]` return?"
    ranked = await _place(st, rows, query, [])
    assert ranked[:4] == rows[:4]
    assert st.body_group == ("Table.__getitem__", "Table.__init__")
    assert ranked[4].unit_id == "Table.__init__"
