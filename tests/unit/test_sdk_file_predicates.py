"""Trace a property check through a type guard used in the caller's result."""

import sys

import pytest
from loom.file_catalog import from_files

from tests.unit.test_sdk_file_defaults import _SHA, _file

_ENTRY = "mail/filter.ts"
_HELPER = "mail/stamps.ts"
_FILTER = """import { hasStamp } from './stamps'
export function canDispatch(item: any): item is Parcel {
  return hasStamp(item) && 'weight' in item && typeof item.weight === 'number'
}
"""
_STAMP = """export function hasStamp(value: any): value is Marked {
  return typeof value.stamp === 'string'
}
"""
_REPORT = (
    "We gave canDispatch a box with a string stamp and a crate with a null stamp, "
    "both with a number weight. Which stamp guard rejects the crate and accepts the box?"
)
_SHORT = "Where does canDispatch check the stamp?"


def _catalog(first=_FILTER, second=_STAMP, *, linked=True, stale=False, other=""):
    sources = {_ENTRY: first, _HELPER: second}
    files = [
        _file(_ENTRY, first, ("canDispatch", "function", 2, 4)),
        _file(_HELPER, second, ("hasStamp", "function", 1, second.count("\n") - int(stale))),
    ]
    if other:
        sources["mail/extra.ts"] = second
        files.append(_file("mail/extra.ts", second, (other, "function", 1, 3)))
    for file in files:
        file["links"] = []
    if linked:
        files[0]["links"].append([0, 1, 0, "calls"])
    if other == "anotherCheck":
        files[0]["links"].append([0, 2, 0, "calls"])
    catalog = from_files(
        "org",
        "code-demo",
        dict(
            files=files, total=len(files), truncated=False, as_of=dict(status="fresh", commit=_SHA)
        ),
        extension=".ts",
        include_links=True,
    )
    assert catalog
    return catalog, sources


def _check(query=_REPORT, *, expected=(), **kwargs):
    catalog, sources = _catalog(**kwargs)
    eager = catalog.with_sources(sources, expected_commit=_SHA)
    reads = []

    def read(commit, paths):
        reads.append((commit, paths))
        return sources

    lazy = catalog.defer_sources(read, expected_commit=_SHA)
    assert eager and lazy
    assert not catalog.shortlist(query, expected_commit=_SHA)
    for selection in (eager, lazy):
        assert not selection.shortlist(query, expected_commit="b" * 40)
        assert selection.shortlist(query, expected_commit=_SHA) == expected
    eligible = catalog.source_paths_for(query, expected_commit=_SHA)
    if not eligible:
        assert not reads
    if expected:
        assert eligible == tuple(sources)
        assert reads == [(_SHA, tuple(sources))]


@pytest.mark.parametrize(
    "query", [_REPORT, _REPORT.replace(",", ""), _SHORT, "Which stamp check does canDispatch use?"]
)
def test_select_the_guard_that_checks_the_requested_field(query):
    _check(query, expected=(_HELPER,))


def test_a_shared_requirement_is_checked_in_the_caller():
    _check("Which weight guard does canDispatch use?", expected=(_ENTRY,))


def test_a_builtin_accessor_and_a_default_import():
    first = _FILTER.replace("{ hasStamp }", "hasStamp")
    second = """export default function hasStamp(value: any): value is Marked {
  if (typeof value !== 'object' || value === null) return false
  return Object.getPrototypeOf(value) === null
}
"""
    _check(
        "Where does canDispatch check the prototype?",
        first=first,
        second=second,
        expected=(_HELPER,),
    )


@pytest.mark.parametrize(
    "old,new",
    [
        ("a string stamp", "a boolean stamp"),
        ("a box", "a box and a box"),
        ("a crate with a null stamp", "except the crate"),
        ("a crate with a null stamp", "a string stamp crate"),
        ("a crate with a null stamp", "a crate with a null tag"),
        ("a null stamp", "a string stamp"),
        ("a number weight", "a number height"),
        ("a number weight", "a string weight"),
        ("the crate", "the box"),
        ("the box", "the crate"),
        ("rejects", "accepts"),
        ("stamp guard", "weight guard"),
        ("stamp guard", "stamp test"),
        ("canDispatch", "canReceive"),
        ("accepts", "never accepts"),
        ("?", "? Where is the caller defined?"),
    ],
)
def test_the_report_and_requested_outcomes_must_agree(old, new):
    _check(_REPORT.replace(old, new))


@pytest.mark.parametrize(
    "old,new",
    [
        ("./stamps", "./other"),
        ("{ hasStamp }", "hasStamp"),
        ("{ hasStamp }", "type { hasStamp }"),
        ("hasStamp(item)", "!hasStamp(item)"),
        ("hasStamp(item)", "hasStamp(item.child)"),
        ("hasStamp(item)", "hasStamp(item) || true"),
        ("hasStamp(item)", "false && hasStamp(item)"),
        ("return ", "hasStamp(item); return "),
        ("return ", "const hasStamp = () => true; return "),
        ("item is Parcel", "boolean"),
        ("item.weight", "item.size"),
    ],
)
def test_the_return_must_require_the_imported_guard_on_the_original_input(old, new):
    _check(first=_FILTER.replace(old, new))


@pytest.mark.parametrize(
    "replacement",
    [
        "typeof value.stamp !== 'string'",
        "typeof value.label === 'string' /* value.stamp */",
        "typeof another.stamp === 'string'",
        "true || typeof value.stamp === 'string'",
        "false && typeof value.stamp === 'string'",
    ],
)
def test_the_callee_must_compare_the_field_on_its_parameter(replacement):
    _check(second=_STAMP.replace("typeof value.stamp === 'string'", replacement))


@pytest.mark.parametrize(
    "overrides",
    [
        {"linked": False},
        {"stale": True},
        {"other": "hasStamp"},
        {"other": "hasStamp#2"},
        {"other": "anotherCheck"},
    ],
)
def test_require_unique_current_declarations_and_an_observed_call(overrides):
    _check(**overrides)


def test_missing_parser_does_not_read_for_a_report(monkeypatch):
    monkeypatch.setitem(sys.modules, "tree_sitter_typescript", None)
    catalog, _ = _catalog()
    assert not catalog.source_paths_for(_REPORT, expected_commit=_SHA)
    _check()


_WALK = """export function hasStamp(value: any): value is Marked {
  let top = value;
  while (Object.getPrototypeOf(top) !== null) {
    top = Object.getPrototypeOf(top);
  }
  return Object.getPrototypeOf(value) === null || Object.getPrototypeOf(value) === top;
}
"""
_BUILTIN = "Which prototype check does canDispatch use?"


def test_a_comparison_against_the_root_and_null():
    _check(
        _BUILTIN,
        first=_FILTER.replace("item.weight", "(item as Parcel).weight"),
        second=_WALK,
        expected=(_HELPER,),
    )


@pytest.mark.parametrize(
    "old,new",
    [
        ("top = value", "top = other"),
        ("top) !== null", "top) === null"),
        ("top = Object.getPrototypeOf(top)", "top = Object.getPrototypeOf(value)"),
        ("value) === null", "top) === null"),
        ("value) === top", "value) !== top"),
        (" || ", " && "),
        ("value) === top", "value) === value"),
    ],
)
def test_a_walk_or_comparison_on_another_value_does_not_prove_the_check(old, new):
    _check(_BUILTIN, second=_WALK.replace(old, new))


def test_an_exact_tag_can_locate_a_check_but_its_type_alone_cannot_prove_acceptance():
    tagged = _STAMP.replace("typeof value.stamp === 'string'", "value.stamp === 'inspected'")
    _check(_SHORT, second=tagged, expected=(_HELPER,))
    _check(second=tagged)


def test_a_field_named_prototype_does_not_establish_the_chain():
    second = _STAMP.replace("typeof value.stamp === 'string'", "value.prototype === null")
    _check(_BUILTIN, second=second)
