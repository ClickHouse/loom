"""`server.knowledge.domain.facets`: each rule kind's raw values, each value type's parse
and canonical text, the first rule that yields a value winning its field, the per-item
bound and the drops counted under their rule. A defect these fail on: a value that does
not parse stored as text, a later rule overriding an earlier one of its field, a value
read in fenced code or in a hidden passage, a span that does not point at its value, an
enum stored in the item's spelling, a drop counted under the wrong rule, a bound cut in
another order than the profile's, a rule holding more values than the item may keep, and
a label, heading or taxonomy word written into the engine."""

from __future__ import annotations

import ast
import re
import tracemalloc
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Any, Final, get_args

import pytest
import re2
from pydantic import BaseModel, ValidationError

from server.knowledge.api.models_knowledge import KnowledgeFacetExplain
from server.knowledge.domain import facets, hidden_text, reference_rules
from server.knowledge.domain.facets import (
    FacetInput,
    FacetRule,
    FacetValue,
    extract,
    parse,
    parse_rule,
    patterned,
)
from server.knowledge.domain.section_split import detect_sections

ROOT = Path(__file__).resolve().parents[2]

TEXT = (
    "Summary line\n\n"
    "## Version\n\n- 26.10\n\n"
    "## Owner\nada@example.com\n\n"
    "## Severity\nSEV-2 first\n\n"
    "```\nSEV-1 in code\n```\n"
)


def item(
    *, title: str = "[P1] [Sales] Release notes", text: str = TEXT, hidden: Any = (), **meta: Any
) -> FacetInput:
    prepared = reference_rules.prepare(text)
    code, code_end = reference_rules.code_spans(prepared), reference_rules.code_end(prepared)
    sections = detect_sections(hidden_text.blank_ranges(text, hidden))
    return FacetInput(title, text, meta, sections, hidden, code, code_end)


def rule(rule_id: str, field: str, value_type: str, inner: dict[str, Any], **kw: Any) -> FacetRule:
    return FacetRule.model_validate(
        {"id": rule_id, "field": field, "type": value_type, "rule": inner, **kw}
    )


def compiled(*rules: FacetRule) -> dict[str, Any]:
    """Each rule's compiled pattern or map lookup, as `compiled_facets` builds them."""
    patterns = {r.id: re2.compile(p) for r in rules if (p := patterned(r)) is not None}
    lookups = {r.id: built for r in rules if (built := facets.lookup(r)) is not None}
    return patterns | lookups


def run(it: FacetInput, *rules: FacetRule, limit: int = 64) -> facets.FacetResult:
    return extract(it, rules, limit=limit, compiled=compiled(*rules))


def values(res: facets.FacetResult) -> list[tuple[str, str]]:
    return [(v.field, v.value) for v in res.values]


# ---- the value types ----


@pytest.mark.parametrize(
    ("value_type", "raw", "canonical"),
    [
        ("keyword", "  Billing  ", "Billing"),
        ("number", "1,234.50", "1234.5"),
        ("number", "-3e2", "-300"),
        ("duration", "90", "90"),
        ("duration", "P1DT2H", "93600"),
        ("duration", "pt30m", "1800"),
        ("version", "v26.10.1-rc1", "v26.10.1-rc1"),
        ("datetime", "2026-12-01T09:30:00+02:00", "2026-12-01T07:30:00.000Z"),
        ("datetime", "2026-12-01", "2026-12-01T00:00:00.000Z"),
        ("boolean", "Yes", "true"),
        ("boolean", "0", "false"),
        ("person", "entity:person/ada", "entity:person/ada"),
        ("person", "Ada", "entity:person/ada"),
        ("address", "https://Tracker.Example.com/ENG/12", "https://tracker.example.com/ENG/12"),
    ],
)
def test_each_type_stores_its_canonical_text(value_type: str, raw: str, canonical: str) -> None:
    v = parse(value_type, raw)
    assert isinstance(v, FacetValue) and (v.value, v.type) == (canonical, value_type)


def test_the_typed_columns_hold_the_value() -> None:
    assert parse("number", "1,234.5").number == 1234.5  # type: ignore[union-attr]
    assert parse("duration", "P1W").number == 604_800  # type: ignore[union-attr]
    assert parse("version", "26.10").version == (26, 10)  # type: ignore[union-attr]
    assert parse("version", "26.9").version < parse("version", "26.10").version  # type: ignore[union-attr]
    assert parse("boolean", "true").number == 1.0  # type: ignore[union-attr]
    t = parse("datetime", "2026-12-01T09:30:00.123456Z")
    assert t.time == datetime(2026, 12, 1, 9, 30, 0, 123000)  # type: ignore[union-attr]


@pytest.mark.parametrize(
    ("value_type", "raw", "reason"),
    [
        ("keyword", "   ", "empty"),
        ("number", "", "empty"),
        ("keyword", "x" * (facets.VALUE_CHARS_MAX + 1), "too_long"),
        ("enum", "Purple", "enum_unknown"),
        ("number", "12abc", "type_invalid"),
        ("number", "1,23", "type_invalid"),
        ("number", "nan", "type_invalid"),
        ("duration", "P", "type_invalid"),
        ("duration", "PT", "type_invalid"),
        ("duration", "-5", "out_of_range"),
        ("version", "next", "type_invalid"),
        ("datetime", "yesterday", "type_invalid"),
        ("datetime", "1850-01-01", "out_of_range"),
        ("datetime", "2400-01-01", "out_of_range"),
        ("datetime", "0001-01-01T00:00:00+01:00", "out_of_range"),
        ("datetime", "9999-12-31T23:30:00-01:00", "out_of_range"),
        ("boolean", "maybe", "type_invalid"),
        ("person", "ada@example.com", "contact_dropped"),
        ("person", "Ada@Example.com", "contact_dropped"),
        ("person", "entity:team/ops", "type_invalid"),
        ("address", "entity:person/ada@example.com", "contact_dropped"),
        ("address", "ada@example.com", "contact_dropped"),
        ("address", "mailto:ada@example.com", "contact_dropped"),
        ("address", "https://cal.example.com/?attendee=ada%40example.com", "contact_dropped"),
        ("address", "https://example.com/" + "x" * facets.VALUE_CHARS_MAX, "too_long"),
        ("person", "a" * (facets.VALUE_CHARS_MAX + 1), "too_long"),
    ],
)
def test_a_value_that_does_not_parse_names_its_reason(
    value_type: str, raw: str, reason: str
) -> None:
    assert parse(value_type, raw, ["Red", "Green"]) == reason
    assert reason in facets.DROP_REASONS


def test_the_value_types_are_the_stored_enum_in_its_order() -> None:
    sql = (ROOT / "schemas" / "migrations" / "317_item_links.sql").read_text()
    stored = re.search(r"`value_type` Enum8\(([^)]*)\)", sql)
    assert stored is not None
    assert tuple(re.findall(r"'([a-z]+)' = \d+", stored.group(1))) == facets.VALUE_TYPES


def test_an_enum_is_matched_without_case_and_stored_as_listed() -> None:
    v = parse("enum", "  gREEN ", ["Red", "Green"])
    assert isinstance(v, FacetValue) and v.value == "Green"


# ---- the rule kinds ----


def test_a_field_rule_reads_a_dotted_path_and_each_item_of_a_list() -> None:
    it = item(fields={"team": "Billing"}, owners=["a", "b", {"x": 1}])
    r1 = rule("team", "team", "keyword", {"kind": "field", "path": "fields.team"})
    r2 = rule("owners", "owner", "keyword", {"kind": "field", "path": "owners"})
    res = run(it, r1, r2)
    assert values(res) == [("team", "Billing"), ("owner", "a"), ("owner", "b")]
    assert res.values[0].explain == {"input": "metadata.fields.team"}


def test_a_label_map_gives_each_matched_entrys_value_once() -> None:
    entries = [
        {"match": ["comp:billing", "billing"], "value": "Billing"},
        {"match": ["comp:"], "prefix": True, "value": "Other"},
    ]
    r = rule(
        "component",
        "component",
        "enum",
        {"kind": "label_map", "entries": entries},
        values=["Billing", "Other"],
    )
    res = run(item(labels=["billing", "comp:billing", "comp:search", "unrelated"]), r)
    assert values(res) == [("component", "Billing"), ("component", "Other")]
    assert [v.explain for v in res.values] == [
        {"input": "metadata.labels", "entry": 0},
        {"input": "metadata.labels", "entry": 1},
    ]


def test_a_map_lookup_finds_every_entry_a_text_matches_in_entry_order() -> None:
    """Fails when the lookup built once per profile answers otherwise than a test of each
    match: an exact match, a prefix match only for an entry with `prefix`, every entry a
    text matches once, in entry order."""
    entries = [
        facets.MapEntry.model_validate({"match": ["comp:search"], "value": "Search"}),
        facets.MapEntry.model_validate({"match": ["comp:"], "prefix": True, "value": "Other"}),
        facets.MapEntry.model_validate({"match": ["comp"], "value": "Bare"}),
        facets.MapEntry.model_validate({"match": ["co", "comp:s"], "prefix": True, "value": "S"}),
    ]
    find = facets.map_lookup(entries)
    assert find("comp:search") == [0, 1, 3]
    assert find("comp:searches") == [1, 3]
    assert find("comp") == [2, 3]
    assert find("co") == [3]
    assert find("c") == [] and find("") == []


def test_a_path_map_takes_the_longest_prefix_of_each_path() -> None:
    entries = [
        {"match": ["src/"], "value": "core"},
        {"match": ["src/billing/"], "value": "billing"},
    ]
    r = rule(
        "area",
        "area",
        "keyword",
        {"kind": "path_map", "input": {"source": "field", "path": "files"}, "entries": entries},
    )
    res = run(item(files=["src/billing/x.py", "src/y.py", "docs/z.md"]), r)
    assert values(res) == [("area", "billing"), ("area", "core")]
    assert res.values[0].explain == {"input": "metadata.files", "entry": 1}


def test_a_path_map_reads_the_lines_of_a_section_with_their_spans() -> None:
    text = "## Files\n- src/billing/x.py\n"
    r = rule(
        "area",
        "area",
        "keyword",
        {
            "kind": "path_map",
            "input": {"source": "section", "heading": "files"},
            "entries": [{"match": ["src/billing/"], "value": "billing"}],
        },
    )
    (v,) = run(item(text=text), r).values
    s, e = v.explain["span"]
    assert text[s:e] == "src/billing/x.py" and v.explain["entry"] == 0


def test_a_template_reads_the_first_line_under_its_generations_heading() -> None:
    gens = [
        {"id": "old", "detect": ["Release"], "heading": "Release"},
        {"id": "new", "detect": ["version", "OWNER"], "heading": "Version"},
    ]
    r = rule("version", "version", "version", {"kind": "template", "generations": gens})
    (v,) = run(item(), r).values
    s, e = v.explain["span"]
    assert (v.value, v.version, TEXT[s:e]) == ("26.10", (26, 10), "26.10")
    assert v.explain["generation"] == "new" and v.explain["input"] == "text"


def test_a_template_no_generation_of_which_matches_counts_unmatched() -> None:
    gens = [{"id": "old", "detect": ["Release"], "heading": "Release"}]
    r = rule("version", "version", "version", {"kind": "template", "generations": gens})
    res = run(item(), r)
    assert res.values == [] and res.unmatched == Counter({"version": 1}) and not res.dropped


def test_title_tags_are_mapped_or_kept_with_their_spans() -> None:
    title = "[P1] [ Sales ] Release notes"
    kept = rule("tag", "tag", "keyword", {"kind": "title_tag"})
    res = run(item(title=title), kept)
    assert values(res) == [("tag", "P1"), ("tag", "Sales")]
    s, e = res.values[1].explain["span"]
    assert title[s:e] == "Sales" and res.values[1].explain["input"] == "title"
    mapped = rule(
        "priority",
        "priority",
        "enum",
        {"kind": "title_tag", "entries": [{"match": ["P1"], "value": "High"}]},
        values=["High"],
    )
    assert values(run(item(title=title), mapped)) == [("priority", "High")]
    unmapped = rule(
        "tag",
        "tag",
        "keyword",
        {
            "kind": "title_tag",
            "entries": [{"match": ["P1"], "value": "High"}],
            "keep_unmapped": True,
        },
    )
    assert values(run(item(title=title), unmapped)) == [("tag", "High"), ("tag", "Sales")]


def test_a_section_rule_takes_the_listed_headings_or_their_lines() -> None:
    headings = rule(
        "parts",
        "part",
        "keyword",
        {"kind": "section", "take": "heading", "headings": ["owner", "Missing"]},
    )
    (v,) = run(item(), headings).values
    s, e = v.explain["span"]
    assert v.value == "owner" and TEXT[s:e] == "Owner"
    lines = rule(
        "severity",
        "severity",
        "keyword",
        {
            "kind": "section",
            "take": "lines",
            "headings": ["Severity"],
            "pattern": r"(?P<value>SEV-\d)",
        },
    )
    res = run(item(), lines)
    assert values(res) == [("severity", "SEV-2"), ("severity", "SEV-1")]
    for v in res.values:
        s, e = v.explain["span"]
        assert TEXT[s:e] == v.value


def test_a_capture_skips_fenced_code_and_reads_the_first_match_by_default() -> None:
    text = "```\nSEV-1\n```\nThen SEV-2 and SEV-3."
    first = rule("sev", "severity", "keyword", {"kind": "capture", "pattern": r"SEV-(\d)"})
    (v,) = run(item(text=text), first).values
    s, e = v.explain["span"]
    assert v.value == "2" and text[s:e] == "2"
    every = rule(
        "sev", "severity", "keyword", {"kind": "capture", "pattern": r"SEV-\d", "first": False}
    )
    assert values(run(item(text=text), every)) == [("severity", "SEV-2"), ("severity", "SEV-3")]
    spans = "`SEV-1` a `SEV-4` then SEV-2, `x` SEV-5 and `SEV-6`."
    assert values(run(item(text=spans), every)) == [("severity", "SEV-2"), ("severity", "SEV-5")]


def test_no_value_is_read_of_a_hidden_passage() -> None:
    text = "Then SEV-2 and SEV-3."
    at = text.index("SEV-2")
    r = rule("sev", "severity", "keyword", {"kind": "capture", "pattern": r"SEV-\d"})
    (v,) = run(item(text=text, hidden=[(at, at + 5)]), r).values
    assert v.value == "SEV-3"
    every = rule(
        "sev", "severity", "keyword", {"kind": "capture", "pattern": r"SEV-\d", "first": False}
    )
    many = "SEV-1 SEV-2 SEV-3 SEV-4 SEV-5"
    cut = [(0, 2), (6, 8), (14, 15), (24, 29)]  # over SEV-1, SEV-2, SEV-3 and SEV-5
    assert values(run(item(text=many, hidden=cut), every)) == [("severity", "SEV-4")]
    gens = [{"id": "new", "detect": ["Version"], "heading": "Version"}]
    template = rule("version", "version", "version", {"kind": "template", "generations": gens})
    at = TEXT.index("26.10")
    assert run(item(hidden=[(at, at + 5)]), template).values == []
    title = rule("tag", "tag", "keyword", {"kind": "title_tag"})
    assert values(run(item(hidden=[(0, 4)]), title))[0] == ("tag", "P1")  # the title is not text


def test_a_capture_reads_no_match_past_where_the_texts_code_is_known() -> None:
    marks = "`a` " * reference_rules.EXCLUSION_SPANS_MAX
    text = f"SEV-1 {marks}`b` then SEV-2 and SEV-3."
    every = rule(
        "sev", "severity", "keyword", {"kind": "capture", "pattern": r"SEV-\d", "first": False}
    )
    res = run(item(text=text), every)
    assert values(res) == [("severity", "SEV-1")]
    assert res.dropped == Counter({"sev:code_unknown": 2})
    first = rule("sev", "severity", "keyword", {"kind": "capture", "pattern": r"SEV-[23]"})
    res = run(item(text=text), first)
    assert res.values == [] and res.dropped == Counter({"sev:code_unknown": 1})
    title = rule("t", "t", "keyword", {"kind": "capture", "pattern": r"Release", "input": "title"})
    assert values(run(item(text=text), title)) == [("t", "Release")]  # the title holds no code


def test_derived_rules_read_the_values_other_rules_set() -> None:
    opened = rule("opened", "opened", "datetime", {"kind": "field", "path": "opened"})
    closed = rule("closed", "closed", "datetime", {"kind": "field", "path": "closed"})
    took = rule(
        "took",
        "time_to_close",
        "duration",
        {"kind": "derived", "op": "duration", "inputs": ["opened", "closed"]},
    )
    owner = rule(
        "owner",
        "owner",
        "keyword",
        {"kind": "derived", "op": "first_of", "inputs": ["assignee", "opened"]},
    )
    it = item(opened="2026-12-01T00:00:00Z", closed="2026-12-02T00:00:00Z")
    # the derived rules come first in the profile and still read the others' values
    res = run(it, took, owner, opened, closed)
    by = dict(values(res))
    assert by["time_to_close"] == "86400" and by["owner"] == "2026-12-01T00:00:00.000Z"
    took_v = next(v for v in res.values if v.field == "time_to_close")
    assert took_v.explain == {
        "input": "derived",
        "inputs": ["opened", "closed"],
        "sources": [{"input": "metadata.opened"}, {"input": "metadata.closed"}],
    }
    assert values(run(item(opened="2026-12-01"), took, opened)) == [
        ("opened", "2026-12-01T00:00:00.000Z")
    ]


def test_a_derived_value_names_each_value_it_was_computed_from_as_read() -> None:
    """`first` copies each severity and `copy` copies `first`. Fails when a copy names no
    source, the field's other values, or a derived source in place of what was read: a
    read that leaves text out judges the copy by its sources alone."""
    sev = rule(
        "sev", "severity", "keyword", {"kind": "capture", "pattern": r"SEV-\d", "first": False}
    )
    first = rule(
        "first", "first", "keyword", {"kind": "derived", "op": "first_of", "inputs": ["severity"]}
    )
    copy = rule(
        "copy", "copy", "keyword", {"kind": "derived", "op": "first_of", "inputs": ["first"]}
    )
    text = "SEV-1 then SEV-2"
    res = run(item(text=text), sev, first, copy)
    sources = {(v.field, v.value): v.explain.get("sources") for v in res.values}
    for field in ("first", "copy"):
        assert sources[(field, "SEV-1")] == [{"input": "text", "span": [0, 5]}]
        assert sources[(field, "SEV-2")] == [{"input": "text", "span": [11, 16]}]
    assert sources[("severity", "SEV-1")] is None  # a value read from the item names none


# ---- the field, the drops and the bound ----


def test_the_first_rule_with_a_value_wins_its_field() -> None:
    empty = rule("a", "team", "keyword", {"kind": "field", "path": "missing"})
    first = rule("b", "team", "keyword", {"kind": "field", "path": "team"})
    later = rule("c", "team", "keyword", {"kind": "field", "path": "other"})
    res = run(item(team="Billing", other="Search"), empty, first, later)
    assert values(res) == [("team", "Billing")] and res.values[0].rule_id == "b"


def test_drops_are_counted_under_their_rule_and_reason() -> None:
    r = rule(
        "pri", "priority", "enum", {"kind": "field", "path": "p"}, values=["High"], multi=False
    )
    res = run(item(p=["high", "HIGH", "Low", "", "High", "high"]), r)
    assert values(res) == [("priority", "High")]
    assert res.dropped == Counter({"pri:enum_unknown": 1, "pri:empty": 1})
    two = rule(
        "pri",
        "priority",
        "enum",
        {"kind": "field", "path": "p"},
        values=["High", "Low"],
        multi=False,
    )
    assert run(item(p=["Low", "High"]), two).dropped == Counter({"pri:multi": 1})
    # only the first is held, so each read of another counts
    assert run(item(p=["Low", "High", "High"]), two).dropped == Counter({"pri:multi": 2})


def test_a_pattern_that_did_not_compile_drops_its_rule() -> None:
    r = rule("sev", "severity", "keyword", {"kind": "capture", "pattern": "SEV"})
    res = extract(item(), [r], limit=8, compiled={})
    assert res.values == [] and res.dropped == Counter({"sev:pattern_unloadable": 1})


def test_the_bound_keeps_values_in_profile_order_and_counts_the_rest() -> None:
    a = rule("a", "a", "keyword", {"kind": "field", "path": "a"})
    b = rule("b", "b", "keyword", {"kind": "field", "path": "b"})
    res = run(item(a=["1", "2"], b=["3", "4"]), b, a, limit=3)
    assert values(res) == [("b", "3"), ("b", "4"), ("a", "1")]
    assert res.dropped == Counter({"a:cap": 1})
    assert res.produced() == Counter({"b": 2, "a": 1})


def test_a_rules_values_past_the_bound_are_counted_as_cut() -> None:
    r = rule("n", "n", "keyword", {"kind": "field", "path": "n"})
    res = run(item(n=[str(i) for i in range(1_000)]), r, limit=8)
    assert values(res) == [("n", str(i)) for i in range(8)]
    assert res.dropped == Counter({"n:cap": 992})


def test_a_repeat_of_a_held_value_is_no_drop_and_a_new_one_past_the_bound_is() -> None:
    """Fails when the bound counts the raw values read rather than the distinct ones
    held: a path map over many files of one component would give no later component and
    count every repeat as cut."""
    entries = [
        {"match": ["src/billing/"], "value": "billing"},
        {"match": ["src/search/"], "value": "search"},
    ]
    path_map = {"kind": "path_map", "input": {"source": "field", "path": "files"}}
    r = rule("c", "component", "keyword", {**path_map, "entries": entries})
    files = [f"src/billing/{i}.py" for i in range(2_048)]
    res = run(item(files=[*files, "src/search/q.py"]), r, limit=8)
    assert values(res) == [("component", "billing"), ("component", "search")]
    assert res.dropped == Counter()
    n = rule("n", "n", "keyword", {"kind": "field", "path": "n"})
    held = [str(i) for i in range(8)]
    res = run(item(n=[*held, *held, "new", "new"]), n, limit=8)
    assert len(res.values) == 8 and "new" not in {v.value for v in res.values}
    assert res.dropped == Counter({"n:cap": 2})  # not held, so each read of it counts


def test_a_rule_holds_no_more_values_than_the_bound_however_many_it_reads() -> None:
    """Fails when a reader builds every value it reads before the bound cuts them, or
    when each rule holds more values than the item may keep: a pattern or a section that
    matches each of an item's many lines would hold them all, and many such rules each
    their share. Holding 1,024 values of each of the 24 rules here takes some 10 MiB. A
    path map that gives every line one value holds that value once and drops none."""
    n = 8_192
    text = "## Words\n" + "".join(f"w{i}\n" for i in range(n))
    it = item(text=text)
    section = {"source": "section", "heading": "Words"}
    readers = [
        rule("c", "c", "keyword", {"kind": "capture", "pattern": r"w\d+", "first": False}),
        rule("l", "l", "keyword", {"kind": "section", "take": "lines", "headings": ["Words"]}),
        rule(
            "p",
            "p",
            "keyword",
            {"kind": "path_map", "input": section, "entries": [{"match": ["w"], "value": "w"}]},
        ),
    ]
    for r in readers:
        tracemalloc.start()
        try:
            res = run(it, r, limit=1_024)
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        if r.id == "p":  # every line maps to one value
            assert len(res.values) == 1 and res.dropped == Counter()
        else:
            assert len(res.values) == 1_024
            assert res.dropped == Counter({f"{r.id}:cap": n - 1_024})
        assert peak < 2 << 20, (r.id, peak)
    many = [
        rule(f"c{i}", f"c{i}", "keyword", {"kind": "capture", "pattern": r"w\d+", "first": False})
        for i in range(24)
    ]
    tracemalloc.start()
    try:
        res = run(it, *many, limit=8)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert values(res) == [("c0", f"w{i}") for i in range(8)]
    assert res.dropped == Counter({"c0:cap": n - 8} | {f"c{i}:cap": n for i in range(1, 24)})
    assert peak < 1 << 20, peak


# ---- the stored rules ----


def test_a_stored_rule_of_a_kind_this_build_does_not_read_parses_to_none() -> None:
    later = {"id": "x", "field": "x", "type": "keyword", "rule": {"kind": "embedding", "id": "b"}}
    assert parse_rule(later) is None
    with pytest.raises(ValidationError):
        parse_rule({"id": "x", "field": "x", "type": "keyword", "rule": {"kind": "field"}})


@pytest.mark.parametrize(
    "bad",
    [
        {"id": "Bad Id", "field": "x", "type": "keyword", "rule": {"kind": "field", "path": "a"}},
        {"id": "x", "field": "X", "type": "keyword", "rule": {"kind": "field", "path": "a"}},
        {"id": "x", "field": "x", "type": "text", "rule": {"kind": "field", "path": "a"}},
        {
            "id": "x",
            "field": "x",
            "type": "keyword",
            "rule": {
                "kind": "path_map",
                "input": {"source": "section"},
                "entries": [{"match": ["a"], "value": "b"}],
            },
        },
        {
            "id": "x",
            "field": "x",
            "type": "keyword",
            "rule": {
                "kind": "path_map",
                "input": {"source": "field", "path": "files"},
                "entries": [{"match": ["src/"], "prefix": False, "value": "b"}],
            },
        },
        {
            "id": "x",
            "field": "x",
            "type": "keyword",
            "rule": {"kind": "field", "path": "a"},
            "extra": 1,
        },
    ],
)
def test_a_rule_out_of_shape_is_refused(bad: dict[str, Any]) -> None:
    """A path map's entries always match as a prefix, so one that names `prefix` is
    refused rather than read without it."""
    with pytest.raises(ValidationError):
        FacetRule.model_validate(bad)


# ---- the engine holds no vocabulary of its own ----

# The words the engine may hold beyond the vocabulary it declares: none names a label, a
# heading or a taxonomy.
_STRUCTURAL: Final = frozenset(
    {
        "after",  # a pydantic validator's mode
        "true",  # the boolean spellings
        "false",
        "yes",
        "no",
        "contact_in_clear",  # the address module's refusal of a contact
        "at ",  # a stack frame's leading `at`, which a signature drops
        "line",  # a stack frame's `line <n>`, which a signature drops
    }
)
# A literal the scan reads as a word: two letters or more, and no character a pattern or
# a format holds.
_WORD: Final = re.compile(r"(?=.*[A-Za-z]{2})[A-Za-z0-9_./: -]+")


def _declared() -> set[str]:
    """The vocabulary the facet modules declare: the value types, the rule kinds, the
    reasons and inputs, each reason as counted after a rule id, the rule models' field
    names, choices and defaults, and the explain keys an answer names."""
    words = {
        *facets.VALUE_TYPES,
        *facets.RULE_KINDS,
        *facets.DROP_REASONS,
        facets.TEMPLATE_UNMATCHED,
        facets.RULE_UNKNOWN,
        facets.UNDECLARED,
        facets.INPUT_TITLE,
        facets.INPUT_TEXT,
        facets.INPUT_DERIVED,
        facets.METADATA_INPUT,
        facets.EXPLAIN_SOURCES,
        facets.COUNT_PREFIX,
    }
    words |= {f":{reason}" for reason in facets.DROP_REASONS}
    models = [m for m in vars(facets).values() if isinstance(m, type) and issubclass(m, BaseModel)]
    for model in models:
        for name, info in model.model_fields.items():
            words.add(name)
            words.update(a for a in get_args(info.annotation) if isinstance(a, str))
            if isinstance(info.default, str):
                words.add(info.default)
    return words | set(KnowledgeFacetExplain.model_fields)


def _literals(path: Path) -> set[str]:
    """Every string literal of a module but its docstrings and the messages it raises."""
    tree = ast.parse(path.read_text())
    skipped: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Module | ast.ClassDef | ast.FunctionDef) and ast.get_docstring(
            node, clean=False
        ):
            skipped.add(id(node.body[0].value))  # type: ignore[attr-defined]
        if isinstance(node, ast.Raise):
            skipped.update(id(c) for c in ast.walk(node) if isinstance(c, ast.Constant))
    return {
        n.value
        for n in ast.walk(tree)
        if isinstance(n, ast.Constant) and isinstance(n.value, str) and id(n) not in skipped
    }


@pytest.mark.parametrize(
    "module", ["server/knowledge/domain/facets.py", "server/knowledge/app/facet_rules.py"]
)
def test_no_literals_in_the_module(module: str) -> None:
    """Fails when the engine holds a label, a heading, a template or a taxonomy word
    (`SEV-2`, `Version`, `incident`) rather than reading them from the profile's rules:
    every word it holds is one it declares as vocabulary, or a structural word listed
    here."""
    words = {w for w in _literals(ROOT / module) if _WORD.fullmatch(w)}
    assert words - _declared() - _STRUCTURAL == set()
