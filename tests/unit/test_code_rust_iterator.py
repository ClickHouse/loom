"""An iterator can decide what to yield after its public factory returns."""

from __future__ import annotations

from dataclasses import asdict

import pytest

from server.code.app.search.result_windows import BuilderWindow, _excerpt
from server.code.app.search.rust_iterator import IteratorEvidence, iterator_evidence
from server.code.domain.extract.chunker import chunk_file
from server.code.domain.extract.lang_rust import parse_rust
from server.code.domain.units import CodeUnit, unit_from_chunk

_SOURCE = """#[derive(Copy, Clone)]
pub struct Rules {
    pub keep_empty: bool,
    pub reverse: bool,
}
impl Rules {
    pub fn new() -> Self { Rules { keep_empty: true, reverse: false } }
}
pub struct Fault;
pub struct Rows {
    pending: Vec<u8>,
    rules: Rules,
}

/// Read rows using default rules.
pub fn read(text: &str) -> Result<Rows, Fault> {
    read_with(text, Rules::new())
}

/// Read rows with configurable rules.
pub fn read_with(text: &str, rules: Rules) -> Result<Rows, Fault> {
    #[cfg(unix)]
    fn bytes(text: &str) -> Vec<u8> { text.as_bytes().to_vec() }
    let pending = bytes(text);
    Ok(Rows {
        pending,
        rules,
    })
}

impl Iterator for Rows {
    type Item = Result<u8, Fault>;

    fn next(&mut self) -> Option<Self::Item> {
        // A leading comment can include a fake return Some(Ok(item)).
        if self.pending.is_empty() {
            assert!(self.pending.capacity() > 0);
            refill(&mut self.pending, self.rules);
        }
        if let Some(item) = self.pending.pop() {
            return Some(Ok(item));
        }
        None
    }
}

fn refill(items: &mut Vec<u8>, policy: Rules) {
    if policy.keep_empty {
        items.push(0);
    }
}
"""
_FIELDS = frozenset({"keep_empty"})


def _rows(source: str = _SOURCE) -> list[CodeUnit]:
    units = {}
    for chunk in chunk_file(parse_rust("src/lib.rs", source.encode())):
        if chunk.scope:
            unit = unit_from_chunk(asdict(chunk) | {"chunk_id": chunk.chunk_id("ns")})
            unit.via = "both"
            units[chunk.scope.removeprefix("crate::")] = unit
    return [
        units[name]
        for name in (
            "read_with",
            "Rules",
            "read",
            "Rows",
            "Rows::impl Iterator",
            "Rows::next",
            "refill",
        )
    ]


def _configured(rows: list[CodeUnit], *hidden: CodeUnit) -> IteratorEvidence | None:
    return iterator_evidence(rows, list(hidden), "read_with", _FIELDS, option_type="Rules")


def _line(text: str) -> int:
    return _SOURCE.splitlines().index(text) + 1


def test_numbered_loop_keeps_each_branch_and_literal_whitespace() -> None:
    source = (
        _SOURCE.replace(
            "        if self.pending.is_empty() {",
            "        loop {\n        if self.pending.is_empty() {",
        )
        .replace(
            "        None\n",
            "        if self.pending.is_empty() { return Some(Ok(42)); }\n        }\n",
        )
        .replace(
            "    if policy.keep_empty",
            '    let _ = "content\n        // still content\n        end";\n    if policy.keep_empty',
        )
    )
    rows = _rows(source)
    result = _configured(rows)
    assert result
    method, helper = rows[-2:]
    page = _excerpt(method, result.windows[method.unit_id])
    reader = _excerpt(helper, result.windows[helper.unit_id])
    assert page and reader
    assert page.granularity == reader.granularity == "preview"
    assert "return Some(Ok(item))" in page.body and "return Some(Ok(42))" in page.body
    assert "A leading comment" not in page.body
    lines = source.splitlines()
    for entry in page.body.splitlines():
        number, text = entry.split("\t", 1)
        assert text.lstrip(" ") == lines[int(number) - 1].lstrip(" ")
    assert "\t        // still content\n" in reader.body
    assert '\t        end";' in reader.body


def test_configured_iterator_keeps_the_reader_and_its_first_yield() -> None:
    rows = _rows()
    original = [u.model_copy(deep=True) for u in rows]
    result = _configured(rows)
    assert result == IteratorEvidence(
        (0, 6, 5),
        {
            rows[0].unit_id: BuilderWindow(
                _line("    let pending = bytes(text);"), _line("    Ok(Rows {"), rows[0].end_line
            ),
            rows[5].unit_id: (
                _line("        if self.pending.is_empty() {"),
                _line("            return Some(Ok(item));") + 1,
            ),
        },
    )
    assert list(result.windows) == [rows[0].unit_id, rows[5].unit_id]
    assert rows == original


def test_default_wrapper_keeps_the_complete_iterator_and_the_returned_builder() -> None:
    rows = _rows()
    rows[0], rows[2] = rows[2], rows[0]
    result = iterator_evidence(rows, [], "read", frozenset(), option_type="")
    assert result is not None
    assert result.selected == (0, 5, 2)
    assert list(result.windows) == [rows[0].unit_id, rows[2].unit_id]
    assert result.windows[rows[0].unit_id] == (rows[0].start_line, rows[0].end_line)
    start, end = result.windows[rows[2].unit_id]
    assert start == _line("    let pending = bytes(text);")
    assert end == rows[2].end_line


def test_direct_factory_without_explicit_options_needs_only_the_iterator() -> None:
    rows = _rows(
        _SOURCE.replace("text: &str, rules: Rules", "text: &str")
        .replace("read_with(text, Rules::new())", "read_with(text)")
        .replace("        rules,", "        rules: Rules::new(),")
    )
    result = iterator_evidence(rows, [], "read_with", frozenset(), option_type="")
    assert result is not None
    assert result.selected == (0, 5)
    assert set(result.windows) == {rows[0].unit_id}


@pytest.mark.parametrize(
    ("index", "original", "replacement"),
    [
        (0, "Result<Rows,", "Result<Other,"),
        (0, "Ok(Rows {", "Ok(Other {"),
        (0, "rules: Rules", "rules: Other"),
        (0, "        rules,", "        rules: Rules::new(),"),
        (0, "let pending", "let rules = Rules::new(); let pending"),
        (0, "let pending", "let (rules, _) = defaults(); let pending"),
        (0, "let pending", "let Rows { rules, .. } = defaults(); let pending"),
        (0, "let pending", "let Outer { inner: Rows { rules, .. } } = defaults(); let pending"),
        (1, "pub keep_empty", "pub ignore_empty"),
        (1, "pub keep_empty: bool,", "/* pub keep_empty: bool, */"),
        (3, "rules: Rules", "rules: Other"),
        (4, "impl Iterator", "impl Other"),
        (4, "for Rows", "for other::Rows"),
        (4, "    fn next", "    #[cfg(unix)] fn next"),
        (5, "&mut self)", "&self)"),
        (5, "refill(&mut", "old::refill(&mut"),
        (5, "refill(&mut", "let refill = other; refill(&mut"),
        (5, "refill(&mut", "// refill(&mut"),
        (
            5,
            "refill(&mut self.pending, self.rules);",
            "trace!(refill(&mut self.pending, self.rules));",
        ),
        (5, "refill(&mut", "self.rules.keep_empty = true; refill(&mut"),
        (5, "refill(&mut", "let _ = std::mem::replace(&mut self.rules, Rules::new()); refill(&mut"),
        (5, "Option<Self::Item>", "Option<Other>"),
        (5, "self.pending, self.rules", "self.pending, self.other"),
        (6, "policy: Rules", "policy: Other"),
        (6, "items: &mut Vec<u8>", "items: &mut Vec<u16>"),
        (6, "items: &mut Vec<u8>", "items: Vec<u8>"),
        (6, "items: &mut Vec<u8>", "items: &mutVec<u8>"),
        (6, "if policy.keep_empty", "let (policy, _) = defaults(); if policy.keep_empty"),
        (
            6,
            "if policy.keep_empty",
            "match choose() { Some(policy) => { if policy.keep_empty { items.push(0); } }, "
            "None => () } if false",
        ),
        (6, "if policy.keep_empty", "trace!(if policy.keep_empty {}); if false"),
        (6, "if policy.keep_empty", "if other.keep_empty"),
        (6, "if policy.keep_empty", "let policy = other; if policy.keep_empty"),
        (6, "if policy.keep_empty", 'let _ = "if policy.keep_empty"; if true'),
        (6, "if policy.keep_empty", "if policy.reverse"),
    ],
)
def test_unverified_links_preserve_ranking(index: int, original: str, replacement: str) -> None:
    rows = _rows()
    assert original in rows[index].body
    rows[index].body = rows[index].body.replace(original, replacement)
    assert _configured(rows) is None


@pytest.mark.parametrize("index", [0, 1, 3, 4, 5, 6])
def test_ambiguous_or_elided_evidence_cannot_supply_a_link(index: int) -> None:
    rows = _rows()
    second = rows[index].model_copy(update={"unit_id": "other"})
    assert _configured(rows, second) is None
    rows[index].elided = True
    assert _configured(rows) is None


@pytest.mark.parametrize(
    "replacement",
    [
        "other(text, Rules::new())",
        "read_with(text, Other::new())",
        "read_with(text, Rules::new()).map(rewrite)",
        "let read_with = other; read_with(text, Rules::new())",
    ],
)
def test_a_wrapper_must_forward_the_same_result(replacement: str) -> None:
    rows = _rows()
    rows[0], rows[2] = rows[2], rows[0]
    rows[0].body = rows[0].body.replace("read_with(text, Rules::new())", replacement)
    assert iterator_evidence(rows, [], "read", frozenset(), option_type="") is None


def test_another_iterator_trait_or_mutable_helper_keeps_the_ranking() -> None:
    rows = _rows()
    local_trait = rows[3].model_copy(
        update={"symbol": "crate::Iterator", "unit_id": "trait", "body": "pub trait Iterator {}"}
    )
    assert _configured(rows, local_trait) is None
    call = "refill(&mut self.pending, self.rules);"
    rows[5].body = rows[5].body.replace(call, call + " " + call)
    assert _configured(rows) is not None
    rows[5].body = rows[5].body.replace(call, "refresh(&mut self.pending, self.rules);", 1)
    assert _configured(rows) is None


@pytest.mark.parametrize("counter", [True, False])
def test_a_mutable_helper_cannot_replace_a_competing_item_picker(counter: bool) -> None:
    source = _SOURCE.replace("self.pending.pop()", "pick(&mut self.pending, self.rules)")
    if counter:
        source = (
            source.replace("pending: Vec<u8>,", "pending: Vec<u8>, scans: Vec<u8>,")
            .replace("        pending,", "        pending, scans: Vec::new(),")
            .replace("refill(&mut self.pending", "refill(&mut self.scans")
        )
    else:
        source = source.replace(
            "if let Some(item)", "let _ = self.pending.pop(); if let Some(item)"
        )
    assert _configured(_rows(source)) is None


def test_a_predicate_on_the_popped_item_can_read_the_same_options() -> None:
    source = _SOURCE.replace(
        "return Some(Ok(item));",
        "if self.filters[0].accept(item, self.rules) { return Some(Ok(item)); }",
    )
    assert _configured(_rows(source)) is not None


def test_a_different_scope_or_hidden_helper_cannot_supply_the_evidence() -> None:
    rows = _rows()
    assert _configured(rows[:-1], rows[-1]) is None
    rows[-1].namespace = "different"
    assert _configured(rows) is None
    rows[-1].namespace = ""
    rows[-1].path = "src/main.rs"
    assert _configured(rows) is None


def test_a_local_binding_in_an_inner_function_does_not_start_the_window() -> None:
    source = _SOURCE.replace(
        "text.as_bytes().to_vec()", "let pending = text.as_bytes().to_vec(); pending"
    )
    rows = _rows(source)
    rows[0], rows[2] = rows[2], rows[0]
    result = iterator_evidence(rows, [], "read", frozenset(), option_type="")
    assert result is not None
    assert result.windows[rows[2].unit_id] == (
        _line("    let pending = bytes(text);"),
        rows[2].end_line,
    )
