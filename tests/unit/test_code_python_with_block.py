"""Keep the method observed inside or after a with block with its cleanup."""

from __future__ import annotations

from typing import Any, cast
from unittest.mock import Mock

import pytest

from server.code.app.search.related_methods import place_python_operations
from server.code.app.search.serve import _serve_page
from server.code.domain.units import CodeUnit, budget_units, estimate_unit_tokens
from tests.unit.test_code_python_context_manager import _chunks
from tests.unit.test_code_python_operations import _other
from tests.unit.test_code_related_methods import _order, _state

_SOURCE = """from contextlib import contextmanager

class Router:
    def __init__(self):
        self.table = {}
        self.waiting = False

    @contextmanager
    def paused(self):
        self.waiting = True
        try:
            yield
        finally:
            self.waiting = False

    @contextmanager
    def temporary(self, fn, channel):
        self.watch(fn, channel)
        try:
            yield None
        finally:
            self.clear(fn)

    def watch(self, fn, channel=None):
        self.table[fn, channel] = fn

    def clear(self, fn, channel=None):
        self._remove(fn, channel)
        if "logger" in self.__dict__:
            self.logger.info("removed")

    def _remove(self, fn, channel):
        self.table.pop((fn, channel), None)

    def emit(self, item, /, *, limit=None):
        if self.waiting:
            return 0
        return len(self.table)
"""
_NESTED = (
    "My outer routine and a helper both use `with bus.paused():` on the same router. "
    "I registered a callback with `bus.watch(note)`. What does `bus.emit(item)` return "
    "inside the helper? What does it return after the helper exits, while the caller "
    "is still in its own `with` block?"
)
_FAILURE = (
    "I call bus.watch(note, channel='a') on a new relay.Router. "
    "I run a test inside `with bus.temporary(note, channel='b'):`. "
    "The test raises LookupError and I catch it outside. How many times will note run "
    "for bus.emit('b') after that? How many times for bus.emit('a')?"
)


def _rows(lead: str, source: str = _SOURCE) -> list[CodeUnit]:
    units = _chunks("src/relay/core.py", source, 6000)
    first = next(u for u in units if u.symbol.endswith(f"::{lead}"))
    setup = next(u for u in units if u.symbol.endswith("::watch"))
    others = _other()
    remaining = [u for u in units if u not in (first, setup)]
    exports = _chunks("src/relay/__init__.py", "from .core import Router\n", 6000)
    for u in exports:
        u.unit_id = "export" + u.unit_id
    return [first, others[0], setup, *others[1:], *remaining, *exports]


@pytest.mark.parametrize(
    ("lead", "query", "names"),
    [
        ("emit", _NESTED, {"emit", "paused", "watch"}),
        ("temporary", _FAILURE, {"temporary", "clear", "_remove", "watch", "emit"}),
    ],
)
async def test_operation_and_cleanup_survive_file_decay_and_retry(
    lead: str, query: str, names: set[str]
) -> None:
    rows = _rows(lead)
    original = [u.model_copy() for u in rows]
    expected = {u.unit_id for u in rows if u.symbol.rpartition("::")[2] in names}
    previous: list[CodeUnit] = []
    for k in (1, 3, 8, 5):
        st = _state()
        ordered = await _order(st, rows, query, k=k)
        assert set(st.body_group + st.supporting_ids) == expected
        assert ordered[0].unit_id == rows[0].unit_id
        assert expected <= {u.unit_id for u in ordered[:5]}
        assert not previous or previous == ordered
        assert st.result.pool == ordered
        previous = ordered
    assert rows == original
    await _serve_page(
        cast(Any, Mock(spec_set=[])),
        "o",
        "ns",
        st,
        ordered,
        top_k=5,
        bodies="auto",
        token_budget=2400,
        track_path="",
        embedder=None,
        question=query,
    )
    assert expected <= {u.unit_id for u in st.result.units if u.body}
    assert st.result.tokens_returned <= 2400


@pytest.mark.parametrize(
    "query",
    [
        _NESTED.replace("bus.emit", "other.emit"),
        _NESTED.replace("bus.paused", "other.paused"),
        _NESTED.replace("bus.watch", "other.watch"),
        _NESTED.replace("paused()", "paused(True)"),
        _NESTED.replace("emit(item)", "emit()"),
        _NESTED.replace("with bus.paused", "async with bus.paused"),
        _NESTED.replace("paused():", "paused() as child:"),
        _NESTED.replace("same router", "same editor"),
        _NESTED.replace("same router", "same editor").replace("emit(item)", "emit('router')"),
        _NESTED.replace("same router", "same editor").replace("bus.", "router."),
        _NESTED.replace("same router", "same other.Router"),
        _NESTED.replace("same router", "same relay.Router") + " What does bus.extra() return?",
        "I set bus = other. " + _NESTED,
        "I set bus.emit = other. " + _NESTED,
        _NESTED + " Which caller uses bus.emit(item)?",
        _NESTED + " What does retry(item) return?",
        _NESTED + " Where is it defined?",
        _NESTED + " Which tests cover this?",
        "Show the tests. " + _NESTED,
        "I use bus.close(). " + _NESTED,
    ],
)
def test_ambiguous_setup_or_another_request_keeps_the_order(query: str) -> None:
    rows, st = _rows("emit"), _state()
    assert place_python_operations(st, rows, query, []) is rows
    assert not st.body_group


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("@contextmanager", "@custom"),
        ("from contextlib", "from another"),
        ("self.clear(fn)", "other.clear(fn)"),
        ("self.clear(fn)", "self.clear(other)"),
        ("self.clear(fn)", "self.clear()"),
        ("self.clear(fn)", "self.clear(fn)\n            self.reset()"),
        ("yield None", "yield None\n            yield None"),
        ("yield None", "return"),
        ("self._remove(fn, channel)", "self._remove = other"),
        ("self._remove(fn, channel)", "self._remove(fn, channel)\n        if fn: self.watch(fn)"),
        ("self._remove(fn, channel)", 'self.__dict__["emit"] = fn'),
        ("self._remove(fn, channel)", "self._remove(other, channel, 1)"),
        ("def clear(self", "@staticmethod\n    def clear(self"),
        ("class Router:", "class Router(Base):"),
        ("self.table = {}", "self.emit = other"),
        ("class Router:", "class Router:\n    def __getattribute__(self, name): return other"),
        ("def emit(self", "def emit(other"),
    ],
)
def test_unverified_cleanup_keeps_the_order(old: str, new: str) -> None:
    rows, st = _rows("temporary", _SOURCE.replace(old, new)), _state()
    assert place_python_operations(st, rows, _FAILURE, []) is rows
    assert not st.body_group


def test_named_setup_keeps_its_earlier_slot_before_file_decay() -> None:
    rows, st = _rows("emit"), _state()
    rows[1], rows[2] = rows[2], rows[1]
    result = place_python_operations(st, rows, _NESTED, [])
    assert result[:2] == rows[:2]
    assert result[2].symbol.endswith("::paused")
    assert st.body_group == (result[0].unit_id, result[2].unit_id)
    assert st.supporting_ids == (result[1].unit_id,)


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ("self.waiting = True", "self.waiting = (yield None)"),
        ("self.waiting = False", "self.other = False"),
        ("self.waiting = False", "other.waiting = False"),
        ("if self.waiting:", "if other.waiting:"),
        ("if self.waiting:", "if True:"),
    ],
)
def test_both_assignments_and_the_operation_use_the_same_field(before: str, after: str) -> None:
    rows, st = _rows("emit", _SOURCE.replace(before, after)), _state()
    assert place_python_operations(st, rows, _NESTED, []) is rows
    assert not st.body_group


def test_a_second_cleanup_method_disables_grouping() -> None:
    rows, st = _rows("temporary"), _state()
    target = next(u for u in rows if u.symbol.endswith("::_remove"))
    other = target.model_copy(update={"symbol": target.symbol + "#2", "unit_id": "shadow"})
    assert place_python_operations(st, rows, _FAILURE, [other]) is rows
    assert not st.body_group


@pytest.mark.parametrize("remaining", [[0], [10, 0]])
def test_expired_budget_does_not_change_the_order(remaining: list[int]) -> None:
    rows, st = _rows("emit"), _state()
    st.result.budget = Mock(left_ms=Mock(side_effect=remaining))
    assert place_python_operations(st, rows, _NESTED, []) is rows
    assert not st.body_group


@pytest.mark.parametrize("lead, query", [("emit", _NESTED), ("temporary", _FAILURE)])
async def test_a_small_page_keeps_cleanup_ahead_of_setup(lead: str, query: str) -> None:
    source = _SOURCE.replace(
        "        self.table[fn,", "        # inputs\n" * 3 + "        self.table[fn,"
    )
    rows, st = _rows(lead, source), _state()
    ordered = await _order(st, rows, query)
    page = ordered[:5]
    cards, _ = budget_units(page, 0, bodies="none")
    needed = {"emit", "paused"} if lead == "emit" else {"emit", "temporary", "clear", "_remove"}
    cap = sum(
        estimate_unit_tokens(u)
        if u.symbol.rpartition("::")[2] in needed
        else min(estimate_unit_tokens(u), estimate_unit_tokens(cards[i]))
        for i, u in enumerate(page)
    )
    await _serve_page(
        cast(Any, Mock(spec_set=[])),
        "o",
        "ns",
        st,
        ordered,
        top_k=5,
        bodies="auto",
        token_budget=cap,
        track_path="",
        embedder=None,
        question=query,
    )
    assert needed <= {u.symbol.rpartition("::")[2] for u in st.result.units if u.body}
    assert st.result.tokens_returned <= cap


def test_a_single_iteration_helper_remains_available_after_the_field_check() -> None:
    source = _SOURCE.replace(
        "        return len(self.table)",
        """        count = 0
        for callback in self.listeners(item):
            callback(item)
            count += 1
        return count

    def listeners(self, item):
        for fn, channel in self.table:
            if channel == item:
                yield fn""",
    )
    rows, st = _rows("emit", source), _state()
    result = place_python_operations(st, rows, _NESTED, [])
    helper = next(u for u in rows if u.symbol.endswith("::listeners"))
    assert helper in result[:5]
    assert helper.unit_id in st.supporting_ids


@pytest.mark.parametrize("invalid", ["elided", "foreign", "missing", "replaced"])
def test_untrusted_source_cannot_supply_a_cleanup_helper(invalid: str) -> None:
    rows, st = _rows("temporary"), _state()
    target = next(u for u in rows if u.symbol.endswith("::_remove"))
    if invalid == "elided":
        target.elided = True
    elif invalid == "foreign":
        target.namespace = "elsewhere"
    elif invalid == "replaced":
        rows.append(
            target.model_copy(
                update=dict(
                    unit_id="replacement", kind="other", symbol="", body="Router._remove = custom\n"
                )
            )
        )
    else:
        rows.remove(target)
    assert place_python_operations(st, rows, _FAILURE, []) is rows
    assert not st.body_group


def test_qualified_decorator_and_a_single_operation() -> None:
    source = _SOURCE.replace("from contextlib import contextmanager", "import contextlib").replace(
        "@contextmanager", "@contextlib.contextmanager"
    )
    query = "I have a Router. Inside `with bus.paused():`, what does bus.emit(item) return?"
    rows, st = _rows("paused", source), _state()
    result = place_python_operations(st, rows, query, [])
    assert [u.symbol.rpartition("::")[2] for u in result[:2]] == ["paused", "emit"]
    assert st.body_group == tuple(u.unit_id for u in result[:2])


@pytest.mark.parametrize("name", ["emit", "watch", "clear", "_remove"])
def test_a_discarded_assignment_can_replace_another_method(name: str) -> None:
    rows, st = _rows("temporary"), _state()
    replacement = rows[0].model_copy(
        update=dict(
            unit_id="hidden",
            kind="other",
            symbol="",
            body=f"Router.{name} = custom\n",
            start_line=80,
            end_line=80,
        )
    )
    assert place_python_operations(st, rows, _FAILURE, [replacement]) is rows
    assert not st.body_group


@pytest.mark.parametrize(
    "query",
    [
        "I use an Editor. Inside `with bus.paused():`, what does `bus.emit(router)` return?",
        "I use an Editor. Inside `with bus.paused():`, what does bus.emit([Router]) return?",
        _FAILURE.replace("relay.Router", "Editor").replace("note,", "router,"),
        _NESTED.replace("same router", "same editor").replace("watch(note)", "watch(router)"),
    ],
)
def test_argument_names_cannot_identify_the_receiver(query: str) -> None:
    rows, st = _rows("emit"), _state()
    assert place_python_operations(st, rows, query, []) is rows
    assert not st.body_group


@pytest.mark.parametrize(
    "prefix",
    [
        "I set Router.emit: Callable = other.",
        "I use `del Router.emit`.",
        "I use `Router.paused: api.Callback[A, B] = other`.",
        "I set Router: type[Base] = other.",
        "I apply `Router.emit |= other`.",
        "I call `setattr(Router, 'emit', other)`.",
    ],
)
def test_replaced_class_or_method_in_the_setup_keeps_the_order(prefix: str) -> None:
    rows, st = _rows("emit"), _state()
    assert place_python_operations(st, rows, f"{prefix} {_NESTED}", []) is rows
    assert not st.body_group


@pytest.mark.parametrize("owner", ["relay.Router", "Router"])
@pytest.mark.parametrize(
    "target", ["clear", "_remove", "__init__", "__getattribute__", "__new__", "__setattr__"]
)
def test_package_replacement_invalidates_the_whole_chain(owner: str, target: str) -> None:
    rows, st = _rows("temporary"), _state()
    header = next(u for u in rows if u.path == "src/relay/__init__.py")
    header.body += f"Router.{target} = custom\n"
    header.end_line += 1
    assert place_python_operations(st, rows, _FAILURE.replace("relay.Router", owner), []) is rows
    assert not st.body_group
