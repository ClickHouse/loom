"""A decorator can be a method on a value returned through a public factory."""

from __future__ import annotations

import pytest

from server.code.app.search.related_methods import _order, place_related
from server.code.app.search.state import CodeSearchResult, _SearchState
from server.code.domain.units import CodeUnit

_QUERY = "I set width = forms.option(check=small) and use @width.check. How does the decorated method receive its input?"


def _row(name: str, start: int, body: str, *, module: str = "model") -> CodeUnit:
    return CodeUnit(
        path=f"src/forms/{module}.py",
        symbol=f"src.forms.{module}::{name}",
        start_line=start,
        end_line=start + len(body.splitlines()) - 1,
        unit_id=f"{module}-{start}",
        kind="function",
        body=body,
        via="both",
    )


def _rows() -> tuple[list[CodeUnit], list[CodeUnit]]:
    return [
        _row("option", 1, 'def option(check=None):\n    """Create an option.\n', module="api"),
        _row("describe", 1, "def describe(): pass"),
        _row("build", 10, "def build(check):\n    return Setting(check=check)"),
        _row("convert", 20, "def convert(): pass"),
        _row("remove", 25, "def remove(): pass"),
        _row(
            "Setting::check",
            31,
            "    def check(self, callback):\n"
            "        self._check = compose(self._check, callback)\n"
            "        return callback\n",
        ),
        _row("compose", 40, "def compose(*fns):\n    return Check(fns)"),
        _row(
            "Check::__call__",
            52,
            "    def __call__(self, value):\n        for fn in self.fns:\n            fn(value)",
        ),
    ], [
        _row(
            "option",
            3,
            '# … continued from def option(\n    """\n    return build(check=check)',
            module="api",
        )
    ]


async def _place(
    rows: list[CodeUnit], hidden: list[CodeUnit], query: str = _QUERY
) -> list[CodeUnit]:
    st = _SearchState(
        CodeSearchResult(), {}, "m", None, False, "issue", "hybrid", True, True, fusion_signals=True
    )
    return await place_related(st, rows, query, hidden)


def test_a_cyclic_chain_cannot_take_two_slots_for_the_same_method() -> None:
    rows, _ = _rows()
    assert _order(rows, (5, 6, 5), _QUERY, 1) == []


async def test_a_decorator_can_store_a_callback_in_a_composite() -> None:
    rows, hidden = _rows()
    assert await _place(rows, hidden) == [rows[0], *rows[5:], *rows[1:5]]


async def test_a_decorator_can_store_just_the_function() -> None:
    rows, hidden = _rows()
    rows[5].body = rows[5].body.replace("compose(self._check, callback)", "callback")
    assert await _place(rows, hidden) == [rows[0], rows[5], *rows[1:5], *rows[6:]]


async def test_a_composite_cannot_return_to_the_decorator_method() -> None:
    rows, hidden = _rows()
    rows[5] = _row("Setting::__call__", 31, rows[5].body.replace("def check(", "def __call__("))
    rows[6].body = rows[6].body.replace("Check(fns)", "Setting(fns)")
    for index, row in enumerate(rows):
        row.score = 1 / (1 + index)
    query = _QUERY.replace("@width.check", "@width.__call__")
    assert await _place(rows, hidden, query) is rows


@pytest.mark.parametrize(
    "declaration,valid",
    [
        ("from .model import build", True),
        ("from forms.model import build", True),
        ("from .other import build", False),
        ("from .model import unrelated as build", False),
        ("from .model import build as other", False),
        ("from .model import build\nbuild = replacement", False),
    ],
)
async def test_visible_imports_must_agree_with_the_factory(declaration: str, valid: bool) -> None:
    rows, hidden = _rows()
    header = _row("", 1, declaration, module="api")
    header.unit_id = "api-header"
    header.kind, header.symbol = "file_header", ""
    rows.append(header)
    assert (await _place(rows, hidden) is not rows) == valid


async def test_a_sibling_package_cannot_import_the_name_from_another_module() -> None:
    rows, hidden = _rows()
    exports = _row("", 1, "from forms.api import describe\nfrom another import (\n    option,\n)")
    exports.unit_id = "public-api"
    exports.path = "src/public/__init__.py"
    exports.kind, exports.symbol = "other", ""
    rows.append(exports)
    assert await _place(rows, hidden, _QUERY.replace("forms.", "public.")) is rows


@pytest.mark.parametrize(
    "hook, body",
    [
        ("__init__", "def __init__(self, check): self.check = check"),
        ("__new__", "def __new__(cls): return other"),
        ("__getattribute__", "def __getattribute__(self, name): return other"),
    ],
)
async def test_a_visible_instance_override_hides_the_decorator(hook: str, body: str) -> None:
    rows, hidden = _rows()
    rows.append(_row(f"Setting::{hook}", 28, "    " + body))
    assert await _place(rows, hidden) is rows


async def test_nested_arguments_can_belong_to_a_direct_factory_call() -> None:
    rows, hidden = _rows()
    query = _QUERY.replace("small)", "small(')'))")
    assert (await _place(rows, hidden, query))[1:4] == rows[5:]


@pytest.mark.parametrize("replacement", [False, True])
async def test_a_keyword_inside_a_class_call_is_not_a_method_assignment(replacement: bool) -> None:
    rows, hidden = _rows()
    outline = _row(
        "Setting",
        23,
        "class Setting:\n    config = rules(\n        check=None,\n    )\n"
        "    def check(self, callback):\n    # …\n" + ("    check = other" if replacement else ""),
    )
    outline.kind = "class_skeleton"
    outline.end_line = 38
    rows.append(outline)
    assert (await _place(rows, hidden) is rows) == replacement


@pytest.mark.parametrize("declaration", ["I declare", "I set"])
async def test_the_leading_factory_can_forward_from_a_generation_module(declaration: str) -> None:
    rows, hidden = _rows()
    for u in (rows[0], *hidden):
        u.path = "src/forms/layout_gen.py"
        u.symbol = "src.forms.layout_gen::option"
    query = _QUERY.replace("I set", declaration)
    assert (await _place(rows, hidden, query))[1:4] == rows[5:]


@pytest.mark.parametrize(
    "query",
    [
        _QUERY.replace("@width", "@height"),
        _QUERY.replace("forms.", "unrelated."),
        _QUERY.replace("option(", "other("),
        _QUERY.replace("width =", "width =="),
        _QUERY.replace("small)", "small).child"),
        _QUERY.replace("small)", "small)[0]"),
        _QUERY.replace("small)", "small)()"),
        _QUERY.replace("small)", "small"),
        _QUERY.replace("@width.check", "@width.check()"),
        _QUERY.replace("@width.check", "@width.other.check"),
        _QUERY.replace("@width.check", "@width.check and @size.check"),
        "I set width = forms.option(). Where is @width.check defined?",
        "I set width = forms.option(). Who calls @width.check?",
        "I set width = forms.option(). What tests cover @width.check?",
        "I set width = forms.option(). What does the documentation say about @width.check?",
        "I set width = forms.option(). width = another(). What does @width.check do?",
    ],
)
async def test_only_the_assigned_object_can_supply_a_decorator(query: str) -> None:
    rows, hidden = _rows()
    assert await _place(rows, hidden, query) is rows


@pytest.mark.parametrize(
    "case",
    [
        "gap",
        "overlap",
        "no_note",
        "other_note",
        "unrelated",
        "decorated",
        "missing",
        "conflicting",
        "shadow",
        "different",
        "not_decorator",
        "empty",
        "over_budget",
        "duplicate",
        "test",
        "method_owner",
        "overloaded",
    ],
)
async def test_a_partial_or_ambiguous_return_path_keeps_the_original_order(case: str) -> None:
    rows, hidden = _rows()
    if case == "gap":
        hidden[0].start_line += 1
    if case == "overlap":
        hidden[0].start_line -= 1
    if case == "no_note":
        hidden[0].body = hidden[0].body.partition("\n")[2]
    if case == "other_note":
        hidden[0].body = hidden[0].body.replace("option", "another")
    if case == "unrelated":
        rows[2].path = "src/other/model.py"
        rows[2].symbol = "src.other.model::build"
    if case == "decorated":
        rows[2].body = "@replace\n" + rows[2].body
        rows[2].end_line += 1
    if case == "missing":
        hidden.clear()
    if case == "conflicting":
        rows.append(_row("build", 60, rows[2].body, module="util"))
    if case == "shadow":
        rows[2].body = rows[2].body.replace("build(check)", "build(Setting)")
    if case == "different":
        rows[2].body = rows[2].body.replace("Setting", "Other")
    if case == "not_decorator":
        rows[5].body = rows[5].body.replace("return callback", "return value")
    if case == "empty":
        rows[5].body = ""
    if case == "over_budget":
        rows[5].body += " " * 10000
    if case == "duplicate":
        hidden.append(rows[5])
    if case == "test":
        rows[5].path = "tests/test_form.py"
    if case == "method_owner":
        rows[5].symbol = "src.forms.model::Unrelated::check"
    if case == "overloaded":
        rows.append(_row("Setting::check#2", 60, rows[5].body))
    assert await _place(rows, hidden) is rows
