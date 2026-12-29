"""A parser must return the specific error handled by the diagnostic formatter."""

from __future__ import annotations

import sys
from dataclasses import replace

import pytest

from tests.unit.test_sdk_file_stage_links import _HEAD, _LIB, _catalog

_READ = "src/intake.rs"
_WRITE = "src/details.rs"
_TEXT = {
    _LIB: """mod intake;
mod details;
pub struct Parcel {
    lines: Vec<String>,
}
""",
    _READ: """use crate::details::Reason;
use crate::Parcel;
use std::str::FromStr;

pub struct Issue { pub(crate) why: Reason }

impl Issue {
    fn wrap(why: Reason) -> Self {
        Self { why }
    }
}

impl FromStr for Parcel {
    type Err = Issue;
    fn from_str(input: &str) -> Result<Self, Self::Err> {
        let mut lines = Vec::new();
        gather(input, &mut lines, 0)?;
        Ok(Parcel { lines })
    }
}

fn gather(input: &str, out: &mut Vec<String>, index: usize) -> Result<usize, Issue> {
    let (line, tail) = input.split_once(';').unwrap_or((input, ""));
    out.push(line.to_owned());
    if tail.is_empty() {
        return Ok(index + 1);
    }
    const CAPACITY: usize = 7;
    if index + 1 >= CAPACITY {
        return Err(Issue::wrap(Reason::Full));
    }
    let total = gather(tail, out, index + 1)?;
    Ok(total)
}
""",
    _WRITE: """use crate::intake::Issue;
use std::fmt::{self, Display};
pub(crate) enum Reason {
    Bad,
    Full,
}
impl Display for Issue {
    fn fmt(&self, sink: &mut fmt::Formatter) -> fmt::Result {
        match &self.why {
            Reason::Bad => sink.write_str("bad input"),
            Reason::Full => { sink.write_str("parcel capacity exceeded") }
        }
    }
}
""",
}
_REPORT = "Parcels parse with 7 lines but fail with 8. "
_TRACE = "Follow the size limit check to the error formatter."
_QUERY = _REPORT + _TRACE
_REVERSE = "Trace the diagnostic formatter back to the guard."
_PUBLIC = """use crate::intake::Issue;
use std::str::FromStr;
impl Parcel {
    pub fn decode(raw: &str) -> Result<Self, Issue> {
        Self::from_str(raw)
    }
}
"""
_DECODE = {**_TEXT, _LIB: _TEXT[_LIB] + _PUBLIC}
_NAMED = "Parcel::decode accepts 7 semicolon-delimited lines but rejects the 8th. "


@pytest.mark.parametrize(
    ("query", "reverse"),
    [
        (_QUERY, False),
        (_REPORT + _REVERSE, True),
        (
            "The parser accepts 7 lines and rejects 8. Trace the bound to the code that formats the diagnostic.",
            False,
        ),
        (
            "8 lines fail to parse but 7 lines parse. Where is the limit checked and where is the error message formatted?",
            False,
        ),
        (
            "My parcel fails with 8 lines but parses with 7. Can you trace the diagnostic formatting back to the limit check?",
            True,
        ),
    ],
)
def test_a_parse_boundary_selects_the_two_roles_in_request_order(query, reverse):
    _assert_paths(_TEXT, query, reverse)


def _assert_paths(texts, query, reverse):
    catalog = _catalog(texts)
    eager = catalog.with_sources(texts, expected_commit=_HEAD)
    reads = []

    def load(commit, paths):
        reads.append((commit, paths))
        return texts

    lazy = catalog.defer_sources(load, expected_commit=_HEAD)
    assert eager and lazy
    assert not catalog.shortlist(query, expected_commit=_HEAD)
    assert not lazy.shortlist(query, expected_commit="b" * 40)
    assert not reads
    assert catalog.source_paths_for(query, expected_commit=_HEAD) == tuple(texts)
    pair = (_WRITE, _READ) if reverse else (_READ, _WRITE)
    for local in (eager, lazy, lazy):
        assert local.shortlist(query, expected_commit=_HEAD) == pair
    assert reads == [(_HEAD, tuple(texts))]
    assert all(isinstance(key, bytes) for key in eager._diagnostics)


_MARKER = """fn marker(raw: &str) -> Option<(char, &str)> {
    if let Some(tail) = raw.strip_prefix('!') {
        Some(('!', tail))
    } else if let Some(tail) = raw.strip_prefix('~') {
        Some(('~', tail))
    } else {
        None
    }
}
"""
_SPECIAL = """        let input = input.trim_start_matches(' ');
        if let Some((ch, tail)) = marker(input) {
            let rest = tail.trim_start_matches(' ');
            if rest.is_empty() {
                return Ok(Parcel::EMPTY);
            } else if rest.starts_with(';') {
                return Err(Issue::wrap(Reason::MarkerInList(ch)));
            } else {
                return Err(Issue::wrap(Reason::Bad));
            }
        }
"""
_ARM = """Reason::MarkerInList(symbol) => {
                write!(sink, "marker {} must stand alone", symbol)
            },
            """
_PREFIX = {
    _LIB: _TEXT[_LIB] + "impl Parcel { pub const EMPTY: Self = Parcel { lines: Vec::new() }; }",
    _READ: _TEXT[_READ].replace("        let mut lines", _SPECIAL + "        let mut lines")
    + _MARKER,
    _WRITE: _TEXT[_WRITE]
    .replace("    Bad,", "    MarkerInList(char),\n    Bad,")
    .replace("Reason::Bad =>", _ARM + "Reason::Bad =>"),
}
_OBSERVED = "A parcel with a lone marker fails when I add a semicolon. "
_REJECTED = "Where is this input rejected, and where is the error message formatted?"

_DEBUG = """impl Debug for Issue {
    fn fmt(&self, sink: &mut fmt::Formatter) -> fmt::Result {
        sink.write_str("redacted")
    }
}
"""


def _formatters(debug_first=False):
    writer = _PREFIX[_WRITE].replace("self, Display", "self, Debug, Display")
    if debug_first:
        writer = writer.replace("impl Display", _DEBUG + "impl Display")
    else:
        writer += _DEBUG
    return {**_PREFIX, _WRITE: writer}


@pytest.mark.parametrize("debug_first", [False, True])
def test_diagnostic_uses_the_display_span_even_when_debug_has_the_same_method(debug_first):
    texts = _formatters(debug_first)
    _assert_paths(texts, _OBSERVED + _REJECTED, False)
    _assert_paths(texts, _REPORT + _REVERSE, True)
    catalog = _catalog(texts)
    reordered = replace(catalog, _owners={**catalog._owners, "fmt": catalog._owners["fmt"][::-1]})
    local = reordered.with_sources(texts, expected_commit=_HEAD)
    assert local
    assert local.shortlist(_OBSERVED + _REJECTED, expected_commit=_HEAD) == (_READ, _WRITE)


@pytest.mark.parametrize("debug_first", [False, True])
def test_an_unlisted_debug_body_does_not_hide_a_verified_display(debug_first: bool) -> None:
    texts = _formatters(debug_first)
    catalog = _catalog(texts)
    display = catalog._owners["fmt"][int(debug_first)]
    only_display = replace(catalog, _owners={**catalog._owners, "fmt": (display,)})
    local = only_display.with_sources(texts, expected_commit=_HEAD)
    assert local
    assert local.shortlist(_OBSERVED + _REJECTED, expected_commit=_HEAD) == (_READ, _WRITE)


@pytest.mark.parametrize(
    "change",
    [
        "missing",
        "duplicate",
        "other_span",
        "wrong_start",
        "wrong_end",
        "wrong_path",
        "wrong_kind",
        "wrong_name",
        "wrong_owner",
        "compiler",
        "stale_debug",
    ],
)
def test_a_diagnostic_needs_the_display_declaration_and_matching_listed_spans(change):
    texts = _formatters()
    catalog = _catalog(texts)
    display, debug = catalog._owners["fmt"]
    assert display.qualified == debug.qualified and display.end < debug.start
    rows = {
        "missing": (debug,),
        "duplicate": (display, display, debug),
        "other_span": (debug, debug),
        "wrong_start": (replace(display, start=display.start - 1), debug),
        "wrong_end": (replace(display, end=display.end + 1), debug),
        "wrong_path": (replace(display, path=_READ), debug),
        "wrong_kind": (replace(display, kind="method"), debug),
        "wrong_name": (replace(display, name="render"), debug),
        "wrong_owner": (replace(display, qualified="crate::details::Other::fmt"), debug),
        "compiler": (replace(display, tier="scip"), debug),
        "stale_debug": (display, replace(debug, start=debug.start - 1)),
    }[change]
    catalog = replace(catalog, _owners={**catalog._owners, "fmt": rows})
    local = catalog.with_sources(texts, expected_commit=_HEAD)
    assert local and not local.shortlist(_OBSERVED + _REJECTED, expected_commit=_HEAD)


def test_two_formatters_on_one_line_cannot_reuse_one_matching_row():
    texts = _formatters()
    texts[_WRITE] = " ".join(texts[_WRITE].split()) + "\n"
    catalog = _catalog(texts)
    first, second = catalog._owners["fmt"]
    assert first.start == second.start == first.end == second.end == 1
    for other in (second, replace(second, start=2, end=2)):
        checked = replace(catalog, _owners={**catalog._owners, "fmt": (first, other)})
        local = checked.with_sources(texts, expected_commit=_HEAD)
        assert local and not local.shortlist(_OBSERVED + _REJECTED, expected_commit=_HEAD)


@pytest.mark.parametrize(
    "extra",
    [
        _DEBUG.replace("impl Debug", "impl Display"),
        _DEBUG.replace("impl Debug for Issue", "impl Display for r#Issue"),
        _DEBUG.replace("impl Debug", "impl Other"),
        "trait Display {}",
        "mod std {}",
        "#[cfg(test)] use crate::other::Display;",
        "#[cfg(test)] use crate::other as r#Display;",
        "#[cfg(test)] use crate::other::*;",
    ],
)
def test_another_formatter_or_a_shadowed_trait_cannot_prove_the_diagnostic(extra):
    texts = {**_PREFIX, _WRITE: _PREFIX[_WRITE] + extra}
    local = _catalog(texts).with_sources(texts, expected_commit=_HEAD)
    assert local and not local.shortlist(_OBSERVED + _REJECTED, expected_commit=_HEAD)


def test_a_message_only_written_by_debug_is_not_the_diagnostic():
    texts = _formatters()
    texts[_WRITE] = (
        texts[_WRITE]
        .replace("impl Display", "impl Temporary")
        .replace("impl Debug", "impl Display")
        .replace("impl Temporary", "impl Debug")
    )
    local = _catalog(texts).with_sources(texts, expected_commit=_HEAD)
    assert local and not local.shortlist(_OBSERVED + _REJECTED, expected_commit=_HEAD)


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("impl Display", "#[cfg(test)] impl Display"),
        ("impl Display for Issue {", "impl Display for Issue { #![cfg(test)]"),
        ("impl Display for Issue {", "impl Display for Issue { #![r#cfg(any())]"),
        ("impl Display for Issue {", "impl Display for Issue { #![cfg_attr(all(), r#cfg(any()))]"),
        ("impl Debug for Issue {", "impl Debug for Issue { #![r#cfg_attr(all(), cfg(any()))]"),
        ("impl Debug for Issue {", "impl Debug for Issue { #![cfg(test)]"),
        ("fn fmt", "#[cfg(test)] fn fmt"),
        ("self, Debug, Display", "self, Display"),
    ],
)
def test_only_unconditional_imported_formatters_can_share_a_name(old, new):
    texts = _formatters()
    texts[_WRITE] = texts[_WRITE].replace(old, new)
    local = _catalog(texts).with_sources(texts, expected_commit=_HEAD)
    assert local and not local.shortlist(_OBSERVED + _REJECTED, expected_commit=_HEAD)


@pytest.mark.parametrize("trait", ["Display", "Debug"])
def test_inner_condition_can_disable_a_formatter(trait: str) -> None:
    texts = _formatters()
    source = texts[_WRITE]
    start = source.index("fn fmt", source.index(f"impl {trait} for"))
    body = source.index("{", start) + 1
    texts[_WRITE] = source[:body] + " #![cfg(any())] " + source[body:]
    local = _catalog(texts).with_sources(texts, expected_commit=_HEAD)
    assert local and not local.shortlist(_OBSERVED + _REJECTED, expected_commit=_HEAD)


@pytest.mark.parametrize(
    ("report", "question", "reverse"),
    [
        (_OBSERVED, _REJECTED, False),
        (
            "The parcel with a marker fails to parse when followed by a semicolon. ",
            "Where does the parser reject that input and where does the error get formatted?",
            False,
        ),
        (
            "A parcel beginning with a marker fails if a semicolon follows. ",
            "Where is the error formatted and where is the sequence rejected?",
            True,
        ),
        (
            "My parcel starting with a standalone marker fails after I append a semicolon and another line. ",
            "Where is the diagnostic worded for the user and where is that combination rejected?",
            True,
        ),
    ],
)
def test_a_token_accepted_alone_has_its_own_delimiter_diagnostic(report, question, reverse):
    _assert_paths(_PREFIX, report + question, reverse)
    _assert_paths(_PREFIX, _QUERY, False)


def test_a_unit_error_can_render_the_same_rejection_without_a_payload():
    texts = {
        path: source.replace("Parcel", "Record")
        .replace("marker", "sentinel")
        .replace("MarkerInList(char)", "UnexpectedSentinel")
        .replace("MarkerInList(ch)", "UnexpectedSentinel")
        .replace("MarkerInList(symbol)", "UnexpectedSentinel")
        .replace(
            'write!(sink, "sentinel {} must stand alone", symbol)', 'sink.write_str("bad sentinel")'
        )
        .replace("starts_with(';')", "starts_with('|')")
        .replace("} else if rest.", "} if rest.")
        for path, source in _PREFIX.items()
    }
    report = "Our record beginning with a sentinel is rejected if we append a pipe. "
    _assert_paths(texts, report + _REJECTED, False)
    for escaped in (r"\n", r"\t", r"\x20", "\\\n  "):
        empty = {**texts, _WRITE: texts[_WRITE].replace("bad sentinel", escaped)}
        local = _catalog(empty).with_sources(empty, expected_commit=_HEAD)
        assert local and not local.shortlist(report + _REJECTED, expected_commit=_HEAD)


def test_multiple_parsers_can_reject_the_same_token_and_separator():
    texts = {path: text.replace("Parcel", "LocalParcel") for path, text in _PREFIX.items()}
    texts[_LIB] += "\n" + _PREFIX[_LIB].replace("Parcel", "RemoteParcel").replace(
        "intake", "remote"
    ).replace("details", "report")
    texts["src/remote.rs"] = (
        _PREFIX[_READ].replace("Parcel", "RemoteParcel").replace("details", "report")
    )
    texts["src/report.rs"] = _PREFIX[_WRITE].replace("intake", "remote")
    local = _catalog(texts).with_sources(texts, expected_commit=_HEAD)
    assert local and not local.shortlist(_OBSERVED + _REJECTED, expected_commit=_HEAD)


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("parcel", "receipt"),
        ("marker", "header"),
        ("semicolon", "comma"),
        ("fails", "succeeds"),
        ("add", "remove"),
        ("rejected", "accepted"),
        ("error message", "log entry"),
        ("formatted", "formatted in the tests"),
        ("rejected", "not rejected"),
    ],
)
def test_the_report_must_identify_the_rejection_and_its_own_message(old, new):
    query = (_OBSERVED + _REJECTED).replace(old, new)
    local = _catalog(_PREFIX).with_sources(_PREFIX, expected_commit=_HEAD)
    assert local and not local.shortlist(query, expected_commit=_HEAD)


@pytest.mark.parametrize(
    ("path", "old", "new"),
    [
        (_LIB, "mod details;", "#[cfg(test)] mod details;"),
        (_READ, "use crate::details", "use crate::other"),
        (_READ, "use crate::details", "use crate::custom::Err;\nuse crate::details"),
        (_READ, "marker(input)", "marker(other)"),
        (_READ, "raw.strip_prefix", "raw.strip_suffix"),
        (_READ, "Some(('!', tail))", "Some(('!', raw))"),
        (_READ, "let input =", "return Err(Issue::wrap(Reason::Bad)); let input ="),
        (_READ, "tail.trim_start_matches(' ')", "input.trim_start_matches(' ')"),
        (_READ, "tail.trim_start_matches(' ')", "tail.trim_start_matches(';')"),
        (_READ, "if rest.is_empty()", "if !rest.is_empty()"),
        (_READ, "return Ok(Parcel::EMPTY)", "return Err(Issue::wrap(Reason::Bad))"),
        (_READ, "rest.starts_with", "input.starts_with"),
        (_READ, "rest.starts_with(';')", "rest.starts_with(';') && ok"),
        (_READ, "MarkerInList(ch)", "MarkerInList(other)"),
        (_READ, "Self { why }", "Self { why: Reason::Bad }"),
        (_WRITE, "use crate::intake", "use crate::elsewhere"),
        (_WRITE, "MarkerInList(char)", "MarkerInList(bool)"),
        (_WRITE, "match &self.why", "match &self.other"),
        (_WRITE, "MarkerInList(symbol) =>", "MarkerInList(symbol) if enabled =>"),
        (_WRITE, "MarkerInList(symbol) =>", "Other(symbol) =>"),
        (_WRITE, "write!(sink", "write!(elsewhere"),
        (_WRITE, 'alone", symbol', 'alone", other'),
        (_WRITE, "marker {} must stand alone", "{}"),
        (_WRITE, "write!(sink", "log!(sink"),
        (_WRITE, "impl Display", "impl Debug"),
        (_WRITE, "impl Display", "macro_rules! write { () => {} } impl Display"),
        (_LIB, "mod intake;", "#[macro_use] mod macros;\nmod intake;"),
    ],
)
def test_a_broken_token_or_message_path_cannot_explain_the_failure(path, old, new):
    assert old in _PREFIX[path]
    texts = {**_PREFIX, path: _PREFIX[path].replace(old, new)}
    local = _catalog(texts).with_sources(texts, expected_commit=_HEAD)
    assert local and not local.shortlist(_OBSERVED + _REJECTED, expected_commit=_HEAD)


@pytest.mark.parametrize(
    ("path", "statement"),
    [
        (_READ, "use crate::substitute as Err;"),
        (_READ, "use crate::{substitute as r#Err};"),
        (_READ, "use crate::overrides::*;"),
        (_WRITE, "use crate::quiet as write;"),
        (_WRITE, "use crate::{quiet as r#write};"),
        (_WRITE, "use crate::overrides::*;"),
    ],
)
def test_conditional_imports_can_change_the_result_or_formatter(path, statement):
    texts = dict(_PREFIX)
    texts[_LIB] += """
fn substitute<T>(_: intake::Issue) -> Result<T, intake::Issue> {
    Err(intake::Issue { why: details::Reason::Bad })
}
#[macro_export]
macro_rules! quiet { ($($t:tt)*) => { Ok(()) }; }
mod overrides { pub(super) use crate::{substitute as Err, quiet as write}; }
"""
    texts[path] = "#[cfg(not(test))]\n" + statement + "\n" + texts[path]
    local = _catalog(texts).with_sources(texts, expected_commit=_HEAD)
    assert local and not local.shortlist(_OBSERVED + _REJECTED, expected_commit=_HEAD)


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("return Ok(Parcel::EMPTY)", "returnOk(Parcel::EMPTY)"),
        ("let Some((ch, tail))", "letSome((ch, tail))"),
        ("let Some(tail)", "letSome(tail)"),
        ("let mut lines", "use crate::other::Err; let mut lines"),
        ("let mut lines", "fn marker(_: &str) -> Option<(char, &str)> { None } let mut lines"),
        (
            "        }\n        let mut lines",
            "            #[cfg(not(test))] use crate::choose as Err;\n        }\n        let mut lines",
        ),
    ],
)
def test_a_similar_spelling_or_a_block_local_binding_cannot_prove_the_branch(old, new):
    assert old in _PREFIX[_READ]
    texts = {**_PREFIX, _READ: _PREFIX[_READ].replace(old, new)}
    local = _catalog(texts).with_sources(texts, expected_commit=_HEAD)
    assert local and not local.shortlist(_OBSERVED + _REJECTED, expected_commit=_HEAD)


def test_a_conditional_import_of_an_unrelated_name_keeps_the_proof():
    reader = "#[cfg(test)] use crate::helper as check;\n" + _PREFIX[_READ].replace(
        "return Ok(Parcel::EMPTY);", "return /* alone */ Ok(Self::EMPTY);"
    )
    _assert_paths({**_PREFIX, _READ: reader}, _OBSERVED + _REJECTED, False)


@pytest.mark.parametrize("name", ["from_str", "marker", "wrap", "Reason", "fmt"])
def test_the_token_diagnostic_requires_current_declarations(name):
    catalog = _catalog(_PREFIX, stale=name)
    local = catalog.with_sources(_PREFIX, expected_commit=_HEAD)
    assert local and not local.shortlist(_OBSERVED + _REJECTED, expected_commit=_HEAD)


@pytest.mark.parametrize(
    ("report", "action", "reverse"),
    [
        (_NAMED, "Locate the function that checks the cap and the error formatter.", False),
        (
            "The parser accepts 7 lines but fails when we append an 8th line. ",
            "Could you point us to both the diagnostic formatter and the code that enforces the bound?",
            True,
        ),
        (
            "crate::Parcel::decode fails on the 8th line but works with 7. ",
            _TRACE,
            False,
        ),
        ("Parcel::decode accepts 7 lines. It fails with 8.", _REVERSE, True),
    ],
)
def test_an_entry_point_and_separator_constrain_the_verified_parser(report, action, reverse):
    _assert_paths(_DECODE, report.rstrip() + " " + action, reverse)


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("Parcel::decode", "archive::Parcel::decode"),
        ("Parcel::decode", "Package::decode"),
        ("Parcel::decode", "Parcel::Decode"),
        ("Parcel::decode", "Parcel::unpack"),
        ("semicolon", "unknown"),
        ("8th", "8rd"),
        ("8th", "9th"),
        ("rejects the 8th", "fails when I add 8 lines"),
        ("rejects the 8th", "rejects the 8th byte"),
        ("rejects the 8th", "rejects the 8th comma-separated line"),
        ("rejects", "Order::decode rejects"),
        ("Follow", "Do not follow"),
        ("formatter.", "formatter and locate the caller."),
        ("formatter.", "formatter. Where is the decoder?"),
    ],
)
def test_incompatible_reports_do_not_open_source(old, new):
    query = (_NAMED + _TRACE).replace(old, new)
    catalog = _catalog(_DECODE)
    assert not catalog.source_paths_for(query, expected_commit=_HEAD)
    eager = catalog.with_sources(_DECODE, expected_commit=_HEAD)
    assert eager and not eager.shortlist(query, expected_commit=_HEAD)


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("pub fn decode", "fn decode"),
        ("pub fn decode", "pub(crate) fn decode"),
        ("pub fn decode", "#[cfg(test)] pub fn decode"),
        ("Self::from_str(raw)", "Self::from_str(other)"),
        ("Self::from_str(raw)", "Other::from_str(raw)"),
        ("Self::from_str(raw)", "Self::from_str(raw.trim())"),
        ("Self::from_str(raw)", "return Err(denied()); Self::from_str(raw)"),
        ("use crate::intake", "use crate::other"),
        ("use std::str", "use other::str"),
        ("pub struct Parcel", "struct Parcel"),
    ],
)
def test_the_public_entry_must_forward_its_own_input_to_the_checked_trait(old, new):
    texts = {**_DECODE, _LIB: _DECODE[_LIB].replace(old, new)}
    local = _catalog(texts).with_sources(texts, expected_commit=_HEAD)
    assert local and not local.shortlist(_NAMED + _TRACE, expected_commit=_HEAD)
    assert local.shortlist(_QUERY, expected_commit=_HEAD) == (_READ, _WRITE)


def test_the_named_method_requires_a_current_unique_declaration():
    shadowed = {**_DECODE, _LIB: _DECODE[_LIB] + "impl Parcel { fn from_str() {} }"}
    for catalog in (
        _catalog(_DECODE, stale="decode"),
        _catalog(_DECODE, compiler="decode"),
    ):
        local = catalog.with_sources(_DECODE, expected_commit=_HEAD)
        assert local and not local.shortlist(_NAMED + _TRACE, expected_commit=_HEAD)
    local = _catalog(shadowed).with_sources(shadowed, expected_commit=_HEAD)
    assert local and not local.shortlist(_NAMED + _TRACE, expected_commit=_HEAD)


def test_a_second_receiver_with_the_same_method_makes_the_short_name_ambiguous():
    texts = {
        **_DECODE,
        _LIB: _DECODE[_LIB] + "mod archive;",
        "src/archive.rs": "pub struct Parcel; impl Parcel { pub fn decode() {} }",
    }
    catalog = _catalog(texts)
    query = _NAMED + _TRACE
    assert not catalog.source_paths_for(query, expected_commit=_HEAD)
    local = catalog.with_sources(texts, expected_commit=_HEAD)
    assert local and not local.shortlist(query, expected_commit=_HEAD)


@pytest.mark.parametrize(
    ("cap", "next_item"), [(10, "11th"), (11, "12th"), (20, "21st"), (21, "22nd"), (22, "23rd")]
)
def test_an_ordinal_counts_the_next_item_only_at_the_checked_boundary(cap, next_item):
    texts = {**_DECODE, _READ: _DECODE[_READ].replace("usize = 7", f"usize = {cap}")}
    query = _NAMED.replace("7", str(cap)).replace("8th", next_item) + _TRACE
    local = _catalog(texts).with_sources(texts, expected_commit=_HEAD)
    assert local and local.shortlist(query, expected_commit=_HEAD) == (_READ, _WRITE)
    assert not local.shortlist(_NAMED + _TRACE, expected_commit=_HEAD)


@pytest.mark.parametrize(
    "query",
    [
        _QUERY.replace("7", "6"),
        _QUERY.replace("8", "9"),
        _QUERY.replace("lines", "files"),
        _QUERY.replace("Parcels", "Messages"),
        _QUERY.replace("fail", "pass"),
        _QUERY.replace("limit", "retry"),
        _QUERY.replace("to the", "without the"),
        _QUERY.replace("Follow", "Do not follow"),
        _QUERY.replace("formatter", "formatter and the parser tests"),
        _QUERY.replace("lines", "lines per batch"),
        _QUERY.replace("8.", "8 bytes."),
        _QUERY.replace("fail with 8", "fail with 8 or 9"),
    ],
)
def test_a_contradictory_count_or_subject_cannot_use_the_pair(query):
    local = _catalog(_TEXT).with_sources(_TEXT, expected_commit=_HEAD)
    assert local and not local.shortlist(query, expected_commit=_HEAD)


@pytest.mark.parametrize(
    ("path", "old", "new"),
    [
        (_LIB, "mod details;", "#[cfg(test)] mod details;"),
        (_READ, "details::Reason", "other::Reason"),
        (_READ, "CAPACITY: usize = 7", "CAPACITY: usize = 6"),
        (_READ, "index + 1 >=", "index + 1 >"),
        (_READ, "index + 1 >=", "index + 2 >="),
        (_READ, "if index", "if false && index"),
        (_READ, "return Err", "let _ = Err"),
        (_READ, "Reason::Full", "Reason::Missing"),
        (_READ, "Self { why }", "Self { why: Reason::Bad }"),
        (_READ, "gather(input, &mut lines, 0)?", "gather(input, &mut lines, 1)?"),
        (_READ, "gather(tail, out, index + 1)", "gather(tail, out, index + 2)"),
        (_WRITE, "intake::Issue", "other::Issue"),
        (_WRITE, "impl Display", "impl Debug"),
        (_WRITE, "match &self.why", "match &self.other"),
        (_WRITE, "Reason::Full =>", "_ =>"),
        (_WRITE, "Reason::Full =>", "Reason::Full if false =>"),
        (_WRITE, 'sink.write_str("parcel capacity exceeded")', "Ok(())"),
    ],
)
def test_a_broken_call_error_or_formatting_link_abstains(path, old, new):
    assert old in _TEXT[path]
    texts = {**_TEXT, path: _TEXT[path].replace(old, new)}
    local = _catalog(texts).with_sources(texts, expected_commit=_HEAD)
    assert local and not local.shortlist(_QUERY, expected_commit=_HEAD)


@pytest.mark.parametrize("name", ["Parcel", "gather", "Issue", "wrap", "Reason", "fmt", "from_str"])
def test_each_link_needs_a_current_declaration(name):
    local = _catalog(_TEXT, stale=name).with_sources(_TEXT, expected_commit=_HEAD)
    assert local and not local.shortlist(_QUERY, expected_commit=_HEAD)


def test_missing_syntax_support_cannot_trigger_a_read(monkeypatch):
    catalog = _catalog(_TEXT)
    lazy = catalog.defer_sources(lambda *_: pytest.fail("unexpected read"), expected_commit=_HEAD)
    assert lazy
    monkeypatch.setitem(sys.modules, "tree_sitter_rust", None)
    assert not lazy.shortlist(_QUERY, expected_commit=_HEAD)


def _direct(read: str) -> dict[str, str]:
    start = _TEXT[_READ].split("        let mut lines", 1)[0]
    return {
        **_TEXT,
        _READ: start
        + "        "
        + read
        + """
        if 8 <= lines.len() {
            return Err(Issue::wrap(Reason::Full));
        }
        Ok(Self { lines })
    }
}
""",
    }


@pytest.mark.parametrize("read", ["lines()", "split(' ')"])
def test_a_count_on_the_parsed_collection_does_not_need_recursion(read):
    texts = _direct(f"let lines: Vec<_> = input.{read}.map(str::to_owned).collect();")
    local = _catalog(texts).with_sources(texts, expected_commit=_HEAD)
    assert local and local.shortlist(_QUERY, expected_commit=_HEAD) == (_READ, _WRITE)


@pytest.mark.parametrize(
    "read", ["let lines = Vec::new();", "let lines = other.lines().collect();", ""]
)
def test_a_length_check_needs_data_from_the_parsed_argument(read):
    texts = _direct(read)
    local = _catalog(texts).with_sources(texts, expected_commit=_HEAD)
    assert local and not local.shortlist(_QUERY, expected_commit=_HEAD)


@pytest.mark.parametrize(
    ("path", "old", "new"),
    [
        (_READ, "Ok(Parcel", "let lines = Vec::new(); Ok(Parcel"),
        (_READ, "let (line, tail)", "let _ = {return Ok(0);}; let (line, tail)"),
        (_READ, "input.split_once", "unrelated.split_once"),
        (_READ, "if tail", 'let tail = ""; if tail'),
        (_READ, "out.push(line.to_owned());", ""),
        (_READ, "return Ok(index", "return Ok(0); return Ok(index"),
        (_READ, "Ok(total)", "return Err(Issue::wrap(Reason::Bad));"),
        (_WRITE, "Reason::Full =>", "#[cfg(test)] Reason::Full =>"),
    ],
)
def test_the_tested_count_must_control_the_parsed_output(path, old, new):
    assert old in _TEXT[path]
    texts = {**_TEXT, path: _TEXT[path].replace(old, new)}
    local = _catalog(texts).with_sources(texts, expected_commit=_HEAD)
    assert local and not local.shortlist(_QUERY, expected_commit=_HEAD)


@pytest.mark.parametrize(
    "check", ["index + 1 == CAPACITY", "6 <= index", "index > 5usize", "CAPACITY == index + 1"]
)
def test_the_first_rejected_count_is_independent_of_operand_order(check):
    texts = {**_TEXT, _READ: _TEXT[_READ].replace("index + 1 >= CAPACITY", check)}
    local = _catalog(texts).with_sources(texts, expected_commit=_HEAD)
    assert local and local.shortlist(_QUERY, expected_commit=_HEAD) == (_READ, _WRITE)


def test_the_owner_can_expand_its_abbreviation_in_its_type_description():
    texts = {k: v.replace("Parcel", "ShipmentRec") for k, v in _TEXT.items()}
    query = _QUERY.replace("Parcels", "Our generated records")
    local = _catalog(texts).with_sources(texts, expected_commit=_HEAD)
    assert local and not local.shortlist(query, expected_commit=_HEAD)
    texts[_LIB] = texts[_LIB].replace(
        "pub struct", "/// A shipment record.\n#[derive(Debug)]\npub struct"
    )
    local = _catalog(texts).with_sources(texts, expected_commit=_HEAD)
    assert local and local.shortlist(query, expected_commit=_HEAD) == (_READ, _WRITE)
    assert not local.shortlist(query.replace("records", "receipts"), expected_commit=_HEAD)


def test_related_parsers_need_the_owner_to_disambiguate_the_count():
    second = _TEXT[_READ].replace("Parcel", "Order").replace("details", "report")
    texts = {
        **_TEXT,
        _LIB: _TEXT[_LIB] + "mod shipping;\nmod report;\npub struct Order { lines: Vec<String> }\n",
        "src/shipping.rs": second,
        "src/report.rs": _TEXT[_WRITE].replace("intake", "shipping"),
    }
    local = _catalog(texts).with_sources(texts, expected_commit=_HEAD)
    assert local and local.shortlist(_QUERY, expected_commit=_HEAD) == (_READ, _WRITE)
    assert local.shortlist(_QUERY.replace("Parcels", "Orders"), expected_commit=_HEAD) == (
        "src/shipping.rs",
        "src/report.rs",
    )
    assert not local.shortlist(
        _QUERY.replace("Parcels parse with 7 lines", "7 lines parse"), expected_commit=_HEAD
    )


def test_a_different_declared_owner_cannot_trigger_a_read():
    catalog = _catalog(_TEXT)
    lazy = catalog.defer_sources(lambda *_: pytest.fail("unexpected read"), expected_commit=_HEAD)
    assert lazy
    assert not lazy.shortlist(_QUERY.replace("Parcels", "Receipts"), expected_commit=_HEAD)


@pytest.mark.parametrize(
    "change",
    [
        'Reason::Full if skip => sink.write_str("skip"), Reason::Full =>',
        'Reason::Bad | Reason::Full => sink.write_str("skip"), Reason::Full =>',
    ],
)
def test_a_competing_match_arm_cannot_take_the_variant(change):
    texts = {**_TEXT, _WRITE: _TEXT[_WRITE].replace("Reason::Full =>", change)}
    local = _catalog(texts).with_sources(texts, expected_commit=_HEAD)
    assert local and not local.shortlist(_QUERY, expected_commit=_HEAD)


@pytest.mark.parametrize(
    "query",
    [
        "Follow the count limit to the error formatter. Parcels parse with 7 lines but fail with 8.",
        "7 lines parse. 8 lines fail. Where is the limit enforced and where is the diagnostic formatted?",
    ],
)
def test_the_report_can_be_separate_observations_or_follow_the_request(query):
    local = _catalog(_TEXT).with_sources(_TEXT, expected_commit=_HEAD)
    assert local and local.shortlist(query, expected_commit=_HEAD) == (_READ, _WRITE)


_STRIP = """    let tail = if let Some(tail) = tail.strip_prefix('|') {
        tail
    } else {
        return Err(Issue::wrap(Reason::Bad));
    };
"""


def _find_reader(advance: str = _STRIP) -> str:
    return (
        _TEXT[_READ]
        .replace(
            "fn gather(",
            """fn row(text: &str) -> Result<(String, &str), Issue> {
    let end = text.find('|').unwrap_or(text.len());
    Ok((text[..end].to_owned(), &text[end..]))
}
fn gather(""",
        )
        .replace(
            """let (line, tail) = input.split_once(';').unwrap_or((input, ""));
    out.push(line.to_owned());""",
            """let (line, tail) = match row(input) {
        Ok(tuple) => tuple,
        Err(e) => {return Err(e);}
    };
    out.push(line);""",
        )
        .replace(
            "    const CAPACITY",
            advance + "    const CAPACITY",
        )
    )


def test_a_typed_item_reader_feeds_each_recursive_step():
    source = _find_reader()
    texts = {**_TEXT, _READ: source}
    local = _catalog(texts).with_sources(texts, expected_commit=_HEAD)
    assert local and local.shortlist(_QUERY, expected_commit=_HEAD) == (_READ, _WRITE)
    stale = _catalog(texts, stale="row").with_sources(texts, expected_commit=_HEAD)
    assert stale and not stale.shortlist(_QUERY, expected_commit=_HEAD)
    changed = {**texts, _READ: source.replace("tail.strip_prefix", "input.strip_prefix")}
    local = _catalog(changed).with_sources(changed, expected_commit=_HEAD)
    assert local and not local.shortlist(_QUERY, expected_commit=_HEAD)


@pytest.mark.parametrize(
    "advance",
    [
        "",
        _STRIP.replace("'|'", "','"),
        _STRIP.replace("        tail\n", "        tail.trim_start_matches('|')\n"),
    ],
)
def test_a_retained_delimiter_must_be_removed_once(advance):
    texts = {**_TEXT, _READ: _find_reader(advance)}
    local = _catalog(texts).with_sources(texts, expected_commit=_HEAD)
    assert local and not local.shortlist(_QUERY, expected_commit=_HEAD)


def _take_reader(body: str) -> str:
    source = _TEXT[_READ].replace(
        """let (line, tail) = input.split_once(';').unwrap_or((input, ""));
    out.push(line.to_owned());""",
        "let (line, tail) = take(input)?; out.push(line);",
    )
    source += f"fn take(input: &str) -> Result<(String, &str), Issue> {{ {body} }}\n"
    return source


@pytest.mark.parametrize(
    ("source", "separator"),
    [
        (_TEXT[_READ], "semicolon"),
        (_find_reader(), "pipe"),
        (
            _take_reader("""let (item, tail) = input.split_once(':').unwrap_or((input, ""));
    Ok((item.to_owned(), tail))"""),
            "colon",
        ),
        (_direct("let lines = input.split(' ').map(str::to_owned).collect();")[_READ], "space"),
    ],
)
def test_the_delimiter_must_match_the_input_consumed_by_the_parser(source, separator):
    texts = {**_DECODE, _READ: source}
    local = _catalog(texts).with_sources(texts, expected_commit=_HEAD)
    query = _NAMED.replace("semicolon", separator) + _TRACE
    assert local and local.shortlist(query, expected_commit=_HEAD) == (_READ, _WRITE)
    assert not local.shortlist(query.replace(separator, "comma"), expected_commit=_HEAD)


@pytest.mark.parametrize("typed", [False, True])
@pytest.mark.parametrize("change", ["nonempty", "strip"])
def test_a_split_consumes_the_separator_and_returns_an_empty_final_tail(typed, change):
    body = """let (item, tail) = input.split_once(';').unwrap_or((input, ""));
    Ok((item.to_owned(), tail))"""
    source = _take_reader(body) if typed else _TEXT[_READ]
    if change == "nonempty":
        source = source.replace('input, ""', 'input, " "')
    else:
        source = source.replace(
            "    const CAPACITY", _STRIP.replace("'|'", "';'") + "    const CAPACITY"
        )
    texts = {**_TEXT, _READ: source}
    local = _catalog(texts).with_sources(texts, expected_commit=_HEAD)
    assert local and not local.shortlist(_QUERY, expected_commit=_HEAD)


@pytest.mark.parametrize(
    "source", [_TEXT[_READ].replace("';'", "' '"), _find_reader().replace("'|'", "' '")]
)
def test_whitespace_can_be_a_real_separator(source):
    texts = {**_TEXT, _READ: source}
    local = _catalog(texts).with_sources(texts, expected_commit=_HEAD)
    assert local and local.shortlist(_QUERY, expected_commit=_HEAD) == (_READ, _WRITE)


def test_indexed_writes_need_the_same_count_on_the_output():
    source = (
        _TEXT[_READ]
        .replace(
            "gather(input, &mut lines, 0)?;",
            """let count = 0;
        let n = gather(input, &mut lines, count)?;
        unsafe { lines.set_len(n) }""",
        )
        .replace(
            "    out.push(line.to_owned());",
            "",
        )
    )
    source = source.replace(
        "let (line, tail) = input.split_once(';').unwrap_or((input, \"\"));",
        "let (line, tail) = take(input)?;",
    ).replace(
        "fn gather(",
        """fn take(input: &str) -> Result<(String, &str), Issue> {
    let (item, tail) = input.split_once(';').unwrap_or((input, ""));
    Ok((item.to_owned(), tail))
}
fn gather(""",
    )
    write = "unsafe { out.as_mut_ptr().add(index).write(line) }"
    source = source.replace(
        "return Ok(index + 1);",
        "out.reserve(index + 1);\n        " + write + "\n        return Ok(index + 1);",
    ).replace("Ok(total)", write + "\n    Ok(total)")
    texts = {**_TEXT, _READ: source}
    local = _catalog(texts).with_sources(texts, expected_commit=_HEAD)
    assert local and local.shortlist(_QUERY, expected_commit=_HEAD) == (_READ, _WRITE)
    for other in (
        source.replace("unsafe { lines.set_len(n) }", ""),
        source.replace("out.reserve(index + 1);", ""),
        source.replace(write, "", 1),
        source.replace("total", "index"),
    ):
        changed = {**texts, _READ: other}
        assert changed != texts
        local = _catalog(changed).with_sources(changed, expected_commit=_HEAD)
        assert local and not local.shortlist(_QUERY, expected_commit=_HEAD)


def test_a_missing_library_root_cannot_trigger_a_read():
    texts = dict(_TEXT)
    texts["src/main.rs"] = texts.pop(_LIB)
    catalog = _catalog(texts)
    lazy = catalog.defer_sources(lambda *_: pytest.fail("unexpected read"), expected_commit=_HEAD)
    assert lazy and not lazy.shortlist(_QUERY, expected_commit=_HEAD)
    assert not catalog.source_paths_for(_QUERY, expected_commit=_HEAD)


@pytest.mark.parametrize(
    "body",
    [
        'Ok((input.to_owned(), ""))',
        'let tail = ""; Ok((input.to_owned(), tail))',
        "let end = input.len(); Ok((input.to_owned(), &input[end..]))",
        'let (item, tail) = input.split_once(\';\').unwrap_or((input, "")); let tail = ""; Ok((item.to_owned(), tail))',
    ],
)
def test_a_reader_that_consumes_everything_cannot_reach_the_limit(body):
    source = _take_reader(body)
    texts = {**_TEXT, _READ: source}
    local = _catalog(texts).with_sources(texts, expected_commit=_HEAD)
    assert local and not local.shortlist(_QUERY, expected_commit=_HEAD)


@pytest.mark.parametrize(
    "bad",
    [
        "A parcel with a marker succeeds when followed by a semicolon.",
        "The parcel with a marker fails to parse when followed by a pipe.",
        "The parcel with a marker fails to parse when preceded by a semicolon.",
        "A parcel beginning with a marker fails if a semicolon follows except at the end.",
        "A parcel beginning with a marker fails if another marker follows.",
    ],
)
def test_a_delimiter_needs_the_right_failure_and_direction(bad: str) -> None:
    local = _catalog(_PREFIX).with_sources(_PREFIX, expected_commit=_HEAD)
    assert local and not local.shortlist(bad + " " + _REJECTED, expected_commit=_HEAD)


@pytest.mark.parametrize(
    "origin",
    [
        'const EMPTY: &str = "";',
        'const empty: &str = "";',
        'const r#empty: &str = "";',
        "#[cfg(not(test))]\nuse crate::empty;",
        "use crate::EMPTY as empty;",
    ],
)
@pytest.mark.parametrize("where", ["reader", "parser"])
def test_an_existing_binding_can_limit_a_token_or_the_suffix(origin, where):
    name = "EMPTY" if "const EMPTY" in origin else "empty"
    texts = dict(_PREFIX)
    if where == "reader":
        texts[_READ] = texts[_READ].replace(_MARKER, _MARKER.replace("tail", name))
    else:
        texts[_READ] = texts[_READ].replace(_SPECIAL, _SPECIAL.replace("tail", name))
    texts[_READ] = origin + "\n" + texts[_READ]
    local = _catalog(texts).with_sources(texts, expected_commit=_HEAD)
    assert local and not local.shortlist(_OBSERVED + _REJECTED, expected_commit=_HEAD)


@pytest.mark.parametrize(
    ("initial", "changed"),
    [
        ("if let Some(tail)", "if let Some(ref tail)"),
        ("if let Some((ch, tail))", "if let Some((ch, ref tail))"),
        ("if let Some((ch, tail))", "if let Some((ref ch, tail))"),
    ],
)
def test_only_plain_match_bindings_carry_the_token_and_suffix(initial, changed):
    altered = _PREFIX[_READ].replace(initial, changed)
    assert altered != _PREFIX[_READ]
    if initial == "if let Some(tail)":
        altered = altered.replace("', tail))", "', reftail))")
    elif "ref tail" in changed:
        altered = altered.replace("rest = tail.", "rest = reftail.")
    else:
        altered = altered.replace("MarkerInList(ch)", "MarkerInList(refch)")
    texts = {**_PREFIX, _READ: altered}
    local = _catalog(texts).with_sources(texts, expected_commit=_HEAD)
    assert local and not local.shortlist(_OBSERVED + _REJECTED, expected_commit=_HEAD)


@pytest.mark.parametrize("hidden", ['const tail: &str = "";', "use crate::EMPTY as tail;"])
def test_a_block_item_can_change_what_the_guard_reads(hidden):
    texts = dict(_PREFIX)
    texts[_LIB] += '\nconst EMPTY: &str = "";'
    texts[_READ] = texts[_READ].replace(
        _SPECIAL, _SPECIAL.rsplit("}", 1)[0] + hidden + "\n        }\n"
    )
    local = _catalog(texts).with_sources(texts, expected_commit=_HEAD)
    assert local and not local.shortlist(_OBSERVED + _REJECTED, expected_commit=_HEAD)


def test_a_block_item_can_replace_the_input():
    texts = dict(_PREFIX)
    texts[_READ] = (
        texts[_READ]
        .replace("let input = input.trim_start_matches(' ');", "")
        .replace("let mut lines", 'const input: &str = ""; let mut lines')
    )
    local = _catalog(texts).with_sources(texts, expected_commit=_HEAD)
    assert local and not local.shortlist(_OBSERVED + _REJECTED, expected_commit=_HEAD)


@pytest.mark.parametrize(
    ("path", "constant", "replacements"),
    [
        (
            _READ,
            'const mutraw: &str = "";',
            [("marker(raw:", "marker(mut raw:"), ("raw.strip_prefix", "mutraw.strip_prefix")],
        ),
        (
            _READ,
            'const mutinput: &str = "";',
            [("from_str(input:", "from_str(mut input:"), ("= input.trim", "= mutinput.trim")],
        ),
        (
            _READ,
            "const mutwhy: Reason = Reason::Bad;",
            [("wrap(why:", "wrap(mut why:"), ("Self { why }", "Self { why: mutwhy }")],
        ),
        (
            _WRITE,
            "const refsymbol: char = '?';",
            [
                ("MarkerInList(symbol)", "MarkerInList(ref symbol)"),
                ('alone", symbol', 'alone", refsymbol'),
            ],
        ),
        (
            _WRITE,
            "struct Quiet; const mutsink: Quiet = Quiet; impl Quiet { fn write_fmt(&self, _: fmt::Arguments) -> fmt::Result { Ok(()) } }",
            [("self, sink:", "self, mut sink:"), ("write!(sink,", "write!(mutsink,")],
        ),
    ],
)
def test_modifiers_are_not_part_of_a_bound_name(path, constant, replacements):
    text = _PREFIX[path]
    for before, after in replacements:
        assert before in text
        text = text.replace(before, after)
    texts = {**_PREFIX, path: text + "\n" + constant}
    local = _catalog(texts).with_sources(texts, expected_commit=_HEAD)
    assert local and not local.shortlist(_OBSERVED + _REJECTED, expected_commit=_HEAD)


@pytest.mark.parametrize("stage", ["input", "suffix"])
def test_a_refutable_trim_can_return_an_earlier_error(stage):
    text = _PREFIX[_READ]
    if stage == "input":
        name = "trimmed"
        before = "let input = input.trim_start_matches(' ');"
        text = text.replace("marker(input)", "marker(trimmed)")
    else:
        name = "rest"
        before = "let rest = tail.trim_start_matches(' ');"
    assert before in text
    changed = (
        before.replace("let input", "let trimmed")[:-1]
        + " else { return Err(Issue::wrap(Reason::Bad)); };"
    )
    texts = {**_PREFIX, _READ: f'const {name}: &str = "";\n' + text.replace(before, changed)}
    local = _catalog(texts).with_sources(texts, expected_commit=_HEAD)
    assert local and not local.shortlist(_OBSERVED + _REJECTED, expected_commit=_HEAD)


@pytest.mark.parametrize(
    ("path", "macro"),
    [
        (
            _READ,
            "macro_rules! returns { ($n:ident) => { fn $n<T>(_:Issue) -> Result<T, Issue> { Result::Err(Issue::wrap(Reason::Bad)) } }; }\nreturns!(Err);\n",
        ),
        (_WRITE, "macro_rules! bind { () => { use crate::quiet as write; }; }\nbind!();\n"),
        (_READ, "macro_rules! bind { () => { use crate::quiet as Err; }; }\nbind!{}\n"),
    ],
)
def test_item_macros_can_hide_names(path, macro):
    texts = {**_PREFIX, path: macro + _PREFIX[path]}
    local = _catalog(texts).with_sources(texts, expected_commit=_HEAD)
    assert local and not local.shortlist(_OBSERVED + _REJECTED, expected_commit=_HEAD)


@pytest.mark.parametrize("fmt", [r"{}\n", r"{}\t", r"\x20{}"])
def test_escapes_alone_are_not_words(fmt):
    texts = {**_PREFIX, _WRITE: _PREFIX[_WRITE].replace("marker {} must stand alone", fmt)}
    local = _catalog(texts).with_sources(texts, expected_commit=_HEAD)
    assert local and not local.shortlist(_OBSERVED + _REJECTED, expected_commit=_HEAD)


@pytest.mark.parametrize("proxy", [True, False])
def test_the_import_must_identify_the_standard_formatter(proxy):
    texts = _formatters()
    shadow = """
        pub mod fmt {
            pub use ::std::fmt::{Formatter, Result, Debug};
            pub trait Display { fn fmt(&self, sink: &mut Formatter) -> Result; }
        }
    """
    if proxy:
        texts[_LIB] += "pub mod proxy { pub mod std {" + shadow + "} }"
        texts[_WRITE] = texts[_WRITE].replace(
            "use std::fmt::{self, Debug, Display};",
            "use crate::proxy::std::{self}; use std::fmt; use std::fmt::{Debug, Display};",
        )
        assert "use crate::proxy" in texts[_WRITE]
    else:
        texts[_LIB] += "extern crate self as core;" + shadow
        texts[_WRITE] = texts[_WRITE].replace("std::fmt", "core::fmt")
    texts[_LIB] += """
        impl std::fmt::Display for intake::Issue {
            fn fmt(&self,sink:&mut std::fmt::Formatter)->std::fmt::Result {
                sink.write_str("actual error")
            }
        }
    """
    catalog = _catalog(texts)
    eager = catalog.with_sources(texts, expected_commit=_HEAD)
    lazy = catalog.defer_sources(lambda commit, paths: texts, expected_commit=_HEAD)
    for local in (eager, lazy):
        assert local and not local.shortlist(_OBSERVED + _REJECTED, expected_commit=_HEAD)


def test_an_unrelated_module_can_import_itself() -> None:
    writer = _PREFIX[_WRITE].replace(
        "use std::fmt::{self, Display};",
        "use std::fmt; use std::fmt::Display; use std::io::{self, Write};",
    )
    assert "use std::io" in writer
    writer += """
        pub fn log(out: &mut impl Write) -> io::Result<()> { out.write_all(b"logged") }
    """
    _assert_paths({**_PREFIX, _WRITE: writer}, _OBSERVED + _REJECTED, False)
