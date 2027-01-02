"""A call on a context manager's result can select a dynamically installed method."""

from __future__ import annotations

from typing import Any, cast
from unittest.mock import Mock

import pytest

from server.code.app.search.related_methods import place_python_operations
from server.code.app.search.serve import _serve_page
from server.code.app.search.state import _SearchState
from server.code.domain.units import CodeUnit, budget_units, estimate_unit_tokens
from tests.unit.test_code_python_operations import _other
from tests.unit.test_code_related_methods import _order, _state

_QUERY = (
    'I use `with Meter.observe(pipe, "send", size=10) as handle:` for an export. '
    "The first handle.send(b'abc') sends one byte. What does the meter record?"
)
_MANAGER = """    @classmethod
    @contextmanager
    def observe(cls, pipe, operation, **options):
        with cls(**options) as meter:
            yield Adapter(meter.bump, pipe, operation)
"""
_INIT = """    def __init__(self, count, pipe, method="recv"):
        if method == "send":
            def send(chunk):
                count(len(chunk))
                return pipe.send(chunk)
            self.attach("send", send)
"""


def _example() -> tuple[_SearchState, list[CodeUnit]]:
    def unit(key: str, file: str, name: str, kind: str, body: str, start: int) -> CodeUnit:
        return CodeUnit(
            unit_id=key,
            path=f"meter/{file}.py",
            symbol=f"meter.{file}::{name}",
            kind=kind,
            body=body,
            start_line=start,
            end_line=start + len(body.splitlines()) - 1,
            via="both",
        )

    owner = unit("owner", "core", "Meter", "class_skeleton", "class Meter:\n" + _MANAGER, 10)
    manager = unit("manager", "core", "Meter::observe", "function", _MANAGER, 11)
    imported = unit("import", "core", "", "other", "from .adapter import Adapter\n", 2)
    wrapper = unit("init", "adapter", "Adapter::__init__", "function", _INIT, 4)
    st = _state()
    st.definition_rows = [
        dict(chunk_id=manager.unit_id, symbol_ids=[manager.symbol], kind="function")
    ]
    st.work["named_definitions"] = 1
    return st, [owner, manager, *_other(), imported, wrapper]


@pytest.mark.parametrize("receiver", ["self", "pipe"])
@pytest.mark.parametrize("separator", ["count, /, pipe", 'count, pipe, method="recv", /'])
def test_positional_only_registration_uses_the_instance(receiver: str, separator: str) -> None:
    st, rows = _example()
    before = 'count, pipe, method="recv"' if separator.endswith("/") else "count, pipe"
    rows[-1].body = _INIT.replace(before, separator).replace("self.attach", f"{receiver}.attach")
    order = place_python_operations(st, rows, _QUERY, [])
    if receiver == "self":
        assert st.body_group == ("manager", "init")
        assert order[2].unit_id == "init"
    else:
        assert order is rows
        assert not st.body_group


async def test_yielded_wrapper_survives_file_decay_and_cursor_retry() -> None:
    order: list[str] = []
    for k in (1, 3, 5, 8):
        st, rows = _example()
        rows[2].symbol = "util0::send"
        result = await _order(st, rows, _QUERY, k=k)
        assert st.body_group == ("manager", "init")
        ids = [r.unit_id for r in result]
        assert ids[:4] == ["owner", "manager", "other0", "init"]
        assert sorted(ids) == sorted(r.unit_id for r in rows)
        assert not order or ids == order
        assert [r.unit_id for r in st.result.pool] == ids
        order = ids


@pytest.mark.parametrize(
    "question",
    [
        _QUERY.replace("handle.send", "other.send"),
        _QUERY.replace("handle.send", "handle.recv"),
        _QUERY.replace("handle.send", "handle = pipe. Then handle.send"),
        _QUERY.replace("handle.send", "handle.flush() and handle.send"),
        _QUERY.replace("handle.send", "other.send(chunk) and handle.send"),
        _QUERY.replace('"send"', "op"),
        _QUERY.replace('pipe, "send"', 'operation="send"'),
        _QUERY.replace("b'abc'", ""),
        _QUERY.replace("handle", "3"),
        _QUERY.replace("with Meter", "async with Meter"),
        "Meter = Old. " + _QUERY,
        "Meter.observe = old. " + _QUERY,
        "After `Meter: type[Base] = Old`, " + _QUERY,
        "After `Meter.observe: Callable = other`, " + _QUERY,
        "After `Meter.observe: api.Callback[A, B] = other`, " + _QUERY,
        "After `del Meter.observe`, " + _QUERY,
        "After `from other import Meter`, " + _QUERY,
        "After `from other import Pipe, Meter`, " + _QUERY,
        "After `from other import (Pipe, Meter)`, " + _QUERY,
        "After `from other import Pipe as P, Other as Meter`, " + _QUERY,
        "After `from other import *`, " + _QUERY,
        "After `import helper, Meter`, " + _QUERY,
        _QUERY + " Show the tests.",
        _QUERY.replace("What does the meter record?", "Which tests call the method?"),
    ],
)
def test_unclear_use_preserves_order(question: str) -> None:
    st, rows = _example()
    assert place_python_operations(st, rows, question, []) is rows
    assert not st.body_group


def test_a_second_import_can_still_name_the_ranked_class() -> None:
    st, rows = _example()
    question = "After `from meter.core import Pipe, Meter`, " + _QUERY
    place_python_operations(st, rows, question, [])
    assert st.body_group == ("manager", "init")


@pytest.mark.parametrize(
    ("index", "old", "replacement"),
    [
        (1, "@contextmanager", "@custom"),
        (1, "operation)", '"send")'),
        (1, "yield", "operation = 'recv'; yield"),
        (1, "yield", "yield None; yield"),
        (-2, ".adapter", ".other"),
        (-1, "method ==", "other =="),
        (-1, 'method="recv"', 'method="recv", *, required'),
        (-1, "if method", 'method = "recv"\n        if method'),
        (-1, 'self.attach("send", send)', 'self.attach("recv", send)'),
        (-1, 'self.attach("send", send)', 'self.attach("send", other)'),
    ],
)
def test_incomplete_chain_preserves_order(index: int, old: str, replacement: str) -> None:
    st, rows = _example()
    rows[index].body = rows[index].body.replace(old, replacement)
    rows[index].end_line = rows[index].start_line + len(rows[index].body.splitlines()) - 1
    assert place_python_operations(st, rows, _QUERY, []) is rows
    assert not st.body_group


@pytest.mark.parametrize("remaining", [[0], [10, 0]])
def test_expired_budget_skips_context_selection(remaining: list[int]) -> None:
    st, rows = _example()
    st.result.budget = Mock(left_ms=Mock(side_effect=remaining))
    assert place_python_operations(st, rows, _QUERY, []) is rows
    assert not st.body_group


@pytest.mark.parametrize("index", [1, -1])
def test_hidden_second_definition_disallows_selection(index: int) -> None:
    st, rows = _example()
    hidden = rows[index].model_copy(
        update={"unit_id": "hidden", "symbol": rows[index].symbol + "#2"}
    )
    assert place_python_operations(st, rows, _QUERY, [hidden]) is rows
    assert not st.body_group


@pytest.mark.parametrize(
    ("file", "body"),
    [
        ("core.py", "Meter = Old"),
        ("core.py", "from other import contextmanager"),
        ("core.py", "contextmanager = custom"),
        ("core.py", "classmethod = custom"),
        ("core.py", "Meter.observe = old"),
        ("core.py", "Adapter = Old"),
        ("adapter.py", "Adapter = Old"),
        ("adapter.py", "Adapter.__init__ = old"),
        ("adapter/__init__.py", "from .other import Adapter"),
    ],
)
def test_visible_conflicts_preserve_order(file: str, body: str) -> None:
    st, rows = _example()
    hidden = rows[-2].model_copy(
        update={
            "unit_id": "hidden",
            "path": "meter/" + file,
            "symbol": "",
            "start_line": 40,
            "end_line": 40,
            "body": body + "\n",
        }
    )
    assert place_python_operations(st, rows, _QUERY, [hidden]) is rows
    assert not st.body_group


@pytest.mark.parametrize(
    ("binding", "expected"),
    [
        ("import contextlib", True),
        ("from . import alternate as contextlib", False),
        ("import extra as contextlib", False),
        ("contextlib = alternate", False),
    ],
)
def test_a_qualified_decorator_keeps_its_import(binding: str, expected: bool) -> None:
    st, rows = _example()
    for unit in rows[:2]:
        unit.body = unit.body.replace("@contextmanager", "@contextlib.contextmanager")
    hidden = rows[-2].model_copy(
        update={"unit_id": "binding", "start_line": 1, "end_line": 1, "body": binding + "\n"}
    )
    place_python_operations(st, rows, _QUERY, [hidden])
    assert bool(st.body_group) is expected


async def test_a_tight_budget_retains_both_bodies_before_the_class_outline() -> None:
    st, rows = _example()
    rows[0].body += "    # filler\n" * 100
    query = _QUERY.replace('"send"', 'operation="send"')
    ordered = await _order(st, rows, query)
    cards, _ = budget_units(ordered[:5], 0, bodies="none")
    cap = sum(estimate_unit_tokens(u) for u in [cards[0], *ordered[1:3], *cards[3:]])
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
    assert [u.unit_id for u in st.result.units] == [u.unit_id for u in ordered[:5]]
    assert st.result.units[0].elided
    assert [u.body for u in st.result.units[1:3]] == [_MANAGER, _INIT]
    assert st.result.tokens_returned <= cap


def test_resolved_first_method_keeps_its_slot_with_visible_decorators() -> None:
    st, rows = _example()
    rows[0], rows[1] = rows[1], rows[0]
    rows[-2].body = "from contextlib import contextmanager\n" + rows[-2].body
    rows[-2].start_line -= 1
    rows[-1].body = rows[-1].body.replace("def send", "@wraps(original)\n            def send")
    rows[-1].end_line += 1
    result = place_python_operations(st, rows, _QUERY, [])
    assert result[0] == rows[0]
    assert st.body_group == ("manager", "init")


def _chunks(path: str, source: str, width: int) -> list[CodeUnit]:
    from server.code.domain.extract.lang_python import parse_python
    from server.code.domain.extract.py_decorated_chunks import python_chunks

    chunks = python_chunks(parse_python(path, source.encode()), max_chars=width)
    return [
        CodeUnit(
            unit_id=f"chunk{i}",
            path=c.path,
            symbol=c.scope,
            kind=c.kind,
            body=c.content,
            start_line=c.start_line,
            end_line=c.end_line,
            via="both",
        )
        for i, c in enumerate(chunks)
    ]


@pytest.mark.parametrize("header", ["class Adapter:", "class Adapter(Other):", "Adapter = Other"])
def test_matching_extracted_header_and_wrapper_outline(header: str) -> None:
    st, rows = _example()
    units = _chunks("meter/adapter.py", "class Adapter:\n" + _INIT, 6000)
    other = next(u for u in units if u.kind == "other")
    assert other.body == "class Adapter:\n"
    other.body = header + "\n"
    rows[-1:] = units
    result = place_python_operations(st, rows, _QUERY, [])
    if header == "class Adapter:":
        assert st.body_group == ("manager", next(u.unit_id for u in units if u.kind == "function"))
    else:
        assert result is rows
        assert not st.body_group


@pytest.mark.parametrize(
    ("prefix", "qualified", "conflict"),
    [
        ("from other import contextmanager", False, True),
        ("classmethod = custom", False, True),
        ("import other as contextlib", True, True),
        ("contextlib.contextmanager = custom", True, True),
        ("import other as contextlib", False, False),
        ("from other import contextmanager", True, False),
    ],
)
def test_class_bindings_precede_the_method_decorators(
    prefix: str, qualified: bool, conflict: bool
) -> None:
    st, rows = _example()
    if qualified:
        rows[1].body = _MANAGER.replace("@contextmanager", "@contextlib.contextmanager")
    rows[0].body = f"class Meter:\n    {prefix}\n" + rows[1].body
    rows[0].end_line += 1
    rows[1].start_line += 1
    rows[1].end_line += 1
    result = place_python_operations(st, rows, _QUERY, [])
    if conflict:
        assert result is rows
        assert not st.body_group
    else:
        assert st.body_group == ("manager", "init")


@pytest.mark.parametrize("width", [6000, 480])
@pytest.mark.parametrize("replacement", ["", "    observe = Alternate.observe\n"])
def test_only_the_owner_outline_exposes_a_replaced_method(width: int, replacement: str) -> None:
    st, rows = _example()
    source = (
        "from contextlib import contextmanager\nfrom .adapter import Adapter\n\n"
        'class Meter:\n    """Info.\n'
        + "    One line of class documentation.\n" * 8
        + '    """\n'
        + _MANAGER
        + replacement
    )
    # The assignment's independent chunk was not retrieved. Only the outline
    # and any continuations discarded during deduplication carry that line.
    units = [u for u in _chunks("meter/core.py", source, width) if u.kind != "other"]
    rows[0], *pieces = [u for u in units if u.kind == "class_skeleton"]
    assert bool(pieces) == (width == 480)
    rows[1] = next(u for u in units if u.kind == "function")
    rows[-2] = next(u for u in units if u.kind == "file_header")
    st.definition_rows[0]["chunk_id"] = rows[1].unit_id
    result = place_python_operations(st, rows, _QUERY, pieces[::-1])
    if replacement:
        assert result is rows
        assert not st.body_group
    else:
        assert st.body_group == (rows[1].unit_id, "init")
