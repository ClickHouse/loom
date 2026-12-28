"""A displayed prefix must come from the parser's default for the same field."""

import sys

import pytest

from tests.unit.test_sdk_file_stage_links import _HEAD, _LIB, _catalog

_READ = "src/input.rs"
_WRITE = "src/output.rs"
_TEXT = {
    _LIB: """mod input;
mod output;
/// A release constraint.
pub struct ReleaseCon { terms: Vec<Term> }
pub struct Term { sign: Relation, digits: String }
pub enum Relation { Exactly, Older, Newer }
""",
    _READ: """use crate::{ReleaseCon, Relation, Term};
use std::str::FromStr;

impl FromStr for ReleaseCon {
    type Err = Fault;
    fn from_str(raw: &str) -> Result<Self, Self::Err> {
        let mut terms = Vec::new();
        gather(raw, &mut terms, 0)?;
        Ok(Self { terms })
    }
}
fn gather(s: &str, values: &mut Vec<Term>, index: usize) -> Result<usize, Fault> {
    let (term, tail) = read(s)?;
    values.push(term);
    if tail.is_empty() { return Ok(index + 1); }
    gather(tail, values, index + 1)
}
fn read(raw: &str) -> Result<(Term, &str), Fault> {
    let (sign, rest) = relation(raw);
    let (digits, rest) = rest.split_once('|').unwrap_or((rest, ""));
    Ok((Term { sign, digits: digits.to_owned() }, rest))
}
impl Relation {
    const IMPLICIT: Self = Relation::Older;
}
fn relation(text: &str) -> (Relation, &str) {
    if let Some(s) = text.strip_prefix('=') {
        (Relation::Exactly, s)
    } else if let Some(s) = text.strip_prefix('>') {
        (Relation::Newer, s)
    } else {
        (Relation::IMPLICIT, text)
    }
}
""",
    _WRITE: """use crate::{ReleaseCon, Relation, Term};
use std::fmt::{self, Display};
impl Display for ReleaseCon {
    fn fmt(&self, sink: &mut fmt::Formatter) -> fmt::Result {
        for part in &self.terms {
            write!(sink, "{}", part)?;
        }
        Ok(())
    }
}
impl Display for Term {
    fn fmt(&self, sink: &mut fmt::Formatter) -> fmt::Result {
        let prefix = match self.sign {
            Relation::Exactly => "=",
            Relation::Older => "<",
            Relation::Newer => ">",
        };
        sink.write_str(prefix)?;
        write!(sink, "{}", self.digits)
    }
}
""",
}
_REPORTED = "I parsed `8.5.0` as a ReleaseCon and it printed as `<8.5.0`. "
_DESCRIBED = "I parse the constraint 15.9.42 and it prints as <15.9.42. "
_DEFAULT = "where does the parser choose an operator when I omit it"
_WRITE_PREFIX = "where does the formatter emit the prefix"
_ASK = "Find both where an omitted operator gets its default and where the formatter writes the extra symbol."
_QUERY = _REPORTED + _DEFAULT.replace("where", "Where") + ", and " + _WRITE_PREFIX + "?"


def _assert_pair(texts, query, pair):
    catalog = _catalog(texts)
    assert not catalog.shortlist(query, expected_commit=_HEAD)
    reads = []

    def load(commit, paths):
        reads.append((commit, paths))
        return texts

    eager = catalog.with_sources(texts, expected_commit=_HEAD)
    lazy = catalog.defer_sources(load, expected_commit=_HEAD)
    assert eager and lazy
    assert not lazy.shortlist(query, expected_commit="b" * 40)
    assert not reads
    assert catalog.source_paths_for(query, expected_commit=_HEAD) == tuple(texts)
    for local in (lazy, eager, lazy):
        assert local.shortlist(query, expected_commit=_HEAD) == pair
    assert reads == [(_HEAD, tuple(texts))]
    assert all(isinstance(key, bytes) for key in eager._operators)


@pytest.mark.parametrize(
    ("query", "pair"),
    [
        (_QUERY, (_READ, _WRITE)),
        (_DESCRIBED + _ASK, (_READ, _WRITE)),
        (_REPORTED + "Show " + _WRITE_PREFIX + " and " + _DEFAULT, (_WRITE, _READ)),
    ],
)
def test_default_and_output_in_the_requested_order(query, pair):
    _assert_pair(_TEXT, query, pair)


def test_an_inline_variant_can_supply_a_different_prefix():
    texts = {
        **_TEXT,
        _READ: _TEXT[_READ].replace("Relation::IMPLICIT", "Relation::Newer"),
        _WRITE: _TEXT[_WRITE].replace('=> ">"', '=> ">="'),
    }
    _assert_pair(texts, _QUERY.replace("<8", ">=8"), (_READ, _WRITE))
    local = _catalog(texts).with_sources(texts, expected_commit=_HEAD)
    assert local and not local.shortlist(_QUERY, expected_commit=_HEAD)


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("ReleaseCon", "ReleaseOther"),
        ("ReleaseCon", "Releasecon"),
        ("<8.5.0", "<8.5.1"),
        ("<8.5.0", "8.5.0"),
        ("8.5.0", "8.5.*"),
        ("8.5.0", "8.05.0"),
        ("8.5.0", ">8.5.0"),
        ("8.5.0", "8.5.0-beta"),
        ("operator", "delimiter"),
        ("omit", "specify"),
        ("prefix", "suffix"),
        ("formatter", "parser"),
        ("emit", "not emit"),
        ("prefix?", "prefix and where is it tested?"),
    ],
)
def test_unsupported_reports_and_requests_do_not_open_source(old, new):
    query = _QUERY.replace(old, new)
    catalog = _catalog(_TEXT)
    assert not catalog.source_paths_for(query, expected_commit=_HEAD)
    eager = catalog.with_sources(_TEXT, expected_commit=_HEAD)
    assert eager and not eager.shortlist(query, expected_commit=_HEAD)


@pytest.mark.parametrize(
    ("path", "old", "new"),
    [
        (_LIB, "mod input;", "#[cfg(test)] mod input;"),
        (_LIB, "terms: Vec<Term>", "terms: Vec<Other>"),
        (_LIB, "sign: Relation", "sign: Condition"),
        (_LIB, "Exactly, Older,", "Exactly,"),
        (_READ, "std::str", "other::str"),
        (_READ, "gather(raw,", "gather(previous,"),
        (_READ, "let mut terms", "let raw = raw.trim_start_matches('8'); let mut terms"),
        (_READ, "read(s)?", "read(other)?"),
        (_READ, "values.push(term)", "values.push(other)"),
        (_READ, "relation(raw)", "relation(old)"),
        (_READ, "Relation::IMPLICIT, text", "Relation::IMPLICIT, &text[1..]"),
        (_READ, "strip_prefix('=')", "strip_prefix('8')"),
        (_READ, "const IMPLICIT:", "#[cfg(test)] const IMPLICIT:"),
        (_READ, "Self = Relation::Older;", "Self = Relation::Newer; // Relation::Older"),
        (_READ, "Term { sign,", "Term { sign: Relation::Newer,"),
        (_READ, "let (digits,", "let sign = Relation::Newer; let (digits,"),
        (_WRITE, "impl Display for Term", "impl Debug for Term"),
        (_WRITE, "&self.terms", "&self.others"),
        (_WRITE, '"{}", part', '"{:?}", part'),
        (_WRITE, "match self.sign", "match self.alternate"),
        (_WRITE, "Relation::Older =>", "Relation::Older if false =>"),
        (_WRITE, "Relation::Older =>", 'Relation::Older if skip => "!", Relation::Older =>'),
        (_WRITE, "use std::fmt", "use elsewhere::write; use std::fmt"),
        (_WRITE, "Relation::Older =>", "_ =>"),
        (_WRITE, 'Older => "<"', 'Older => " <"'),
        (_WRITE, "sink.write_str(prefix)?;", "// sink.write_str(prefix)?;"),
        (_WRITE, "sink.write_str(prefix)?;", "sink.write_str(other)?;"),
        (_WRITE, "let prefix =", 'sink.write_str("*")?; let prefix ='),
        (_WRITE, "self.digits", "self.other"),
    ],
)
def test_a_broken_link_abstains(path, old, new):
    assert old in _TEXT[path]
    texts = {**_TEXT, path: _TEXT[path].replace(old, new)}
    local = _catalog(texts).with_sources(texts, expected_commit=_HEAD)
    assert local and not local.shortlist(_QUERY, expected_commit=_HEAD)


@pytest.mark.parametrize(
    "name", ["ReleaseCon", "Term", "Relation", "relation", "gather", "read", "fmt", "from_str"]
)
def test_each_declaration_must_be_current(name):
    local = _catalog(_TEXT, stale=name).with_sources(_TEXT, expected_commit=_HEAD)
    assert local and not local.shortlist(_QUERY, expected_commit=_HEAD)


def test_missing_syntax_support_cannot_trigger_a_read(monkeypatch):
    catalog = _catalog(_TEXT)
    lazy = catalog.defer_sources(lambda *_: pytest.fail("unexpected read"), expected_commit=_HEAD)
    assert lazy
    monkeypatch.setitem(sys.modules, "tree_sitter_rust", None)
    assert not lazy.shortlist(_QUERY, expected_commit=_HEAD)


def test_two_valid_owners_need_their_own_name():
    texts = {
        **_TEXT,
        _LIB: _TEXT[_LIB]
        + """
mod import; mod print;
pub struct Policy { terms: Vec<Limit> }
pub struct Limit { sign: Relation, digits: String }
""",
        "src/import.rs": _TEXT[_READ]
        .replace("ReleaseCon", "Policy")
        .replace("Relation::IMPLICIT", "Relation::Older")
        .replace("impl Relation {\n    const IMPLICIT: Self = Relation::Older;\n}", ""),
        "src/print.rs": _TEXT[_WRITE].replace("ReleaseCon", "Policy"),
    }
    for key in ("src/import.rs", "src/print.rs"):
        texts[key] = texts[key].replace("Term", "Limit")
    query = _QUERY.replace(" as a ReleaseCon", "")
    local = _catalog(texts).with_sources(texts, expected_commit=_HEAD)
    assert local and not local.shortlist(query, expected_commit=_HEAD)
    assert local.shortlist(_QUERY, expected_commit=_HEAD) == (_READ, _WRITE)
    assert local.shortlist(_QUERY.replace("ReleaseCon", "Policy"), expected_commit=_HEAD) == (
        "src/import.rs",
        "src/print.rs",
    )


def test_a_single_term_can_be_the_public_parser():
    texts = {
        **_TEXT,
        _READ: """use crate::{Relation, Term};
use std::str::FromStr;
impl FromStr for Term {
    type Err = Fault;
    fn from_str(s: &str) -> Result<Self, Self::Err> {
        let (sign, rest) = relation(s);
        Ok(Self { sign, digits: rest.to_owned() })
    }
}
fn relation(text: &str) -> (Relation, &str) {
    let bytes = text.as_bytes();
    if bytes.first() == Some(&b'=') {
        (Relation::Exactly, &text[1..])
    } else {
        (Relation::Older, text)
    }
}
""",
    }
    _assert_pair(texts, _QUERY.replace("ReleaseCon", "Term"), (_READ, _WRITE))
    _assert_pair(texts, _QUERY.replace(" as a ReleaseCon", ""), (_READ, _WRITE))
    local = _catalog(texts).with_sources(texts, expected_commit=_HEAD)
    assert local and not local.shortlist(_QUERY, expected_commit=_HEAD)


def _numeric():
    from tests.unit.test_sdk_file_rust import _BODY

    return {
        _LIB: _TEXT[_LIB].replace(
            "digits: String", "first: u32, second: Option<u32>, third: Option<u32>"
        ),
        _READ: _TEXT[_READ].replace(
            """let (sign, rest) = relation(raw);
    let (digits, rest) = rest.split_once('|').unwrap_or((rest, ""));
    Ok((Term { sign, digits: digits.to_owned() }, rest))""",
            """let (mut sign, rest) = relation(raw);
    let implicit = raw.len() == rest.len();
    let mut key = Key::Start;
    let (first, rest) = read_number(rest, key)?;
    let (second, rest) = if let Some(rest) = rest.strip_prefix('.') {
        if let Some((_, rest)) = any(rest) {
            if implicit { sign = Relation::Exactly; }
            (None, rest)
        } else {
            let (second, rest) = read_number(rest, key)?;
            (Some(second), rest)
        }
    } else { (None, rest) };
    let (third, rest) = if let Some(rest) = rest.strip_prefix('.') {
        let (third, rest) = read_number(rest, key)?;
        (Some(third), rest)
    } else { (None, rest) };
    Ok((Term { sign, first, second, third }, rest))
}
fn any(data: &str) -> Option<(char, &str)> {
    if let Some(t) = data.strip_prefix('*') { Some(('*', t)) } else { None }""",
        )
        + "\nfn read_number"
        + _BODY.split("fn read_number")[1],
        _WRITE: _TEXT[_WRITE]
        .replace(
            """for part in &self.terms {""",
            """for (i, part) in self.terms.iter().enumerate() {
            if i > 0 { sink.write_str("|")?; }""",
        )
        .replace(
            'write!(sink, "{}", self.digits)',
            """write!(sink, "{}", self.first)?;
        if let Some(two) = &self.second {
            write!(sink, ".{}", two)?;
            if let Some(three) = &self.third {
                write!(sink, ".{}", three)?;
            }
        }
        Ok(())""",
        ),
    }


def test_decimal_components_keep_the_default_while_wildcards_can_override_it():
    _assert_pair(_numeric(), _QUERY, (_READ, _WRITE))


@pytest.mark.parametrize(
    ("path", "old", "new"),
    [
        (_READ, "strip_prefix('*')", "strip_prefix('5')"),
        (
            _READ,
            "if d < b'0' || d > b'9' {\n            break;",
            "if !d.is_ascii_digit() { return Err(Fault::Empty);",
        ),
        (
            _READ,
            "} else {\n            let (second, rest) = read_number",
            "} else if implicit { return Err(Fault::Empty); } else {\n"
            "            let (second, rest) = read_number",
        ),
        (_READ, "read_number(rest, key)", "read_number(raw, key)"),
        (_READ, "Ok((Term", "let (build, rest) = read_number(rest, key)?; Ok((Term"),
        (
            _READ,
            "let (second, rest) = if",
            "let (build, rest) = read_number(rest, key)?; let (second, rest) = if",
        ),
        (
            _READ,
            "let (second, rest) = read_number",
            "sign = Relation::Newer; let (second, rest) = read_number",
        ),
        (_WRITE, "i > 0", "i >= 0"),
        (_WRITE, "self.first", "self.third"),
        (_WRITE, '".{}", two', '"-{}", two'),
        (_WRITE, "self.third", "self.second"),
        (_WRITE, "three)?;", 'three)?; sink.write_str("x")?;'),
    ],
)
def test_the_displayed_digits_must_follow_the_same_numeric_parse(path, old, new):
    texts = _numeric()
    assert old in texts[path]
    texts[path] = texts[path].replace(old, new)
    local = _catalog(texts).with_sources(texts, expected_commit=_HEAD)
    assert local and not local.shortlist(_QUERY, expected_commit=_HEAD)


def test_a_prior_wildcard_can_only_set_the_flag_for_non_numeric_input():
    texts = _numeric()
    texts[_READ] = (
        texts[_READ]
        .replace("let (second, rest) = if", "let mut seen = false; let (second, rest) = if")
        .replace("if implicit", "seen = true; if implicit")
        .replace(
            """        let (third, rest) = read_number(rest, key)?;
        (Some(third), rest)""",
            """        if let Some((_, rest)) = any(rest) {
            (None, rest)
        } else if seen {
            return Err(Fault::Empty);
        } else {
            let (third, rest) = read_number(rest, key)?;
            (Some(third), rest)
        }""",
        )
    )
    _assert_pair(texts, _QUERY, (_READ, _WRITE))
    for new in ("let mut seen = true;", "let mut seen = false; let seen = true;"):
        changed = {**texts, _READ: texts[_READ].replace("let mut seen = false;", new)}
        local = _catalog(changed).with_sources(changed, expected_commit=_HEAD)
        assert local and not local.shortlist(_QUERY, expected_commit=_HEAD)


@pytest.mark.parametrize("call", ["read_number(rest, key)?", "read_build(rest)?"])
def test_a_mandatory_fourth_read_cannot_accept_the_reported_triple(call):
    texts = _numeric()
    texts[_LIB] = texts[_LIB].replace("third: Option<u32>", "third: Option<u32>, build: u32")
    texts[_READ] = (
        texts[_READ].replace(
            "Ok((Term { sign, first, second, third }, rest))",
            f"let (build, rest) = {call};\n    Ok((Term {{ sign, first, second, third, build }}, rest))",
        )
        + """
fn read_build(rest: &str) -> Result<(u32, &str), Fault> {
    let rest = rest.strip_prefix('+').ok_or(Fault::Empty)?;
    read_number(rest, Key::Build)
}
"""
    )
    local = _catalog(texts).with_sources(texts, expected_commit=_HEAD)
    assert local and not local.shortlist(_QUERY, expected_commit=_HEAD)


def test_an_optional_component_needs_a_delimiter_absent_from_the_remainder():
    texts = _numeric()
    optional = """let (build, rest) = if let Some(rest) = rest.strip_prefix('+') {
        let (build, rest) = read_number(rest, key)?;
        (Some(build), rest)
    } else { (None, rest) };
    """
    texts[_READ] = texts[_READ].replace("Ok((Term", optional + "Ok((Term")
    _assert_pair(texts, _QUERY, (_READ, _WRITE))
