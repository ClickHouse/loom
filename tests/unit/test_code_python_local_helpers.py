"""Keep source for a default callback or a freshly constructed receiver with its call."""

from __future__ import annotations

from typing import Any, cast
from unittest.mock import Mock

import pytest

from server.code.app.search.related_methods import place_related
from server.code.app.search.serve import _serve_page
from server.code.app.search.state import CodeSearchResult, _SearchState
from server.code.app.search.window import _order_window
from server.code.domain.extract.chunker import continuation_prefix
from server.code.domain.units import CodeUnit, budget_units, estimate_unit_tokens

_DEFAULT = "What exact string does packets.describe(value, path='row') return?"
_METHOD = (
    "I call packets.Writer().render(row) on an @model.define record. "
    "What result do I get for a numeric field?"
)


def _unit(name: str, start: int, source: str) -> CodeUnit:
    return CodeUnit(
        unit_id=name,
        symbol=f"src.packets.codec::{name}",
        path="src/packets/codec.py",
        kind="function",
        start_line=start,
        end_line=start + len(source.splitlines()) - 1,
        body=source,
        via="both",
    )


def _state() -> _SearchState:
    return _SearchState(
        CodeSearchResult(), {}, "m", None, False, "issue", "hybrid", True, True, fusion_signals=True
    )


def _case(method: bool) -> list[CodeUnit]:
    header = _unit("imports", 1, "from .codec import (\n")
    header.path = "src/packets/__init__.py"
    header.symbol = ""
    header.kind = "file_header"
    imports = header.model_copy(
        update={
            "kind": "other",
            "start_line": 2,
            "end_line": 4,
            "unit_id": "exports",
            "body": "    Writer,\n    describe,\n)\n",
        }
    )
    others = [_unit(f"side{i}", 80 + i, f"def side{i}(): pass\n") for i in range(4)]
    if method:
        outline = _unit(
            "Writer",
            20,
            "class Writer:\n    def __init__(self):\n"
            "    def render(self, value):\n    def _format(self, value):\n",
        )
        outline.kind = "class_skeleton"
        outline.end_line = 60
        root = _unit(
            "Writer::render",
            30,
            "    def render(self, value):\n        return self._format(value)\n",
        )
        init = _unit(
            "Writer::__init__",
            21,
            "    def __init__(self):\n        self.precision = 2\n",
        )
        helper = _unit(
            "Writer::_format",
            40,
            "    def _format(self, value):\n        return round(value, self.precision)\n",
        )
        rows = [root, outline, *others, header, imports, init, helper]
    else:
        root = _unit(
            "describe",
            20,
            "def describe(value, path='', formatter=_show):\n    return formatter(value) + path\n",
        )
        helper = _unit("_show", 3, "def _show(value):\n    return str(value)\n")
        rows = [root, *others, header, imports, helper]
    for i, row in enumerate(rows, 1):
        row.score, row.vector_rank = 1 / i, i
    rows[-1].via = "vector"
    return rows


@pytest.mark.parametrize("name", ["Cafe\u0301", "\u212aelvin"])
async def test_normalized_class_names_keep_the_existing_order(name: str) -> None:
    rows, state = _case(True), _state()
    for unit in rows:
        unit.symbol = unit.symbol.replace("Writer", name)
        unit.body = unit.body.replace("Writer", name)
    query = f"What does {name}().render(row) return?"
    assert await place_related(state, rows, query, []) is rows
    assert not state.body_group


async def test_named_constructor_keeps_the_same_prefix_on_a_deeper_retry() -> None:
    rows = _case(True)
    rows[1], rows[4] = rows[4], rows[1]
    for i, unit in enumerate(rows, 1):
        unit.score = 1 / i

    async def order(offset: int) -> list[CodeUnit]:
        st = _state()
        st.result.page_offset = offset
        return await _order_window(
            cast(Any, Mock(spec_set=[])),
            "o",
            "ns",
            st,
            list(rows),
            query="I use the Writer constructor. What does packets.Writer().render(row) return?",
            top_k=offset + 3,
            path_prefix="",
            sort_by="score",
            min_fan_in=0,
            exclude_unit_ids=None,
            allow_constructor=True,
            allow_forwarded=True,
        )

    first, retry = await order(0), await order(3)
    assert first[:3] == retry[:3]
    assert len({u.unit_id for u in first[:3] + retry[3:6]}) == 6


@pytest.mark.parametrize("method", [False, True])
async def test_consumed_defaults_keep_their_source_on_a_tight_page(method: bool) -> None:
    rows, state = _case(method), _state()
    query = _METHOD if method else _DEFAULT
    rows[1].body += "    # " + "details " * 80 + "\n"
    before = [u.model_copy() for u in rows]
    ranked = await place_related(state, rows, query, [])
    expected = (rows[0], rows[-1], rows[-2]) if method else (rows[0], rows[-1])
    assert state.body_group == tuple(u.unit_id for u in expected)
    assert [u.score for u in ranked] == [u.score for u in rows]
    assert all(u == rows[u.vector_rank - 1].model_copy(update={"score": u.score}) for u in ranked)
    assert rows == before
    if method:
        assert ranked[:2] == rows[:2]
    page = ranked[:5]
    cards, _ = budget_units(page, 0, bodies="none")
    target = [u if u.unit_id in state.body_group else cards[i] for i, u in enumerate(page)]
    cap = sum(map(estimate_unit_tokens, target))
    await _serve_page(
        cast(Any, Mock(spec_set=[])),
        "o",
        "ns",
        state,
        ranked,
        top_k=5,
        bodies="auto",
        token_budget=cap,
        track_path="",
        embedder=None,
        question=query,
    )
    assert {u.unit_id for u in state.result.units if not u.elided} >= set(state.body_group)
    assert state.result.tokens_returned <= cap


@pytest.mark.parametrize("method", [False, True])
@pytest.mark.parametrize("exported", ["packets", "other", ""])
async def test_a_package_can_skip_its_namesake_module(method: bool, exported: str) -> None:
    rows, state = _case(method), _state()
    for u in rows:
        u.path = u.path.replace("codec.py", "packets.py")
        u.symbol = u.symbol.replace("packets.codec::", "packets.packets::")
        u.body = u.body.replace("from .codec import", f"from .{exported} import")
    if not exported:
        rows = [u for u in rows if not u.path.endswith("__init__.py")]
    result = await place_related(state, rows, _METHOD if method else _DEFAULT, [])
    if exported == "packets":
        assert result is not rows and rows[-1].unit_id in state.body_group
    else:
        assert result is rows and not state.body_group


@pytest.mark.parametrize("method", [False, True])
async def test_a_module_qualifier_cannot_exclude_another_visible_package(method: bool) -> None:
    rows, state = _case(method), _state()
    query = (_METHOD if method else _DEFAULT).replace("packets.", "codec.")
    rows.append(
        _unit("sibling", 1, "from .other import Writer, describe\n").model_copy(
            update={"path": "src/codec/__init__.py", "symbol": "", "kind": "file_header"}
        )
    )
    assert await place_related(state, rows, query, []) is rows and not state.body_group


@pytest.mark.parametrize(
    "query",
    [
        _DEFAULT.replace("path='row'", "formatter=other"),
        _DEFAULT.replace("path='row'", "'x', other"),
        _DEFAULT.replace("path='row'", "**options"),
        _DEFAULT.replace("path='row'", "unknown=1"),
        _DEFAULT.replace("value, ", ""),
        _DEFAULT.replace("packets", "unrelated"),
        _DEFAULT + " Where is it defined?",
        _DEFAULT + " Which tests cover describe?",
        _METHOD.replace("Writer()", "Other()"),
        _METHOD.replace("Writer()", "writer"),
        _METHOD + " Show all its callers.",
        "Who calls packets.Writer().render(row)?",
    ],
)
async def test_other_subjects_and_explicit_overrides_do_not_promote_defaults(query: str) -> None:
    rows, state = _case("render" in query), _state()
    assert await place_related(state, rows, query, []) is rows
    assert not state.body_group


@pytest.mark.parametrize("method", [False, True])
@pytest.mark.parametrize(
    "issue", ["partial", "duplicate", "rebound", "export", "elided", "decorated"]
)
async def test_ambiguous_binding_keeps_the_original_page(method: bool, issue: str) -> None:
    rows, state = _case(method), _state()
    hidden = []
    if issue == "partial":
        state.result.legs_timed_out = ["vector"]
    elif issue == "duplicate":
        hidden.append(rows[-1].model_copy(update={"unit_id": "copy"}))
    elif issue == "rebound" and method:
        rows[-2].body = rows[-2].body.replace("self.precision = 2", "self._format = other")
    elif issue == "rebound":
        rows[0].body = rows[0].body.replace(
            "return formatter", "formatter = other\n    return formatter"
        )
        rows[0].end_line += 1
    elif issue == "export":
        header = next(u for u in rows if u.kind == "file_header")
        header.body = "from .other import (\n"
    elif issue == "elided":
        rows[-1].elided = True
    else:
        rows[-1].body = ("    " if method else "") + "@replace\n" + rows[-1].body
        rows[-1].end_line += 1
    assert await place_related(state, rows, _METHOD if method else _DEFAULT, hidden) is rows
    assert not state.body_group


async def test_a_discarded_callback_does_not_displace_the_returned_helper() -> None:
    rows, state = _case(False), _state()
    root = rows[0]
    root.body = (
        "def describe(value, path='', trace=_trace):\n"
        "    trace(value)\n    return _show(value) + path\n"
    )
    root.end_line += 1
    rows[4], rows[-1] = rows[-1], _unit("_trace", 7, "def _trace(value):\n    log(value)\n")
    query = _DEFAULT.replace("packets.", "codec.")
    assert await place_related(state, rows, query, []) is rows
    assert not state.body_group


@pytest.mark.parametrize("qualifier", ["codec.", "packets.", ""])
@pytest.mark.parametrize("where", ["module", "package"])
@pytest.mark.parametrize(
    "replacement",
    [
        'describe.__defaults__ = ("", lambda v: "override")',
        'describe.__kwdefaults__ = {"formatter": other}',
        'describe.__kwdefaults__["formatter"] = other',
        "describe.__kwdefaults__.update(formatter=other)",
        'defaults = describe.__kwdefaults__\ndefaults["formatter"] = other',
        "_show.__code__ = other.__code__",
    ],
)
async def test_runtime_overrides_keep_the_original_order(
    where: str, replacement: str, qualifier: str
) -> None:
    rows, state = _case(False), _state()
    if "__kwdefaults__" in replacement:
        rows[0].body = rows[0].body.replace("formatter=_show", "*, formatter=_show")
    if where == "module":
        row = _unit("override", 50, replacement + "\n")
        row.kind, row.symbol = "other", ""
        rows.append(row)
    else:
        exports = next(u for u in rows if u.unit_id == "exports")
        exports.body += replacement + "\n"
        exports.end_line += len(replacement.splitlines())
    assert await place_related(state, rows, _DEFAULT.replace("packets.", qualifier), []) is rows
    assert not state.body_group


@pytest.mark.parametrize(
    "replacement",
    [
        "Writer.render = custom",
        "Writer._format = custom",
        "Writer.__init__ = custom",
        "Writer.__getattribute__ = dispatch",
        "Writer.__new__ = other",
        "Writer.__setattr__ = other",
        "Writer = Other",
        "self._format = custom",
    ],
)
async def test_visible_replacements_keep_the_original_order(replacement: str) -> None:
    rows, state = _case(True), _state()
    if replacement.startswith("self."):
        rows[-2].body += "        self.install()\n"
        rows[-2].end_line += 1
        rows.append(_unit("Writer::install", 50, f"    def install(self): {replacement}\n"))
    elif replacement.startswith("Writer."):
        exports = next(u for u in rows if u.unit_id == "exports")
        exports.body += replacement + "\n"
        exports.end_line += 1
    else:
        alias = _unit("alias", 70, replacement + "\n")
        alias.symbol, alias.kind = "", "other"
        rows.append(alias)
    assert await place_related(state, rows, _METHOD, []) is rows
    assert not state.body_group


@pytest.mark.parametrize(
    "constructor,arguments",
    [
        (", path", "row"),
        (", *, path", "row"),
        ("", ""),
        ("", "row, extra"),
        ("", "unknown=row"),
        ("", "row, self=other"),
        ("", "row, value=other"),
        ("", "*values"),
    ],
)
async def test_unbound_calls_cannot_supply_a_receiver_helper(
    constructor: str, arguments: str
) -> None:
    rows, state = _case(True), _state()
    rows[-2].body = rows[-2].body.replace("(self)", f"(self{constructor})")
    query = _METHOD.replace("render(row)", f"render({arguments})")
    assert await place_related(state, rows, query, []) is rows
    assert not state.body_group


async def test_receiver_calls_allow_optional_constructor_and_keyword_method_arguments() -> None:
    rows, state = _case(True), _state()
    rows[-2].body = rows[-2].body.replace("(self)", "(self, /, path=None)")
    query = _METHOD.replace("render(row)", "render(value=row)")
    await place_related(state, rows, query, [])
    assert state.body_group == ("Writer::render", "Writer::_format", "Writer::__init__")


@pytest.mark.parametrize("method", [False, True])
@pytest.mark.parametrize("hidden", [False, True])
async def test_a_package_shadows_a_sibling_file_in_a_relative_import(
    method: bool, hidden: bool
) -> None:
    rows, state = _case(method), _state()
    sibling = _unit("sibling", 1, "from .other import Writer, describe\n").model_copy(
        update={"path": "src/packets/codec/__init__.py", "symbol": "", "kind": "file_header"}
    )
    if not hidden:
        rows.append(sibling)
    query = _METHOD if method else _DEFAULT
    assert await place_related(state, rows, query, [sibling] if hidden else []) is rows
    assert not state.body_group


@pytest.mark.parametrize(
    "signature,first,last,show_last,include_init",
    [
        ("precision=2", "self.mode = 1", "self.precision = precision + 5", False, False),
        ("", "# self.precision = 2", "self.precision = 7", False, False),
        ("", "self.mode = 'precision'", "self.precision = 7", False, False),
        ("", "self.precision: int", "self.precision = 7", False, False),
        ("", "def later(): self.precision = 2", "self.precision = 7", False, False),
        ("", "self.precision = (", "    2 + 5)", False, False),
        ("", "self.precision = 7", "self.mode = 'precision'", True, False),
        ("", "self.mode = 1", "self.precision: int = 7", True, True),
        ("", "self.precision = 7", "self.mode = 1", False, True),
    ],
)
async def test_only_a_visible_field_assignment_adds_the_constructor(
    signature: str, first: str, last: str, show_last: bool, include_init: bool
) -> None:
    rows, state = _case(True), _state()
    header = "def __init__(self" + (f", {signature}" if signature else "") + "):"
    lead = _unit("Writer::__init__", 21, f"    {header}\n        {first}\n")
    tail = _unit("Writer::__init__", 23, f"        {last}\n")
    tail.body = continuation_prefix("#") + header + "\n" + tail.body
    tail.unit_id = "tail"
    visible, hidden = (tail, lead) if show_last else (lead, tail)
    rows[-2] = visible
    result = await place_related(state, rows, _METHOD, [hidden])
    expected = ("Writer::render", "Writer::_format")
    assert state.body_group == ((*expected, visible.unit_id) if include_init else expected)
    assert (visible.unit_id in {u.unit_id for u in result[:5]}) == include_init


@pytest.mark.parametrize("method", [False, True])
@pytest.mark.parametrize(
    "shadow",
    [
        "packets/__init__.py",
        "other/packets/__init__.py",
        "packets.py",
        "src/packets.py",
        "src/packets/{name}.py",
        "src/packets/{name}/__init__.py",
    ],
)
async def test_another_source_root_or_import_can_replace_the_export(
    method: bool, shadow: str
) -> None:
    rows, state = _case(method), _state()
    name = "Writer" if method else "describe"
    if "{name}" in shadow:
        export = next(u for u in rows if u.unit_id == "exports")
        export.body += f"from .{name} import demo\n"
        export.end_line += 1
        body = "demo = 1\n"
    else:
        body = "from .other import describe, Writer\n"
    rows.append(
        _unit("shadow", 1, body).model_copy(
            update={"path": shadow.format(name=name), "symbol": "", "kind": "file_header"}
        )
    )
    query = _METHOD if method else _DEFAULT
    assert await place_related(state, rows, query, []) is rows
    assert not state.body_group


@pytest.mark.parametrize("method", [False, True])
async def test_the_export_can_come_from_a_module_of_the_same_name(method: bool) -> None:
    rows, state = _case(method), _state()
    name = "Writer" if method else "describe"
    for u in rows:
        u.path = u.path.replace("codec.py", f"{name}.py")
        u.symbol = u.symbol.replace("packets.codec::", f"packets.{name}::")
        u.body = u.body.replace("from .codec import", f"from .{name} import")
    await place_related(state, rows, _METHOD if method else _DEFAULT, [])
    assert rows[-1].unit_id in state.body_group


@pytest.mark.parametrize(
    "statement,allow",
    [
        ("kind = value.__class__", True),
        ("kind = self.__class__", False),
        ("kind = value.item.__class__", False),
        ("self.__class__ = Other", False),
        ("value.__class__ = Other", False),
        ("del value.__class__", False),
    ],
)
async def test_an_input_type_read_preserves_the_receiver(statement: str, allow: bool) -> None:
    rows, state = _case(True), _state()
    rows[0].body = rows[0].body.replace("return self.", f"{statement}\n        return self.")
    rows[0].end_line += 1
    result = await place_related(state, rows, _METHOD, [])
    if allow:
        assert state.body_group == ("Writer::render", "Writer::_format", "Writer::__init__")
    else:
        assert result is rows and not state.body_group
