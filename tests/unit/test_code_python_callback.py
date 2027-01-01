"""A Python decorator can pass an optional class method to its wrapper."""

from __future__ import annotations

from typing import Any, cast
from unittest.mock import Mock

import pytest

from server.code.app.search.python_callback import place_python_callback
from server.code.app.search.serve import _serve_page
from server.code.app.search.state import CodeSearchResult, _SearchState
from server.code.app.search.window import _order_window
from server.code.domain.units import CodeUnit, budget_units

_QUERY = (
    "A function uses @capture(writer=Writer(), details=True). "
    "What does send_summary() return for length and count?"
)
_FACTORY = """def capture(writer, *, details=False):
    def decorate(send):
        summarize = Snapshot.collect if details else None
        return wrap(send, writer, summarize)
    return decorate
"""
_METHOD = """    @classmethod
    def collect(cls, batch):
        return cls(batch.length, batch.count)
"""


def _unit(name: str, start: int, source: str, kind: str = "function") -> CodeUnit:
    return CodeUnit(
        unit_id=name,
        path="src/stream.py",
        symbol=f"src.stream::{name}",
        body=source,
        start_line=start,
        end_line=start + len(source.splitlines()) - 1,
        kind=kind,
        via="both",
    )


def _case() -> tuple[list[CodeUnit], _SearchState]:
    outline = _unit(
        "Snapshot",
        1,
        "class Snapshot(NamedTuple):\n    length: int\n    count: int\n"
        "    @classmethod\n    def collect(cls, batch):\n    # … body elided …\n",
        "class_skeleton",
    )
    rows = [
        _unit("capture", 10, _FACTORY),
        _unit("encode", 20, "def encode(data): return data"),
        _unit("Reader::__call__", 30, "    def __call__(self): return self.read()"),
        _unit(
            "Sender::send_summary", 40, "    def send_summary(self): return self.report(self.data)"
        ),
        _unit("Sender::__call__", 50, "    def __call__(self): return self.send()"),
        outline,
        _unit("Snapshot::collect", 4, _METHOD),
    ]
    for i, row in enumerate(rows, 1):
        row.vector_rank = i
        row.score = 1 / i
    state = _SearchState(
        CodeSearchResult(),
        {"named_definitions": 1},
        "m",
        None,
        False,
        "issue",
        "hybrid",
        True,
        True,
        fusion_signals=True,
        definition_rows=[dict(chunk_id=rows[0].unit_id, symbol_ids=[rows[0].symbol])],
    )
    return rows, state


@pytest.mark.parametrize("query", [_QUERY, _QUERY.replace("writer=Writer()", "sink")])
def test_callback_and_field_order_keep_the_named_method_and_its_call(query: str) -> None:
    rows, state = _case()
    original = [row.model_copy() for row in rows]
    placed = place_python_callback(state, rows, query, [])
    assert [u.vector_rank for u in placed] == [1, 7, 6, 4, 5, 2, 3]
    assert [u.score for u in placed] == [u.score for u in original]
    assert rows == original


@pytest.mark.parametrize(
    "query",
    [
        _QUERY.replace("details=True", "details=False"),
        _QUERY.replace("details=True", "details=enabled"),
        _QUERY.replace("details=True", "**options"),
        _QUERY.replace("details=True", "details=True, details=False"),
        _QUERY.replace("A function", "After capture(sink, details=False), a function"),
        _QUERY.replace("writer=Writer(), details=True", "writer=Writer(details=True)"),
        _QUERY.replace("length and count", "status"),
        _QUERY.replace("What does", "Where does"),
        _QUERY.replace("@capture", "@other.capture"),
        _QUERY.replace("A function", "The function encode"),
    ],
)
def test_only_explicit_inputs_and_free_slots_can_select_a_callback(query: str) -> None:
    rows, state = _case()
    assert place_python_callback(state, rows, query, []) is rows
    assert not state.body_group


@pytest.mark.parametrize("prefix", ["Build a wrapper.", "@other", "send", ""])
def test_only_the_docstring_can_be_copied_above_the_definition(prefix: str) -> None:
    rows, state = _case()
    source = _FACTORY.replace("    def decorate", '    """Build a wrapper."""\n    def decorate')
    rows[0] = _unit("capture", 10, source)
    rows[0].body = prefix + "\n" + source
    place_python_callback(state, rows, _QUERY, [])
    assert bool(state.body_group) == (prefix in ("", "Build a wrapper."))


@pytest.mark.parametrize(
    "source",
    [
        _FACTORY.replace("if details", "if writer"),
        _FACTORY.replace("send, writer, summarize", "send, writer, None"),
        _FACTORY.replace("def decorate", "details = False\n    def decorate"),
        _FACTORY.replace("decorate(send)", "decorate(Snapshot)"),
        _FACTORY.replace("return decorate", "return other"),
        _FACTORY.replace("return wrap", "summarize = other\n        return wrap"),
    ],
)
def test_only_the_forwarded_class_method_qualifies(source: str) -> None:
    rows, state = _case()
    rows[0] = _unit("capture", 10, source)
    assert place_python_callback(state, rows, _QUERY, []) is rows


@pytest.mark.parametrize("index", [0, 5, 6])
def test_incomplete_or_ambiguous_sources_keep_the_ranking(index: int) -> None:
    rows, state = _case()
    other = rows[index].model_copy(
        update={"unit_id": "another", "symbol": rows[index].symbol + "#2"}
    )
    assert place_python_callback(state, rows, _QUERY, [other]) is rows
    rows[index].elided = True
    assert place_python_callback(state, rows, _QUERY, []) is rows


@pytest.mark.parametrize(
    "source",
    [
        _METHOD.replace("classmethod", "staticmethod"),
        _METHOD.replace("cls(", "Other("),
        _METHOD.replace("return cls(batch.length, batch.count)", "return batch.length"),
        _METHOD.replace("return cls", "cls = Other\n        return cls"),
    ],
)
def test_the_callback_must_return_an_instance_with_the_requested_fields(source: str) -> None:
    rows, state = _case()
    rows[-1] = _unit("Snapshot::collect", 4, source)
    rows[-2].end_line = rows[-1].end_line
    assert place_python_callback(state, rows, _QUERY, []) is rows


@pytest.mark.parametrize(
    "source", ["Snapshot.collect = other", "capture = other", "from alt import *"]
)
def test_module_bindings_can_replace_a_callback(source: str) -> None:
    rows, state = _case()
    assert place_python_callback(state, rows, _QUERY, [_unit("", 60, source, "other")]) is rows


@pytest.mark.parametrize("method", [False, True])
def test_a_direct_wrapper_on_the_page_keeps_its_slot(method: bool) -> None:
    rows, state = _case()
    if method:
        source = _FACTORY.replace("wrap(send, writer, summarize)", "writer.wrap(send, summarize)")
        rows[0] = _unit("capture", 10, source)
        rows[1] = _unit("Writer::wrap", 20, "    def wrap(self, fn, callback): return fn")
    else:
        rows[1] = _unit("wrap", 20, "def wrap(fn, writer, callback): return fn")
    assert place_python_callback(state, rows, _QUERY, []) is rows
    assert not state.body_group


@pytest.mark.parametrize("refill", [False, True])
async def test_every_page_size_keeps_the_same_prefix_and_fits_the_budget(refill: bool) -> None:
    repo = cast(Any, Mock(spec_set=[]))
    rows, _ = _case()
    if refill:
        rows.append(rows[1].model_copy(update={"unit_id": "repeat"}))
    for size in (1, 2, 5, len(rows)):
        _, state = _case()
        ranked = await _order_window(
            repo,
            "o",
            "ns",
            state,
            rows,
            query=_QUERY,
            top_k=size,
            path_prefix="",
            sort_by="score",
            min_fan_in=0,
            exclude_unit_ids=None,
            allow_forwarded=True,
        )
        assert ranked == state.result.pool
        assert [u.vector_rank for u in ranked[:5]] == (
            [1, 2, 3, 4, 5] if refill else [1, 7, 6, 4, 5]
        )
        if size != 5:
            continue
        _, budget = budget_units(ranked[:size], 0, bodies="none")
        await _serve_page(
            repo,
            "o",
            "ns",
            state,
            ranked,
            top_k=size,
            bodies="auto",
            token_budget=budget,
            track_path="",
            embedder=None,
            question=_QUERY,
        )
        assert [u.unit_id for u in state.result.units] == [u.unit_id for u in ranked[:size]]
        assert state.result.tokens_returned <= budget
