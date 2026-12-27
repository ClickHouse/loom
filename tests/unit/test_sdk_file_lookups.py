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
_EXPORT = (
    _WRAPPER
    + """
    def export(self, record):
        return self.read_field(record, record.field, None)
"""
)
_DELEGATE = (
    _WRAPPER
    + """
    def export(self, record):
        result = self.entries(record)
        return result

    def entries(self, record):
        output = {}
        for column in self.columns:
            value = column.render(record, fetch=self.read_field)
            output[column.name] = value
        return output
"""
)
_EXAMPLE = (
    'When I export a record with field="team.rank", both team["rank"] and team.rank work. '
    "Which method decides how to look up each segment of the nested path?"
)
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
    other: str = "",
    reads: int | None = None,
) -> None:
    texts = {_MAIN: wrapper, _HELP: source, "lib/guide.py": "def help_page(): pass\n" + other}
    files: list[dict[str, Any]] = []
    for path, text in texts.items():
        rows = []
        tree = ast.parse(text)
        owners = {
            child: cls.name + "::"
            for cls in tree.body
            if isinstance(cls, ast.ClassDef)
            for child in cls.body
        }
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.ClassDef)):
                name = owners.get(node, "") + node.name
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


def test_lookup_examples_bind_both_reads_to_the_assigned_path():
    _check((_HELP,), query=_EXAMPLE, wrapper=_EXPORT, reads=1)
    _check(
        (_HELP,),
        query="I export records with field = 'row.x'. Both row.x and row['x'] work. "
        "Where does it resolve every component of this dotted key?",
        wrapper=_EXPORT,
        reads=1,
    )
    _check((), query=_EXAMPLE, wrapper=_EXPORT, source=_DIRECT)
    _check((), query=_EXAMPLE, wrapper=_EXPORT, link=False, reads=0)
    _check((), query=_EXAMPLE, wrapper=_EXPORT, stale="fetch")
    _check((), query=_EXAMPLE, wrapper=_WRAPPER, reads=0)
    _check((), query=_EXAMPLE, wrapper=_EXPORT.replace("record.field", '"constant"'))
    _check(
        (_HELP,),
        query=_EXAMPLE.split("Which")[0] + "Where does it choose between an item and an attribute?",
        wrapper=_EXPORT,
    )


def test_a_reported_method_can_delegate_one_step_to_a_callback():
    _check((_HELP,), query=_EXAMPLE, wrapper=_DELEGATE, reads=1)
    for name in ("export", "entries"):
        _check((), query=_EXAMPLE, wrapper=_DELEGATE, stale=name)
    _check(
        (),
        query=_EXAMPLE,
        wrapper=_DELEGATE,
        other="class Other:\n    def export(self): pass\n",
        reads=0,
    )
    _check((), query=_EXAMPLE, wrapper=_DELEGATE + "\n    def entries(self): pass\n")


def test_guarded_transforms_keep_the_input_and_the_result():
    wrapper = _DELEGATE.replace(
        "result = self.entries(record)",
        """if self.filters[BEFORE]:
            item = self.apply(BEFORE, record)
        else:
            item = record
        result = self.entries(item)
        if self.filters[AFTER]:
            result = self.apply(AFTER, result)""",
    )
    _check((_HELP,), query=_EXAMPLE, wrapper=wrapper)
    for before, after in [
        ("BEFORE, record", "BEFORE, other"),
        ("item = record", "item = None"),
        ("AFTER, result", "AFTER, record"),
        ("AFTER, result", "BEFORE, result"),
    ]:
        _check((), query=_EXAMPLE, wrapper=wrapper.replace(before, after))


def test_only_recursive_per_item_dispatch_can_precede_the_lookup():
    wrapper = _DELEGATE.replace(
        "def entries(self, record):",
        """def entries(self, record, *, batch=False):
        if batch and record is not None:
            return [self.entries(row, batch=False) for row in record]""",
    )
    _check((_HELP,), query=_EXAMPLE, wrapper=wrapper)
    for before, after in [
        ("self.entries(row", "self.unrelated(row"),
        ("self.entries(row", "other.entries(row"),
        ("for row in record", "for row in other"),
        ("row, batch=False", "row, batch=True"),
        ("if batch and", 'if "." in record.field and'),
    ]:
        _check((), query=_EXAMPLE, wrapper=wrapper.replace(before, after))


@pytest.mark.parametrize(
    "wrapper,before",
    [
        (_EXPORT, "return self.read_field"),
        (_DELEGATE, "result = self.entries"),
        (_DELEGATE, "output = {}"),
    ],
)
def test_an_earlier_exit_can_divert_the_dotted_path(wrapper, before):
    for exit_step in ("return record.nested()", "raise ValueError()"):
        _check(
            (),
            query=_EXAMPLE,
            wrapper=wrapper.replace(
                before, f'if "." in record.field: {exit_step}\n        {before}'
            ),
        )


@pytest.mark.parametrize(
    "change",
    [
        ("record.field", "record.unrelated"),
        ("record.field", "other.field"),
        ("record, record.field", "other, record.field"),
        (
            "return self.read_field(record, record.field",
            'label = "constant"\n        return self.read_field(record, label',
        ),
        ("return self.read_field", 'record.field = "fixed"\n        return self.read_field'),
    ],
)
def test_the_accessor_must_read_the_reported_field_on_the_input(change):
    _check((), query=_EXAMPLE, wrapper=_EXPORT.replace(*change))


@pytest.mark.parametrize(
    "change",
    [
        ("self.entries(record)", "other.entries(record)"),
        ("self.entries(record)", "self.entries(None)"),
        ("result = self.entries", "self.read_field = record.fetch\n        result = self.entries"),
        ("return result", "return record"),
        ("return result", "result: dict = {}\n        return result"),
        ("return result", "result.clear()\n        return result"),
        ("return result", "if record:\n            result = {}\n        return result"),
        ("self.entries(record)", "self.unrelated(record)"),
        ("def entries", "@staticmethod\n    def entries"),
        ("output = {}", "self = other\n        output = {}"),
        ("output = {}", "self.read_field = other\n        output = {}"),
        ("self.columns", "()"),
        ("column.render", "logger.render"),
        ("column.render(record", "column.render(None"),
        ("fetch=self.read_field", "fetch=other.read_field"),
        ("fetch=self.read_field", "fetch=self.no_such_field"),
        ("fetch=self.read_field", "fetch=lambda: self.read_field"),
        ("output[column.name]", "value = None\n            output[column.name]"),
        ("output[column.name]", "continue\n            output[column.name]"),
        ("output[column.name] = value", "output[column.name] = 1"),
        ("return output", "return {}"),
        ("return output", "output.clear()\n        return output"),
        ("return output", "output: dict = {}\n        return output"),
    ],
)
def test_an_unrelated_sibling_or_unused_callback_is_not_an_accessor(change):
    _check((), query=_EXAMPLE, wrapper=_DELEGATE.replace(*change))


@pytest.mark.parametrize(
    "change",
    [
        ('"team.rank"', '"team.level"'),
        ('"team.rank"', '"team"'),
        ('team["rank"]', 'team["level"]'),
        ('team["rank"]', 'other["rank"]'),
        ('team["rank"]', 'team["Rank"]'),
        ("and team.rank", "and team.level"),
        ("and team.rank", "and Team.rank"),
        ("and team.rank", "and other.rank"),
        ("and team.rank", "and team.rank and team.level"),
        ("and team.rank", "and team.rank and team.rank"),
        ("field=", "label="),
        ("field=", 'other="team.rank", field='),
        ("export", "import"),
        ("export", "ignore export"),
        ("export", "never export"),
        ("export", "export or import"),
        ("both", "neither"),
        ("work.", "do not work."),
        ("Which method", "Which test"),
        ("look up", "write"),
        ("look up", "not look up"),
        ("nested path?", "nested path and log a warning?"),
    ],
)
def test_lookup_examples_require_agreement_on_owner_input_and_operation(change):
    _check((), query=_EXAMPLE.replace(*change), wrapper=_EXPORT, reads=0)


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
