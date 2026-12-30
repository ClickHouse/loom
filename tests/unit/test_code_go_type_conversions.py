"""A Go conversion refers to its type without calling a function."""

from __future__ import annotations

from dataclasses import asdict, replace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from server.code.app.index import ingest_edges, pr_overlay
from server.code.app.index.ingest_stats import FileIngestStats
from server.code.domain.extract.edges_treesitter import extract_edges_and_misses
from server.code.domain.extract.lang_go import go_type_uses, parse_go
from server.code.domain.index.overlay_merge import FileMerge
from tests.unit.lane_walks import NameRepo, name_table


async def test_ingest_and_overlay_keep_calls_around_conversions() -> None:
    pf = parse_go(
        "size.go",
        b"""package p
type Size int
func count(a Size, b Size) {}
func use(n int) { count(Size(n), Size(n+1)) }
func local(Size func(int) int) { _ = Size(2) }
""",
    )
    table = name_table(pf)
    repo: Any = NameRepo(table)
    repo.live_paths_named = AsyncMock(return_value=[])
    repo.symbols_by_keys = AsyncMock(return_value=[])
    repo.return_types_for_qualified = AsyncMock(return_value={})
    stats = FileIngestStats(path=pf.path)
    edges, misses = await ingest_edges._derive_edges(repo, "o", "n", pf, pf.path, stats)
    assert not stats.error and not misses
    assert [(e.line, e.edge_kind, e.to_qualified_name) for e in edges] == [
        (4, "calls", "/.p::count"),
        (4, "uses_type", "/.p::Size"),
        (5, "calls", "/.p::Size"),
    ]
    assert not edges[1].site_ranges
    assert edges[1].to_symbol_id == pf.symbols[0].id
    overlay = pr_overlay._file_edges(pf, pr_overlay._Names(table))
    assert not overlay.failed and not overlay.misses
    assert [(e.line, e.to_qualified_name) for e in overlay.found] == [
        (4, "/.p::count"),
        (5, "/.p::Size"),
    ]


@pytest.mark.parametrize(
    "typ", ["map[string]int", "[]int", "int", "func()", "= int", "struct{ N int }", "interface{}"]
)
async def test_named_conversions_keep_the_exact_type_reference(typ: str) -> None:
    underlying = typ.removeprefix("= ")
    pf = parse_go(
        "value.go",
        f"package p\ntype Value {typ}\nfunc asValue(x {underlying}) Value {{ return Value(x) }}".encode(),
    )
    table = name_table(pf)
    raw, _ = extract_edges_and_misses(pf, table)
    (call,) = raw
    names = ingest_edges._EdgeNames(table, {}, [], {})
    repo: Any = NameRepo(table)
    stats = FileIngestStats(path=pf.path)
    edges = await ingest_edges._language_pass_edges(repo, "o", "n", pf, raw, names, stats)
    assert edges == [replace(call, edge_kind="uses_type", site_ranges=())]
    assert not repo.asked


@pytest.mark.parametrize(
    "declaration",
    [
        "func f(Value func(int) int) { _ = Value(1) }",
        "func f() (Value func(int) int) { _ = Value(1); return }",
        "func f() { Value := func(a int) int { return a }; _ = Value(1) }",
        "func f() { var Value = func(a int) int { return a }; _ = Value(1) }",
        "func f() { type Value int; _ = Value(1) }",
        "func f() { type Value = int; _ = Value(1) }",
        "func f() { func(Value func(int) int) { _ = Value(1) }(nil) }",
        "func f[Value ~int]() { _ = Value(1) }",
        "type Box[T any] int\nfunc (x Box[Value]) f() { _ = Value(1) }",
        "type Fn func(int) int\nfunc (Value Fn) f() { _ = Value(1) }",
        "func f(a []func(int) int) { for _, Value := range a { _ = Value(1) } }",
        "func f(x any) { switch Value := x.(type) { case func(int) int: _ = Value(1) } }",
        "func f(ch chan func(int) int) { select { case Value := <-ch: _ = Value(1) } }",
        "var f = func(Value func(int) int) int { return Value(1) }",
        "var f = func() int { Value := func(i int) int { return i }; return Value(1) }",
        "var f = func() Value { return Value(1) }; var n = Value(2)",
        "func f(cb func(int) int) { _ = Value(1); if Value := cb; Value != nil { _ = Value(2) } }",
        "func f(x interface{ Value(int) int }) { _ = x.Value(1) }",
        "func f() { _ = (Value)(1) }",
        "func f() { _ = Value(1, 2) }",
        "func f(args []int) { _ = Value(args...) }",
        "func f() { _ = Value(1) }\nfunc broken() { @ }",
    ],
)
def test_uncertain_occurrences_keep_the_call_and_its_ranges(declaration: str) -> None:
    pf = parse_go("n.go", f"package p\ntype Value int\n{declaration}".encode())
    edges, _ = extract_edges_and_misses(pf, name_table(pf))
    assert edges and all(e.site_ranges and e.edge_kind == "calls" for e in edges)
    assert go_type_uses(pf, edges) == edges


@pytest.mark.parametrize("grouped", [False, True])
def test_package_function_literals_have_separate_scopes(grouped: bool) -> None:
    declarations = b"""convert = func(n int) Size { return Size(n) }
callback = func(Size func(int) int) int { return Size(1) }
"""
    if grouped:
        declarations = b"var (\n" + declarations + b")\n"
    else:
        declarations = b"var " + declarations.replace(b"callback =", b"var callback =")
    pf = parse_go("size.go", b"package p\ntype Size int\n" + declarations)
    raw, _ = extract_edges_and_misses(pf, name_table(pf))
    edges = go_type_uses(pf, raw)
    assert [(e.from_qualified_name, e.edge_kind) for e in edges] == [
        ("/.p::convert", "uses_type"),
        ("/.p::callback", "calls"),
    ]
    assert edges[1] == raw[1]


def test_the_declared_identity_and_every_byte_range_must_match() -> None:
    pf = parse_go(
        "v.go", "package p\ntype Size int\nfunc f(π int) Size { return Size(π) }".encode()
    )
    (edge,), _ = extract_edges_and_misses(pf, name_table(pf))
    ((start, end),) = edge.site_ranges
    assert go_type_uses(pf, [edge])[0].edge_kind == "uses_type"
    keep = [
        replace(edge, site_ranges=()),
        replace(edge, site_ranges=((start, end), (start, end - 1))),
        replace(edge, line=edge.line + 1),
        replace(edge, path="other.go"),
        replace(edge, to_symbol_id="other"),
        replace(edge, to_qualified_name="other::Size"),
        replace(edge, edge_kind="inherits"),
    ]
    assert go_type_uses(pf, keep) == keep
    pf.symbols.append(pf.symbols[0])
    assert go_type_uses(pf, [edge]) == [edge]


def test_another_file_in_the_same_package_is_out_of_scope() -> None:
    other = parse_go("other.go", b"package p\ntype Value int")
    pf = parse_go("value.go", b"package p\nfunc sum(x int) Value { return Value(x) }")
    edges, _ = extract_edges_and_misses(pf, name_table(pf, other))
    assert edges and go_type_uses(pf, edges) == edges


def _merged(
    old: bytes, source: bytes, *, old_parser: bool = False, device: bool = False
) -> FileMerge:
    path = "size.go"
    others = []
    if device:
        others.append(
            parse_go(
                "device.go",
                b"""package p
type Device struct{}
func (Device) Size(n int) int { return n }
""",
            )
        )
    prior = parse_go(path, old)
    rows, _ = extract_edges_and_misses(prior, name_table(prior, *others))
    if not old_parser:
        rows = go_type_uses(prior, rows)
    index = pr_overlay._IndexRows(
        {path: []},
        {path: [dict(asdict(e), tier="treesitter") for e in rows]},
        {},
        {path: [dict(asdict(s), symbol_id=s.id) for s in prior.symbols]},
        {},
    )
    parsed = pr_overlay._parsed_facts(path, source)
    assert parsed is not None
    pf, facts = parsed
    edges = pr_overlay._file_edges(pf, pr_overlay._Names(name_table(pf, *others)))
    sent = pr_overlay._Sent(source, "", pf, facts, edges)
    ov = pr_overlay.PrOverlay(0, replaced=frozenset({path}))
    return pr_overlay._merged_files(index, {}, {path: sent}, {}, ov)[path]


@pytest.mark.parametrize("before", ["callback", "old_parser", "conversion"])
def test_overlay_does_not_restore_a_call_from_a_conversion(before: str) -> None:
    source = b"""package p
type Size int
func use(n int) Size {
    return Size(keep(n))
}
func other(Size func(int) int) int { return Size(2) }
func keep(n int) int { return n }
"""
    old = source
    if before == "callback":
        old = source.replace(
            b"    return", b"    Size := func(v int) Size { return 1 }\n    return"
        )
    merged = _merged(old, source, old_parser=before == "old_parser")
    assert [(e.from_qualified_name, e.to_qualified_name, e.line) for e in merged.edges] == [
        ("/.p::use", "/.p::keep", 4),
        ("/.p::other", "/.p::Size", 6),
    ]
    removed = [(c.caller, c.callee) for c in merged.changes if c.change == "removed"]
    assert removed == ([] if before == "conversion" else [("/.p::use", "/.p::Size")])


def test_another_init_can_still_call_a_callback_of_that_name() -> None:
    source = b"""package p
type Size int
func init() {
    Size := func(v int) Size { return 1 }
    _ = Size(3)
}
func init() { _ = Size(4) }
"""
    merged = _merged(source, source)
    assert [e.line for e in merged.edges] == [5]
    assert not merged.changes


@pytest.mark.parametrize("call", [b"d.Size(n)", b"Size(n /* units */)"])
@pytest.mark.parametrize("old_parser", [False, True])
def test_the_overlay_matches_other_calls_before_retiring_a_conversion(
    call: bytes, old_parser: bool
) -> None:
    source = (
        b"""package p
type Size int
func use(n int, d interface{ Size(int) int }) Size {
    _ = %s
    return Size(n)
}
"""
        % call
    )
    merged = _merged(source, source, old_parser=old_parser)
    assert [(e.line, e.to_qualified_name) for e in merged.edges] == [(4, "/.p::Size")]
    assert [(c.change, c.line) for c in merged.changes] == ([("removed", 5)] if old_parser else [])


_DEVICE_CALL = b"""package p
type Size int
func use(d Device, n int) {
    _ = d.Size(n)
}
"""


@pytest.mark.parametrize("both", [False, True])
@pytest.mark.parametrize("converted", [b"Size(n)", b"Size(n) + Size(n+1)"])
def test_conversions_cannot_restore_a_removed_method_call(both: bool, converted: bytes) -> None:
    prior = _DEVICE_CALL
    if both:
        prior = prior.replace(b"d.Size(n)", b"d.Size(n)\n    _ = Size(n)")
    merged = _merged(prior, _DEVICE_CALL.replace(b"d.Size(n)", converted), device=True)
    assert not merged.edges
    assert [(c.change, c.callee) for c in merged.changes] == [("removed", "/.p::Device::Size")]


@pytest.mark.parametrize("selector", [b"d.Size(n)", b"d.Size", b"d.\n        Size"])
def test_a_selector_beside_conversions_still_holds_the_indexed_method(selector: bytes) -> None:
    sent = _DEVICE_CALL.replace(b"d Device", b"d interface{ Size(int) int }")
    sent = sent.replace(b"d.Size(n)", b"Size(n); _ = Size(n+1); _ = " + selector)
    merged = _merged(_DEVICE_CALL, sent, device=True)
    line = 4 + selector.count(b"\n")
    assert [(e.line, e.to_qualified_name) for e in merged.edges] == [(line, "/.p::Device::Size")]
    assert [c.change for c in merged.changes] == ([] if line == 4 else ["moved"])


@pytest.mark.parametrize("signature", [b"int) Size {", b"int, more ...Size) Size {"])
def test_a_type_in_the_signature_is_no_evidence_of_the_removed_method(signature: bytes) -> None:
    sent = _DEVICE_CALL.replace(b"int) {", signature).replace(b"_ = d.Size", b"return Size")
    merged = _merged(_DEVICE_CALL, sent, device=True)
    assert not merged.edges


@pytest.mark.parametrize(
    "selector", [b"d.\n        Size(n+1)", b"d.Size(n+1)", b"d.\n        Size"]
)
def test_a_single_selector_replaces_only_one_of_two_calls(selector: bytes) -> None:
    prior = _DEVICE_CALL.replace(b"d.Size(n)", b"d.Size(n)\n    _ = d.Size(n+1)")
    sent = _DEVICE_CALL.replace(b"d.Size(n)", b"Size(n)\n    _ = " + selector)
    merged = _merged(prior, sent, device=True)
    line = 6 if selector.endswith(b"Size") else 5
    assert [(e.line, e.to_qualified_name) for e in merged.edges] == [(line, "/.p::Device::Size")]
    assert sum(c.change == "removed" for c in merged.changes) == 1
