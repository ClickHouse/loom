"""Require a verified handoff before attributing lookup precedence to a helper."""

from __future__ import annotations

import ast
from typing import Any
from unittest.mock import Mock

import pytest
from loom.file_catalog import from_files

_REV = "1" * 40
_MAIN = "lib/archive.py"
_HELP = "lib/extract.py"
_LOOKUP = "Where does Archive.read_field decide whether to try an item or attribute first?"
_PATH = (
    "A record has a dictionary entry and an attribute under one key. "
    "When Archive.read_field reads a dotted path, where does it decide when to fall back?"
)
_WRAPPER = """\
from .extract import read_one

class Archive:
    def read_field(self, record, label, missing):
        return read_one(record, label, missing)
"""
_DIRECT = """\
def read_one(value, field, alt):
    try:
        return value[field]
    except KeyError:
        return getattr(value, field, alt)
"""
_MULTI = '''\
def read_one(obj, path, fallback):
    """Follow a path through several entries."""
    if "." in path:
        for piece in path.split("."):
            obj = fetch(obj, piece, fallback)
    else:
        obj = fetch(obj, path, fallback)
    return obj

def fetch(value, field, alt):
    if not hasattr(value, "__getitem__"):
        return getattr(value, field, alt)
    try:
        return value[field]
    except (TypeError, KeyError):
        return getattr(value, field, alt)
'''


def _check(
    expected: tuple[str, ...],
    *,
    query: str = _PATH,
    source: str = _MULTI,
    wrapper: str = _WRAPPER,
    link: bool = True,
    stale: str = "",
    reads: int | None = None,
) -> None:
    texts = {_MAIN: wrapper, _HELP: source, "lib/guide.py": "def help_page(): pass\n"}
    files: list[dict[str, Any]] = []
    for path, text in texts.items():
        rows = []
        for node in ast.walk(ast.parse(text)):
            if isinstance(node, (ast.FunctionDef, ast.ClassDef)):
                name = ("Archive::" if node.name == "read_field" else "") + node.name
                rows.append(
                    dict(
                        name=node.name,
                        qualified_name=path[:-3].replace("/", ".") + "::" + name,
                        tier="treesitter",
                        kind="class" if isinstance(node, ast.ClassDef) else "function",
                        start_line=node.lineno,
                        end_line=node.end_lineno + int(stale == node.name),
                    )
                )
        files.append(
            dict(
                path=path,
                declarations=rows,
                loc=text.count("\n") + 1,
                indexed_commit=_REV,
                size_bytes=len(text.encode()),
                links=[],
            )
        )
    if link:
        files[0]["links"] = [[1, 1, 0, "calls"]]
    catalog = from_files(
        "main",
        "code-records",
        dict(
            files=files, total=len(files), truncated=False, as_of=dict(status="fresh", commit=_REV)
        ),
        include_links=True,
    )
    assert catalog
    read = Mock(return_value=texts)
    eager = catalog.with_sources(texts, expected_commit=_REV)
    deferred = catalog.defer_sources(read, expected_commit=_REV)
    for local in (eager, deferred):
        assert local
        assert not local.shortlist(query, expected_commit="0" * 40)
        assert local.shortlist(query, expected_commit=_REV) == expected
    if reads is not None:
        assert read.call_count == reads


def test_lookup_can_be_direct_or_delegated_per_component():
    _check((_HELP,), reads=1)
    _check((_HELP,), query=_LOOKUP, source=_DIRECT, reads=1)
    _check((_HELP,), wrapper=_WRAPPER.replace("from .extract", "from lib.extract"))
    _check(
        (_HELP,),
        query="Where does Archive.read_field choose between a property and mapping access?",
    )
    _check(
        (_HELP,),
        query="Where does Archive.read_field fall back to an attribute if a mapping key is missing?",
    )
    _check((_HELP,), query=_PATH.replace("decide when to fall back", "determine the order"))
    _check((), source=_DIRECT)


@pytest.mark.parametrize(
    "query",
    [
        _PATH.replace("Archive", "Panel"),
        _PATH.replace("decide when to fall back", "first open a database connection"),
        "Where does Archive.read_field first log a missing item or attribute?",
        "Where does Archive.read_field fall back to mapping access when an attribute is missing?",
        "Where does Archive.read_field pick the attribute first and fall back to an item?",
        _PATH.replace("Archive.read_field", "Archive.read_field and Other.read_field"),
        _PATH.replace("dictionary entry", "timestamp"),
        _PATH.replace("attribute", "function"),
        _PATH.replace("fall back", "call an expensive database"),
        _PATH.replace("decide", "not decide"),
        _PATH.replace("decide when to fall back", "log fallback errors and write records"),
        _LOOKUP.replace("an item or attribute first", "an attribute first"),
        _LOOKUP.replace("first?", "first and show the fallback?"),
        _LOOKUP.replace("an item or attribute first", "the attribute before the item"),
        _LOOKUP.replace("first?", "first and where are the tests?"),
        _LOOKUP.replace("first?", "first in another file?"),
    ],
)
def test_unrelated_or_conflicting_question_does_not_pick_a_helper(query):
    _check((), query=query, reads=0)


@pytest.mark.parametrize(
    "before,after",
    [
        (".extract", ".other"),
        ("class Archive", "read_one = replacement\nclass Archive"),
        ("class Archive", "from context import *\nclass Archive"),
        ("return read_one", "return other"),
        ("record, label, missing)", "label, record, missing)"),
        ("return read_one", "read_one = getattr\n        return read_one"),
    ],
)
def test_call_must_forward_the_original_arguments(before, after):
    start, sep, end = _WRAPPER.rpartition(before)
    assert sep
    _check((), wrapper=start + after + end)


@pytest.mark.parametrize(
    "before,after",
    [
        ("value[field]", "value[other]"),
        ("getattr(value, field, alt)", "getattr(value, other, alt)"),
        ("getattr(value, field, alt)", "lookup(value, field, alt)"),
        ("(TypeError, KeyError)", "AttributeError"),
        ("def fetch", "getattr = custom\ndef fetch"),
        ("def fetch", "KeyError = OtherError\ndef fetch"),
        ("def fetch", "@custom\ndef fetch"),
        ("obj, piece, fallback", "obj, path, fallback"),
        ('path.split(".")', 'path.split("/")'),
        ("return obj", "return fallback"),
        ("fetch(obj, path, fallback)", "fetch(obj, path, None)"),
        ('"__getitem__"', '"__len__"'),
    ],
)
def test_unrelated_reads_and_unverified_exceptions_do_not_count(before, after):
    assert before in _MULTI
    _check((), source=_MULTI.replace(before, after))


def test_require_observed_call_and_current_spans():
    _check((), link=False, reads=0)
    for name in ("Archive", "read_field", "read_one", "fetch"):
        _check((), stale=name)
