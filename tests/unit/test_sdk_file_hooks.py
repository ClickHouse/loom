"""A decorator can link an indexed class to its state loader without a call edge."""

from __future__ import annotations

import ast
from unittest.mock import Mock

import pytest
from loom.file_catalog import from_files

_REV = "a" * 40
_PATHS = ("lib/parcel.py", "lib/rebuild.py")
_QUESTION = (
    "Where does Parcel enable pickle compatibility, and where does its hook "
    "verify the keys before setting fields in order?"
)
_CLASS = """\
from dataclasses import dataclass
from .rebuild import install as adapt

@adapt
@dataclass(slots=True, frozen=True)
class Parcel:
    weight: int
    label: str
"""
_HELPER = """\
from dataclasses import fields as schema

def load(record, data):
    columns = schema(record)
    if isinstance(data, dict):
        labels = [column.name for column in columns]
        if data.keys() != set(labels):
            raise ValueError(data)
        data = [data[key] for key in labels]
    for col, item in zip(columns, data, strict=True):
        object.__setattr__(record, col.name, item)

def install(model):
    model.__setstate__ = load
    return model
"""


def _check(
    expected, *, query=_QUESTION, owner=_CLASS, helper=_HELPER, stale="", extra=None, reads=None
):
    files = []
    sources = dict(zip(_PATHS, (owner, helper), strict=True))
    if extra:
        sources.update(extra)
    for path, text in sources.items():
        rows = []
        for node in ast.parse(text).body:
            if isinstance(node, (ast.FunctionDef, ast.ClassDef)):
                rows.append(
                    dict(
                        name=node.name,
                        qualified_name=path[:-3].replace("/", ".") + "::" + node.name,
                        kind="class" if isinstance(node, ast.ClassDef) else "function",
                        start_line=node.lineno,
                        end_line=node.end_lineno + int(node.name == stale),
                        tier="treesitter",
                    )
                )
        files.append(
            dict(
                path=path,
                declarations=rows,
                indexed_commit=_REV,
                links=[],
                size_bytes=len(text.encode()),
                loc=text.count("\n") + 1,
            )
        )
    catalog = from_files(
        "main",
        "code-parcel",
        dict(
            files=files, total=len(files), truncated=False, as_of=dict(status="fresh", commit=_REV)
        ),
        include_links=True,
    )
    assert catalog
    reader = Mock(return_value=sources)
    eager = catalog.with_sources(sources, expected_commit=_REV)
    lazy = catalog.defer_sources(reader, expected_commit=_REV)
    assert eager and lazy
    for local in (eager, lazy):
        assert local.shortlist(query, expected_commit="e" * 40) == ()
        assert local.shortlist(query, expected_commit=_REV) == expected
    if reads is not None:
        assert reader.call_count == reads
    if reads:
        assert catalog.source_paths_for(query, expected_commit=_REV)


def test_restore_follows_the_imported_decorator():
    _check(_PATHS, reads=1)
    _check(
        _PATHS,
        query="I am unpickling a Parcel. Locate where it registers the decorator and "
        "where the state hook validates dict keys before assigning the fields in declaration order.",
        owner=_CLASS.replace("from dataclasses import dataclass", "import dataclasses")
        .replace("@dataclass(", "@dataclasses.dataclass(")
        .replace("install as adapt", "install")
        .replace("@adapt", "@install"),
        helper=_HELPER.replace(
            "from dataclasses import fields as schema", "import dataclasses as dc"
        )
        .replace("schema(record)", "dc.fields(record)")
        .replace(
            "raise ValueError(data)", "reason = f'bad {data}'\n            raise TypeError(reason)"
        ),
        reads=1,
    )
    _check(_PATHS, extra={"lib/other.py": "def install(cls): return cls\n"})
    _check(
        _PATHS,
        query="Where does Parcel install __setstate__ and where does the hook check "
        "mapping keys and then restore fields?",
        reads=1,
    )


@pytest.mark.parametrize("name", ["Parcel", "load", "install"])
def test_each_declaration_must_have_the_indexed_span(name):
    _check((), stale=name)


@pytest.mark.parametrize(
    "before,after",
    [
        ("from .rebuild", "from .other"),
        ("@adapt", "@other"),
        ("@dataclass(slots=True", "@dataclass(other, slots=True"),
        ("@dataclass(slots=True", "@dataclass(slots=change()"),
        ("    label: str", "    label: str\nParcel.__setstate__ = replacement"),
        ("@adapt", "adapt = other\n@adapt"),
        ("@adapt", "from extra import *\n@adapt"),
        ("@adapt", "@override\n@adapt"),
        (
            "@adapt\n@dataclass(slots=True, frozen=True)",
            "@dataclass(slots=True, frozen=True)\n@adapt",
        ),
        ("from dataclasses", "from wrappers"),
        ("class Parcel:", "class Parcel:\n    def __setstate__(self, value): pass"),
    ],
)
def test_owner_must_apply_the_verified_decorator_last(before, after):
    _check((), owner=_CLASS.replace(before, after))


@pytest.mark.parametrize(
    "before,after",
    [
        ("model.__setstate__", "elsewhere.__setstate__"),
        ("model.__setstate__", "model.__getstate__"),
        ("return model", "return other"),
        ("= load", "= other"),
        ("def install", "load = other\ndef install"),
        ("def load", "zip = custom\ndef load"),
        ("def load", "@replace\ndef load"),
        ("from dataclasses", "from wrappers"),
        ("schema(record)", "schema(other)"),
        ("isinstance(data", "isinstance(other"),
        ("column.name", "column.type"),
        ("data.keys()", "other.keys()"),
        ("!= set", "== set"),
        ("set(labels)", "set(columns)"),
        ("raise ValueError(data)", "return"),
        ("raise ValueError(data)", "raise ValueError((yield data))"),
        ("data[key]", "data['x']"),
        ("for key in labels", "for key in data"),
        ("zip(columns, data", "zip(columns, other"),
        ("strict=True", "strict=False"),
        ("col.name, item", "col.name, col"),
        ("__setattr__(record", "__setattr__(other"),
    ],
)
def test_key_check_and_assignment_must_follow_the_same_data(before, after):
    assert before in _HELPER
    _check((), helper=_HELPER.replace(before, after))


@pytest.mark.parametrize(
    "before,after",
    [
        ("Parcel", "Ticket"),
        ("Parcel", "Ticket or Parcel"),
        ("enable", "disable"),
        ("pickle", "JSON"),
        ("verify", "skip"),
        ("verify", "not verify"),
        ("keys", "values"),
        ("before", "after"),
        ("in order", "in reverse order"),
        ("setting fields", "deleting fields"),
        ("?", " and show its tests?"),
    ],
)
def test_unrelated_and_conflicting_requests_skip_the_read(before, after):
    _check((), query=_QUESTION.replace(before, after), reads=0)


def test_an_ambiguous_owner_cannot_choose_the_hook():
    _check((), extra={"lib/other.py": "class Parcel: pass\n"}, reads=0)


@pytest.mark.parametrize(
    "operation",
    ['setattr(Parcel, "__setstate__", replace)', 'delattr(Parcel, "__setstate__")'],
)
def test_the_installed_hook_cannot_be_replaced_or_removed(operation):
    _check(
        (),
        owner=_CLASS + f"from .other import replace\n{operation}\n",
        extra={"lib/other.py": "def replace(record, data): pass\n"},
    )


def test_an_unrelated_attribute_or_package_does_not_hide_the_hook():
    _check(
        _PATHS,
        owner=_CLASS + 'setattr(Parcel, "description", "outbound")\n',
        extra={"lib/other/__init__.py": "def install(cls): return cls\n"},
    )


def test_the_sibling_package_takes_precedence_over_the_module():
    _check((), extra={"lib/rebuild/__init__.py": "def install(cls): return cls\n"})


def test_installation_and_key_validation_can_be_asked_about_by_file():
    query = (
        "I have an old pickle with dictionary state for Parcel. "
        "Which file enables support for this format on Parcel, "
        "and which one validates field names and restores values in order?"
    )
    _check(_PATHS, query=query, reads=1)
    for old, new in (
        ("on Parcel", "on Shipment"),
        ("Which file", "Which function"),
        ("Which file", "Which method"),
        ("enables", "removes"),
        ("dictionary", "sequence"),
        ("field names", "field types"),
        ("values", "weights"),
        ("in order", "in random order"),
        ("and restores", "or restores"),
    ):
        _check((), query=query.replace(old, new))
