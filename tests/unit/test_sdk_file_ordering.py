"""Default ordering needs an indexed Rust implementation on the requested type."""

from typing import Any

import pytest
from loom.file_catalog import FileCatalog, from_files

_COMMIT = "d" * 40
_PATH = "src/ranks.rs"
_TYPE = "#[derive(Eq, PartialEq)]\npub struct TaskRank { urgent: bool }\nmod ranks;\n"
_SOURCE = """use crate::TaskRank;
use std::cmp::Ordering;

impl PartialOrd for TaskRank {
    fn partial_cmp(&self, other: &Self) -> Option<Ordering> {
        Some(self.cmp(other))
    }
}

impl Ord for TaskRank {
    fn cmp(&self, other: &Self) -> Ordering {
        // Archived tasks are not special.
        match (self.urgent, other.urgent) {
            (true, false) => Ordering::Less,
            (false, true) => Ordering::Greater,
            _ => Ordering::Equal,
        }
    }
}
"""
_REQUEST = "When sorting TaskRank values, where are urgent tasks ordered before others?"


def _file(path: str, text: str, *rows: tuple[str, str, int, int]) -> dict[str, Any]:
    return {
        "path": path,
        "indexed_commit": _COMMIT,
        "loc": text.count("\n") + 1,
        "size_bytes": len(text.encode()),
        "declarations": [
            {
                "qualified_name": name,
                "name": name.split("::")[-1],
                "kind": kind,
                "tier": "treesitter",
                "start_line": start,
                "end_line": end,
            }
            for name, kind, start, end in rows
        ],
    }


def _rows(source: str) -> tuple[list[dict[str, Any]], dict[str, str]]:
    texts = {"src/lib.rs": _TYPE, _PATH: source}
    rows = [
        _file("src/lib.rs", _TYPE, ("crate::TaskRank", "struct", 2, 2)),
        _file(
            _PATH,
            source,
            ("crate::ranks::TaskRank::partial_cmp", "function", 5, 7),
            ("crate::ranks::TaskRank::cmp", "function", 11, 18),
        ),
    ]
    return rows, texts


def _catalog(source: str = _SOURCE, *, extra: str = "") -> tuple[FileCatalog, dict[str, str]]:
    rows, texts = _rows(source)
    if extra:
        texts["src/shadow.rs"] = f"pub struct {extra};"
        rows.append(
            _file(
                "src/shadow.rs", texts["src/shadow.rs"], ("crate::shadow::" + extra, "struct", 1, 1)
            )
        )
    return _listing(rows), texts


def _listing(rows: list[dict[str, Any]]) -> FileCatalog:
    reply = {
        "files": rows,
        "total": len(rows),
        "truncated": False,
        "as_of": {"commit": _COMMIT, "status": "fresh"},
    }
    catalog = from_files("org", "code-a", reply, extension=".rs")
    assert catalog is not None
    return catalog


@pytest.mark.parametrize(
    "query",
    [
        _REQUEST,
        "Sorting task rank places 4 after 9. Where are urgent tasks compared?",
        "Where is the default ordering for TaskRank defined?",
        "Where is Ord implemented for TaskRank?",
    ],
)
def test_ordering_needs_source_and_reuses_the_verified_checkout(query: str) -> None:
    catalog, texts = _catalog()
    assert not catalog.shortlist(query, expected_commit=_COMMIT)
    assert catalog.source_paths_for(query, expected_commit=_COMMIT) == tuple(texts)
    reads = []

    def read(commit: str, paths: tuple[str, ...]) -> dict[str, str]:
        reads.append((commit, paths))
        return texts

    local = catalog.defer_sources(read, expected_commit=_COMMIT)
    assert local is not None
    assert not local.shortlist(query, expected_commit="f" * 40)
    assert not reads
    for _ in range(2):
        assert local.shortlist(query, expected_commit=_COMMIT) == (_PATH,)
    assert reads == [(_COMMIT, tuple(texts))]


def test_grouped_import_and_member_expression_on_an_enum() -> None:
    text = """#[derive(Eq, PartialEq)]
pub enum Parcel { Regular, Fragile }
impl Parcel { fn is_fragile(&self) -> bool { matches!(self, Self::Fragile) } }
mod ranks;
"""
    source = (
        _SOURCE.replace("TaskRank", "Parcel")
        .replace("use crate::Parcel;", "use crate::{Parcel};")
        .replace("std::cmp", "core::cmp")
        .replace(".urgent", ".is_fragile()")
    )
    rows, texts = _rows(source)
    rows[0] = _file("src/lib.rs", text, ("crate::Parcel", "enum", 2, 2))
    texts["src/lib.rs"] = text
    for row in rows[1]["declarations"]:
        row["qualified_name"] = row["qualified_name"].replace("TaskRank", "Parcel")
    catalog = _listing(rows)
    local = catalog.with_sources(texts, expected_commit=_COMMIT)
    assert local is not None
    query = "When sorting Parcel values, where is a fragile shipment ranked above another?"
    assert local.shortlist(query, expected_commit=_COMMIT) == (_PATH,)


@pytest.mark.parametrize("case", ["duplicate", "unpaired", "tier", "module", "crossing", "short"])
def test_unreliable_declarations_cannot_locate_the_method(case: str) -> None:
    rows, texts = _rows(_SOURCE)
    declarations = rows[1]["declarations"]
    partial, cmp = declarations
    if case == "duplicate":
        declarations.append(dict(cmp))
    elif case == "unpaired":
        declarations.remove(partial)
    elif case == "tier":
        cmp["tier"] = "scip"
    elif case == "module":
        for row in declarations:
            row["qualified_name"] = row["qualified_name"].replace("ranks", "other")
    elif case == "crossing":
        partial.update(start_line=10, end_line=12)
    else:
        cmp["end_line"] = rows[1]["loc"]
    local = _listing(rows).with_sources(texts, expected_commit=_COMMIT)
    assert local is not None
    assert not local.shortlist(_REQUEST, expected_commit=_COMMIT)


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("impl Ord for TaskRank", "impl CustomOrd for TaskRank"),
        ("impl Ord for TaskRank", "impl Ord for Task"),
        ("impl PartialOrd for TaskRank", "impl PartialOrd for Other"),
        ("Some(self.cmp(other))", "Some(other.cmp(self))"),
        ("other: &Self", "other: &TaskRank"),
        ("use crate::TaskRank;", "use crate::*;"),
        ("use crate::TaskRank;", "use other::TaskRank;"),
        ("use crate::TaskRank;", "use crate::TaskRank; use custom::Ord;"),
        ("use std::cmp::Ordering;", "use other::{Ordering, Ord};"),
        ("Ordering;\n\n", "Ordering;\nuse other::Ord;\n"),
        ("Ordering;\n\n", "Ordering;\nuse other::Comparison as Ord;\n"),
        ("Ordering;\n\n", "Ordering;\n#[cfg(test)]\n"),
        ("// Archived tasks are not special.", 'let fake = "self.urgent";'),
        ("impl Ord for TaskRank", "/* anything */ impl Ord for TaskRank"),
        ("impl Ord for TaskRank", "// impl Ord for TaskRank"),
        ("impl Ord for TaskRank", "\nimpl Ord for TaskRank"),
    ],
)
def test_a_matching_method_name_cannot_prove_an_order(old: str, new: str) -> None:
    catalog, texts = _catalog(_SOURCE.replace(old, new))
    local = catalog.with_sources(texts, expected_commit=_COMMIT)
    assert local is not None
    assert not local.shortlist(_REQUEST, expected_commit=_COMMIT)


@pytest.mark.parametrize("name", ["TaskRank", "Ord", "PartialOrd", "Ordering"])
def test_shadowed_types_or_traits_do_not_trigger_a_checkout(name: str) -> None:
    catalog, texts = _catalog(extra=name)
    assert not catalog.source_paths_for(_REQUEST, expected_commit=_COMMIT)
    local = catalog.with_sources(texts, expected_commit=_COMMIT)
    assert local is not None
    assert not local.shortlist(_REQUEST, expected_commit=_COMMIT)


@pytest.mark.parametrize(
    "query",
    [
        _REQUEST.replace("urgent", "archived"),
        _REQUEST.replace("urgent", "customer"),
        _REQUEST.replace("values", "values by key"),
        _REQUEST.replace("values", "values in reverse"),
        _REQUEST.replace("values", "values and Priority"),
        _REQUEST.replace("values", "values with sort_by"),
        _REQUEST.replace("others", "others using a key"),
        _REQUEST.replace("others", "others and saved"),
        _REQUEST.replace("others", "others within range checks"),
        _REQUEST.replace("others", "others during batch uploads"),
        "Sorting TaskRank puts one first and posts notifications. Where are urgent jobs ranked?",
        _REQUEST.replace("values", "results"),
        _REQUEST.replace("where are", "where are tests for"),
        _REQUEST.replace("TaskRank", "rank"),
        _REQUEST[:-1] + " and where are errors stored?",
        "Where is the default ordering for TaskRank and Team defined?",
        "Where is the custom sort order for TaskRank implemented?",
    ],
)
def test_unsupported_order_or_missing_operand_yields_to_live_search(query: str) -> None:
    catalog, texts = _catalog()
    local = catalog.with_sources(texts, expected_commit=_COMMIT)
    assert local is not None
    assert not local.shortlist(query, expected_commit=_COMMIT)


@pytest.mark.parametrize(
    "query",
    [
        "Which method implements the natural ordering of TaskRank?",
        "Where does TaskRank implement Ord?",
        "Where is TaskRank's natural ordering defined?",
        "Urgent tasks come first when sorting TaskRank values. Where are urgent tasks compared?",
        "Where does TaskRank get its default sort order?",
        "Where is the Ord implementation for TaskRank?",
        "When I sort TaskRank values, urgent tasks come first. Where is that order defined?",
        "Where is the default ordering defined? Urgent tasks sort ahead of others in TaskRank.",
        "Urgent tasks come first when sorting TaskRank values. Which method compares them?",
        "When sorting TaskRank values, where does the comparison put urgent tasks before others?",
    ],
)
def test_bind_an_observed_order_to_its_type_and_compared_operand(query):
    catalog, texts = _catalog()
    assert catalog.source_paths_for(query, expected_commit=_COMMIT) == tuple(texts)
    local = catalog.defer_sources(lambda *_: texts, expected_commit=_COMMIT)
    assert local is not None
    assert local.shortlist(query, expected_commit=_COMMIT) == (_PATH,)


@pytest.mark.parametrize(
    "query",
    [
        "Which method implements the natural ordering of TeamRank?",
        "Which method implements the natural ordering of TaskRank by name?",
        "Which method implements the natural ordering of TaskRank and TeamRank?",
        "Where does TaskRank get its custom sort order?",
        "Where is the PartialOrd implementation for TaskRank?",
        "When I sort TaskRank values, urgent tasks come last. Where is that order defined?",
        "When I sort TaskRank values, archived tasks come first. Where is that order defined?",
        "When I sort TaskRank values, urgent customers come first. Where is that order defined?",
        "Where is the default ordering defined? Urgent tasks sort behind others in TaskRank.",
        "When sorting TaskRank values, where does the comparison put urgent tasks before archived tasks?",
        "When sorting TaskRank values, where does the comparison put urgent tasks after others?",
        "Urgent tasks come first when sorting TaskRank values in reverse. Which method compares them?",
    ],
)
def test_relative_order_does_not_hide_a_different_type_operand_or_direction(query):
    catalog, texts = _catalog()
    local = catalog.with_sources(texts, expected_commit=_COMMIT)
    assert local is not None
    assert not local.shortlist(query, expected_commit=_COMMIT)


def test_direction_depends_on_the_verified_comparison_arms():
    source = (
        _SOURCE.replace("Ordering::Less", "Ordering::X")
        .replace("Ordering::Greater", "Ordering::Less")
        .replace("Ordering::X", "Ordering::Greater")
    )
    catalog, texts = _catalog(source)
    local = catalog.with_sources(texts, expected_commit=_COMMIT)
    assert local is not None
    query = "Urgent tasks come first when sorting TaskRank values. Which method compares them?"
    assert not local.shortlist(query, expected_commit=_COMMIT)
    assert local.shortlist(query.replace("first", "last"), expected_commit=_COMMIT) == (_PATH,)


_GUARDED = (
    _SOURCE.partition("        // Archived")[0]
    + """        if self.data.ptr_eq(&other.data) { return Ordering::Equal; }
        match self.is_empty() {
            true => return Ordering::Greater,
            false if other.is_empty() => return Ordering::Less,
            false => {}
        }
        self.as_str().split('.').cmp(other.as_str().split('.'))
    }
}
"""
)
_EMPTY = "When sorting TaskRank values, where is an empty label ordered above a nonempty one?"
_GREATER = (
    "Where in the ordering for TaskRank is an empty tag considered greater than a nonempty one?"
)


def _guarded(text=_GUARDED):
    rows, texts = _rows(text)
    rows[1]["declarations"][1]["end_line"] = len(text.splitlines()) - 1
    return _listing(rows), texts


@pytest.mark.parametrize(
    "query", [_EMPTY, _GREATER, _EMPTY.replace("above", "after"), _GREATER.replace("tag", "value")]
)
def test_relative_order_requires_both_complementary_returns(query):
    catalog, texts = _guarded()
    assert catalog.source_paths_for(query, expected_commit=_COMMIT) == tuple(texts)
    for local in (
        catalog.with_sources(texts, expected_commit=_COMMIT),
        catalog.defer_sources(lambda *_: texts, expected_commit=_COMMIT),
    ):
        assert local and local.shortlist(query, expected_commit=_COMMIT) == (_PATH,)


@pytest.mark.parametrize(
    "query",
    [
        _EMPTY.replace("above", "below"),
        _EMPTY.replace("above", "before"),
        _EMPTY.replace("nonempty", "nonurgent"),
        _EMPTY.replace("label", "account"),
        _EMPTY.replace("nonempty one", "nonempty customer"),
        _GREATER.replace("greater", "less"),
        _GREATER.replace("considered", "not considered"),
        _GREATER.replace("ordering", "reverse ordering"),
        _GREATER.replace("empty tag", "empty tag or item"),
    ],
)
def test_relative_order_does_not_supply_a_different_operand(query):
    catalog, texts = _guarded()
    local = catalog.with_sources(texts, expected_commit=_COMMIT)
    assert local and not local.shortlist(query, expected_commit=_COMMIT)


@pytest.mark.parametrize(
    "old,new",
    [
        ("other.is_empty()", "self.is_empty()"),
        ("other.is_empty()", "other.is_locked()"),
        ("if other.is_empty()", "if !other.is_empty()"),
        ("Ordering::Less", "Ordering::Greater"),
        ("Ordering::Greater", "Ordering::Equal"),
        ("Ordering::Equal", "Ordering::Less"),
        ("other.data", "other.key"),
        ("if self.data", "if self.urgent { return Ordering::Less; } if self.data"),
        ("other.as_str()", "other.title()"),
        ("other.as_str()", "another.as_str()"),
        ("self.as_str()", "item.self.as_str()"),
        ("other.as_str()", "item.other.as_str()"),
    ],
)
def test_an_unrelated_or_overriding_guard_cannot_establish_direction(old, new):
    catalog, texts = _guarded(_GUARDED.replace(old, new))
    local = catalog.with_sources(texts, expected_commit=_COMMIT)
    assert local and not local.shortlist(_EMPTY, expected_commit=_COMMIT)


def test_the_reverse_comparison_places_the_empty_value_first():
    text = (
        _GUARDED.replace("Ordering::Less", "Ordering::X")
        .replace("Ordering::Greater", "Ordering::Less")
        .replace("Ordering::X", "Ordering::Greater")
    )
    catalog, texts = _guarded(text)
    local = catalog.with_sources(texts, expected_commit=_COMMIT)
    assert local and not local.shortlist(_EMPTY, expected_commit=_COMMIT)
    assert local.shortlist(_GREATER.replace("greater", "less"), expected_commit=_COMMIT) == (_PATH,)
    assert local.shortlist(_EMPTY.replace("above", "below"), expected_commit=_COMMIT) == (_PATH,)


def test_an_overlong_span_cannot_take_an_operand_from_the_next_method() -> None:
    source = (
        _SOURCE
        + """impl TaskRank {
    fn archived(&self) -> bool {
        self.archived
    }
}
"""
    )
    rows, texts = _rows(source)
    texts["src/lib.rs"] = _TYPE.replace("urgent: bool", "urgent: bool, archived: bool")
    rows[0]["size_bytes"] = len(texts["src/lib.rs"].encode())
    decls = rows[1]["declarations"]
    decls.append(
        dict(
            decls[1],
            name="archived",
            qualified_name="crate::ranks::TaskRank::archived",
            start_line=21,
            end_line=23,
        )
    )
    for end in (18, 23):
        decls[1]["end_line"] = end
        local = _listing(rows).with_sources(texts, expected_commit=_COMMIT)
        assert local is not None
        assert not local.shortlist(_REQUEST.replace("urgent", "archived"), expected_commit=_COMMIT)


@pytest.mark.parametrize(
    "suffix",
    [
        "with a sorting hook",
        "with an override",
        "with a worker thread",
        "with the timestamp breaking ties",
        "after loading the entire table",
    ],
)
def test_an_unverified_comparison_or_feature_does_not_identify_the_default(suffix: str) -> None:
    catalog, texts = _catalog()
    local = catalog.with_sources(texts, expected_commit=_COMMIT)
    assert local
    assert not local.shortlist(_REQUEST.replace("before others", suffix), expected_commit=_COMMIT)


def test_a_secondary_comparison_requires_its_own_operand() -> None:
    source = _SOURCE.replace("_ => Ordering::Equal,", "_ => self.priority.cmp(&other.priority),")
    rows, texts = _rows(source)
    texts["src/lib.rs"] = _TYPE.replace("urgent: bool", "urgent: bool, priority: i32")
    rows[0]["size_bytes"] = len(texts["src/lib.rs"].encode())
    local = _listing(rows).with_sources(texts, expected_commit=_COMMIT)
    assert local
    query = _REQUEST.replace("before others", "with priority breaking ties")
    assert local.shortlist(query, expected_commit=_COMMIT) == (_PATH,)
    assert not local.shortlist(query.replace("priority", "hours"), expected_commit=_COMMIT)


@pytest.mark.parametrize(
    "sequence",
    [
        "ranks 6 before 4 and both before 01",
        "orders 5 above 03 and both above 0",
        "places 2 after 00 and both after 3",
    ],
)
def test_a_sequence_of_examples_is_context_for_the_sort_operand(sequence):
    rows, texts = _rows(_SOURCE)
    local = _listing(rows).with_sources(texts, expected_commit=_COMMIT)
    assert local
    query = f"Sorting TaskRank {sequence}. Where are urgent tasks compared?"
    assert local.shortlist(query, expected_commit=_COMMIT) == (_PATH,)
    assert not local.shortlist(query.replace("urgent", "archived"), expected_commit=_COMMIT)
    assert not local.shortlist(query.replace("both", "other jobs"), expected_commit=_COMMIT)


@pytest.mark.parametrize(
    "key,phrase",
    [
        ("status_flag", "flags"),
        ("serial_number", "numbers"),
        ("important_task", "tasks"),
    ],
)
def test_a_plural_can_name_an_operand_inside_a_compound_identifier(key, phrase):
    rows, texts = _rows(_SOURCE.replace("urgent", key))
    texts["src/lib.rs"] = _TYPE.replace("urgent", key)
    rows[0]["size_bytes"] = len(texts["src/lib.rs"].encode())
    local = _listing(rows).with_sources(texts, expected_commit=_COMMIT)
    assert local
    q = f"Sorting TaskRank puts 7 before 9 and both before 11. Where are {phrase} compared?"
    assert local.shortlist(q, expected_commit=_COMMIT) == (_PATH,)
    assert not local.shortlist(q.replace(phrase, "salaries"), expected_commit=_COMMIT)


@pytest.mark.parametrize(
    "question",
    [
        "Urgent customers come before another when sorting TaskRank values. Which method compares them?",
        "Urgent products come before another when sorting TaskRank values. Which method compares them?",
        "When sorting TaskRank values, where is an urgent task ordered above others?",
        "When sorting TaskRank values, where is an urgent task ordered above another?",
        "When sorting TaskRank values, where is an urgent task ordered above a nonurgent task?",
    ],
)
def test_a_position_cannot_establish_an_unrelated_noun_or_reversed_value(question):
    catalog, texts = _catalog()
    local = catalog.with_sources(texts, expected_commit=_COMMIT)
    assert local and not local.shortlist(question, expected_commit=_COMMIT)


_RELATIVE = "Which part of the ordering for TaskRank values makes an empty tag sort higher than a nonempty tag?"


@pytest.mark.parametrize(
    "q",
    [
        _RELATIVE,
        _RELATIVE.replace("Which part of", "What rule in").replace(
            "for TaskRank values", "of TaskRank"
        ),
        _RELATIVE.replace("ordering", "default ordering").replace("higher than", "after"),
        "When sorting TaskRank values, an empty tag sorts higher than a nonempty tag. Where is that order implemented?",
    ],
)
def test_comparison_with_an_explicit_type_and_two_operands(q: str) -> None:
    catalog, texts = _guarded()
    assert catalog.source_paths_for(q, expected_commit=_COMMIT) == tuple(texts)
    for local in (
        catalog.with_sources(texts, expected_commit=_COMMIT),
        catalog.defer_sources(lambda *_: texts, expected_commit=_COMMIT),
    ):
        assert local
        assert not local.shortlist(q, expected_commit="c" * 40)
        assert local.shortlist(q, expected_commit=_COMMIT) == (_PATH,)


@pytest.mark.parametrize(
    "query",
    [
        _RELATIVE.replace("higher", "lower"),
        _RELATIVE.replace("sort higher than a nonempty tag", "sort"),
        _RELATIVE.replace("ordering", "reverse ordering"),
        _RELATIVE.replace("higher than", "before"),
        _RELATIVE.replace("nonempty", "nonurgent"),
        _RELATIVE.replace("sort higher", "ranked higher"),
        _RELATIVE.replace("a nonempty tag", "a nonempty value"),
        _RELATIVE.replace("nonempty tag", "nonempty tag in a different locale"),
        _RELATIVE.replace("TaskRank", "QueueRank"),
        _RELATIVE.replace("TaskRank", "TaskRank and Parcel"),
        _RELATIVE.replace("sort higher", "never sort higher"),
        _RELATIVE.replace("?", "? Show the tests too."),
    ],
)
def test_a_sort_rule_needs_the_requested_direction_and_nouns(query: str) -> None:
    catalog, texts = _guarded()
    view = catalog.with_sources(texts, expected_commit=_COMMIT)
    assert view and not view.shortlist(query, expected_commit=_COMMIT)


def test_higher_and_lower_are_relative_to_the_verified_comparison() -> None:
    body = (
        _GUARDED.replace("Ordering::Less", "Ordering::X")
        .replace("Ordering::Greater", "Ordering::Less")
        .replace("Ordering::X", "Ordering::Greater")
    )
    catalog, texts = _guarded(body)
    view = catalog.with_sources(texts, expected_commit=_COMMIT)
    assert view and not view.shortlist(_RELATIVE, expected_commit=_COMMIT)
    assert view.shortlist(_RELATIVE.replace("higher", "lower"), expected_commit=_COMMIT) == (_PATH,)


_SEGMENTS = (
    _SOURCE.partition("        // Archived")[0].replace("TaskRank", "QueueLabel")
    + """        let first = self.as_str().split('-');
        let second = other.as_str().split('-');
        for (a, b) in first.zip(second) {
            let number = |x: u8| x.is_ascii_digit();
            let result = match (a.bytes().all(number), b.bytes().all(number)) {
                (true, true) => {
                    let x = a.trim_start_matches('0');
                    let y = b.trim_start_matches('0');
                    x.len().cmp(&y.len())
                        .then_with(|| x.cmp(y))
                        .then_with(|| a.len().cmp(&b.len()))
                }
                _ => a.cmp(b),
            };
            if result != Ordering::Equal {
                return result;
            }
        }
        self.as_str().len().cmp(&other.as_str().len())
    }
}
"""
)
_WIDTH = "QueueLabel values sort as test-7, test-007, test-12. Which rule resolves ties for decimal parts with leading zeros?"


def _segment_catalog(source, *, duplicate=False):
    root = """#[derive(Eq, PartialEq)]
pub struct QueueLabel(String);
impl QueueLabel { fn as_str(&self) -> &str { &self.0 } }
mod ranks;
"""
    name = "crate::ranks::QueueLabel::"
    rows = [
        _file("src/lib.rs", root, ("crate::QueueLabel", "struct", 2, 2)),
        _file(
            _PATH,
            source,
            (name + "partial_cmp", "function", 5, 7),
            (name + "cmp", "function", 11, len(source.splitlines()) - 1),
        ),
    ]
    if duplicate:
        rows[1]["declarations"].append(dict(rows[1]["declarations"][-1]))
    return _listing(rows), {"src/lib.rs": root, _PATH: source}


@pytest.mark.parametrize(
    "query",
    [
        _WIDTH,
        _WIDTH.replace("QueueLabel", "queue label"),
        "The queue label sorts as r-0, then r-00. What comparison breaks the tie?",
        "My queue label is sorted as a-4, a-04, then a-11. Where are ties between numeric components broken?",
    ],
)
def test_sort_examples_can_show_a_secondary_comparison(query):
    catalog, texts = _segment_catalog(_SEGMENTS)
    assert not catalog.shortlist(query, expected_commit=_COMMIT)
    assert catalog.source_paths_for(query, expected_commit=_COMMIT) == tuple(texts)
    for view in (
        catalog.with_sources(texts, expected_commit=_COMMIT),
        catalog.defer_sources(lambda *_: texts, expected_commit=_COMMIT),
    ):
        assert view and not view.shortlist(query, expected_commit="c" * 40)
        assert view.shortlist(query, expected_commit=_COMMIT) == (_PATH,)


@pytest.mark.parametrize(
    "old,new",
    [
        ("test-007", "test-8"),
        ("test-007", "live-007"),
        ("test-12", "test-3"),
        ("test-7, test-007", "test-007, test-7"),
        ("test-", "test."),
        ("QueueLabel", "QueueLabel and JobRank"),
        ("sort as", "sort in reverse as"),
        ("decimal", "alphabetic"),
        ("leading", "trailing"),
        ("zeros?", "zeros or spaces?"),
        ("zeros?", "zeros? Which file tests it?"),
    ],
)
def test_examples_must_agree_on_the_sort_key_and_direction(old, new):
    catalog, texts = _segment_catalog(_SEGMENTS)
    view = catalog.with_sources(texts, expected_commit=_COMMIT)
    assert view
    query = _WIDTH.replace(old, new)
    assert not view.shortlist(query, expected_commit=_COMMIT)
    assert not view.shortlist(query.replace("QueueLabel", "queue label"), expected_commit=_COMMIT)


@pytest.mark.parametrize(
    "old,new",
    [
        ("other.as_str()", "self.as_str()"),
        ("other.as_str().split('-')", "other.as_str().split('.')"),
        ("first.zip(second)", "second.zip(first)"),
        ("b.bytes()", "a.bytes()"),
        ("is_ascii_digit", "is_ascii_alphabetic"),
        ("(true, true)", "(false, false)"),
        ("b.trim_start", "a.trim_start"),
        ("matches('0')", "matches('1')"),
        ("x.cmp(y)", "y.cmp(x)"),
        ("a.len().cmp(&b.len())", "b.len().cmp(&a.len())"),
        ("a.len().cmp(&b.len())", "x.len().cmp(&y.len())"),
        ("a.len().cmp(&b.len()))", "a.len().cmp(&b.len())).reverse()"),
        ("return result;", "return result.reverse();"),
        ("_ => a.cmp(b)", "_ => Ordering::Less"),
    ],
)
def test_the_tie_break_must_compare_the_original_widths_in_order(old, new):
    catalog, texts = _segment_catalog(_SEGMENTS.replace(old, new))
    view = catalog.with_sources(texts, expected_commit=_COMMIT)
    assert view and not view.shortlist(_WIDTH, expected_commit=_COMMIT)


def test_iterator_advance_and_associated_comparisons_preserve_operand_order():
    source = (
        _SEGMENTS.replace("let second", "let mut second")
        .replace(
            "for (a, b) in first.zip(second) {",
            """for a in first {
            let Some(b) = second.next() else { return Ordering::Greater; };""",
        )
        .replace("x.len().cmp(&y.len())", "Ord::cmp(&x.len(), &y.len())")
        .replace("x.cmp(y)", "Ord::cmp(x, y)")
        .replace("a.len().cmp(&b.len())", "Ord::cmp(&a.len(), &b.len())")
        .replace(
            "_ => a.cmp(b)",
            """(true, false) => return Ordering::Less,
                (false, true) => return Ordering::Greater,
                (false, false) => Ord::cmp(a, b)""",
        )
        .replace("split('-')", "split('.')")
    )
    query = _WIDTH.replace("test-", "row.")
    catalog, texts = _segment_catalog(source)
    view = catalog.with_sources(texts, expected_commit=_COMMIT)
    assert view and view.shortlist(query, expected_commit=_COMMIT) == (_PATH,)
    catalog, texts = _segment_catalog(source.replace("second.next()", "first.next()"))
    view = catalog.with_sources(texts, expected_commit=_COMMIT)
    assert view and not view.shortlist(query, expected_commit=_COMMIT)


def test_an_ambiguous_comparison_cannot_fall_back_to_the_type_declaration():
    catalog, texts = _segment_catalog(_SEGMENTS, duplicate=True)
    query = _WIDTH.replace("QueueLabel", "queue label")
    assert not catalog.shortlist(query, expected_commit=_COMMIT)
    assert not catalog.source_paths_for(query, expected_commit=_COMMIT)
    view = catalog.with_sources(texts, expected_commit=_COMMIT)
    assert view and not view.shortlist(query, expected_commit=_COMMIT)


@pytest.mark.parametrize(
    "query",
    [
        "Where does the results sort in v1.2 resolve timestamp ties?",
        "Where does the sort for round-1 resolve timestamp ties?",
    ],
)
def test_a_single_version_or_round_is_not_a_reported_order(query: str) -> None:
    rows, texts = _rows(_SOURCE)
    path = "src/results.rs"
    texts[path] = "pub fn sort_results(scores: &mut [Score]) { resolve_timestamp_ties(scores); }\n"
    rows.append(_file(path, texts[path], ("crate::results::sort_results", "function", 1, 1)))
    catalog = _listing(rows)
    view = catalog.with_sources(texts, expected_commit=_COMMIT)
    lazy = catalog.defer_sources(lambda *_: texts, expected_commit=_COMMIT)
    assert view and lazy
    for target in (view, lazy):
        assert target.shortlist(query, expected_commit=_COMMIT) == (path,)
