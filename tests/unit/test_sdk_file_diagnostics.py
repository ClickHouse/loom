"""Only a checked count and its own error formatter can explain a parse boundary."""

from __future__ import annotations

import sys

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
    catalog = _catalog(_TEXT)
    eager = catalog.with_sources(_TEXT, expected_commit=_HEAD)
    reads = []

    def load(commit, paths):
        reads.append((commit, paths))
        return _TEXT

    lazy = catalog.defer_sources(load, expected_commit=_HEAD)
    assert eager and lazy
    assert not catalog.shortlist(query, expected_commit=_HEAD)
    assert not lazy.shortlist(query, expected_commit="b" * 40)
    assert not reads
    assert catalog.source_paths_for(query, expected_commit=_HEAD) == tuple(_TEXT)
    pair = (_WRITE, _READ) if reverse else (_READ, _WRITE)
    for local in (eager, lazy, lazy):
        assert local.shortlist(query, expected_commit=_HEAD) == pair
    assert reads == [(_HEAD, tuple(_TEXT))]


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
