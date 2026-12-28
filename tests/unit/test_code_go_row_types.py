"""A Go receiver the tree cannot type from this file alone
is typed from the repository's rows — a package-level const or var declared
in another file (`ColumnTypeInt8.Array()`, the row `const ColumnTypeInt8
ColumnType`), and the element of a named container type (`c[i].Time()` with
`type ColDate32 []Date32` elsewhere). The parser carries a const group's
implied type into the row; an indexed receiver is spelled `c[]`."""

from __future__ import annotations

from dataclasses import asdict

import pytest

from server.code.app.index.ingest_parse import parse_file
from server.code.domain.extract.edges_treesitter import extract_edges_and_misses
from server.code.domain.extract.go_implementors import (
    candidate_method_keys,
    type_element,
    value_type,
)
from server.code.domain.extract.go_receivers import (
    GoReceiverTyper,
    go_receiver_chain,
    unbound_receiver_heads,
)
from server.code.domain.extract.lang_go import go_module_index, go_package_context
from server.code.domain.extract.name_scope import gate_name_table
from server.code.domain.extract.treesitter import symbol_id
from server.code.store.index.symbol_rank import _prefer_scip


def test_signature_readers() -> None:
    assert type_element("type ColDate32 []Date32") == "Date32"
    assert type_element("type Set map[string]*Item") == "Item"
    assert type_element("type Grid [][]Cell") == "Cell"
    assert type_element("type Rows [8]Row") == "Row"
    assert type_element("type Q chan *Msg") == "Msg"
    assert type_element("type M map[string][]proto.Col") == "proto.Col"  # the qualifier stays
    assert type_element("type Kind int") == ""  # not a container
    assert type_element("type Pair[K comparable, V any] struct{+Base}") == ""
    assert type_element("type Fn func(int) []Item") == ""  # a func, whatever it returns
    assert value_type("const KindA Kind") == "Kind"
    assert value_type("var Def *Client") == "Client"
    assert value_type("const X proto.Kind") == "proto.Kind"
    assert value_type("var Default") == ""  # untyped: the tree's composite literal, not the row


def test_a_const_groups_implied_type_reaches_the_row() -> None:
    pf = parse_file(
        "p/k.go",
        b"""package p
type Kind int
const (
	KindA Kind = iota
	KindB
	KindC
	Loose = 5
	Next
	Typed Kind = 9
)
var (
	Def Client
	x = 1
)
""",
    )
    sigs = {s.name: s.signature for s in pf.symbols}
    assert sigs["KindA"] == "const KindA Kind"
    assert sigs["KindB"] == "const KindB Kind" and sigs["KindC"] == "const KindC Kind"
    assert sigs["Loose"] == "const Loose"  # a new untyped value starts a new implicit type
    assert sigs["Next"] == "const Next"
    assert sigs["Typed"] == "const Typed Kind"
    assert sigs["Def"] == "var Def Client" and sigs["x"] == "var x"


def test_receiver_chain_spells_an_index_as_the_element() -> None:
    pf = parse_file(
        "p/r.go",
        b"""package p
func f(c Cols, m map[string]*Item) {
	c[0].Time()
	(c[1]).Time()
	m["a"].items[2].Go()
	c[0]().Run()
	x.(*T).Run()
}
""",
    )
    calls: list[str] = []

    def walk(node) -> None:
        for child in node.named_children:
            if child.type == "call_expression":
                fn = child.child_by_field_name("function")
                if fn is not None and fn.type == "selector_expression":
                    calls.append(go_receiver_chain(fn.child_by_field_name("operand"), pf.source))
            walk(child)

    walk(pf.tree.root_node)
    assert calls == ["c[]", "c[]", "m[].items[]", "", ""]


_FILES = {
    "go.mod": b"module example.com/m\n",
    "proto/column.go": (
        b"package proto\ntype ColumnType string\n"
        b"func (c ColumnType) Array() ColumnType { return c }\n"
        b'const (\n\tColumnTypeNone ColumnType = ""\n\tColumnTypeInt8\n)\n'
        b"type Date32 int32\nfunc (d Date32) Time() int { return 0 }\ntype ColDate32 []Date32\n"
    ),
    # a same-package namesake of both methods: only a typed receiver binds
    "proto/other.go": (
        b"package proto\ntype Other struct{}\n"
        b"func (o Other) Array() int { return 0 }\nfunc (o Other) Time() int { return 0 }\n"
    ),
    "proto/use_test.go": (
        b"package proto\nfunc use(c ColDate32) {\n\tColumnTypeInt8.Array()\n\tc[0].Time()\n"
        b"\tfor _, d := range c {\n\t\td.Time()\n\t}\n\tx := c[1]\n\tx.Time()\n}\n"
    ),
}


def _module(files=_FILES):
    parsed = {p: parse_file(p, src) for p, src in files.items() if p.endswith(".go")}
    index = go_module_index({"go.mod": files["go.mod"].decode()})
    table: dict[str, list[tuple[str, str, str]]] = {}
    for pf in parsed.values():
        for s in pf.symbols:
            table.setdefault(s.name, []).append((s.id, s.qualified_name, s.kind))
    return parsed, gate_name_table(table, "go"), index


def test_receivers_type_from_rows_of_other_files() -> None:
    parsed, table, index = _module()
    pf = parsed["proto/use_test.go"]
    typer = GoReceiverTyper(pf)
    assert unbound_receiver_heads(pf, typer) == {"ColumnTypeInt8"}  # `c`, `d`, `x` the tree types
    assert typer.type_of(4, "c[]") == "ColDate32"  # no rows yet: a named type is its own element
    values = {
        s.name: value_type(s.signature)
        for f in parsed.values()
        for s in f.symbols
        if s.kind in ("const", "var") and value_type(s.signature)
    }
    elems = {
        s.name: type_element(s.signature)
        for f in parsed.values()
        for s in f.symbols
        if s.kind == "type" and type_element(s.signature)
    }
    assert values == {"ColumnTypeNone": "ColumnType", "ColumnTypeInt8": "ColumnType"}
    assert elems == {"ColDate32": "Date32"}
    ctx = {
        "go_packages": go_package_context(pf, index),
        "go_method_sigs": {},
        "go_value_types": values,
        "go_type_elems": elems,
    }
    edges, misses = extract_edges_and_misses(pf, table, None, None, ctx)
    assert {(e.line, e.to_qualified_name, e.confidence) for e in edges} == {
        (3, "proto.proto::ColumnType::Array", 0.9),  # the const's row types it
        (4, "proto.proto::Date32::Time", 0.9),  # `c[0]`: the named slice's element
        (6, "proto.proto::Date32::Time", 0.9),  # range over the named slice
        (9, "proto.proto::Date32::Time", 0.9),  # `x := c[1]`
    }
    assert misses == []
    # without the rows every one of them is ambiguous with Other's namesakes
    edges, misses = extract_edges_and_misses(
        pf,
        table,
        None,
        None,
        {"go_packages": ctx["go_packages"], "go_method_sigs": {}},
    )
    assert edges == [] and sorted(m.callee_name for m in misses) == [
        "Array",
        "Time",
        "Time",
        "Time",
    ]


def test_the_ingest_reads_const_and_type_rows_for_the_file() -> None:
    parsed, table, _index = _module()
    ids = {sid for _qn, sid in candidate_method_keys(parsed["proto/use_test.go"], table)}
    rows = {s.qualified_name: s.id for f in parsed.values() for s in f.symbols}
    assert rows["proto.proto::ColumnTypeInt8"] in ids  # the const the receiver names
    assert rows["proto.proto::ColDate32"] in ids  # the parameter's named container type
    assert rows["proto.proto::ColumnTypeNone"] not in ids  # not named by this file


async def _lane(monkeypatch, files, *, omit="", compiler="", reverse=False):
    from server.code.app.index import ingest_edges

    parsed, table, index = _module(files)
    defined = {
        (s.qualified_name, s.id): dict(asdict(s), symbol_id=s.id, tier="treesitter")
        for f in parsed.values()
        for s in f.symbols
    }
    if compiler:
        (s,) = (s for s in parsed[compiler].symbols if s.kind == "struct")
        sid = symbol_id(s.qualified_name, "")
        table[s.name].append((sid, s.qualified_name, s.kind))
        defined[s.qualified_name, sid] = dict(asdict(s), symbol_id=sid, tier="scip", signature="")
    asked: list[list[tuple[str, str]]] = []
    returned: set[str] = set()

    class Repo:  # no `symbols_by_ids`
        async def name_candidates(self, org, ns, names):
            return {n: sorted(table[n]) for n in names if n in table}

        async def symbols_by_keys(self, org: str, ns: str, keys: list[tuple[str, str]]):
            asked.append(list(keys))
            rows = [defined[k] for k in keys if defined[k]["path"] != omit]
            merged = _prefer_scip(sorted(rows, key=lambda r: r["path"], reverse=reverse))
            returned.update(r["symbol_id"] for r in merged)
            return merged

    async def module_index(repo, org: str, ns: str):
        return index

    monkeypatch.setattr(ingest_edges, "_go_module_index", module_index)
    pf = parsed["proto/use_test.go"]
    repo = Repo()
    table = (await ingest_edges._edge_names(repo, "o", "n", pf, None)).calls
    ctx = await ingest_edges._go_lane_context(repo, "o", "n", pf, table)
    assert ctx is not None
    # A read by bare ids would take the namespace's slice of the id-keyed side table.
    (keys,) = asked
    assert keys == candidate_method_keys(pf, table) and set(keys) <= set(defined)
    assert set(ctx["go_method_sigs"]) == returned
    assert all(isinstance(sig, str) for sig in ctx["go_method_sigs"].values())
    return pf, table, ctx


async def test_the_lane_reads_its_rows_by_the_keys_of_its_name_table(monkeypatch) -> None:
    _, _, ctx = await _lane(monkeypatch, _FILES)
    assert ctx["go_value_types"] == {"ColumnTypeInt8": "ColumnType"}
    assert ctx["go_type_elems"] == {"ColDate32": "Date32"}


@pytest.mark.parametrize("header", [b"// +build linux\n\n", b"  //go:build linux\n\n"])
async def test_a_build_constraint_preserves_receiver_types_in_a_sibling(monkeypatch, header):
    files = {p: header + src if p.endswith(".go") else src for p, src in _FILES.items()}
    files["proto/column.go"] += b"type Stamp = Date32\ntype Clock struct{Date32; value Date32}\n"
    files["proto/use_test.go"] += b"""type Local = Date32
func read(t Stamp, c Clock, l Local) {
    t.Time()
    c.Time()
    c.value.Time()
    l.Time()
}
"""
    pf, table, ctx = await _lane(monkeypatch, files)
    edges, misses = extract_edges_and_misses(pf, table, lane_context=ctx)
    assert not misses
    assert [(e.line, e.to_qualified_name, e.confidence) for e in edges] == [
        (5, "proto.proto::ColumnType::Array", 0.9),
        *((n, "proto.proto::Date32::Time", 0.9) for n in (6, 8, 11, 15, 16, 17, 18)),
    ]


_CLOCKS = {
    "go.mod": _FILES["go.mod"],
    "proto/clock.go": b"package proto\ntype Clock struct{Wall}\n",
    "proto/use_test.go": b"""package proto
type Wall struct{}
func (Wall) Tick() {}
type Timer struct{}
func (Timer) Tick() {}
func read(c Clock) { c.Tick() }
""",
}


@pytest.mark.parametrize("doc", ["proto/use_test.go", "proto/doc.go"])
@pytest.mark.parametrize(
    "declaration,parameter,receiver",
    [
        (b"type proto struct{Wall}", b"c proto", b"c"),
        (b"const proto Wall = 0", b"", b"proto"),
        (b"var proto Wall", b"", b"proto"),
    ],
)
async def test_package_docs_do_not_shadow_receiver_rows(
    monkeypatch, doc, declaration, parameter, receiver
):
    files = {
        "go.mod": _FILES["go.mod"],
        "proto/clock.go": b"package proto\n" + declaration,
        "proto/use_test.go": b"""package proto
type Wall int
func (Wall) Tick() {}
type Timer int
func (Timer) Tick() {}
func read(%s) { %s.Tick() }
"""
        % (parameter, receiver),
    }
    files[doc] = b"// Package proto defines clocks.\n" + files.get(doc, b"package proto\n")
    pf, table, ctx = await _lane(monkeypatch, files)
    assert any(kind == "module" for _, _, kind in table["proto"])
    edges, _ = extract_edges_and_misses(pf, table, lane_context=ctx)
    assert [(e.to_qualified_name, e.confidence) for e in edges] == [
        ("proto.proto::Wall::Tick", 0.9)
    ]


@pytest.mark.parametrize("header", [b"", b"//go:build linux\n\n"])
async def test_a_parser_and_compiler_row_for_one_clock_preserve_its_methods(monkeypatch, header):
    files = {**_CLOCKS, "proto/clock.go": header + _CLOCKS["proto/clock.go"]}
    pf, table, ctx = await _lane(monkeypatch, files, compiler="proto/clock.go")
    assert len(table["Clock"]) == 2
    edges, _ = extract_edges_and_misses(pf, table, lane_context=ctx)
    assert [(e.to_qualified_name, e.confidence) for e in edges] == [
        ("proto.proto::Wall::Tick", 0.9)
    ]


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("omit", ["", "proto/timer.go"])
@pytest.mark.parametrize("compiler", ["", "proto/clock.go"])
async def test_two_build_variants_cannot_choose_a_receiver_by_row_order(
    monkeypatch, reverse, omit, compiler
):
    files = {
        **_CLOCKS,
        "proto/clock.go": b"// +build linux\n\n" + _CLOCKS["proto/clock.go"],
        "proto/timer.go": b"// +build !linux\n\npackage proto\ntype Clock struct{Timer}\n",
    }
    pf, table, ctx = await _lane(monkeypatch, files, omit=omit, compiler=compiler, reverse=reverse)
    edges, _ = extract_edges_and_misses(pf, table, lane_context=ctx)
    assert not [e for e in edges if e.edge_kind == "calls"]


async def test_an_interface_variant_vetoes_a_struct_without_reading_its_signature(monkeypatch):
    files = {
        **_CLOCKS,
        "proto/clock.go": b"//go:build linux\n\n" + _CLOCKS["proto/clock.go"],
        "proto/use_test.go": b"//go:build !linux\n\n" + _CLOCKS["proto/use_test.go"],
        "proto/timer.go": b"""//go:build !linux

package proto
type Event interface{Tick()}
type Clock interface{Event}
""",
    }
    pf, table, ctx = await _lane(monkeypatch, files)
    assert {k for _, _, k in table["Clock"]} == {"struct", "interface"}
    edges, _ = extract_edges_and_misses(pf, table, lane_context=ctx)
    assert not [e for e in edges if e.edge_kind == "calls"]


async def test_a_merged_sibling_cannot_replace_the_local_build_variant(monkeypatch):
    files = {
        **_CLOCKS,
        "proto/clock.go": b"//go:build linux\n\n" + _CLOCKS["proto/clock.go"],
        "proto/use_test.go": b"//go:build !linux\n\n"
        + _CLOCKS["proto/use_test.go"]
        + b"type Clock struct{Timer}\n",
    }
    pf, table, ctx = await _lane(monkeypatch, files, compiler="proto/clock.go")
    assert not ctx["go_struct_embeds"]
    edges, _ = extract_edges_and_misses(pf, table, lane_context=ctx)
    assert [e.to_qualified_name for e in edges if e.edge_kind == "calls"] == [
        "proto.proto::Timer::Tick"
    ]


@pytest.mark.parametrize("container", [False, True])
@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("local", [True, False])
@pytest.mark.parametrize("header", [b"//go:build linux\n\n", b"// +build linux\n\n"])
async def test_a_tagged_namesake_cannot_replace_the_local_type(
    monkeypatch, container, reverse, local, header
):
    files = {
        "other/other.go": b"""package other
type Clock struct{Timer}
type Timer struct{}
func (Timer) Tick() {}
""",
        **_CLOCKS,
    }
    key = "proto/clock.go" if local else "other/other.go"
    files[key] = header + files[key]
    if container:
        files = {
            path: src.replace(b"struct{Wall}", b"[]Wall")
            .replace(b"struct{Timer}", b"[]Timer")
            .replace(b"c.Tick()", b"c[0].Tick()")
            for path, src in files.items()
        }
    pf, table, ctx = await _lane(monkeypatch, files, reverse=reverse)
    edges, _ = extract_edges_and_misses(pf, table, lane_context=ctx)
    assert [(e.to_qualified_name, e.confidence) for e in edges] == [
        ("proto.proto::Wall::Tick", 0.9)
    ]


@pytest.mark.parametrize(
    "declaration,receiver",
    [
        (b"type Clock = lib.Detail", b"c"),
        (b"type Clock struct{lib.Detail}", b"c"),
        (b"type Clock []lib.Detail", b"c[0]"),
        (b"type Clock struct{item lib.Detail}", b"c.item"),
        (b"type Clock struct{}\nvar Main lib.Detail", b"Main"),
    ],
)
async def test_a_tagged_sibling_cannot_borrow_the_callers_import(
    monkeypatch, declaration, receiver
):
    files = {
        "go.mod": _FILES["go.mod"],
        "proto/clock.go": b'//go:build linux\n\npackage proto\nimport lib "example.com/m/real"\n'
        + declaration,
        "proto/use_test.go": b"""package proto
import lib "example.com/m/wrong"
func read(c Clock) { lib.Touch(); %s.Tick() }
"""
        % receiver,
        "real/data.go": b"package real\ntype Detail struct{}\nfunc (Detail) Tick() {}",
        "wrong/data.go": b"package wrong\ntype Detail struct{}\nfunc (Detail) Tick() {}\nfunc Touch() {}",
    }
    pf, table, ctx = await _lane(monkeypatch, files)
    edges, _ = extract_edges_and_misses(pf, table, lane_context=ctx)
    assert [e.to_qualified_name for e in edges if e.edge_kind == "calls"] == ["wrong.wrong::Touch"]


async def test_the_lane_reads_at_most_500_keys_a_file(monkeypatch) -> None:
    """A name table that yields more than 500 candidates still reads the first 500, however
    many statements the store splits them into."""
    from server.code.app.index import ingest_edges

    parsed, table, index = _module()
    pf = parsed["proto/use_test.go"]
    qn, sid = candidate_method_keys(pf, table)[0]
    name, kind = next(
        (n, k) for n, rows in table.items() for s, q, k in rows if (s, q) == (sid, qn)
    )
    extra = [(f"{sid}-{i}", f"{qn}{i}", kind) for i in range(600)]
    wide = {**table, name: table[name] + extra}
    assert len(candidate_method_keys(pf, wide)) > 500
    asked: list[list[tuple[str, str]]] = []

    class Repo:
        async def symbols_by_keys(self, org: str, ns: str, keys: list[tuple[str, str]]):
            asked.append(list(keys))
            return []

    async def module_index(repo, org: str, ns: str):
        return index

    monkeypatch.setattr(ingest_edges, "_go_module_index", module_index)
    await ingest_edges._go_lane_context(Repo(), "o", "n", pf, wide)
    (keys,) = asked
    assert keys == candidate_method_keys(pf, wide)[:500]


async def test_an_empty_module_index_is_not_cached(monkeypatch) -> None:
    """A first backfill may derive a .go file before its go.mod is indexed:
    the index is re-read on the next file instead of an empty one being
    served for the cache's ten minutes."""
    from server.code.app.index import ingest_resolve

    paths: list[str] = []

    class Repo:
        async def live_paths_named(self, org: str, ns: str, name: str) -> list[str]:
            return list(paths)

    async def text(repo, org: str, ns: str, path: str, max_bytes: int = 0) -> str:
        return "module example.com/m\n"

    monkeypatch.setattr(ingest_resolve, "_package_json_text", text)
    ingest_resolve._GO_MODULE_INDEX_CACHE.pop(("o", "ns-11140"))
    assert await ingest_resolve._go_module_index(Repo(), "o", "ns-11140") == []
    paths.append("go.mod")  # the go.mod lands
    index = await ingest_resolve._go_module_index(Repo(), "o", "ns-11140")
    assert index and index[0][0] == "example.com/m"
    paths.clear()  # now cached: the index outlives a transient empty listing
    assert await ingest_resolve._go_module_index(Repo(), "o", "ns-11140") == index
    ingest_resolve._GO_MODULE_INDEX_CACHE.pop(("o", "ns-11140"))


@pytest.mark.parametrize("reverse", [False, True])
async def test_a_tagged_local_type_cannot_lend_its_embed_to_an_import(monkeypatch, reverse):
    files = {
        **_CLOCKS,
        "proto/clock.go": b"//go:build linux\n\n" + _CLOCKS["proto/clock.go"],
        "other/other.go": b"package other\ntype Clock struct{Timer}\ntype Wall struct{}\nfunc (Wall) Tick(){}\ntype Timer struct{}\nfunc (Timer) Tick(){}\n",
        "proto/use_test.go": b"""package proto
import "example.com/m/other"
type Wall struct{}
func (Wall) Tick() {}
type Timer struct{}
func (Timer) Tick() {}
func Read(c Clock) { c.Tick() }
func Imported(c other.Clock) { c.Tick() }
""",
    }
    pf, table, ctx = await _lane(monkeypatch, files, reverse=reverse)
    edges, _ = extract_edges_and_misses(pf, table, lane_context=ctx)
    assert {
        (e.from_qualified_name, e.to_qualified_name) for e in edges if e.edge_kind == "calls"
    } <= {
        ("proto.proto::Read", "proto.proto::Wall::Tick"),
        ("proto.proto::Imported", "other.other::Timer::Tick"),
    }


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("container", [False, True])
@pytest.mark.parametrize("tag_foreign", [False, True])
async def test_only_imported_receiver_uses_its_declaring_type(
    monkeypatch, reverse, container, tag_foreign
):
    files = {
        **_CLOCKS,
        "proto/clock.go": b"//go:build linux\n\n" + _CLOCKS["proto/clock.go"],
        "other/other.go": b"package other\ntype Clock struct{Timer}\ntype Wall struct{}\nfunc (Wall) Tick(){}\ntype Timer struct{}\nfunc (Timer) Tick(){}\n",
        "proto/use_test.go": b"""package proto
import "example.com/m/other"
type Wall struct{}
func (Wall) Tick() {}
type Timer struct{}
func (Timer) Tick() {}
func Imported(c other.Clock) { c.Tick() }
""",
    }
    if tag_foreign:
        files["proto/clock.go"] = _CLOCKS["proto/clock.go"]
        files["other/other.go"] = b"// +build linux\n\n" + files["other/other.go"]
    if container:
        files = {
            p: t.replace(b"struct{Wall}", b"[]Wall")
            .replace(b"struct{Timer}", b"[]Timer")
            .replace(b"c.Tick()", b"c[0].Tick()")
            for p, t in files.items()
        }
    pf, table, ctx = await _lane(monkeypatch, files, reverse=reverse)
    edges, _ = extract_edges_and_misses(pf, table, lane_context=ctx)
    assert [(e.to_qualified_name, e.confidence) for e in edges if e.edge_kind == "calls"] == [
        ("other.other::Timer::Tick", 0.9)
    ]


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize(
    ("decl", "call"),
    [
        (b"= Middle", b"c"),
        (b"struct{Middle}", b"c"),
        (b"[]Middle", b"c[0]"),
        (b"struct{item Middle}", b"c.item"),
    ],
)
@pytest.mark.parametrize("in_caller", [False, True])
async def test_a_tagged_receiver_cannot_inherit_a_sibling_import(
    monkeypatch, reverse, decl, call, in_caller
):
    files = {
        "go.mod": _FILES["go.mod"],
        "proto/clock.go": b"//go:build linux\n\npackage proto\ntype Clock " + decl + b"\n",
        "proto/other.go": b'package proto\nimport lib "example.com/m/real"\ntype Middle = lib.Detail\n',
        "proto/use_test.go": b"""package proto
import lib "example.com/m/wrong"
func read(c Clock,x Middle) { lib.Touch(); recv.Tick() }
""".replace(b"recv", call),
        "real/data.go": b"package real\ntype Detail struct{}\nfunc (Detail) Tick(){}",
        "wrong/data.go": b"package wrong\ntype Detail struct{}\nfunc (Detail) Tick(){}\nfunc Touch(){}",
    }
    if in_caller:
        del files["proto/clock.go"]
        files["proto/use_test.go"] = (
            b"//go:build linux\n\n" + files["proto/use_test.go"] + b"\ntype Clock " + decl + b"\n"
        )
    pf, table, ctx = await _lane(monkeypatch, files, reverse=reverse)
    edges, _ = extract_edges_and_misses(pf, table, lane_context=ctx)
    assert [e.to_qualified_name for e in edges if e.edge_kind == "calls"] == ["wrong.wrong::Touch"]


@pytest.mark.parametrize("reverse", [False, True])
async def test_foreign_struct_cannot_supply_embeds_for_a_local_interface(monkeypatch, reverse):
    files = {
        **_CLOCKS,
        "proto/clock.go": b"// +build linux\n\npackage proto\ntype Event interface{Tick()}\ntype Clock interface{Event}\n",
        "other/types.go": b"package other\ntype Clock struct{Timer}\ntype Timer struct{}\nfunc (Timer) Tick(){}\n",
    }
    pf, table, ctx = await _lane(monkeypatch, files, reverse=reverse)
    assert {k for _, _, k in table["Clock"]} == {"interface", "struct"}
    edges, _ = extract_edges_and_misses(pf, table, lane_context=ctx)
    assert not [e for e in edges if e.edge_kind == "calls"]


@pytest.mark.parametrize("scope", ["example.com/m/proto", "example.com.m.proto"])
def test_joined_type_uses_the_parser_owner_without_changing_the_row(scope):
    from server.code.app.index.ingest_edges import _go_receiver_rows

    parsed, table, _ = _module(
        {**_CLOCKS, "proto/clock.go": b"//go:build linux\n\n" + _CLOCKS["proto/clock.go"]}
    )
    item = next(s for s in parsed["proto/clock.go"].symbols if s.kind == "struct")
    qn = scope + "::Clock"
    scip = symbol_id(qn, "")
    table["Clock"].append((scip, qn, item.kind))
    parser = dict(asdict(item), symbol_id=item.id, tier="treesitter")
    compiler = dict(parser, qualified_name=qn, tier="scip", signature="", symbol_id=scip)
    joined = _prefer_scip([parser, compiler])
    assert len(joined) == 1 and joined[0]["parser_name"] == item.qualified_name
    sigs, rows = _go_receiver_rows(parsed["proto/use_test.go"], table, joined, "proto.proto", {})
    assert sigs == {scip: "type Clock struct{+Wall}"}
    assert [r["qualified_name"] for r in rows] == [item.qualified_name]
    assert joined[0]["qualified_name"] == qn


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize(
    ("receiver", "returns"),
    [
        ("other.Clock{}", {}),
        ("new(other.Clock)", {}),
        ("value.(other.Clock)", {}),
        ("other.NewClock()", {"other.NewClock": "Clock"}),
    ],
)
async def test_an_unused_parameter_does_not_type_an_imported_receiver(
    monkeypatch, reverse, receiver, returns
):
    files = {
        **_CLOCKS,
        "proto/clock.go": b"//go:build linux\n\n" + _CLOCKS["proto/clock.go"],
        "proto/use_test.go": b"""package proto
import "example.com/m/other"
func Attach(c Clock){}
func Imported(value any) { recv.Tick() }
""".replace(b"recv", receiver.encode()),
        "other/other.go": b"""package other
type Clock struct{Timer}
type Timer struct{}
func (Timer) Tick(){}
type Wall struct{}
func (Wall) Tick(){}
func NewClock() Clock {return Clock{}}
""",
    }
    pf, table, ctx = await _lane(monkeypatch, files, reverse=reverse)
    edges, _ = extract_edges_and_misses(pf, table, None, returns, ctx)
    ticks = [e.to_qualified_name for e in edges if e.to_qualified_name.endswith("::Tick")]
    if returns:
        # A return type may arrive after the receiver rows. Neither scope is proven.
        assert ticks in ([], ["other.other::Timer::Tick"])
    else:
        assert ticks == ["other.other::Timer::Tick"]


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("link", [b"= Middle", b"struct{Middle}"])
async def test_a_sibling_alias_cannot_inherit_an_import_through_the_caller(
    monkeypatch, reverse, link
):
    files = {
        "go.mod": _FILES["go.mod"],
        "proto/clock.go": b"//go:build linux\n\npackage proto\ntype Clock = Mid\n",
        "proto/other.go": b'package proto\nimport lib "example.com/m/real"\ntype Middle = lib.Detail\n',
        "proto/use_test.go": b"""package proto
import lib "example.com/m/wrong"
type Mid %s
func read(c Clock,x Middle) { lib.Touch(); c.Tick() }
"""
        % link,
        "real/data.go": b"package real\ntype Detail struct{}\nfunc (Detail) Tick(){}",
        "wrong/data.go": b"package wrong\ntype Detail struct{}\nfunc (Detail) Tick(){}\nfunc Touch(){}",
    }
    pf, table, ctx = await _lane(monkeypatch, files, reverse=reverse)
    edges, _ = extract_edges_and_misses(pf, table, lane_context=ctx)
    assert [e.to_qualified_name for e in edges if e.edge_kind == "calls"] == ["wrong.wrong::Touch"]


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("link", [b"= Middle", b"struct{Middle}"])
@pytest.mark.parametrize("other", [False, True])
async def test_a_tagged_receiver_keeps_the_package_of_its_untagged_dependency(
    monkeypatch, reverse, link, other
):
    files = {
        **_CLOCKS,
        "proto/clock.go": b"//go:build linux\n\npackage proto\ntype Clock " + link + b"\n",
        "proto/middle.go": b"package proto\ntype Middle struct{Wall}\n",
        "other/types.go": b"package other\ntype Middle struct{Timer}\ntype Timer struct{}\nfunc (Timer) Tick(){}\n",
    }
    caller = _CLOCKS["proto/use_test.go"]
    if other:
        caller = caller.replace(b"package proto", b'package proto\nimport "example.com/m/other"')
        caller += b"func imported(v other.Middle) {v.Tick()}\n"
    else:
        caller = caller.replace(b"c Clock", b"c Clock, x Middle")
    files["proto/use_test.go"] = caller
    pf, table, ctx = await _lane(monkeypatch, files, reverse=reverse)
    edges, _ = extract_edges_and_misses(pf, table, lane_context=ctx)
    actual = {(e.from_qualified_name, e.to_qualified_name) for e in edges if e.edge_kind == "calls"}
    expected = {("proto.proto::read", "proto.proto::Wall::Tick")}
    if other:
        assert actual <= expected | {("proto.proto::imported", "other.other::Timer::Tick")}
    else:
        assert actual == expected


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("imported", [False, True])
async def test_a_package_call_keeps_the_receiver_package_known(monkeypatch, reverse, imported):
    files = {
        **_CLOCKS,
        "proto/clock.go": b"//go:build linux\n\n" + _CLOCKS["proto/clock.go"],
        "proto/use_test.go": b"""package proto
import lib "example.com/m/other"
type Wall struct{}
func (Wall) Tick() {}
type Timer struct{}
func (Timer) Tick() {}
func read(c %s) { lib.Touch(); c.Tick() }
"""
        % (b"lib.Clock" if imported else b"Clock"),
        "other/other.go": b"""package other
type Clock struct{Timer}
type Timer struct{}
func (Timer) Tick(){}
type Wall struct{}
func (Wall) Tick(){}
func Touch(){}
""",
    }
    pf, table, ctx = await _lane(monkeypatch, files, reverse=reverse)
    edges, _ = extract_edges_and_misses(pf, table, lane_context=ctx)
    assert [e.to_qualified_name for e in edges if e.edge_kind == "calls"] == [
        "other.other::Touch",
        "other.other::Timer::Tick" if imported else "proto.proto::Wall::Tick",
    ]


@pytest.mark.parametrize("binding,owner", [(b"makeOne()", ""), (b"Clock{}", "Clock")])
def test_a_shadowed_import_stays_a_value_receiver(binding, owner):
    from server.code.domain.extract.go_receivers import receiver_types

    pf = parse_file(
        "proto/use.go",
        b"""package proto
import lib "example.com/m/other"
func read() { lib.Touch(); lib := %s; lib.Tick() }
"""
        % binding,
    )
    assert receiver_types(pf, GoReceiverTyper(pf)) == {owner}


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize(
    "declaration,receiver",
    [
        (b"type Clock struct{item lib.Detail}", b"c.item"),
        (b"type Clock struct{}\nvar Main lib.Detail", b"Main"),
        (b"type Clock []lib.Detail\nfunc (Clock) Tick() {}", b"c[0]"),
        (b"type Clock = lib.Detail", b"c"),
        (b"type Clock struct{lib.Detail}", b"c"),
    ],
)
@pytest.mark.parametrize("header", [b"", b"//go:build linux\n\n", b"// +build linux\n\n"])
async def test_an_imported_receiver_cannot_expose_an_unrelated_local_method(
    monkeypatch, reverse, declaration, receiver, header
):
    files = {
        "go.mod": _FILES["go.mod"],
        "proto/clock.go": header
        + b'package proto\nimport lib "example.com/m/real"\n'
        + declaration,
        "proto/use_test.go": (b"" if header else b"//go:build linux\n\n")
        + b"""package proto
import lib "example.com/m/real"
type Wall struct{}
func (Wall) Tick() {}
func read(c Clock) { lib.Touch(); %s.Tick() }
"""
        % receiver,
        "real/data.go": b"package real\ntype Detail struct{}\nfunc (Detail) Tick(){}\nfunc Touch() {}",
    }
    pf, table, ctx = await _lane(monkeypatch, files, reverse=reverse)
    edges, _ = extract_edges_and_misses(pf, table, lane_context=ctx)
    calls = [(e.to_qualified_name, e.confidence) for e in edges if e.edge_kind == "calls"]
    # Without a trusted import map, a tagged sibling supplies no package proof.
    expected = [("real.real::Touch", 1.0)]
    if not header:
        expected.append(("real.real::Detail::Tick", 0.9))
    assert calls == expected


@pytest.mark.parametrize("reverse", [True, False])
@pytest.mark.parametrize("both", [False, True])
async def test_a_named_collection_keeps_its_own_element_type(monkeypatch, reverse, both):
    foreign = b"""//go:build linux

package other
type ErrorList struct{}
func (ErrorList) Error() string {return ""}
"""
    if both:
        foreign = (
            foreign.replace(b"struct{}", b"[]Fault")
            + b"""
type Fault struct{}
func (Fault) Error() string {return ""}
"""
        )
    files = {
        "go.mod": _FILES["go.mod"],
        "proto/clock.go": b"""package proto
type ErrorList []Detail
func (ErrorList) Error() string {return ""}
""",
        "other/other.go": foreign,
        "proto/use_test.go": b"""package proto
import "example.com/m/other"
type Detail struct{}
func (Detail) Error() string {return ""}
func read(c ErrorList) string {return c[0].Error()}
func imported(c other.ErrorList) string {return %s.Error()}
"""
        % (b"c[0]" if both else b"c"),
    }
    pf, table, ctx = await _lane(monkeypatch, files, reverse=reverse)
    edges, _ = extract_edges_and_misses(pf, table, lane_context=ctx)
    owner = "Fault" if both else "ErrorList"
    assert [(e.to_qualified_name, e.confidence) for e in edges if e.edge_kind == "calls"] == [
        ("proto.proto::Detail::Error", 0.9),
        (f"other.other::{owner}::Error", 0.9),
    ]


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("missing", [False, True])
@pytest.mark.parametrize("conflict", [False, True])
@pytest.mark.parametrize(
    ("declaration", "receiver", "arg"),
    [
        (b"var Main Detail", b"Main", b""),
        (b"const Main Detail = 1", b"Main", b""),
        (b"type Clock struct{item Detail}", b"c.item", b"c Clock"),
        (b"type Clock []Detail", b"c[0]", b"c Clock"),
    ],
)
async def test_competing_build_ids_preserve_only_a_proven_receiver(
    monkeypatch, reverse, missing, conflict, declaration, receiver, arg
):
    second = declaration.replace(b"Detail", b"Timer") if conflict else declaration
    files = {
        "go.mod": _FILES["go.mod"],
        "proto/clock.go": b"// +build linux\n\npackage proto\n" + declaration,
        "proto/other.go": b"// +build !linux\n\npackage proto\n" + second,
        "proto/detail.go": b"""package proto
type Detail int
func (Detail) Tick() {}
type Timer int
func (Timer) Tick() {}
""",
        "proto/use_test.go": b"""package proto
type Wall int
func (Wall) Tick() {}
func read(%s) { %s.Tick() }
"""
        % (arg, receiver),
    }
    if receiver == b"c[0]":
        files["proto/detail.go"] += b"func (Clock) Tick() {}\n"
    omit = "proto/other.go" if missing else ""
    pf, table, ctx = await _lane(monkeypatch, files, reverse=reverse, omit=omit)
    edges, _ = extract_edges_and_misses(pf, table, lane_context=ctx)
    expected = [] if missing or conflict else [("proto.proto::Detail::Tick", 0.9)]
    assert [
        (e.to_qualified_name, e.confidence) for e in edges if e.edge_kind == "calls"
    ] == expected


@pytest.mark.parametrize("reverse", [False, True])
async def test_the_imported_fields_package_does_not_type_a_local_promoted_field(
    monkeypatch, reverse
):
    files = {
        "go.mod": _FILES["go.mod"],
        "proto/use_test.go": b"""package proto
import "example.com/m/other"
type Clock struct{Inner}
type Inner struct{Item Wall}
type Wall struct{}
func (Wall) Tick() {}
type Timer struct{}
func (Timer) Tick() {}
func read(c Clock) { c.Item.Tick() }
func imported(c other.Clock) { c.Item.Tick() }
""",
        "other/other.go": b"""//go:build linux

package other
type Clock struct{Item Timer}
type Timer struct{}
func (Timer) Tick(){}
""",
    }
    pf, table, ctx = await _lane(monkeypatch, files, reverse=reverse)
    edges, _ = extract_edges_and_misses(pf, table, lane_context=ctx)
    calls = {(e.from_qualified_name, e.to_qualified_name) for e in edges if e.edge_kind == "calls"}
    assert ("proto.proto::imported", "other.other::Timer::Tick") in calls
    assert calls <= {
        ("proto.proto::read", "proto.proto::Wall::Tick"),
        ("proto.proto::imported", "other.other::Timer::Tick"),
    }


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("name", [b"entry", b"Entry"])
@pytest.mark.parametrize(
    "declaration,receiver",
    [(b"[]entry", b"c[0]"), (b"struct{Item entry}", b"c.Item")],
)
async def test_a_method_on_an_unexported_type_keeps_the_imports_scope(
    monkeypatch, reverse, name, declaration, receiver
):
    files = {
        "go.mod": _FILES["go.mod"],
        "other/other.go": b"""//go:build linux

package other
type List %s
type entry struct{}
func (entry) Tick(){}
"""
        % declaration,
        "proto/use_test.go": b"""package proto
import "example.com/m/other"
type entry struct{}
func (entry) Tick(){}
func read(c other.List) { %s.Tick() }
"""
        % receiver,
    }
    files = {path: data.replace(b"entry", name) for path, data in files.items()}
    pf, table, ctx = await _lane(monkeypatch, files, reverse=reverse)
    edges, _ = extract_edges_and_misses(pf, table, lane_context=ctx)
    assert [(e.to_qualified_name, e.confidence) for e in edges if e.edge_kind == "calls"] == [
        (f"other.other::{name.decode()}::Tick", 0.9)
    ]


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize(
    "shape,call,other",
    [
        (b"struct{Item lib.Detail}", b"c.Item", b"struct{Item int}"),
        (b"[]lib.Detail", b"c[0]", b"struct{Item int}"),
        (b"[]lib.Detail", b"c[0]", b"[]int"),
    ],
)
async def test_binding_a_collision_cannot_make_a_sibling_import_visible(
    monkeypatch, reverse, shape, call, other
):
    files = {
        "go.mod": _FILES["go.mod"],
        "proto/clock.go": b'package proto\nimport lib "example.com/m/real"\ntype Clock ' + shape,
        "proto/use_test.go": b"""package proto
import lib "example.com/m/wrong"
func read(c Clock) { lib.Touch(); %s.Tick() }
"""
        % call,
        "other/types.go": b"package other\ntype Clock " + other,
        "real/data.go": b"package real\ntype Detail struct{}\nfunc (Detail) Tick(){}",
        "wrong/data.go": b"package wrong\ntype Detail struct{}\nfunc (Detail) Tick(){}\nfunc Touch(){}",
    }
    pf, table, ctx = await _lane(monkeypatch, files, reverse=reverse)
    edges, _ = extract_edges_and_misses(pf, table, lane_context=ctx)
    assert [e.to_qualified_name for e in edges if e.edge_kind == "calls"] == ["wrong.wrong::Touch"]
