"""A decorator can be a method on a value returned through a public factory."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from server.code.app.index import gitrepo
from server.code.app.search import public_import
from server.code.app.search.related_methods import _order, place_related
from server.code.app.search.state import CodeSearchResult, _SearchState
from server.code.app.search.window import _order_window
from server.code.domain.extract.chunker import continuation_prefix
from server.code.domain.extract.lang_python import parse_python
from server.code.domain.extract.py_decorated_chunks import python_chunks
from server.code.domain.git_blob import blob_sha
from server.code.domain.index.repos import WHOLE_TREE
from server.code.domain.units import CodeUnit
from server.settings import settings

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


@pytest.mark.parametrize("tail_first", [True, False])
async def test_a_split_optional_call_does_not_cost_the_decorator_its_slot(
    tail_first: bool,
) -> None:
    rows, hidden = _rows()
    name = "Check::__call__"
    head = _row(name, 52, "    def __call__(self, value):\n        for fn in self.fns:\n")
    tail = _row(name, 54, continuation_prefix("#") + "def __call__(\n            fn(value)\n")
    rows[7] = tail if tail_first else head
    hidden.append(head if tail_first else tail)
    assert await _place(rows, hidden) == [rows[0], rows[5], *rows[1:5], *rows[6:]]


async def test_pinned_results_can_leave_space_for_only_the_decorator() -> None:
    rows, hidden = _rows()
    query = _QUERY.replace("receive", "describe, convert and remove")
    assert await _place(rows, hidden, query) == [*rows[:2], rows[5], *rows[3:5], rows[2], *rows[6:]]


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
        ("from .other import *", False),
        ("from .model import build\nfrom .other import *", False),
        ("from .model import build  # from .other import *", True),
    ],
)
@pytest.mark.parametrize("discarded", [False, True])
async def test_visible_imports_must_agree_with_the_factory(
    declaration: str, valid: bool, discarded: bool
) -> None:
    rows, hidden = _rows()
    header = _row("", 1, declaration, module="api")
    header.unit_id = "api-header"
    header.kind, header.symbol = "file_header", ""
    (hidden if discarded else rows).append(header)
    assert (await _place(rows, hidden) is not rows) == valid


@pytest.mark.parametrize("module", ["__init__", "api", "model"])
@pytest.mark.parametrize("kind", ["file_header", "other"])
async def test_a_separate_wildcard_can_replace_the_factory_or_receiver(
    module: str, kind: str
) -> None:
    rows, hidden = _rows()
    export = _row("", 2, "from .api import option", module="__init__")
    export.kind, export.symbol = "file_header", ""
    rows.append(export)
    patch = _row("", 67, "from .current import *", module=module)
    patch.kind, patch.symbol = kind, ""
    hidden.append(patch)
    assert await _place(rows, hidden) is rows


async def test_a_sibling_package_cannot_import_the_name_from_another_module() -> None:
    rows, hidden = _rows()
    exports = _row("", 1, "from forms.api import describe\nfrom another import (\n    option,\n)")
    exports.unit_id = "public-api"
    exports.path = "src/public/__init__.py"
    exports.kind, exports.symbol = "other", ""
    rows.append(exports)
    assert await _place(rows, hidden, _QUERY.replace("forms.", "public.")) is rows


@pytest.mark.parametrize("header", ["", "from another import ("])
async def test_a_later_import_cannot_prove_the_owner_of_a_split_export(header: str) -> None:
    rows, hidden = _rows()
    for i, text in enumerate([header, "    option,\n)\nfrom forms.api import describe"], 1):
        if text:
            extra = _row("", i, text)
            extra.path = "src/public/__init__.py"
            extra.kind, extra.symbol = "other", ""
            extra.unit_id = f"public-{i}"
            rows.append(extra)
    assert await _place(rows, hidden, _QUERY.replace("forms.", "public.")) is rows


@pytest.mark.parametrize(
    "case",
    [
        "match",
        "different",
        "changed",
        "missing",
        "other_module",
        "replaced",
        "changed_helper",
        "support_stale_factory",
        "support_stale_call",
        "support_replaced_factory",
        "support_replaced_class",
        "support_replaced_call",
        "support_public_patch",
        "support_package_patch",
        "support_wrapper_patch",
        "support_dispatch_hook",
        "replaced_dispatch_hook",
    ],
)
async def test_a_sibling_package_needs_the_export_and_factory_at_one_revision(
    monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    rows, _ = _rows()
    source = "def option(check=None):\n    return build(check=check)\n"
    rows[0] = _row("option", 2, source, module="api")
    owner = "another" if case == "different" else "forms"
    implementation = (
        "\n" * 9
        + rows[2].body
        + "\n" * 19
        + "class Setting:\n"
        + rows[5].body
        + "\n" * 6
        + rows[6].body
        + "\n" * 10
        + "class Check:\n"
        + rows[7].body
        + "\n"
    )
    files = {
        "src/public/__init__.py": (
            f"from {owner} import (\n    option,\n)\nfrom forms.api import describe\n"
        ).encode(),
        "src/forms/__init__.py": b"from .api import option\n",
        "src/forms/api.py": ("from .model import build\n" + source).encode(),
        rows[2].path: implementation.encode(),
    }
    if case == "changed":
        files[rows[0].path] = files[rows[0].path].replace(b"build(", b"other(")
    if case == "missing":
        del files["src/public/__init__.py"]
    if case == "other_module":
        files[rows[0].path] = files[rows[0].path].replace(b".model", b".other")
    if case == "changed_helper":
        files[rows[2].path] = files[rows[2].path].replace(b"return Setting(", b"return Other(")
    if case == "replaced":
        files[rows[2].path] += b"Setting.check = replacement\n"
    if case == "support_stale_factory":
        rows[6].body = rows[6].body.replace("Check(fns)", "Check([])")
    if case == "support_stale_call":
        rows[7].body = rows[7].body.replace("fn(value)", "raise TypeError")
    if case == "support_replaced_factory":
        files[rows[2].path] += b"compose = other\n"
    if case == "support_replaced_class":
        files[rows[2].path] += b"Check = other\n"
    if case == "support_replaced_call":
        files[rows[2].path] += b"Check.__call__ = other\n"
    if case == "support_public_patch":
        files["src/public/__init__.py"] += b"from forms import model\nmodel.compose = other\n"
    if case == "support_package_patch":
        files["src/forms/__init__.py"] += b"from .model import Check\nCheck.__call__ = other\n"
    if case == "support_wrapper_patch":
        files[rows[0].path] += b"from . import model\nmodel.Check = other\n"
    if case == "support_dispatch_hook":
        files[rows[0].path] += b"from .model import Check, Setting\nCheck.__new__ = other\n"
    if case == "replaced_dispatch_hook":
        files[rows[0].path] += b"from .model import Check, Setting\nSetting.__new__ = other\n"
    head = "c" * 40
    index: Any = SimpleNamespace(
        get_state=AsyncMock(return_value=head),
        file_rows_for_paths=AsyncMock(
            return_value={
                path: dict(
                    indexed_commit=head,
                    index_error="",
                    blob_sha=blob_sha(data),
                    loc=data.count(b"\n"),
                )
                for path, data in files.items()
            }
        ),
    )
    monkeypatch.setattr(
        public_import, "repo_for_namespace", lambda *_: SimpleNamespace(path_prefixes=WHOLE_TREE)
    )
    monkeypatch.setattr(public_import, "present_dir", AsyncMock(return_value="checkout"))
    read = AsyncMock(side_effect=lambda commit, path, **kw: files[path])
    monkeypatch.setattr(gitrepo.LocalBlobBatch, "read", read)
    monkeypatch.setattr(public_import, "_RANK_SECONDS", 10.0)
    monkeypatch.setattr(settings, "code_search_file_saturation", 0.0)
    st = _SearchState(
        CodeSearchResult(), {}, "m", None, False, "issue", "hybrid", True, True, fusion_signals=True
    )
    ranked = await _order_window(
        index,
        "o",
        "ns",
        st,
        rows,
        query=_QUERY.replace("forms.", "public."),
        top_k=5,
        path_prefix="",
        sort_by="score",
        min_fan_in=0,
        exclude_unit_ids=None,
        allow_forwarded=True,
    )
    index.file_rows_for_paths.assert_awaited_once()
    if case.startswith("support_"):
        assert ranked == [rows[0], rows[5], *rows[1:5], *rows[6:]]
    else:
        assert ranked == ([rows[0], *rows[5:], *rows[1:5]] if case == "match" else rows)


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


@pytest.mark.parametrize("tail_first", [False, True])
@pytest.mark.parametrize("field", ["_check", "check"])
async def test_a_split_initializer_is_checked_once_in_source_order(
    tail_first: bool, field: str
) -> None:
    rows, hidden = _rows()
    head = _row("Setting::__init__", 35, "    def __init__(self, check):\n")
    tail = _row(
        "Setting::__init__",
        36,
        continuation_prefix("#") + "def __init__(\n" + f"        self.{field} = check\n",
    )
    rows.append(tail if tail_first else head)
    hidden.append(head if tail_first else tail)
    assert (await _place(rows, hidden) is rows) == (field == "check")


@pytest.mark.parametrize(
    "statement,replaced",
    [
        ("Setting.flag = True", False),
        ("Setting.check = other", True),
        ("Setting = other", True),
        ("option = other", True),
    ],
)
async def test_a_module_write_can_replace_a_factory_method(statement: str, replaced: bool) -> None:
    path = "src/forms/api.py"
    source = (
        "def option(): return Setting()\n\n"
        "class Setting:\n"
        "    def check(self, callback):\n"
        "        self._check = callback\n"
        "        return callback\n\n"
        f"{statement}  # Apply the form settings to every new instance in the application.\n"
    )
    chunks = python_chunks(parse_python(path, source.encode()), max_chars=4096)
    units = [
        CodeUnit(
            path=path,
            unit_id=f"api-{i}",
            symbol=c.scope,
            kind=c.kind,
            start_line=c.start_line,
            end_line=c.end_line,
            body=c.content,
            via="both",
        )
        for i, c in enumerate(chunks)
    ]
    factory = next(u for u in units if u.symbol.endswith("::option"))
    assert any(u.kind == "other" and statement in u.body for u in units)
    rows = [factory, *_rows()[0][1:5], *(u for u in units if u is not factory)]
    placed = await _place(rows, [], _QUERY.replace("check=small", ""))
    assert (placed is rows) == replaced
    if not replaced:
        assert placed[1].symbol.endswith("::Setting::check")


@pytest.mark.parametrize("name", ["option", "build", "compose", "Check", "Check.__call__"])
@pytest.mark.parametrize("discarded", [False, True])
async def test_only_the_part_of_a_factory_chain_that_survives_a_module_write_can_move(
    name: str, discarded: bool
) -> None:
    rows, hidden = _rows()
    module = "api" if name == "option" else "model"
    change = _row("", 63, f"{name} = replacement", module=module)
    change.symbol, change.kind = "", "other"
    (hidden if discarded else rows).append(change)
    result = await _place(rows, hidden)
    if name in {"option", "build"}:
        assert result is rows
    else:
        assert result == [rows[0], rows[5], *rows[1:5], *rows[6:]]


async def test_nested_arguments_can_belong_to_a_direct_factory_call() -> None:
    rows, hidden = _rows()
    query = _QUERY.replace("small)", "small(')'))")
    assert (await _place(rows, hidden, query))[1:4] == rows[5:]


@pytest.mark.parametrize("conditional", [True, False])
@pytest.mark.parametrize("replacement", [True, False])
async def test_a_class_binding_or_initializer_helper_can_hide_the_decorator(
    conditional: bool, replacement: bool
) -> None:
    path = "src/forms/model.py"
    name = "check" if replacement else "_check"
    assign = f"    if not TYPE_CHECKING:\n        {name} = _runtime_check\n"
    source = (
        "def option(check=None):\n    return Setting(check)\n\n"
        "class Setting:\n"
        "    def __init__(self, check):\n        self._check = check\n        self._setup()\n\n"
        "    def _setup(self):\n"
        + ("        pass\n" if conditional else f"        self.{name} = self._runtime_check\n")
        + "    def _runtime_check(self, fn):\n        return fn\n\n"
        "    def check(self, callback):\n        self._check = callback\n        return callback\n"
        + (assign if conditional else "")
    )
    units = [
        CodeUnit(
            path=path,
            unit_id=f"chunk-{i}",
            symbol=c.scope,
            kind=c.kind,
            start_line=c.start_line,
            end_line=c.end_line,
            body=c.content,
            via="both",
        )
        for i, c in enumerate(python_chunks(parse_python(path, source.encode()), max_chars=4096))
    ]
    factory = next(u for u in units if u.symbol.endswith("::option"))
    assert any(u.kind == "class_skeleton" for u in units)
    assert any(u.symbol.endswith("::_setup") for u in units)
    rows = [factory, *_rows()[0][1:5], *(u for u in units if u is not factory)]
    placed = await _place(rows, [])
    assert (placed is rows) == replacement
    if not replacement:
        assert placed[1].symbol.endswith("::Setting::check")


@pytest.mark.parametrize("module", ["__init__", "api"])
@pytest.mark.parametrize(
    "target",
    [
        "Setting.check",
        "model.compose",
        "Check.__call__",
        "Setting.__new__",
        "model.Setting.__init__",
        "Check.__new__",
        "model.Check.__getattribute__",
    ],
)
async def test_a_visible_assignment_in_an_importer_shortens_the_verified_chain(
    module: str, target: str
) -> None:
    rows, hidden = _rows()
    patch = _row("", 63, f"from .model import Check, Setting\n{target} = other", module=module)
    patch.symbol, patch.kind = "", "other"
    rows.append(patch)
    result = await _place(rows, hidden)
    if "Setting." in target:
        assert result is rows
    else:
        assert result == [rows[0], rows[5], *rows[1:5], *rows[6:]]


async def test_an_import_alias_can_replace_dispatch() -> None:
    rows, hidden = _rows()
    patch = _row(
        "",
        63,
        "from .model import Setting as Form\nsetattr(Form, '__new__', other)",
        module="api",
    )
    patch.symbol, patch.kind = "", "other"
    rows.append(patch)
    assert await _place(rows, hidden) is rows


@pytest.mark.parametrize("same_module", [True, False])
@pytest.mark.parametrize("owner", ["Setting", "Check"])
@pytest.mark.parametrize("patch_first", [False, True])
async def test_dispatch_aliases_span_snippets_only_within_the_importer(
    same_module: bool, owner: str, patch_first: bool
) -> None:
    rows, hidden = _rows()
    header = _row("", 1, f"from .model import build, {owner} as Form", module="api")
    header.unit_id = "api-header"
    header.symbol, header.kind = "", "file_header"
    patch = _row("", 63, "Form.__new__ = other", module="api" if same_module else "__init__")
    patch.symbol, patch.kind = "", "other"
    rows.append(patch if patch_first else header)
    hidden.append(header if patch_first else patch)
    result = await _place(rows, hidden)
    if not same_module:
        assert result[1:4] == rows[5:8]
    elif owner == "Setting":
        assert result is rows
    else:
        assert result == [rows[0], rows[5], *rows[1:5], *rows[6:]]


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
        _QUERY.replace("check=small)", ") if enabled else forms.disabled()"),
        _QUERY.replace("check=small)", ") or forms.disabled()"),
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
        "replaced_in_factory",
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
    if case == "replaced_in_factory":
        rows[2] = _row(
            "build", 10, "def build(check):\n    Setting.check = other\n    return Setting(check)"
        )
    assert await _place(rows, hidden) is rows
