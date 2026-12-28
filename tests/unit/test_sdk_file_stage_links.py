"""Trace both Rust operations past the public methods that forward them."""

from __future__ import annotations

import sys

import pytest
from loom.file_catalog import FileCatalog, from_files

from server.code.domain.extract.lang_rust import parse_rust

_HEAD = "a" * 40
_LIB = "src/lib.rs"
_PUT = "src/put.rs"
_GET = "src/get.rs"
_TRACE = "Trace how the writer stores the checksum and how the reader checks the offset."
_TEXT = {
    _LIB: """mod put;
mod get;
mod render;
pub struct Chunk { checksum: u32, offset: u32 }
impl Chunk {
    pub fn write(&self, n: u32) -> bool {
        put::store(self, n)
    }
    pub fn read(&self, n: u32) -> bool {
        get::load(self, n)
    }
}
""",
    _PUT: """use crate::Chunk;
pub(crate) fn store(c: &Chunk, n: u32) -> bool {
    c.checksum == n && c.offset > 0
}
""",
    _GET: """use crate::Chunk;
pub(crate) fn load(c: &Chunk, n: u32) -> bool {
    verify(c, n)
}
fn verify(c: &Chunk, n: u32) -> bool {
    valid(c, n)
}
fn valid(c: &Chunk, n: u32) -> bool {
    c.offset == n && c.checksum > 0
}
""",
    "src/render.rs": """use crate::Chunk;
pub(crate) fn render(c: &Chunk) -> (u32, u32) {
    (c.checksum, c.offset)
}
""",
}


def _catalog(texts: dict[str, str], *, stale: str = "", compiler: str = "") -> FileCatalog:
    files = []
    for path, source in texts.items():
        rows = [
            {
                "name": d.name,
                "kind": d.kind,
                "tier": "scip" if d.name == compiler else "treesitter",
                "qualified_name": d.qualified_name,
                "start_line": d.start_line,
                "end_line": d.end_line + int(d.name == stale),
            }
            for d in parse_rust(path, source.encode()).symbols
            if d.kind in {"struct", "enum", "function", "trait", "type"}
        ]
        files.append(
            dict(
                path=path,
                size_bytes=len(source.encode()),
                loc=source.count("\n") + 1,
                indexed_commit=_HEAD,
                declarations=rows,
            )
        )
    catalog = from_files(
        "org",
        "code-app",
        dict(
            files=files, total=len(files), truncated=False, as_of=dict(status="fresh", commit=_HEAD)
        ),
        extension=".rs",
    )
    assert catalog is not None
    return catalog


@pytest.mark.parametrize(
    ("query", "pair"),
    [
        (_TRACE, (_PUT, _GET)),
        ("Why does a read succeed on both inputs? " + _TRACE, (_PUT, _GET)),
        (
            "How does the reader check the offset and how does the writer set the checksum?",
            (_GET, _PUT),
        ),
    ],
)
def test_resolve_both_stages_only_once_per_checkout(query, pair):
    catalog = _catalog(_TEXT)
    assert not catalog.shortlist(query, expected_commit=_HEAD)
    reads = []

    def load(commit: str, paths: tuple[str, ...]):
        reads.append((commit, paths))
        return _TEXT

    lazy = catalog.defer_sources(load, expected_commit=_HEAD)
    eager = catalog.with_sources(_TEXT, expected_commit=_HEAD)
    assert lazy and eager
    assert catalog.source_paths_for(query, expected_commit=_HEAD) == tuple(_TEXT)
    assert not lazy.shortlist(query, expected_commit="d" * 40)
    assert not reads
    for local in (lazy, eager, lazy):
        assert local.shortlist(query, expected_commit=_HEAD) == pair
    assert reads == [(_HEAD, tuple(_TEXT))]


_CODEC = {
    _LIB: """mod unpack;
mod pack;
use core::str::FromStr;
pub struct Token { mask: u32, revision: u32 }
impl Token {
    pub fn decode(text: &str) -> Result<Self, ()> {
        Token::from_str(text)
    }
    pub fn encode(&self) -> u32 {
        pack::bits(self)
    }
}
""",
    "src/unpack.rs": """use core::str::FromStr;
use crate::Token;
impl FromStr for Token {
    type Err = ();
    fn from_str(text: &str) -> Result<Self, Self::Err> {
        let mask = text.len() as u32;
        Ok(Token { mask, revision: 1 })
    }
}
""",
    "src/pack.rs": """use crate::Token;
pub(crate) fn bits(t: &Token) -> u32 {
    t.mask | t.revision
}
""",
}
_CONVERSION = "Follow how the decoder gets a mask and how the encoder uses the revision."


def test_the_associated_function_can_come_from_an_imported_trait():
    local = _catalog(_CODEC).with_sources(_CODEC, expected_commit=_HEAD)
    assert local
    assert local.shortlist(_CONVERSION, expected_commit=_HEAD) == ("src/unpack.rs", "src/pack.rs")


@pytest.mark.parametrize(
    ("query", "reverse"),
    [
        ("How does the decoder get the mask and the encoder use the revision?", False),
        ("How does the encoder use the revision? How is the mask set by the decoder?", True),
        (
            "Explain how the mask is stored by the decoder, then how the encoder uses the revision.",
            False,
        ),
        (
            "Trace the revision from its storage in the encoder through the decoder's check of the mask.",
            True,
        ),
        (
            "Follow the mask from its representation in the decoder to the encoder’s decision about using the revision field.",
            False,
        ),
        ("Trace from the encoder's use of the revision to how the decoder reads the mask.", True),
        (
            "Trace the mask from how the decoder sets it to the encoder's choice to use the revision.",
            False,
        ),
        (
            "What makes both 17 and 21 decode? Follow the mask from its storage in the decoder to the encoder's use of the revision.",
            False,
        ),
        (
            "Why do 4.6 and 4.8 encode the format 4.x? Trace how the encoder reads the revision and the decoder gets a mask.",
            True,
        ),
    ],
)
def test_stage_roles_and_details_survive_changes_of_voice_and_order(query, reverse):
    catalog = _catalog(_CODEC)
    local = catalog.with_sources(_CODEC, expected_commit=_HEAD)
    assert local
    reads = []

    def load(commit, paths):
        reads.append((commit, paths))
        return _CODEC

    lazy = catalog.defer_sources(load, expected_commit=_HEAD)
    assert lazy
    pair = ("src/unpack.rs", "src/pack.rs")
    expected = pair[::-1] if reverse else pair
    assert not catalog.shortlist(query, expected_commit=_HEAD)
    assert catalog.source_paths_for(query, expected_commit=_HEAD) == tuple(_CODEC)
    assert local.shortlist(query, expected_commit=_HEAD) == expected
    assert lazy.shortlist(query, expected_commit=_HEAD) == expected
    assert reads == [(_HEAD, tuple(_CODEC))]


_ROUTE = "Trace the checksum from its storage in the writer to the reader's check of the offset."


@pytest.mark.parametrize(
    "query",
    [
        _ROUTE.replace("reader", "writer"),
        _ROUTE.replace("checksum", "offset"),
        _ROUTE.replace("its storage", "the storage of the header"),
        _ROUTE.replace("storage", "corruption"),
        _ROUTE.replace("check of", "encryption of"),
        _ROUTE.replace("reader's", "reader's and printer's"),
        _ROUTE.replace("writer", "writer and the renderer"),
        _ROUTE.replace("the offset", "a newOffset"),
        _ROUTE.replace("in the writer", "outside the writer"),
        _ROUTE.replace("reader's", "reader's decision against"),
        _ROUTE.replace("to the", "not to the"),
        _ROUTE.replace("the reader", "the test reader"),
        _ROUTE + " Explain the other operation.",
        "What makes both 17 and 21 render? " + _ROUTE,
        "Why do 17 and 21 read the cache? " + _ROUTE,
        "How does the cache work? " + _ROUTE,
        "What makes both writes read incorrectly? " + _ROUTE,
        "Why do 7.3 and 7.4 read the format 8.x? " + _ROUTE,
        "Why do 7.3 and 7.4 read the printer 7.x? " + _ROUTE,
        "Why do 7.3 and 7.4 read the settings 7.x? " + _ROUTE,
        "What makes both 5 and 5 write? " + _ROUTE,
        "Trace the checksum from how the writer stores it to how the reader checks it.",
        "How does the writer store the checksum, then corrupt the offset in the reader?",
        "The reader checks the offset and the writer stores the checksum.",
    ],
)
def test_each_requested_operation_and_operand_must_bind(query):
    from loom.file_stage_links import _request

    assert _request(query) is None


def test_stage_detail_still_requires_evidence_on_both_sides():
    local = _catalog(_TEXT).with_sources(_TEXT, expected_commit=_HEAD)
    assert local and local.shortlist(_ROUTE, expected_commit=_HEAD) == (_PUT, _GET)
    for path in (_PUT, _GET):
        texts = {**_TEXT, path: _TEXT[path].replace("c.offset", "n")}
        local = _catalog(texts).with_sources(texts, expected_commit=_HEAD)
        assert local and not local.shortlist(_ROUTE, expected_commit=_HEAD)


@pytest.mark.parametrize("redirect", [False, True])
def test_multiple_types_must_agree_on_both_destination_files(redirect):
    sources = dict(_TEXT)
    module = "other" if redirect else "get"
    sources[_LIB] += (
        ("mod other;\n" if redirect else "")
        + f"""
pub struct Page {{ checksum: u32, offset: u32 }}
impl Page {{
    pub fn write(&self) -> bool {{
        put::save(self)
    }}
    pub fn read(&self) -> bool {{
        {module}::open(self)
    }}
}}
"""
    )
    sources[_PUT] += """use crate::Page;
pub(crate) fn save(p: &Page) -> bool { p.offset > p.checksum }
"""
    path = f"src/{module}.rs"
    sources[path] = (
        sources.get(path, "")
        + """use crate::Page;
pub(crate) fn open(p: &Page) -> bool { p.checksum != p.offset }
"""
    )
    local = _catalog(sources).with_sources(sources, expected_commit=_HEAD)
    assert local
    assert local.shortlist(_TRACE, expected_commit=_HEAD) == (() if redirect else (_PUT, _GET))


def test_a_local_name_binds_after_its_initializer():
    sources = {
        **_TEXT,
        _GET: _TEXT[_GET].replace("verify(c, n)", "let verify = verify(c, n); verify"),
    }
    local = _catalog(sources).with_sources(sources, expected_commit=_HEAD)
    assert local and local.shortlist(_TRACE, expected_commit=_HEAD) == (_PUT, _GET)


def test_operations_on_another_type_outside_the_root_can_own_the_trace():
    texts = {
        **_TEXT,
        _LIB: _TEXT[_LIB] + "pub mod other; mod send; mod receive;\n",
        "src/other.rs": """use crate::{send, receive};
pub struct Page { pub checksum: u32, pub offset: u32 }
impl Page {
    pub fn read(&self, n: u32) -> bool { receive::fetch(self, n) }
    pub fn write(&self, n: u32) -> bool { send::post(self, n) }
}
""",
        "src/send.rs": """use crate::other::Page;
pub(crate) fn post(c: &Page, n: u32) -> bool { c.offset > n || c.checksum == n }
""",
        "src/receive.rs": """use crate::other::Page;
pub(crate) fn fetch(c: &Page, n: u32) -> bool { c.offset < n || c.checksum == n }
""",
    }
    catalog = _catalog(texts)
    local = catalog.with_sources(texts, expected_commit=_HEAD)
    assert local and not local.shortlist(_TRACE, expected_commit=_HEAD)
    assert not catalog.source_paths_for(_TRACE, expected_commit=_HEAD)


@pytest.mark.parametrize(
    "query",
    [
        _TRACE.replace("writer", "manager"),
        _TRACE.replace("reader", "writer"),
        _TRACE.replace("stores", "never stores"),
        _TRACE.replace("stores", "ignores"),
        _TRACE.replace("stores", "encrypts"),
        _TRACE.replace("checks the offset", "corrupts the offset"),
        "Why do read operations fail? " + _TRACE,
        "Why read secrets? " + _TRACE,
        "Why does a read call render? " + _TRACE,
        "Why does a read clear the cache? " + _TRACE,
        "Why does a read time out? " + _TRACE,
        "Why does a read clear the cache on both inputs? " + _TRACE,
        _TRACE.replace("reader", "test reader"),
        _TRACE.replace("offset", "checksum"),
        _TRACE.replace("checksum", "index"),
        _TRACE.replace("checks", "checks using otherState"),
        _TRACE.replace("offset.", "offset and validates a receipt."),
        "Where does the password get saved? " + _TRACE,
        _TRACE + " Which file defines the record?",
    ],
)
def test_other_questions_do_not_turn_into_a_stage_pair(query):
    local = _catalog(_TEXT).with_sources(_TEXT, expected_commit=_HEAD)
    assert local and not local.shortlist(query, expected_commit=_HEAD)


@pytest.mark.parametrize(
    "path,old,new",
    [
        (_LIB, "mod put;", "mod put { }"),
        (_LIB, "mod put;", '#[path = "elsewhere.rs"]\nmod put;'),
        (_LIB, "mod get;", '#[cfg(feature = "one")]\nmod get;'),
        (_LIB, "pub fn read", "fn read"),
        (_LIB, "pub struct", "#[cfg(unix)]\npub struct"),
        (_LIB, "mod get;", "mod get;\nmod get;"),
        (_LIB, "get::load(self, n)", "get::load(self, 2)"),
        (_LIB, "get::load(self, n)", "get::load(other, n)"),
        (_LIB, "get::load(self, n)", "get::load(self, n + 1)"),
        (_LIB, "get::load(self, n)", "let n = 1; get::load(self, n)"),
        (_LIB, "get::load(self, n)", "if true { get::load(self, n) } else { false }"),
        (_LIB, "get::load(self, n)", "other::load(self, n)"),
        (_GET, "use crate::Chunk;", "use other::Chunk;"),
        (_GET, "use crate::Chunk;", "use crate::*;"),
        (_GET, "use crate::Chunk;", "use crate::Chunk;\nuse other::verify;"),
        (_GET, "load(c: &Chunk", "load(c: &Backup"),
        (_GET, "verify(c, n)", "let verify = other; verify(c, n)"),
        (_GET, "verify(c, n)", "if false { verify(c, n) } else { true }"),
        (_GET, "verify(c, n)", "return false; verify(c, n)"),
        (_GET, "verify(c, n)", "let verify = |_, _| true; verify(c, n)"),
        (_GET, "verify(c, n)", "use another::verify; verify(c, n)"),
        (_GET, "verify(c, n)", "let huge = |x| verify(c, x); true"),
        (_GET, "valid(c, n)", "false // valid(c, n)"),
        (_GET, "c.offset == n", "n > 0 /* c.offset */"),
        (_GET, "c.offset == n", '"c.offset".len() > 0'),
        (_GET, "c.offset == n", "log!(c.offset)"),
        (_GET, "c.offset == n", "c.offset() == n"),
        (_GET, "c.offset == n", "c.tag == Flags::Offset"),
        (_GET, "c.offset == n", "{ struct Noise { offset: u32 } n > 0 }"),
        (_GET, "c.checksum > 0", "n > 0"),
        (_GET, "valid(c, n)", "verify(c, n)"),
        (_GET, "fn valid", '#[cfg(feature = "one")]\nfn valid'),
        (_GET, "fn valid", "fn valid() {}\nfn valid"),
        (_GET, "fn valid", "fn valid( {\nfn valid"),
        (_PUT, "c.checksum == n", "n != 0"),
    ],
)
def test_a_misbound_call_or_unreachable_clue_does_not_establish_a_pair(path, old, new):
    sources = {**_TEXT, path: _TEXT[path].replace(old, new)}
    local = _catalog(sources).with_sources(sources, expected_commit=_HEAD)
    assert local and not local.shortlist(_TRACE, expected_commit=_HEAD)


@pytest.mark.parametrize("item", ["const", "static"])
@pytest.mark.parametrize("before", [False, True])
@pytest.mark.parametrize("name", ["verify", "r#verify"])
def test_local_function_pointers_hide_the_module_function(item, before, name):
    pointer = f"{item} {name}: fn(&Chunk, u32) -> bool = |_, _| false;"
    body = f"{pointer} verify(c, n)" if before else f"let ok = verify(c, n); {pointer} ok"
    texts = {**_TEXT, _GET: _TEXT[_GET].replace("verify(c, n)", body)}
    local = _catalog(texts).with_sources(texts, expected_commit=_HEAD)
    assert local and not local.shortlist(_TRACE, expected_commit=_HEAD)


@pytest.mark.parametrize(
    "body",
    [
        "if (false) { verify(c, n) } else { true }",
        "if ((/* disabled */ true)) { true } else { verify(c, n) }",
        "if !true { verify(c, n) } else { true }",
        "while (false) { verify(c, n); } true",
        "match false { true => verify(c, n), false => true }",
        "if false && let Some(v) = Some(verify(c, n)) { v } else { true }",
        "false && verify(c, n)",
        "true || verify(c, n)",
        "(( /* off */ false )) && verify(c, n)",
        "!((false)) || verify(c, n)",
        "{ false } && verify(c, n)",
        "(const { false }) && verify(c, n)",
        "match n { _ if (false) => verify(c, n), _ => false }",
    ],
)
def test_a_branch_skipped_by_a_literal_supplies_no_evidence(body):
    texts = {**_TEXT, _GET: _TEXT[_GET].replace("verify(c, n)", body)}
    local = _catalog(texts).with_sources(texts, expected_commit=_HEAD)
    assert local and not local.shortlist(_TRACE, expected_commit=_HEAD)


@pytest.mark.parametrize(
    "body",
    [
        "if n > 0 { verify(c, n) } else { false }",
        "true && verify(c, n)",
        "false || verify(c, n)",
        "!false && verify(c, n)",
        "const BASE: u32 = 1; verify(c, n + BASE)",
        "static BASE: u32 = 1; verify(c, n + BASE)",
    ],
)
def test_reachable_helpers_can_supply_both_clues(body):
    texts = {**_TEXT, _GET: _TEXT[_GET].replace("verify(c, n)", body)}
    local = _catalog(texts).with_sources(texts, expected_commit=_HEAD)
    assert local and local.shortlist(_TRACE, expected_commit=_HEAD) == (_PUT, _GET)


@pytest.mark.parametrize("case", ["same", "foreign", "missing", "conditional"])
def test_a_shared_variant_needs_the_same_enum_and_import(case):
    texts = dict(_TEXT)
    variant = {"missing": "Unknown", "conditional": "#[cfg(unix)] Checksum"}.get(case, "Checksum")
    texts[_LIB] += f"pub enum Code {{ {variant} }}\n"
    for path in (_GET, _PUT):
        origin = "external" if path == _GET and case == "foreign" else "crate"
        texts[path] = f"use {origin}::Code;\n" + texts[path].replace(
            "c.checksum", "Code::Checksum as u32"
        )
    local = _catalog(texts).with_sources(texts, expected_commit=_HEAD)
    assert local
    assert local.shortlist(_TRACE, expected_commit=_HEAD) == (
        (_PUT, _GET) if case == "same" else ()
    )


def test_competing_module_layouts_do_not_resolve():
    sources = {**_TEXT, "src/get/mod.rs": "pub fn other() {}\n"}
    local = _catalog(sources).with_sources(sources, expected_commit=_HEAD)
    assert local and not local.shortlist(_TRACE, expected_commit=_HEAD)


@pytest.mark.parametrize(
    "path,old,new",
    [
        (_LIB, "use core::str::FromStr;", "use another::FromStr;"),
        (_LIB, "Token::from_str", "Sibling::from_str"),
        ("src/unpack.rs", "core::str::FromStr", "other::FromStr"),
        ("src/unpack.rs", "crate::Token", "other::Token"),
        ("src/unpack.rs", "impl FromStr", "#[cfg(unix)]\nimpl FromStr"),
    ],
)
def test_the_type_and_trait_must_resolve_in_both_files(path, old, new):
    sources = {**_CODEC, path: _CODEC[path].replace(old, new)}
    local = _catalog(sources).with_sources(sources, expected_commit=_HEAD)
    assert local and not local.shortlist(_CONVERSION, expected_commit=_HEAD)


def test_an_inherent_method_can_take_precedence_over_a_trait():
    texts = {
        **_CODEC,
        _LIB: _CODEC[_LIB]
        + """
impl Token {
    pub fn from_str(_: &str) -> Result<Self, ()> { Err(()) }
}
""",
    }
    local = _catalog(texts).with_sources(texts, expected_commit=_HEAD)
    assert local and not local.shortlist(_CONVERSION, expected_commit=_HEAD)


@pytest.mark.parametrize("alias", ["use crate::Token as Alias;", "type Alias = crate::Token;"])
@pytest.mark.parametrize("path", ["src/local.rs", "src/unpack.rs"])
def test_an_inherent_method_on_an_alias_may_override_the_trait(alias, path):
    texts = dict(_CODEC)
    if path not in texts:
        texts[_LIB] += "mod local;\n"
    texts[path] = (
        texts.get(path, "")
        + alias
        + """
impl Alias {
    pub fn from_str(s: &str) -> Result<Self, ()> { Err(()) }
}
"""
    )
    local = _catalog(texts).with_sources(texts, expected_commit=_HEAD)
    assert local and not local.shortlist(_CONVERSION, expected_commit=_HEAD)


@pytest.mark.parametrize(
    "query", [_TRACE, _TRACE.replace("writer", "Writer").replace("reader", "Reader")]
)
def test_declared_role_names_take_precedence_over_inferred_nouns(query):
    texts = {
        **_TEXT,
        _LIB: _TEXT[_LIB] + "pub mod network;\n",
        "src/network.rs": """pub struct Reader { offset: u32 }
impl Reader { pub fn check(&self, offset: u32) -> bool { self.offset == offset } }
pub struct Writer { checksum: u32 }
impl Writer { pub fn store(&mut self, checksum: u32) { self.checksum = checksum; } }
""",
    }
    catalog = _catalog(texts)
    local = catalog.with_sources(texts, expected_commit=_HEAD)
    assert local and not local.shortlist(query, expected_commit=_HEAD)
    assert not catalog.source_paths_for(query, expected_commit=_HEAD)


@pytest.mark.parametrize("field", ["stale", "compiler"])
@pytest.mark.parametrize("name", ["Chunk", "write", "load", "verify", "valid"])
def test_only_current_parser_spans_can_supply_a_route(field, name):
    local = _catalog(_TEXT, **{field: name}).with_sources(_TEXT, expected_commit=_HEAD)
    assert local and not local.shortlist(_TRACE, expected_commit=_HEAD)


def test_a_thin_install_or_unrelated_roles_do_not_open_the_checkout(monkeypatch):
    catalog = _catalog(_TEXT)
    lazy = catalog.defer_sources(lambda *_: pytest.fail("unexpected read"), expected_commit=_HEAD)
    assert lazy
    assert not lazy.shortlist(_TRACE.replace("reader", "printer"), expected_commit=_HEAD)
    assert not lazy.shortlist(_ROUTE.replace("writer", "printer"), expected_commit=_HEAD)
    assert not lazy.shortlist("Why do 6 and 8 render? " + _ROUTE, expected_commit=_HEAD)
    monkeypatch.setitem(sys.modules, "tree_sitter_rust", None)
    assert not catalog.source_paths_for(_TRACE, expected_commit=_HEAD)
    assert not lazy.shortlist(_TRACE, expected_commit=_HEAD)
    local = catalog.with_sources(_TEXT, expected_commit=_HEAD)
    assert local and not local.shortlist(_TRACE, expected_commit=_HEAD)


def test_the_parse_budget_applies_before_reading_or_constructing_a_parser(monkeypatch):
    texts = {**_TEXT, "src/other.rs": "// " + "z" * (128 * 1024)}
    catalog = _catalog(texts)
    monkeypatch.setattr("loom.file_stage_links._parser", lambda: pytest.fail("unexpected parser"))
    assert not catalog.source_paths_for(_TRACE, expected_commit=_HEAD)
    local = catalog.with_sources(texts, expected_commit=_HEAD)
    assert local and not local.shortlist(_TRACE, expected_commit=_HEAD)


@pytest.mark.parametrize(
    "prefix",
    [
        "Why does render read both fields?",
        "Why does the renderer read both checksum and offset?",
        "Why does a read succeed on both render and save?",
        "Why does the filter read both inputs?",
    ],
)
def test_a_third_named_subject_cannot_be_dropped_from_a_comparison(prefix):
    catalog = _catalog(_TEXT)
    q = prefix + " " + _ROUTE
    local = catalog.with_sources(_TEXT, expected_commit=_HEAD)
    assert local and not local.shortlist(q, expected_commit=_HEAD)
    assert not catalog.source_paths_for(q, expected_commit=_HEAD)


@pytest.mark.parametrize(
    "pattern,ok", [("7.x", True), ("8.x", False), ("7.4", False), ("7.*.*", False)]
)
@pytest.mark.parametrize("first", [True, False])
def test_both_word_orders_check_every_pattern_component(pattern, ok, first):
    sources = {**_TEXT, _LIB: _TEXT[_LIB].replace("fn read(", "fn matches(")}
    catalog = _catalog(sources)
    local = catalog.with_sources(sources, expected_commit=_HEAD)
    prefix = (
        f"Why does the pattern {pattern} match both 7.3 and 7.4?"
        if first
        else f"Why do both 7.3 and 7.4 match the pattern {pattern}?"
    )
    q = prefix + " " + _ROUTE.replace("reader", "matcher")
    assert local and local.shortlist(q, expected_commit=_HEAD) == ((_PUT, _GET) if ok else ())
    assert catalog.source_paths_for(q, expected_commit=_HEAD) == (tuple(sources) if ok else ())


_FILTER = {
    _LIB: """mod build;
mod apply;
pub enum Mode { Exact, Mask, Other }
pub struct Filter { mode: Mode, group: u32, lane: Option<u32> }
pub struct Record { group: u32, lane: u32 }
impl Filter {
    pub fn parse(text: &str) -> Self {
        build::create(text)
    }
    pub fn matches(&self, record: &Record) -> bool {
        apply::accept(self, record)
    }
}
""",
    "src/build.rs": """use crate::{Filter, Mode};
pub(crate) fn create(text: &str) -> Filter {
    let lane = text.parse().ok();
    Filter { mode: Mode::Mask, group: 3, lane }
}
""",
    "src/apply.rs": """use crate::{Filter, Mode, Record};
pub(crate) fn accept(f: &Filter, record: &Record) -> bool {
    match f.mode {
        Mode::Exact | Mode::Mask => same(f, record),
        Mode::Other => false,
    }
}
fn same(f: &Filter, record: &Record) -> bool {
    if f.group != record.group { return false; }
    if let Some(n) = f.lane {
        if n != record.lane { return false; }
    }
    true
}
""",
}
_OBSERVED = (
    "Both 3.1 and 3.8 satisfy my 3.* rule. How does the parser encode the mask, "
    "and what does the matcher use to decide whether to compare the lane field?"
)


@pytest.mark.parametrize(
    "query",
    [
        _OBSERVED,
        "3.2 and 3.6 match the 3.x pattern. How does the parser represent the mask "
        "and what does the matcher use to determine whether to check the lane?",
    ],
)
@pytest.mark.parametrize("condition", ["n != record.lane", "record.lane != n"])
@pytest.mark.parametrize("prior", ["f.group != record.group", "record.group != f.group"])
def test_the_reported_pattern_reaches_the_optional_comparison(query, condition, prior):
    sources = dict(_FILTER)
    sources["src/apply.rs"] = (
        sources["src/apply.rs"]
        .replace("n != record.lane", condition)
        .replace("f.group != record.group", prior)
    )
    catalog = _catalog(sources)
    reads = []
    assert catalog.source_paths_for(query, expected_commit=_HEAD) == tuple(sources)
    for view in (
        catalog.with_sources(sources, expected_commit=_HEAD),
        catalog.defer_sources(lambda *_: reads.append(1) or sources, expected_commit=_HEAD),
    ):
        assert view
        assert not view.shortlist(query, expected_commit="b" * 40)
        assert view.shortlist(query, expected_commit=_HEAD) == ("src/build.rs", "src/apply.rs")
    assert reads == [1]


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("3.1", "4.1"),
        ("3.8", "3.1"),
        ("3.*", "3.1"),
        ("3.*", "3.*.*"),
        ("3.*", "3.q"),
        ("satisfy", "violate"),
        ("my 3.* rule", "my 3.* settings"),
        ("my 3.* rule", "my 3.* rule after a retry"),
        ("matcher", "parser"),
        ("matcher", "reader"),
        ("encode", "delete"),
        ("compare", "ignore"),
        ("mask", "lane"),
        ("whether to", "whether not to"),
        ("lane field", "lane field or rank"),
    ],
)
def test_conflicting_stage_observations_do_not_request_the_checkout(old, new):
    catalog = _catalog(_FILTER)
    assert not catalog.source_paths_for(_OBSERVED.replace(old, new), expected_commit=_HEAD)


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("if n != record.lane { return false; }", "let _ = (n, record.lane);"),
        ("n != record.lane", "n != record.group"),
        ("n != record.lane", "f.group != record.lane"),
        ("f.group != record.group", "record.group != other.group"),
        ("f.group != record.group", "record.group != f.region"),
        ("return false; }\n    }", "let _ = false; }\n    }"),
        (
            "Mode::Exact | Mode::Mask => same(f, record)",
            "Mode::Mask => true, Mode::Exact => same(f, record)",
        ),
        ("Mode::Mask =>", "Mode::Mask if false =>"),
        ("same(f, record)", "same(record, f)"),
        ("Some(n) = f.lane", "Some(n) = other.lane"),
        ("if let Some", "let record = other; if let Some"),
    ],
)
def test_a_field_mention_or_another_variant_cannot_establish_a_decision(old, new):
    sources = dict(_FILTER)
    assert old in sources["src/apply.rs"]
    sources["src/apply.rs"] = sources["src/apply.rs"].replace(old, new)
    local = _catalog(sources).with_sources(sources, expected_commit=_HEAD)
    assert local and not local.shortlist(_OBSERVED, expected_commit=_HEAD)


def test_the_observed_variant_must_belong_to_one_shared_enum():
    sources = dict(_FILTER)
    sources[_LIB] += "pub enum Profile { Mask }\n"
    for path, before in (("src/build.rs", "let lane ="), ("src/apply.rs", "true\n}")):
        sources[path] = "use crate::Profile;\n" + sources[path].replace(
            before, "let _ = Profile::Mask;\n    " + before
        )
    local = _catalog(sources).with_sources(sources, expected_commit=_HEAD)
    assert local and not local.shortlist(_OBSERVED, expected_commit=_HEAD)


@pytest.mark.parametrize("name", ["parse", "accept", "same"])
def test_the_observed_comparison_requires_current_spans(name):
    local = _catalog(_FILTER, stale=name).with_sources(_FILTER, expected_commit=_HEAD)
    assert local and not local.shortlist(_OBSERVED, expected_commit=_HEAD)


def _observation(sources, accepted, query=_OBSERVED):
    catalog = _catalog(sources)
    expected = ("src/build.rs", "src/apply.rs") if accepted else ()
    for view in (
        catalog.with_sources(sources, expected_commit=_HEAD),
        catalog.defer_sources(lambda *_: sources, expected_commit=_HEAD),
    ):
        assert view and view.shortlist(query, expected_commit=_HEAD) == expected


@pytest.mark.parametrize(
    ("route", "accepted"),
    [
        ("inner(f, record)", True),
        ("inner(f, record) && (record.group > 0 || record.lane == 0)", True),
        ("match f.mode { Mode::Mask => true, _ => inner(f, record) }", False),
        ("inner(&Filter { mode: Mode::Other, group: 3, lane: None }, record)", False),
        ("inner(f, &Record { group: 3, lane: 2 })", False),
        ("let _ = inner(f, record); true", False),
    ],
)
def test_an_observed_switch_must_receive_the_entry_operands(route, accepted):
    sources = dict(_FILTER)
    sources["src/apply.rs"] = sources["src/apply.rs"].replace(
        "    match f.mode {",
        f"    {route}\n}}\nfn inner(f: &Filter, record: &Record) -> bool {{\n    match f.mode {{",
    )
    _observation(sources, accepted)


@pytest.mark.parametrize(
    ("setup", "stored", "accepted"),
    [
        ("let _ = Mode::Mask;", "Mode::Other", False),
        ("let unused = Mode::Mask;", "Mode::Other", False),
        ("let _ = Filter { mode: Mode::Mask, group: 3, lane: None };", "Mode::Other", False),
        ("let selected = Mode::Mask;", "selected", True),
        ("let selected = Mode::Mask; let selected = Mode::Other;", "selected", False),
        ("let mut selected = Mode::Mask; selected = Mode::Other;", "selected", False),
    ],
)
def test_the_reported_variant_must_reach_the_returned_field(setup, stored, accepted):
    sources = dict(_FILTER)
    sources["src/build.rs"] = (
        sources["src/build.rs"]
        .replace("mode: Mode::Mask", "mode: " + stored)
        .replace("let lane =", setup + "\n    let lane =")
    )
    _observation(sources, accepted)


def test_the_switch_must_read_the_same_field_even_when_two_have_the_same_enum():
    sources = dict(_FILTER)
    sources[_LIB] = sources[_LIB].replace("mode: Mode,", "backup: Mode, mode: Mode,")
    sources["src/build.rs"] = sources["src/build.rs"].replace(
        "mode: Mode::Mask,", "backup: Mode::Mask, mode: Mode::Other,"
    )
    _observation(sources, False)


_PARTIAL = """use crate::{Filter, Mode};
pub(crate) fn create(text: &str) -> Result<Filter, ()> {
    let text = text.trim();
    let (filter, rest) = build(text)?;
    if !rest.is_empty() {
        return Err(());
    }
    Ok(filter)
}
fn build(text: &str) -> Result<(Filter, &str), ()> {
    let (mut mode, rest) = start(text);
    let lane = if rest.is_empty() {
        if text.ends_with('*') {
            mode = Mode::Mask;
        }
        None
    } else {
        rest.parse().ok()
    };
    let filter = Filter { mode, group: 3, lane };
    Ok((filter, rest))
}
fn start(s: &str) -> (Mode, &str) {
    (Mode::Exact, s.strip_suffix(".*").map_or(s, |_| ""))
}
"""


@pytest.mark.parametrize(
    ("old", "new", "accepted"),
    [
        ("mode = Mode::Mask;", "mode = Mode::Mask;", True),
        ("let text = text.trim();", "", True),
        ("let text = text.trim();", "let text = text.trim_start_matches(' ');", True),
        ("let text = text.trim();", 'let text = "";', False),
        ("let text = text.trim();", 'let text = text.trim(); let text = "";', False),
        ("let text = text.trim();", "let text = text.trim_end_matches('*');", False),
        ("let (mut mode", 'let text = ""; let (mut mode', False),
        ("        None\n", "        return Err(());\n", False),
        ("        None\n", "        return Err(())\n", False),
        ("        None\n", "        panic!()\n", False),
        ("        None\n", "        { return Err(()); }\n", False),
        ("start(", "mode(", True),
        ("let filter = Filter", "// Keep mode\n    let filter = Filter", True),
        (
            "let filter = Filter",
            "if text.starts_with('3') { mode = Mode::Mask; }\n    let filter = Filter",
            True,
        ),
        ("Filter { mode, group:", "Filter { mode: mode, group:", True),
        (
            "Filter { mode, group: 3, lane }",
            "Filter { group: { mode = Mode::Other; 3 }, mode, lane }",
            False,
        ),
        ("mode = Mode::Mask;", "let _ = Mode::Mask;", False),
        ("mode = Mode::Mask;", "let mode = Mode::Mask;", False),
        ("mode = Mode::Mask;", "mode = Mode::Mask; return Err(());", False),
        (
            "let filter = Filter",
            "let _ = std::mem::replace(&mut mode, Mode::Other); let filter = Filter",
            False,
        ),
        (
            "let (filter, rest) = build(text)?;",
            'let alternate = ""; let (filter, rest) = build(alternate)?;',
            False,
        ),
        ("mode, group:", "mode: Mode::Other, group:", False),
        ("Ok(filter)", "Ok(Filter { mode: Mode::Other, group: 3, lane: None })", False),
    ],
)
def test_a_partial_parse_can_forward_the_constructed_value(old, new, accepted):
    assert old in _PARTIAL
    sources = dict(_FILTER)
    sources[_LIB] = sources[_LIB].replace("-> Self", "-> Result<Self, ()>")
    sources["src/build.rs"] = _PARTIAL.replace(old, new)
    _observation(sources, accepted)


@pytest.mark.parametrize(
    "intervening",
    [
        "(mode, _) = (Mode::Other, ());",
        "(mode) = Mode::Other;",
        "r#mode = Mode::Other;",
        "let backup = &mut (mode); *backup = Mode::Other;",
        "(|| mode = Mode::Other)();",
        "(|| { if rest.is_empty() { mode = Mode::Other; } })();",
        "let _ = stringify!(mode);",
        "let _ = &mode;",
    ],
)
def test_the_guarded_local_must_flow_directly_to_the_final_field(intervening):
    sources = dict(_FILTER)
    sources[_LIB] = sources[_LIB].replace("-> Self", "-> Result<Self, ()>")
    sources["src/build.rs"] = _PARTIAL.replace(
        "let filter = Filter", intervening + "\n    let filter = Filter"
    )
    _observation(sources, False)


@pytest.mark.parametrize("case", ["same", "split", "unknown", "redirect"])
def test_one_complete_owner_can_share_a_route_but_not_borrow_another_owners_proof(case):
    sources = dict(_FILTER)
    module = "other" if case == "redirect" else "apply"
    sources[_LIB] += """
pub struct Criteria { mode: Mode, group: u32, lane: Option<u32> }
impl Criteria {
    pub fn parse(text: &str) -> Self { build::prepare(text) }
    pub fn matches(&self, record: &Record) -> bool { apply::test_for(self, record) }
}
""".replace("apply::", module + "::")
    sources["src/build.rs"] += """use crate::Criteria;
pub(crate) fn prepare(text: &str) -> Criteria {
    let _ = Mode::Mask;
    Criteria { mode: Mode::Other, group: 1, lane: text.parse().ok() }
}
"""
    if case == "redirect":
        sources[_LIB] += "mod other;\n"
        sources["src/other.rs"] = "use crate::{Mode, Record};\n"
    _, _, body = _FILTER["src/apply.rs"].partition("\n")
    sibling = (
        body.replace("Filter", "Criteria")
        .replace("accept", "test_for")
        .replace("same(", "compare(")
    )
    if case == "split":
        sources["src/apply.rs"] = sources["src/apply.rs"].replace("n !=", "n ==")
    else:
        sibling = sibling.replace("n !=", "n ==")
    if case == "unknown":
        sibling = "#[cfg(unix)]\n" + sibling
    sources[f"src/{module}.rs"] += "use crate::Criteria;\n" + sibling
    _observation(sources, case == "same")


@pytest.mark.parametrize("wrapper", [False, True])
def test_the_switch_must_read_the_parsed_type_even_for_an_associated_function(wrapper):
    sources = dict(_FILTER)
    sources[_LIB] = (
        sources[_LIB]
        .replace("group: u32, lane: Option<u32>", "group: u32, lane: u32")
        .replace(
            "struct Record { group: u32, lane: u32",
            "struct Record { mode: Mode, group: u32, lane: Option<u32>",
        )
        .replace("matches(&self, record: &Record)", "matches(record: &Record, filter: &Filter)")
        .replace("accept(self, record)", "accept(record, filter)")
    )
    sources["src/build.rs"] = sources["src/build.rs"].replace(
        "text.parse().ok()", "text.parse().unwrap_or(0)"
    )
    matcher = sources["src/apply.rs"]
    if wrapper:
        matcher = matcher.replace(
            "    match f.mode {",
            "    inner(f, record)\n}\nfn inner(f: &Filter, record: &Record) -> bool {\n    match f.mode {",
        )
    sources["src/apply.rs"] = matcher.replace(
        "(f: &Filter, record: &Record)", "(f: &Record, record: &Filter)"
    )
    _observation(sources, False)


def test_an_associated_function_can_switch_on_the_first_parsed_argument():
    sources = dict(_FILTER)
    sources[_LIB] = (
        sources[_LIB]
        .replace("matches(&self, record: &Record)", "matches(value: &Filter, record: &Record)")
        .replace("accept(self, record)", "accept(value, record)")
    )
    _observation(sources, True)


_EXPLAIN = (
    "3.5 and 3.7 match 3.*. Explain why by tracing the mask from its storage in the parser "
    "to the matcher's decision about comparing lane values."
)


@pytest.mark.parametrize(
    "query",
    [
        _EXPLAIN,
        "Both 3.2 and 3.6 satisfy 3.x. Follow the mask from its representation in the parser "
        "through the matcher’s choice to check the lane field.",
        _OBSERVED.replace("my 3.* rule", "3.*"),
    ],
)
def test_a_trace_can_explain_an_observed_optional_comparison(query):
    _observation(_FILTER, True, query)


def test_the_version_component_must_be_the_optional_field():
    sources = {path: text.replace("lane", "minor") for path, text in _FILTER.items()}
    query = (
        "Both 3.1 and 3.9 satisfy the 3.* pattern. Explain why by following the mask "
        "from its representation in the parser to the matcher's decision about comparing minor versions."
    )
    _observation(sources, True, query)
    _observation(sources, False, query.replace("minor", "major"))


@pytest.mark.parametrize(
    "old,new",
    [
        ("3.5", "4.5"),
        ("3.7", "3.5"),
        ("3.*", "3.q"),
        ("3.*", "3.7"),
        ("match", "never match"),
        ("mask", "exact"),
        ("storage", "use"),
        ("parser", "reader"),
        ("matcher's", "parser's"),
        ("comparing", "ignoring"),
        ("comparing", "not comparing"),
        ("lane values", "group values"),
        ("lane values", "lane values after a retry"),
    ],
)
def test_the_explanation_must_bind_every_operand_and_role(old, new):
    assert old in _EXPLAIN
    _observation(_FILTER, False, _EXPLAIN.replace(old, new, 1))


@pytest.mark.parametrize(
    "module,old,new",
    [
        ("src/build.rs", "mode: Mode::Mask", "mode: { let _ = Mode::Mask; Mode::Other }"),
        ("src/apply.rs", "n != record.lane", "n == record.lane"),
    ],
)
def test_tracing_the_comparison_requires_the_variant_and_a_conditional_check(module, old, new):
    assert old in _FILTER[module]
    _observation(_FILTER | {module: _FILTER[module].replace(old, new)}, False, _EXPLAIN)
