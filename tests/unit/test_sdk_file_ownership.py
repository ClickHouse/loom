"""An allocated copy needs a destructor for the same field on the same receiver."""

from __future__ import annotations

import sys

import pytest

from tests.unit.test_sdk_file_stage_links import _HEAD, _catalog

_POOL = "src/pool.rs"
_ROOT = """mod pool;
use crate::pool::Chunk;
#[derive(Clone)]
pub struct QueueTitle { storage: Chunk }
impl QueueTitle {
    pub fn as_str(&self) -> &str { self.storage.as_str() }
}
"""
_STORAGE = """use std::alloc::{alloc, dealloc, handle_alloc_error, Layout};
use std::ptr;
pub struct Chunk { bytes: *mut u8, used: usize }
impl Chunk {
    pub fn as_str(&self) -> &str {
        unsafe { std::str::from_utf8_unchecked(std::slice::from_raw_parts(self.bytes, self.used)) }
    }
}
impl Clone for Chunk {
    fn clone(&self) -> Self {
        let old = self.bytes;
        let width = self.used;
        let layout = Layout::from_size_align(width, 1).unwrap();
        let fresh = unsafe { alloc(layout) };
        if fresh.is_null() { handle_alloc_error(layout); }
        unsafe { ptr::copy_nonoverlapping(old, fresh, width); }
        Self { bytes: fresh, used: self.used }
    }
}
impl Drop for Chunk {
    fn drop(&mut self) {
        let old = self.bytes;
        let width = self.used;
        let layout = Layout::from_size_align(width, 1).unwrap();
        unsafe { dealloc(old, layout); }
    }
}
"""
_TEXTS = {"src/lib.rs": _ROOT, "queue.rs": "fn main() {}\n", _POOL: _STORAGE}
_REQUEST = "Where does cloning a queue label allocate fresh storage and copy its contents?"


def _check(texts, query=_REQUEST, *, stale="", compiler=""):
    catalog = _catalog(texts, stale=stale, compiler=compiler)
    assert not catalog.shortlist(query, expected_commit=_HEAD)
    eager = catalog.with_sources(texts, expected_commit=_HEAD)
    lazy = catalog.defer_sources(lambda *_: texts, expected_commit=_HEAD)
    assert eager and lazy
    assert not lazy.shortlist(query, expected_commit="b" * 40)
    result = eager.shortlist(query, expected_commit=_HEAD)
    assert lazy.shortlist(query, expected_commit=_HEAD) == result
    return result


@pytest.mark.parametrize(
    "query",
    [
        _REQUEST,
        "Which method allocates new memory and copies the data when cloning a queue label?",
        "Where does cloning a queue title allocate a new buffer and copy the data?",
        "Where does cloning a Chunk allocate memory and copy bytes so dropping one copy keeps the other valid?",
    ],
)
def test_owned_storage_belongs_to_the_inner_type(query):
    assert _check(_TEXTS, query) == (_POOL,)


def test_direct_declaration_and_module_queries_still_work():
    catalog = _catalog(_TEXTS)
    assert catalog.shortlist("Where is QueueTitle defined?", expected_commit=_HEAD) == (
        "src/lib.rs",
    )
    assert catalog.shortlist("Where is Chunk::clone implemented?", expected_commit=_HEAD) == (
        _POOL,
    )
    assert catalog.shortlist("Where is crate::queue::main defined?", expected_commit=_HEAD) == (
        "queue.rs",
    )


@pytest.mark.parametrize(
    "old,new",
    [
        ("impl Clone", "impl Duplicate"),
        ("impl Drop for Chunk", "impl Drop for Other"),
        ("alloc(layout)", "reserve(layout)"),
        ("dealloc(old, layout)", "dealloc(old, spare)"),
        ("dealloc(old, layout)", "dealloc(other, layout)"),
        ("old, fresh, width", "fresh, old, width"),
        ("old, fresh, width", "old, spare, width"),
        ("old, fresh, width", "old, fresh, 0"),
        (
            "ptr::copy_nonoverlapping(old, fresh, width);",
            "/* ptr::copy_nonoverlapping(old, fresh, width); */",
        ),
        ("bytes: fresh", "bytes: self.bytes"),
        ("used: self.used", "used: 0"),
        ("let width = self.used;", "let width = 0 /* self.used */;"),
        ("pub struct Chunk", "#[cfg(any())]\npub struct Chunk"),
        ("bytes: fresh", "extra: fresh, bytes: old"),
        ("let fresh", "return shallow(); let fresh"),
        ("use std::alloc", "use custom::alloc"),
        ("use std::alloc", "use crate::alloc::alloc"),
        ("use std::ptr", "use custom::ptr"),
        ("use std::ptr", "mod std; use std::ptr"),
        ("bytes: *mut u8", '#[cfg(feature = "raw")] bytes: *mut u8'),
        ("impl Clone for Chunk", "#[cfg(test)]\nimpl Clone for Chunk"),
    ],
)
def test_the_copy_must_reach_the_returned_allocation_and_its_destructor(old, new):
    assert not _check(_TEXTS | {_POOL: _STORAGE.replace(old, new)})


@pytest.mark.parametrize(
    "old,new",
    [
        ("mod pool;", ""),
        ("#[derive(Clone)]", ""),
        ("storage: Chunk", "storage: Bag"),
        ("self.storage.as_str()", "self.backup.as_str()"),
        ("use crate::pool", "use crate::archive"),
    ],
)
def test_a_text_subject_must_use_the_owned_storage(old, new):
    assert not _check(_TEXTS | {"src/lib.rs": _ROOT.replace(old, new)})


@pytest.mark.parametrize(
    "old,new",
    [
        ("queue label", "billing label"),
        ("queue label", "queue counter"),
        ("fresh storage", "shared storage"),
        ("allocate", "deallocate"),
        ("copy its contents", "share its contents"),
        ("copy its contents", "skip copying its contents"),
        ("copy its contents", "copy its contents or its checksum"),
        ("cloning", "not cloning"),
        ("its contents?", "its contents? Where is the cache?"),
    ],
)
def test_unsupported_operands_and_conflicting_requests_do_not_open_source(old, new):
    query = _REQUEST.replace(old, new)
    assert not _check(_TEXTS, query)
    assert not _catalog(_TEXTS).source_paths_for(query, expected_commit=_HEAD)


@pytest.mark.parametrize("name", ["clone", "drop", "Chunk", "QueueTitle", "as_str"])
def test_unverified_index_rows_cannot_establish_ownership(name):
    assert not _check(_TEXTS, stale=name)
    assert not _check(_TEXTS, compiler=name)


def _conditional_storage():
    return (
        _STORAGE.replace(
            "impl Chunk {", "impl Chunk { fn is_inline(&self) -> bool { self.used == 0 }"
        )
        .replace(
            "fn clone(&self) -> Self {",
            """fn clone(&self) -> Self {
        if self.is_inline() { Self { bytes: self.bytes, used: self.used } } else {""",
        )
        .replace("used: self.used }\n    }", "used: self.used }\n        }\n    }")
        .replace("fn drop(&mut self) {", "fn drop(&mut self) { if self.is_inline() { return; }")
    )


def test_inline_storage_uses_matching_guards_before_copy_and_release():
    source = _conditional_storage()
    query = _REQUEST.replace("queue label", "large queue label")
    assert _check(_TEXTS | {_POOL: source}, query) == (_POOL,)
    for old, new in [
        ("if self.is_inline() { return;", "if self.is_empty() { return;"),
        ("self.used == 0", "true"),
        ("self.used == 0", "self.unknown == 0"),
        ("self.used == 0", "self.used == 0 || true"),
        ("self.used == 0", "self.used > 0"),
    ]:
        assert not _check(_TEXTS | {_POOL: source.replace(old, new)}, query)
    assert not _check(_TEXTS, query)


@pytest.mark.parametrize(
    "predicate,expected",
    [
        ("self.used & INLINE_BIT != 0", (_POOL,)),
        ("self.used & Self::INLINE_BIT != 0", (_POOL,)),
        ("self.used & Chunk::INLINE_BIT != 0", (_POOL,)),
        ("self.used & 1 != 0", (_POOL,)),
        ("(self.used & 0x80_usize) != (0)", (_POOL,)),
        ("self.used & 0b0001 != 0", (_POOL,)),
        ("self.used & 0 != 0", ()),
        ("self.used & 0x0_usize != 0", ()),
        ("self.used & 0b000 != 0", ()),
        ("self.used & self.used != 0", ()),
        ("(self.used) == self.used", ()),
        ("self.used & INLINE_BIT == INLINE_BIT", (_POOL,)),
        ("self.used == self.used", ()),
        ("self.used <= (self.used)", ()),
        ("self.used & INLINE_BIT == self.used & INLINE_BIT", ()),
        ("self.used != 0", ()),
        ("self.used & INLINE_BIT != 1", ()),
        ("self.used | INLINE_BIT != 0", ()),
        ("self.unknown & INLINE_BIT != 0", ()),
    ],
)
def test_inline_comparisons_distinguish_a_storage_tag_from_a_constant_result(predicate, expected):
    source = "const INLINE_BIT: usize = 1 << (usize::BITS - 1);\n" + _conditional_storage()
    source = source.replace("impl Chunk {", "impl Chunk { const INLINE_BIT: usize = 128;")
    query = _REQUEST.replace("queue label", "large queue label")
    assert _check(_TEXTS | {_POOL: source.replace("self.used == 0", predicate)}, query) == expected


_REPORT = "We're profiling a clone of a QueueTitle value. "
_ASK = "Which method performs the allocation and the byte copy when the string cannot fit inline?"


@pytest.mark.parametrize(
    "query",
    [
        _REPORT + _ASK,
        "I’m measuring the cost of cloning a queue label. What file handles allocation and copying of bytes for non-inline text?",
        "Cloning a large QueueTitle. Which function allocates storage and copies the contents?",
        "When cloning a queue title, which file handles the allocation and byte copy for data that's too large to fit inline?",
    ],
)
def test_a_report_can_supply_the_receiver_of_the_allocation_and_copy(query):
    texts = _TEXTS | {_POOL: _conditional_storage()}
    assert _check(texts, query) == (_POOL,)
    assert not _check(_TEXTS, query)
    assert not _catalog(_TEXTS).source_paths_for(query, expected_commit=_HEAD)


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("QueueTitle", "UserTitle"),
        ("QueueTitle", "other::QueueTitle"),
        ("QueueTitle", "short QueueTitle"),
        ("a clone", "not a clone"),
        ("allocation", "deallocation"),
        ("the byte copy", "the pointer copy"),
        ("cannot fit", "fits"),
        ("cannot fit", "can fit"),
        ("cannot fit", "sometimes fits"),
        ("inline?", "inline or on the stack?"),
        ("inline?", "inline? Where is the cache?"),
    ],
)
def test_a_conflicting_clone_report_or_request_cannot_trigger_a_read(old, new):
    query = (_REPORT + _ASK).replace(old, new)
    texts = _TEXTS | {_POOL: _conditional_storage()}
    assert not _catalog(texts).source_paths_for(query, expected_commit=_HEAD)
    assert not _check(texts, query)


def test_a_named_text_condition_needs_the_text_wrapper_and_a_matching_guard():
    source = _conditional_storage()
    texts = _TEXTS | {_POOL: source}
    assert not _check(
        texts | {"src/lib.rs": _ROOT.replace("storage.as_str", "other.as_str")}, _REPORT + _ASK
    )
    assert not _check(texts | {_POOL: source.replace("is_inline", "is_not_inline")}, _REPORT + _ASK)


def test_an_unrelated_struct_without_a_text_view_does_not_trigger_a_read():
    texts = _TEXTS | {_POOL: _conditional_storage(), "src/lib.rs": _ROOT + "pub struct Header;"}
    query = _REPORT.replace("QueueTitle", "Header") + _ASK
    catalog = _catalog(texts)
    lazy = catalog.defer_sources(lambda *_: pytest.fail("unexpected read"), expected_commit=_HEAD)
    assert lazy and not lazy.shortlist(query, expected_commit=_HEAD)
    assert not catalog.source_paths_for(query, expected_commit=_HEAD)


def test_a_compound_guard_must_call_the_inline_predicate_on_the_receiver():
    source = _conditional_storage().replace("if self.is_inline()", "if self.is_empty_or_inline()")
    source += """
impl Chunk {
    fn is_empty(&self) -> bool { self.used == 0 }
    fn is_empty_or_inline(&self) -> bool { self.is_empty() || self.is_inline() }
}
"""
    assert _check(_TEXTS | {_POOL: source}, _REPORT + _ASK) == (_POOL,)
    for other in (
        "self.is_empty()",
        "self.is_empty() || !self.is_inline()",
        "self.is_inline() && false",
    ):
        changed = source.replace("self.is_empty() || self.is_inline()", other)
        assert not _check(_TEXTS | {_POOL: changed}, _REPORT + _ASK)


def test_ambiguous_receivers_or_wrappers_cannot_settle_an_ownership_question():
    assert not _check(_TEXTS | {"src/spare.rs": _STORAGE.replace("Chunk", "Block")})
    assert not _check(_TEXTS | {"src/spare.rs": "pub struct QueueEntry;\n"})


def test_encoded_pointers_use_checked_conversions_in_both_directions():
    source = (
        _STORAGE.replace("bytes: *mut u8", "bytes: usize")
        .replace("self.bytes, self.used", "decode(self.bytes), self.used")
        .replace("let old = self.bytes;", "let old = decode(self.bytes);", 1)
        .replace("let old = self.bytes;", "let old = writable(self.bytes);")
        .replace("bytes: fresh", "bytes: encode(fresh)")
        + """
fn decode(word: usize) -> *const u8 { word as *const u8 }
fn writable(word: usize) -> *mut u8 { word as *mut u8 }
fn encode(address: *mut u8) -> usize { address as usize }
"""
    )
    assert _check(_TEXTS | {_POOL: source}) == (_POOL,)
    for old, new in (
        ("encode(fresh)", "encode(old)"),
        ("decode(self.bytes);", "decode(self.used);"),
        ("writable(self.bytes);", "writable(self.used);"),
        ("address: *mut u8", "address: *mut u32"),
        ("word as *const u8", "std::ptr::null()"),
        ("word as *const u8", "let x = word; std::ptr::null()"),
    ):
        assert not _check(_TEXTS | {_POOL: source.replace(old, new)})


def test_missing_parser_leaves_the_ownership_question_for_live_search(monkeypatch):
    catalog = _catalog(_TEXTS)
    monkeypatch.setitem(sys.modules, "tree_sitter_rust", None)
    assert not catalog.source_paths_for(_REQUEST, expected_commit=_HEAD)
    view = catalog.with_sources(_TEXTS, expected_commit=_HEAD)
    assert view and not view.shortlist(_REQUEST, expected_commit=_HEAD)


def test_a_module_cannot_establish_ownership_when_both_impls_are_missing():
    texts = _TEXTS | {_POOL: _STORAGE.partition("impl Clone")[0]}
    assert not _check(texts)
    assert not _catalog(texts).source_paths_for(_REQUEST, expected_commit=_HEAD)


@pytest.mark.parametrize(
    "query",
    [
        "Where are crate::from::clone and crate::to::copy defined?",
        "Where are crate::from::clone and crate::to::copy implemented?",
        "Show crate::from::clone and crate::to::copy",
    ],
)
def test_explicit_function_names_take_precedence_over_module_matches(query):
    sources = {
        "src/lib.rs": "mod from;\nmod to;\n",
        "src/from.rs": "pub fn clone() {}\n",
        "src/to.rs": "pub fn copy() {}\n",
    }
    catalog = _catalog(sources)
    eager = catalog.with_sources(sources, expected_commit=_HEAD)
    lazy = catalog.defer_sources(
        lambda *_: pytest.fail("unexpected source read"), expected_commit=_HEAD
    )
    for source in (catalog, eager, lazy):
        assert source
        assert source.shortlist(query, expected_commit=_HEAD) == ("src/from.rs", "src/to.rs")
