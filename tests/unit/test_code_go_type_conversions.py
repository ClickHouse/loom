"""A Go conversion refers to its type without calling a function."""

from __future__ import annotations

from dataclasses import replace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from server.code.app.index import ingest_edges, pr_overlay
from server.code.app.index.ingest_stats import FileIngestStats
from server.code.domain.extract.edges_treesitter import extract_edges_and_misses
from server.code.domain.extract.lang_go import go_type_uses, parse_go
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
    edges = await ingest_edges._language_pass_edges(repo, "o", "n", pf, raw, names)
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
