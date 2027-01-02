"""Slice operations use the class returned by the named method."""

from __future__ import annotations

from typing import Any, cast
from unittest.mock import Mock

import pytest

from server.code.app.search.python_views import place_python_views
from server.code.app.search.serve import _serve_page
from server.code.app.search.state import _SearchState
from server.code.domain.units import CodeUnit, budget_units
from tests.unit.test_code_python_operations import _other, _type
from tests.unit.test_code_python_protocols import _named
from tests.unit.test_code_related_methods import _order

_QUERY = (
    "I have bag = Bag([2, 5, 9]) and keep part = bag.rows(). "
    "What does part[1:-1] return? After `del part[::-2]`, what remains in bag?"
)


def _rows(*, alias: bool = True) -> list[CodeUnit]:
    cls, init, factory, wrong = _type(
        "Bag",
        4,
        ("__init__", "(self, data): self.data = data"),
        ("rows", "(self): return Rows(self)"),
        ("__delitem__", "(self, key): self.data.remove(key)"),
    )
    docs = '        """' + "Sample usage. " * 60 + '"""\n'
    view, bind, read, delete = _type(
        "Rows",
        40,
        ("__init__", "(self, bag): self.bag = bag"),
        ("__getitem__", f"(self, key):\n{docs}        return self.bag.data[key]"),
        ("__delitem__", f"(self, key):\n{docs}        del self.bag.data[key]"),
    )
    if alias:
        view.body = view.body.partition("    def __delitem__")[0] + "    __delitem__ = drop\n"
        view.end_line = read.end_line + 1
        delete.symbol = "src.queue::drop"
        delete.unit_id = "drop"
        delete.body = delete.body.replace("    def __delitem__", "def drop").replace(
            "        ", "    "
        )
        delete.start_line = 20
        delete.end_line = 20 + delete.body.count("\n") - 1
    rows = [cls, wrong, factory, *_other(), init, bind, view, delete, read]
    for i, u in enumerate(rows, 1):
        u.vector_rank = i
        u.score = 1 / i
    return rows


async def _serve(st: _SearchState, ranked: list[CodeUnit], cap: int) -> list[CodeUnit]:
    await _serve_page(
        cast(Any, Mock(spec_set=[])),
        "o",
        "ns",
        st,
        ranked,
        top_k=5,
        bodies="auto",
        token_budget=cap,
        track_path="",
        embedder=None,
        question=_QUERY,
    )
    assert st.result.tokens_returned <= cap
    return st.result.units


@pytest.mark.parametrize("alias", [True, False])
async def test_returned_class_and_both_operations_share_a_stable_page(alias: bool) -> None:
    rows = _rows(alias=alias)
    original = [u.model_copy() for u in rows]
    order: list[str] = []
    for k in (2, 5, 10):
        st = _named()
        ranked = await _order(st, rows, _QUERY, k=k)
        ids = [u.unit_id for u in ranked]
        assert ids[:5] == [
            "Bag",
            "Bag.rows",
            "Rows",
            "Rows.__getitem__",
            "drop" if alias else "Rows.__delitem__",
        ]
        assert tuple(ids[:5]) == st.body_group
        assert sorted(ids) == sorted(u.unit_id for u in rows)
        assert not order or order == ids
        assert st.result.pool == ranked
        assert [u.score for u in ranked] == sorted((u.score for u in ranked), reverse=True)
        order = ids
    assert rows == original


async def test_tight_page_keeps_both_classes_and_the_executable_lines() -> None:
    rows = _rows()
    st = _named()
    ranked = await _order(st, rows, _QUERY)
    _, full = budget_units(ranked[:5], 0)
    served = await _serve(st, ranked, full - 1)
    assert len(served) == 5 and all(u.body and not u.elided for u in served)
    assert "class Bag" in served[0].body and "return Rows(self)" in served[1].body
    assert "__delitem__ = drop" in served[2].body
    assert "return self.bag.data[key]" in served[3].body
    assert "del self.bag.data[key]" in served[4].body
    windows = [u for u in served if u.granularity == "window"]
    assert len(windows) == 1
    window = windows[0]
    source = next(u for u in rows if u.unit_id == window.unit_id)
    assert window.start_line == window.end_line == source.end_line
    assert window.body == source.body.splitlines(keepends=True)[-1]
    assert not window.description and not window.signature
    assert all(u.granularity == "unit" for u in await _serve(st, ranked, full))


@pytest.mark.parametrize(
    "query",
    [
        _QUERY.replace("part = bag.rows()", "part = other.rows()"),
        _QUERY.replace("bag.rows()", "bag.rows().copy()"),
        _QUERY.replace("bag.rows()", "bag.rows() and other"),
        _QUERY.replace("bag.rows()", "bag.rows(3)"),
        _QUERY.replace("bag = Bag", "second, bag = Bag"),
        _QUERY.replace("and keep", "from unrelated and keep"),
        _QUERY.replace("and keep", "or other and keep"),
        _QUERY.replace("Bag([2, 5, 9])", "Bag()"),
        _QUERY.replace("What does", "part = other. What does"),
        _QUERY.replace("What does", "bag.rows = other. What does"),
        _QUERY.replace("part[1:-1]", "part[1]"),
        _QUERY.replace("part[1:-1]", "'part[1:-1]'"),
        _QUERY.replace("part[1:-1]", "part[1:-1] = []"),
        _QUERY.replace("part[::-2]", "bag[::-2]"),
        _QUERY.replace("del part[::-2]", "del part[::-2].attr"),
        _QUERY.replace("del part[::-2]", "del part[::-2]; mutate()"),
        _QUERY.replace("del part[::-2]", "del part[0]"),
        _QUERY.replace("del part[::-2]", "part[::-2]"),
        _QUERY.replace("remains in bag?", "calls Bag.rows()?"),
    ],
)
def test_two_slices_must_refer_to_one_unambiguous_result(query: str) -> None:
    rows = _rows()
    st = _named()
    assert place_python_views(st, rows, query, []) is rows
    assert not st.body_group and not st.direct_sources and not st.go_result_windows


@pytest.mark.parametrize(
    ("key", "before", "after"),
    [
        ("Bag.rows", "Rows(self)", "Rows(self.data)"),
        ("Bag.rows", "Rows(self)", "Rows(self) if self.data else None"),
        ("Bag.rows", "Rows(self)", "Rows(self).copy()"),
        ("Bag.rows", "(self)", "(self, *, size)"),
        ("Bag", "    def rows", "    @property\n    def rows"),
        ("Bag.__init__", "self.data = data", "self.rows = data"),
        ("Rows", "class Rows:", "class Rows(Unknown):"),
        (
            "Rows",
            "    def __getitem__",
            "    def __getattribute__(self, key): pass\n    def __getitem__",
        ),
        ("Rows", " = drop", " = another"),
        ("Rows", " = drop", " = drop\n    __delitem__ = other"),
        ("Rows", " = drop", " = drop\n    drop = other"),
        ("Rows.__init__", "self.bag = bag", "self.__delitem__ = bag.remove"),
        ("Rows.__init__", "self.bag = bag", "replace(self)"),
        ("Rows.__getitem__", "return self.bag.data[key]", "self.__delitem__ = other"),
        ("Rows.__getitem__", "return self.bag.data[key]", "mutate(self)"),
        ("Rows.__getitem__", "return self.bag.data[key]", "self.prepare()"),
        ("drop", "def drop", "    def drop"),
    ],
)
def test_unknown_dispatch_preserves_the_ranking(key: str, before: str, after: str) -> None:
    rows = _rows()
    unit = next(u for u in rows if u.unit_id == key)
    assert before in unit.body
    unit.body = unit.body.replace(before, after, 1)
    st = _named()
    assert place_python_views(st, rows, _QUERY, []) is rows
    assert not st.body_group and not st.result.score_explanation_extra


@pytest.mark.parametrize(
    "binding",
    ["    items = Descriptor()", "    @property\n    def items(self): pass"],
)
def test_a_slice_read_can_invoke_a_descriptor_before_deletion(binding: str) -> None:
    rows = _rows()
    view = next(u for u in rows if u.unit_id == "Rows")
    view.body += binding + "\n"
    view.end_line += binding.count("\n") + 1
    read = next(u for u in rows if u.unit_id == "Rows.__getitem__")
    read.body = read.body.replace("self.bag.data[key]", "self.items[key]")
    st = _named()
    assert place_python_views(st, rows, _QUERY, []) is rows
    assert not st.body_group


def _fragment(body: str, line: int) -> CodeUnit:
    return CodeUnit(
        unit_id="fragment",
        path="src/queue.py",
        kind="other",
        symbol="",
        start_line=line,
        end_line=line,
        body=body,
        via="vector",
    )


def test_only_the_same_declaration_can_also_supply_a_standalone_header() -> None:
    rows = _rows()
    head = rows[0]
    head.body = head.body.replace("class Bag:", "class Bag(dict):")
    header = _fragment("class Bag(dict):\n", head.start_line)
    rows.append(header)
    assert place_python_views(_named(), rows, _QUERY, []) is not rows
    header.start_line += 1
    header.end_line += 1
    assert place_python_views(_named(), rows, _QUERY, []) is rows


def test_a_split_class_and_imported_view_base_supply_visible_bindings() -> None:
    rows = _rows()
    root = rows[0]
    root.body = root.body.replace("class Bag:", "class Bag(dict):")
    first, _, last = root.body.partition("    def rows")
    tail = root.model_copy(
        update={
            "unit_id": "tail",
            "body": "# … continued from class Bag(dict):\n    def rows" + last,
            "start_line": root.start_line + 2,
        }
    )
    root.body = first
    root.end_line = tail.start_line - 1
    view, read = _type(
        "Rows",
        40,
        ("__getitem__", "(self, key): return self._mapping.data[key]"),
        base="ValuesView, Sequence",
    )
    view.body += "    __delitem__ = drop\n"
    view.end_line += 1
    rows = [u for u in rows if not u.unit_id.startswith("Rows")]
    rows.extend([view, read])
    helper = next(u for u in rows if u.unit_id == "drop")
    helper.body = helper.body.replace("self.bag", "self._mapping")
    query = _QUERY.replace("and keep", "from queue and keep")
    assert place_python_views(_named(), rows, query, [tail]) is rows
    rows.append(_fragment("from collections.abc import ValuesView, Sequence\n", 1))
    st = _named()
    assert place_python_views(st, rows, query, [tail]) is not rows
    assert st.body_group == ("Bag", "Bag.rows", "Rows", "Rows.__getitem__", "drop")
    tail.start_line += 1
    assert place_python_views(_named(), rows, query, [tail]) is rows


@pytest.mark.parametrize(
    "replacement",
    [
        "Rows = Base",
        "Rows.__getitem__ = other",
        "Bag.rows = other",
        "drop = other",
        "from another import drop",
        "from another import *",
    ],
)
def test_a_visible_module_rebinding_invalidates_the_chain(replacement: str) -> None:
    rows = [*_rows(), _fragment(replacement, 32)]
    assert place_python_views(_named(), rows, _QUERY, []) is rows


@pytest.mark.parametrize("key", ["Bag.rows", "Rows", "Rows.__getitem__", "drop", "Rows.__init__"])
def test_missing_or_repeated_source_cannot_verify_a_view(key: str) -> None:
    rows = _rows()
    source = next(u for u in rows if u.unit_id == key)
    copy = source.model_copy(update={"unit_id": "second"})
    assert place_python_views(_named(), rows, _QUERY, [copy]) is rows
    source.path = "other.py"
    assert place_python_views(_named(), rows, _QUERY, []) is rows


async def test_supporting_cards_cannot_hide_an_affordable_direct_source() -> None:
    rows = _rows()
    for u in rows:
        if u.unit_id in ("Rows", "drop", "Rows.__getitem__"):
            u.description = "Details. " * 40
    _, cap = budget_units(rows[:5], 0)
    st = _named()
    ranked = place_python_views(st, rows, _QUERY, [])
    assert st.direct_sources is not None
    served = await _serve(st, ranked, cap)
    assert [u.unit_id for u in served] == [u.unit_id for u in ranked[: len(served)]]
    assert {"Bag", "Bag.rows"} <= {u.unit_id for u in served if u.body and not u.elided}


def test_another_named_method_retains_its_slot() -> None:
    rows = _rows()
    alternate = _type("Other", 60, ("rows", "(self): return self.items"))
    rows.extend(alternate)
    assert place_python_views(_named(), rows, _QUERY, []) is rows


def test_a_second_definition_can_be_outside_the_ranked_pool() -> None:
    rows = _rows()
    st = _named()
    st.definition_rows[0]["ambiguous_scope"] = True
    assert place_python_views(st, rows, _QUERY, []) is rows
    assert not st.body_group


@pytest.mark.parametrize(
    ("method", "before", "attribute"),
    [
        ("Bag.__init__", "self.data = data", "Bag.rows"),
        ("Rows.__getitem__", "return self.bag", "Rows.__delitem__"),
    ],
)
@pytest.mark.parametrize("call", ["install()", "setup = install; setup()"])
def test_a_module_function_can_change_dispatch_without_the_receiver(
    method: str, before: str, attribute: str, call: str
) -> None:
    rows = _rows()
    unit = next(u for u in rows if u.unit_id == method)
    assert before in unit.body
    unit.body = unit.body.replace(before, call + "; " + before)
    rows.append(
        CodeUnit(
            unit_id="install",
            path=unit.path,
            kind="function",
            symbol="src.queue::install",
            start_line=12,
            end_line=12,
            body=f"def install(): {attribute} = other\n",
            via="both",
        )
    )
    st = _named()
    assert place_python_views(st, rows, _QUERY, []) is rows
    assert not st.body_group


def test_each_assignment_and_slice_can_be_inline_code() -> None:
    query = (
        "I set `bag = Bag(['part', 'bag'])`. I save `part = bag.rows()`. "
        "What does `part[:2]` return? If I run `del part[1:]`, what remains in bag?"
    )
    rows = _rows()
    st = _named()
    assert place_python_views(st, rows, query, []) is not rows
    assert st.body_group[-2:] == ("Rows.__getitem__", "drop")


def _setup(source: str, *, base: str = "") -> list[CodeUnit]:
    rows = _rows()
    root = rows[0]
    if base:
        root.body = root.body.replace("class Bag:", f"class Bag({base}):")
    init = next(u for u in rows if u.unit_id == "Bag.__init__")
    init.body = "    def __init__(self, data): self.data = data; self.setup()\n"
    _, setup, reset = _type(
        "Bag",
        root.end_line,
        ("setup", f"(self): {source}"),
        ("reset", "(self): self.rows = self.data.copy"),
    )
    root.body += "    def setup(self):\n    def reset(self):\n    clear = reset\n"
    root.end_line += 3
    return [*rows, setup, reset]


@pytest.mark.parametrize(
    "source",
    [
        "configure(self)",
        "alias = self; configure(alias)",
        "configure(Bag)",
        "configure(Rows)",
        "configure(type(self))",
        "callback = self.clear; callback()",
        "self.clear()",
        "self.unknown()",
        "self[0] = self.data",
        "self.reset()",
    ],
)
def test_a_constructor_helper_can_replace_the_view_method(source: str) -> None:
    rows = _setup(source)
    rows.append(
        CodeUnit(
            unit_id="configure",
            path=rows[0].path,
            kind="function",
            symbol="src.queue::configure",
            start_line=12,
            end_line=12,
            body="def configure(target): target.rows = target.data.copy\n",
            via="both",
        )
    )
    st = _named()
    assert place_python_views(st, rows, _QUERY, []) is rows
    assert not st.body_group and not st.direct_sources


@pytest.mark.parametrize("statement", ["    switch = property(reset)", "    switch = Descriptor()"])
def test_a_helper_can_trigger_a_descriptor_without_calling_it(statement: str) -> None:
    rows = _setup("self.switch")
    rows[0].body += statement + "\n"
    rows[0].end_line += 1
    assert place_python_views(_named(), rows, _QUERY, []) is rows


def test_builtin_mapping_calls_require_the_original_dispatch() -> None:
    rows = _setup("dict.update(self, {}); self.size = len(self)", base="dict")
    assert place_python_views(_named(), rows, _QUERY, []) is not rows
    rows.append(_fragment("len = configure", 1))
    assert place_python_views(_named(), rows, _QUERY, []) is rows


def test_verify_the_helper_behind_a_class_alias_before_placing_the_view() -> None:
    rows = _setup("self.clear()")
    reset = next(u for u in rows if u.unit_id == "Bag.reset")
    reset.body = "    def reset(self): self.data.reverse()\n"
    assert place_python_views(_named(), rows, _QUERY, []) is not rows
    patched = [*rows, _fragment("Bag.clear = configure", 25)]
    assert place_python_views(_named(), patched, _QUERY, []) is patched
    reset.body = "    def reset(self): configure(self)\n"
    assert place_python_views(_named(), rows, _QUERY, []) is rows


@pytest.mark.parametrize(
    "source",
    [
        "len = configure; len(self)",
        "dict = proxy; dict.update(self, {})",
        "dict.__setitem__(self, 0, self)",
        "dict.update(self, {}); configure(self)",
        "hasattr = configure; hasattr(self, 'data')",
        "return self",
    ],
)
def test_builtin_uses_cannot_hide_another_escape(source: str) -> None:
    rows = _setup(source, base="dict")
    assert place_python_views(_named(), rows, _QUERY, []) is rows


def test_mapping_hooks_can_intercept_an_implicit_read() -> None:
    rows = _setup("self.empty = not self", base="dict")
    assert place_python_views(_named(), rows, _QUERY, []) is not rows
    rows[0].body += "    __bool__ = reset\n"
    rows[0].end_line += 1
    assert place_python_views(_named(), rows, _QUERY, []) is rows


def test_a_descriptor_can_change_the_target_of_a_chained_call() -> None:
    rows = _setup("self.clear()")
    reset = next(u for u in rows if u.unit_id == "Bag.reset")
    reset.body = "    def reset(self): self.data.reverse()\n"
    rows[0].body = rows[0].body.replace("    def reset", "    @wrap\n    def reset")
    assert place_python_views(_named(), rows, _QUERY, []) is rows
