"""Only an absence test on the requested value can supply its default."""

from __future__ import annotations

from unittest.mock import Mock

import pytest
from loom.file_catalog import from_files

from server.code.domain.extract.lang_go import parse_go

_SHA = "d" * 40
_PATH = "choose.go"
_MAP = """package parcels
type Rack struct { bins map[string]any }
func (r *Rack) FindParcel(label string, defaultParcel any) any {
    item, exists := r.bins[label]
    if !exists {
        return defaultParcel
    }
    return item
}
"""
_EMPTY = """package parcels
type laneSorter string
type Parcel struct { Lane string; Seal *int }
func (s laneSorter) Sort(p *Parcel) bool {
    lane := p.Lane
    if lane == "" {
        if p.Seal == nil {
            lane = "green"
        } else {
            lane = "blue"
        }
    }
    return accepts(s, lane)
}
"""
_MISSING = "What check in FindParcel returns the default only when a label is missing?"
_TWO = (
    "The parcel has no lane. Where does the sorter use the seal to choose between GREEN and BLUE?"
)


def _select(query, source, expect, *, rival="", stale=False, read=None):
    texts = {_PATH: source, "other.go": rival or "package parcels\nfunc Other() {}\n"}
    files = []
    for path, text in texts.items():
        rows = []
        for r in parse_go(path, text.encode()).symbols:
            if r.kind in ("struct", "function"):
                rows.append(
                    dict(
                        name=r.name,
                        kind=r.kind,
                        qualified_name=r.qualified_name,
                        tier="treesitter",
                        start_line=r.start_line,
                        end_line=r.end_line - int(stale and r.end_line > r.start_line),
                    )
                )
        files.append(
            dict(
                path=path,
                indexed_commit=_SHA,
                size_bytes=len(text.encode()),
                loc=text.count("\n") + 1,
                declarations=rows,
            )
        )
    catalog = from_files(
        "main",
        "code-routes",
        dict(files=files, total=2, as_of=dict(status="fresh", commit=_SHA), truncated=False),
        extension=".go",
    )
    assert catalog
    assert not catalog.shortlist(query, expected_commit=_SHA)
    supplier = Mock(return_value=texts)
    for local in (
        catalog.with_sources(texts, expected_commit=_SHA),
        catalog.defer_sources(supplier, expected_commit=_SHA),
    ):
        assert local
        assert not local.shortlist(query, expected_commit="a" * 40)
        assert local.shortlist(query, expected_commit=_SHA) == expect
    if read is not None:
        assert supplier.call_count == read


@pytest.mark.parametrize("query,text", [(_MISSING, _MAP), (_TWO, _EMPTY)])
def test_default_stays_with_its_absence_check(query, text):
    _select(query, text, (_PATH,), read=1)
    _select(query, text, (), stale=True)
    _select(query, text, (), rival=text)


@pytest.mark.parametrize(
    "old,new",
    [
        ("!exists", "exists"),
        ("!exists", "item == nil"),
        ("r.bins[label]", "r.bins[other]"),
        ("return defaultParcel", "return item"),
        ("return item", "return defaultParcel"),
        ("return item", "return other"),
        ("return defaultParcel", "return wrong // defaultParcel"),
        ("if !exists", "item = nil; if !exists"),
    ],
)
def test_key_presence_does_not_mean_a_nonempty_value(old, new):
    _select(_MISSING, _MAP.replace(old, new), ())


@pytest.mark.parametrize(
    "old,new",
    [
        ("p.Lane", "other.Lane"),
        ("p.Seal", "other.Seal"),
        ("p.Seal", "p.Contents"),
        ('lane == ""', 'lane != ""'),
        ("p.Seal == nil", "other != nil"),
        ('lane = "blue"', 'code = "blue"'),
        ('lane = "green"', 'lane = "red"'),
        ("accepts(s, lane)", "accepts(s, other)"),
        ("accepts(s, lane)", "true"),
        ('lane = "blue"', 'lane = "blue"; lane = "green"'),
        ("return accepts", 'lane = "red"; return accepts'),
    ],
)
def test_alternatives_must_reach_the_same_use(old, new):
    _select(_TWO, _EMPTY.replace(old, new), ())


@pytest.mark.parametrize(
    "query,source",
    [
        (_MISSING.replace("missing", "present"), _MAP),
        (_MISSING.replace("FindParcel", "Other"), _MAP),
        (_MISSING.replace("check in", "test of"), _MAP),
        (_MISSING.replace("a label", "a parcel"), _MAP),
        (_MISSING.replace("returns", "logs"), _MAP),
        (_TWO.replace("has no", "has a"), _EMPTY),
        (_TWO.replace("BLUE", "RED"), _EMPTY),
        (_TWO.replace("GREEN", "BLUE"), _EMPTY),
        (_TWO.replace("sorter", "parser"), _EMPTY),
        (_TWO.replace("seal", "sum"), _EMPTY),
        (_TWO.replace("BLUE", "BLUE and why"), _EMPTY),
        (_TWO.replace("sorter", "sorter not"), _EMPTY),
    ],
)
def test_direction_operand_and_result_all_matter(query, source):
    _select(query, source, ())


@pytest.mark.parametrize("noun", ["condition", "branch"])
def test_naming_a_branch_still_requires_the_same_map_lookup(noun):
    query = _MISSING.replace("check", noun)
    _select(query, _MAP, (_PATH,), read=1)
    _select(query, _MAP.replace("!exists", "item == nil"), ())
