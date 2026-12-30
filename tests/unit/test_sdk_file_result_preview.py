"""Compare a final field assignment with a visible helper on the returned value."""

from __future__ import annotations

import ast
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest
from loom.code import CodeClient
from loom.file_selection import FileSelection, LinkedPair

from tests.unit.test_sdk_file_handoffs import _REV, _catalog

_ORDER = "lib/orders.py"
_FORMAT = "lib/codes.py"
_AUDIT = "lib/logs.py"
_QUERY = (
    "The SKU on my OrderDraft expands 7X but leaves the token 3B intact. "
    "Where does processing apply the final formatting pass and what determines which tokens are expanded?"
)
_FILES = {
    _ORDER: """from .codes import render

class OrderDraft:
    def process_sku(self, sku):
        if not sku:
            self.sku = sku
            return
        sku = render(sku.strip())
        self.sku = sku
""",
    _FORMAT: """products = {"7X": "lens"}

def expand(code):
    '''Expand tokens listed in the product table.'''
    parts = code.split()
    for i, part in enumerate(parts):
        if part in products:
            parts[i] = products[part]
        elif not part.isalnum():
            raise ValueError(f"Bad token: {part}")
    return " ".join(parts)

def render(code):
    style = ">8"
    try:
        return format(expand(code), style)
    except ValueError:
        return format(code, style)
""",
    _AUDIT: """class Journal:
    def save(self, sku):
        self.last = sku
""",
}
_LINKS = ((0, 1, 1, 1),)
pytestmark = pytest.mark.asyncio


def _row(path: str, text: str) -> dict[str, Any]:
    tree = ast.parse(text)
    fn = next(n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef))
    scope = next((n.name + "::" for n in tree.body if isinstance(n, ast.ClassDef)), "")
    start = fn.lineno
    lines = text.splitlines()
    return dict(
        path=path,
        start_line=start,
        end_line=fn.end_lineno,
        symbol=path[:-3].replace("/", ".") + "::" + scope + fn.name,
        kind="function",
        body="".join(f"{n}\t{lines[n - 1]}\n" for n in range(start, start + 2)),
        granularity="preview",
        elided=False,
        via="both",
        next=f"code.read expected_commit={_REV}",
    )


async def _choice(query: str, rows: list[dict[str, Any]]) -> FileSelection:
    reply = dict(as_of=dict(status="fresh", commit=_REV), retrieval_risk="low", results=rows)
    agent = Mock(org="main")
    agent.transport.post = AsyncMock(return_value=reply)
    choice = await CodeClient(agent).file_selection(query, namespace="code-parcel")
    agent.transport.post.assert_awaited_once()
    return choice


@pytest.mark.parametrize("paths", [(_AUDIT, _FORMAT, _ORDER), (_ORDER, _FORMAT)])
async def test_pair_needs_both_openings_and_texts(paths: tuple[str, ...]) -> None:
    local = _catalog(_FILES, _LINKS).with_sources(_FILES, expected_commit=_REV)
    assert local
    assert not local.shortlist(_QUERY, expected_commit=_REV)
    choice = await _choice(_QUERY, [_row(p, _FILES[p]) for p in paths])
    assert not choice.shortlist
    assert choice.linked_pair(_QUERY, sources=local, expected_commit=_REV) is None
    assert not choice.candidate_lines(_QUERY, sources=local, texts=_FILES, expected_commit=_REV)
    endpoints = {_ORDER: _FILES[_ORDER], _FORMAT: _FILES[_FORMAT]}
    assert choice.inspect_preview(_QUERY, sources=local, texts=endpoints, expected_commit=_REV) == (
        LinkedPair(_ORDER, _FORMAT, "indexed_call"),
        (),
    )
    assert not choice.shortlist


async def test_lowercase_field_and_a_plain_return() -> None:
    query = _QUERY.replace("SKU", "label").replace("token 3B", "token 32")
    source = _FILES[_ORDER].replace("sku", "label")
    codec = _FILES[_FORMAT].split("    style =")[0] + "    return format(expand(code))\n"
    files = {_ORDER: source, _FORMAT: codec}
    local = _catalog(files, _LINKS).with_sources(files, expected_commit=_REV)
    assert local
    choice = await _choice(query, [_row(p, s) for p, s in files.items()])
    assert choice.inspect_preview(query, sources=local, texts=files, expected_commit=_REV) == (
        LinkedPair(_ORDER, _FORMAT, "indexed_call"),
        (),
    )


@pytest.mark.parametrize(
    ("path", "before", "after"),
    [
        (_ORDER, "from .codes", "from .other"),
        (_ORDER, "class OrderDraft", "render = str\nclass OrderDraft"),
        (_ORDER, "sku = render", "render = int\n        sku = render"),
        (_ORDER, "sku = render", "sku = other"),
        (_ORDER, "self.sku = sku", "self.record = sku"),
        (_ORDER, "render(sku.strip())", "render(sku.strip())\n        sku = sku.lower()"),
        (_ORDER, "render(sku.strip())", "render('fixed')"),
        (
            _ORDER,
            "sku = render(sku.strip())",
            "saved, sample = sku, 'fixed'\n        sku = render(sample)",
        ),
        (
            _ORDER,
            "sku = render(sku.strip())",
            "saved, sku = sku, 'fixed'\n        sku = render(sku)",
        ),
        (_FORMAT, 'return " ".join(parts)', 'parts[:] = [code]\n    return " ".join(parts)'),
        (_FORMAT, 'return " ".join(parts)', 'parts.clear()\n    return " ".join(parts)'),
        (
            _FORMAT,
            "parts[i] = products[part]",
            "parts[i] = products[part]\n            parts[i] = part",
        ),
        (_ORDER, "render(sku.strip())", "render(str(1))"),
        (_ORDER, "sku = render(sku.strip())", "sample = 'fixed'\n        sku = render(sample)"),
        (_ORDER, "sku = render", "sku = 'fixed'\n        sku = render"),
        (_ORDER, "sku = render", "if failed:\n            sku = 'fixed'\n        sku = render"),
        (_FORMAT, 'return " ".join(parts)', "return str(code)"),
        (_FORMAT, "parts[i] =", "other[i] ="),
        (_FORMAT, '".join(parts)', '".join(products)'),
        (_FORMAT, "parts = code.split()", 'parts = "fixed".split()'),
        (
            _ORDER,
            "strip())\n        self.sku = sku",
            "strip())\n        self.sku = sku\n        self.sku = None",
        ),
        (_ORDER, "class OrderDraft", "class OrderDraft:\n    pass\nclass OrderDraft"),
        (_FORMAT, "def expand", "@decorator\ndef expand"),
        (_FORMAT, "def render", "expand = int\ndef render"),
        (_FORMAT, "style =", "expand = str\n    style ="),
        (_FORMAT, "expand(code), style", "expand(style), style"),
        (_FORMAT, "format(expand(code)", "str(expand(code)"),
        (_FORMAT, "expand(code), style", "code, style"),
        (
            _FORMAT,
            "return format(code, style)",
            "return format(code, style)\n    finally:\n        return code",
        ),
        (_FORMAT, "parts = code.split()", "parts = 'test'.split()"),
        (_FORMAT, "Bad token", "Bad input"),
        (_FORMAT, "parts = code.split()", "return code\n    parts = code.split()"),
        (_FORMAT, "return format(code, style)", "yield code"),
        (_FORMAT, 'return " ".join(parts)', "return code"),
    ],
)
async def test_missing_source_support(path: str, before: str, after: str) -> None:
    assert before in _FILES[path]
    files = _FILES | {path: _FILES[path].replace(before, after)}
    local = _catalog(files, _LINKS).with_sources(files, expected_commit=_REV)
    assert local
    choice = await _choice(_QUERY, [_row(p, s) for p, s in files.items()])
    assert (
        choice.inspect_preview(_QUERY, sources=local, texts=files, expected_commit=_REV)[0] is None
    )


@pytest.mark.parametrize(
    "query",
    [
        _QUERY.replace("OrderDraft", "Journal"),
        _QUERY.replace("OrderDraft", "OrderDraft and Journal"),
        _QUERY.replace("OrderDraft", "outside.OrderDraft"),
        _QUERY.replace("SKU", "price"),
        _QUERY.replace("formatting", "billing"),
        _QUERY.replace("apply", "log"),
        _QUERY.replace("are expanded", "are encrypted"),
        _QUERY.replace("are expanded", "are marked for deletion"),
        _QUERY.replace("processing", "storage"),
        _QUERY.replace("which tokens are expanded", "which units are delivered"),
        _QUERY.replace("the token", "the value"),
        _QUERY.replace("expanded?", "expanded in the tests?"),
        _QUERY.replace("expanded?", "expanded in one file?"),
    ],
)
async def test_each_question_needs_its_own_evidence(query: str) -> None:
    local = _catalog(_FILES, _LINKS).with_sources(_FILES, expected_commit=_REV)
    assert local
    choice = await _choice(query, [_row(p, s) for p, s in _FILES.items()])
    assert (
        choice.inspect_preview(query, sources=local, texts=_FILES, expected_commit=_REV)[0] is None
    )


async def test_both_endpoints_must_be_current_and_exact() -> None:
    local = _catalog(_FILES, _LINKS).with_sources(_FILES, expected_commit=_REV)
    assert local
    rows = [_row(p, s) for p, s in _FILES.items()]
    choice = await _choice(_QUERY, rows)
    for i, path in enumerate((_ORDER, _FORMAT)):
        changed = _FILES | {path: _FILES[path] + "# revised\n"}
        assert (
            choice.inspect_preview(_QUERY, sources=local, texts=changed, expected_commit=_REV)[0]
            is None
        )
        row = rows[i]
        for alteration in (
            {"end_line": row["end_line"] - 1},
            {"symbol": row["symbol"] + "_new"},
            {"kind": "class"},
            {"body": f"{row['start_line']}\tpass\n"},
        ):
            wrong = await _choice(_QUERY, [row | alteration, rows[1 - i]])
            assert (
                wrong.inspect_preview(_QUERY, sources=local, texts=_FILES, expected_commit=_REV)[0]
                is None
            )
        missing = await _choice(_QUERY, [row, rows[2]])
        assert (
            missing.inspect_preview(_QUERY, sources=local, texts=_FILES, expected_commit=_REV)[0]
            is None
        )


async def test_the_import_and_a_unique_indexed_target_are_both_required() -> None:
    files = _FILES | {"lib/more.py": "def render(code):\n    return code\n"}
    choice = await _choice(_QUERY, [_row(p, s) for p, s in _FILES.items()])
    for links in ((), _LINKS + ((0, 1, 3, 0),)):
        local = _catalog(files, links).with_sources(files, expected_commit=_REV)
        assert local
        assert (
            choice.inspect_preview(_QUERY, sources=local, texts=files, expected_commit=_REV)[0]
            is None
        )
