"""A receiver that is itself a call (`Conn(t).Do()`,
`(&ColStr{}).Array().Append()`) is typed by the callee's return; a package
written by its clause (`ch` for `…/ch-go`) is a known alias; an alias target
in a package the file does not import is placed by clause."""

from __future__ import annotations

import pytest

from server.code.app.index.ingest_parse import parse_file
from server.code.domain.extract.edges_treesitter import (
    callee_targets,
    collect_call_names,
    extract_edges_and_misses,
)
from server.code.domain.extract.go_implementors import (
    candidate_method_keys,
    go_clauses_of,
    struct_embeds,
    type_alias_target,
)
from server.code.domain.extract.go_receivers import (
    GoReceiverTyper,
    factory_receivers,
    go_value_spelling,
    verified_method_keys,
)
from server.code.domain.extract.lang_go import go_module_index, go_package_context
from server.code.domain.extract.name_scope import gate_name_table


def test_value_spelling_covers_every_receiver_form() -> None:
    pf = parse_file(
        "p/a.go",
        b"""package p
func f(x any, c Cols) {
	a.store.Get()
	c[0].Time()
	(&T{}).M()
	x.(*st.T).M()
	new(proto.Col).M()
	Conn(t).Do()
	table.Block().Encode()
	Kind(3).String()
	NewArray[T]().Append()
	g()()
}
""",
    )
    seen: list[str] = []

    def walk(node) -> None:
        for ch in node.named_children:
            if ch.type == "call_expression":
                fn = ch.child_by_field_name("function")
                if fn is not None and fn.type == "selector_expression":
                    seen.append(go_value_spelling(fn.child_by_field_name("operand"), pf.source))
            walk(ch)

    walk(pf.tree.root_node)
    assert seen == [
        "a.store",
        "c[]",
        "T{}",
        "st.T{}",
        "new(proto.Col)",
        "Conn()",
        "table.Block()",
        "table",  # the outer call's receiver, then the inner call's own
        "Kind()",
        "NewArray()",
    ]


_FILES = {
    "go.mod": b"module example.com/ch-go\n",
    "client.go": (
        b"package ch\ntype Client struct{}\nfunc (c *Client) Do() {}\nfunc (c *Client) Ping() {}\n"
        b"func Dial() *Client { return nil }\n"
    ),
    "client_test.go": b"package ch\nfunc Conn(t any) *Client { return nil }\n",
    "chpool/pool.go": b"package chpool\ntype Client struct{}\nfunc (c *Client) Do() {}\n",
    "proto/col.go": (
        b"package proto\ntype ColStr struct{}\nfunc (c *ColStr) Array() *ColArr { return nil }\n"
        b"type ColArr struct{}\nfunc (c *ColArr) Append(v any) {}\n"
        b"type Other struct{}\nfunc (o *Other) Append(v any) {}\n"
    ),
    "query_test.go": (
        b'package ch\nimport "example.com/ch-go/proto"\nfunc use(t any) {\n'
        b"\tConn(t).Do()\n"  # 4: a call receiver, same-package helper
        b"\tcol := (&proto.ColStr{}).Array()\n"  # 5
        b"\tcol.Append(1)\n"  # 6: typed through the literal-receiver call's return
        b"}\n"
    ),
    # the package is written by its clause `ch`, not the path element `ch_go`
    "cmd/tool/main.go": (
        b'package main\nimport "example.com/ch-go"\nfunc main() {\n'
        b"\tc := ch.Dial()\n"  # 4
        b"\tc.Do()\n"  # 5: ch's Client::Do, not chpool's
        b"\tch.Dial().Ping()\n"  # 6: a qualified call receiver
        b"}\n"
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


def _derive(parsed, table, index, path):
    pf = parsed[path]
    packages = go_package_context(pf, index)
    candidates = factory_receivers(pf, table)
    verified = verified_method_keys(
        pf,
        [
            dict(
                qualified_name=s.qualified_name,
                symbol_id=s.id,
                name=s.name,
                kind=s.kind,
                tier="treesitter",
                signature=s.signature,
                path=s.path,
            )
            for f in parsed.values()
            for s in f.symbols
        ],
    )
    ctx = {
        "go_packages": packages,
        "go_clauses": go_clauses_of(packages, table),
        "go_method_sigs": {},
        "go_type_elems": {site: t for site, (t, key) in candidates.items() if key in verified},
    }
    returns = {
        s.qualified_name: s.return_type for f in parsed.values() for s in f.symbols if s.return_type
    }
    targets = callee_targets(pf, table, ctx)
    callee_returns = {c: returns[q] for c, q in targets.items() if q in returns}
    edges, misses = extract_edges_and_misses(pf, table, None, callee_returns or None, ctx)
    return ctx, targets, callee_returns, edges, misses


def test_a_call_receiver_is_typed_by_the_callees_return() -> None:
    parsed, table, index = _module()
    _ctx, targets, callee_returns, edges, misses = _derive(parsed, table, index, "query_test.go")
    assert targets["Conn"] == "/.ch::Conn" and callee_returns["Conn"] == "Client"
    assert targets["proto.ColStr{}.Array"] == "proto.proto::ColStr::Array"  # the shared spelling
    assert {(e.line, e.to_qualified_name, e.confidence) for e in edges} >= {
        (4, "/.ch::Client::Do", 0.9),  # Conn(t).Do(): ch's, not chpool's
        (6, "proto.proto::ColArr::Append", 0.9),  # col := (&proto.ColStr{}).Array()
    }
    assert [m.callee_name for m in misses] == []


def test_a_same_file_factory_binds_the_next_method_on_its_result() -> None:
    files = {
        "go.mod": b"module example.com/print\n",
        "printer.go": b"""package print
type Printer struct{}
func (p *Printer) Print(text string) int { return p.Page().Text(text).Flush() }
func (p *Printer) Text(text string) *Page { return p.Page().Text(text) }
func (p *Printer) Draw(draw Draw) *Page { return p.Page().Draw(draw) }
func (p *Printer) Page() *Page { return &Page{} }
""",
        "page.go": b"""package print
type Page struct{}
type Draw func(*Page)
func (p *Page) Text(text string) *Page { return p }
func (p *Page) Draw(draw Draw) *Page { draw(p); return p }
func (p *Page) Flush() int { return 0 }
""",
        "other/page.go": b"""package other
type Page struct{}
func (p *Page) Text(text string) *Page { return p }
""",
    }
    parsed, table, index = _module(files)
    _, targets, _, edges, misses = _derive(parsed, table, index, "printer.go")
    assert "p.Page" not in targets  # the signature is in this file
    assert {(e.line, e.to_qualified_name, e.confidence) for e in edges} == {
        (3, "/.print::Printer::Page", 0.9),
        (3, "/.print::Page::Text", 0.9),
        (3, "/.print::Page::Flush", 0.6),
        (4, "/.print::Printer::Page", 0.9),
        (4, "/.print::Page::Text", 0.9),
        (5, "/.print::Printer::Page", 0.9),
        (5, "/.print::Page::Draw", 0.9),
    }
    assert not misses


def test_factory_results_belong_to_the_declared_owner_at_each_call() -> None:
    pf = parse_file(
        "codec.go",
        b"""package codec
func (c Encoder) New() *Writer { return nil }
func (c Decoder) New() Reader { return Reader{} }
func (c Encoder) Reset() { c.New().Reset() }
func (c Decoder) Reset() { c.New().Reset() }
func New() *Unrelated { return nil }
""",
    )
    typer = GoReceiverTyper(pf)
    table = {
        "Reset": [
            ("r", "/.codec::Reader::Reset", "function"),
            ("w", "/.codec::Writer::Reset", "function"),
        ]
    }
    typer.type_elems.update({site: t for site, (t, key) in factory_receivers(pf, table).items()})
    assert typer.type_of(4, "c.New()") == "Writer"
    assert typer.type_of(5, "c.New()") == "Reader"
    assert typer.type_of(0, "c.New()") == ""
    assert typer.type_of(5, "New()") == "Unrelated"


@pytest.mark.parametrize("declaration", ["type Sheet struct{Good}", "type Sheet = Good"])
@pytest.mark.parametrize(
    "attach",
    ["none", "local", "imported", "call", "other_import", "mixed", "touch", "return_value"],
)
@pytest.mark.parametrize("foreign_first", [False, True])
def test_factory_result_can_use_only_its_packages_embeds_and_aliases(
    declaration, attach, foreign_first
) -> None:
    prefix = (
        b'import "example.com/print/other"\n'
        if attach in ("imported", "call", "mixed", "touch", "return_value")
        else b""
    )
    if attach == "other_import":
        prefix = b'import "fmt"\n'
    files = {
        "go.mod": b"module example.com/print\n",
        "printer.go": b"package print\n"
        + prefix
        + b"""type Printer struct{}
func (p *Printer) Print() int { return p.Page().Flush() }
func (p *Printer) Page() *Sheet { return &Sheet{} }
type Good struct{}
func (Good) Flush() int { return 0 }
""",
        "other/page.go": b"""package other
type Bad struct{}
type Sheet struct{Bad}
func (Bad) Flush() int { return 2 }
""",
        "page.go": f"package print\n{declaration}\ntype Bad struct{{}}\nfunc (Bad) Flush() int {{ return 1 }}\n".encode(),
    }
    if attach == "local":
        files["printer.go"] += b"func (p *Printer) Attach(x Sheet) {}\n"
    if attach == "other_import":
        files["printer.go"] += b"func Attach(x *Sheet) int { fmt.Println(x); return x.Flush() }\n"
    if attach == "imported":
        files["printer.go"] += b"func Attach(x other.Sheet) int { return x.Flush() }\n"
    if attach == "call":
        files["printer.go"] += b"func Attach() int { return other.New().Flush() }\n"
        files["other/page.go"] += b"""type Good struct{}
func (Good) Flush() int { return 3 }
func New() *Sheet { return &Sheet{} }
"""
    if attach == "mixed":
        files["printer.go"] += b"""func Attach(x *Sheet) int { return x.Flush() }
func Load() int { return other.New().Flush() }
"""
        files["other/page.go"] = b"""package other
type Sheet struct{Remote}
type Remote struct{}
func (Remote) Flush() int { return 2 }
func New() Sheet { return Sheet{} }
"""
    if attach in ("touch", "return_value"):
        files["printer.go"] += b"func Attach(x *Sheet) int { return x.Flush() }\n"
        files["printer.go"] += (
            b"func Load() { other.Touch() }\n"
            if attach == "touch"
            else b"func Load() { other.Touch().Clean() }\n"
        )
        files["other/page.go"] += (
            b"type Pad struct{}\nfunc (Pad) Clean() {}\nfunc Touch() Pad {return Pad{}}\n"
        )
    if not foreign_first:
        files = dict(reversed(list(files.items())))
    parsed, table, index = _module(files)
    pf = parsed["printer.go"]
    names = collect_call_names(pf)
    rows = {s.id: s for f in parsed.values() for s in f.symbols}
    table = {name: entries for name, entries in table.items() if name in names}
    keys = candidate_method_keys(pf, table)
    ctx = {
        "go_packages": go_package_context(pf, index),
        "go_struct_embeds": {
            q: struct_embeds(rows[k].signature) for q, k in keys if rows[k].kind == "struct"
        },
        "go_type_aliases": {
            q: type_alias_target(rows[k].signature) for q, k in keys if rows[k].kind == "type"
        },
    }
    returns = {"other.New": "Sheet"} if attach in ("call", "mixed") else None
    if attach == "return_value":
        returns = {"other.Touch": "Pad"}
    # None of these results declares Flush directly. An alias or an embed
    # cannot establish a new factory binding or change the existing lookups.
    assert not factory_receivers(pf, table)
    if attach == "none":
        assert keys == []
    if attach in ("other_import", "local", "touch", "return_value"):
        assert {qn for qn, _ in keys} >= {"/.print::Sheet", "other.other::Sheet"}
    edges, _ = extract_edges_and_misses(pf, table, None, returns, ctx)
    if attach == "imported":
        assert any(e.line == 8 and e.to_qualified_name == "other.other::Bad::Flush" for e in edges)
    if attach == "mixed":
        assert any(
            e.line == 9 and e.to_qualified_name == "other.other::Remote::Flush" for e in edges
        )


@pytest.mark.parametrize("prefix", ["", "defer ", "go "])
async def test_factory_is_verified_on_the_result_type(monkeypatch, prefix):
    from server.code.app.index import ingest_edges

    source = f"""package print
type Printer struct{{}}
func (p Printer) Flush() {{ {prefix}p.Next().Flush() }}
func (p Printer) Next() *Page {{return nil}}
"""
    parsed, table, index = _module(
        {
            "go.mod": b"module example.com/print",
            "printer.go": source.encode(),
            "page.go": b"package print\ntype Page struct{}\nfunc (Page) Flush() {}\n",
        }
    )
    pf = parsed["printer.go"]

    async def modules(*args):
        return index

    monkeypatch.setattr(ingest_edges, "_go_module_index", modules)
    method = next(s for s in parsed["page.go"].symbols if s.name == "Flush")

    class Repo:
        async def symbols_by_keys(self, org, ns, keys, *, independent=()):
            assert keys == [(method.qualified_name, method.id)]
            return [
                dict(
                    qualified_name=method.qualified_name,
                    name=method.name,
                    symbol_id=method.id,
                    tier="treesitter",
                    kind=method.kind,
                    path=method.path,
                    signature=method.signature,
                )
            ]

    ctx = await ingest_edges._go_lane_context(Repo(), "o", "n", pf, table)
    assert "go_method_sigs" not in ctx
    assert ctx["go_type_elems"] == {(3, "p.Next()"): "Page"}
    edges, _ = extract_edges_and_misses(pf, table, None, None, ctx)
    assert {(e.to_qualified_name, e.confidence) for e in edges if e.line == 3} == {
        ("/.print::Printer::Next", 0.9),
        ("/.print::Page::Flush", 0.9),
    }
    table["Flush"].append(("extra", "/.print::Page::Flush", "function"))
    assert not factory_receivers(pf, table)


async def test_factory_lookup_preserves_a_field_on_the_same_line_as_a_compiler_method(monkeypatch):
    from server.code.app.index import ingest_edges
    from server.code.store.index import CodeRepo

    parsed, table, index = _module(
        {
            "go.mod": b"module example.com/print",
            "printer.go": b"""package print
type Printer struct{}
func (p Printer) Print(){ p.Next().Flush() }
func (p Printer) Next() *Page { return &Page{} }
func (p Printer) Load(r Registry){ r.Flush.Run() }
func (p Printer) Run(){}
""",
            "other.go": b"""package print
type Page struct{}
type Detail struct{}
type Registry struct{Flush Detail};func (Page) Flush(){}
func (Detail) Run(){}
""",
        }
    )

    async def modules(*args):
        return index

    monkeypatch.setattr(ingest_edges, "_go_module_index", modules)

    class CH:
        calls = 0

        async def query_all(self, sql, params):
            self.calls += 1
            assert "FROM loom.code_symbols FINAL" in sql
            keys = {tuple(k) for k in params["keys"]}
            assert {qn for qn, _ in keys if qn.endswith("::Flush")} == {
                "/.print::Page::Flush",
                "/.print::Registry::Flush",
            }
            rows = []
            for s in parsed["other.go"].symbols:
                if (s.qualified_name, s.id) not in keys:
                    continue
                row = dict(
                    qualified_name=s.qualified_name,
                    symbol_id=s.id,
                    name=s.name,
                    kind=s.kind,
                    signature=s.signature,
                    path=s.path,
                    start_line=s.start_line,
                    end_line=s.end_line,
                    tier="treesitter",
                )
                rows.append(row)
                if s.qualified_name == "/.print::Page::Flush":
                    rows.append({**row, "tier": "scip"})
            return rows

    pf = parsed["printer.go"]
    store = CH()
    ctx = await ingest_edges._go_lane_context(CodeRepo(store), "o", "n", pf, table)
    assert store.calls == 1
    edges, _ = extract_edges_and_misses(pf, table, None, None, ctx)
    assert {(e.to_qualified_name, e.confidence) for e in edges if e.line == 5} == {
        ("/.print::Detail::Run", 0.9)
    }


@pytest.mark.parametrize(
    "factory,use",
    [
        ("func (d Decoder) New() *Reader", "c.New().Reset()"),
        ("func (c Encoder) New(size int) *Reader", "c.New(3).Reset()"),
        ("func (c Encoder) New() *Reader", "c.New(3).Reset()"),
        ("func (c Encoder) New() (*Reader, error)", "c.New().Reset()"),
        ("func (c Encoder) New() []Reader", "c.New().Reset()"),
        ("func (c Encoder) New() *ext.Reader", "c.New().Reset()"),
        ('import . "example.com/ext"\nfunc (c Encoder) New() *Reader', "c.New().Reset()"),
        ("func (c Encoder) New() *Reader", "other.New().Reset()"),
        ("func (c Encoder) New() *Reader", "{ c := other; c.New().Reset() }"),
        ("func (c Encoder) New() *Reader", "if ok { c := other; c.New().Reset() }"),
        ("func (c Encoder) New() *Reader", "func(c Decoder) { c.New().Reset() }(other)"),
        (
            "func (c Encoder) New() *Reader",
            "c.New().Reset(); if ok { c := other; c.New().Reset() }",
        ),
        (
            "func (c Encoder) New() *Reader",
            "c.New().Reset(); if ok { c := other; (c.New()).Reset() }",
        ),
        ("func (c Encoder) New() *Reader\nfunc (c Encoder) New() *Writer", "c.New().Reset()"),
    ],
)
def test_factory_typing_needs_one_direct_proven_receiver_and_result(factory, use) -> None:
    source = f"package codec\n{factory}\nfunc (c Encoder) Reset() {{ {use} }}\n"
    pf = parse_file("codec.go", source.encode())
    table = {"Reset": [("r", "/.codec::Reader::Reset", "function")]}
    assert not factory_receivers(pf, table)


def test_a_package_is_known_by_its_clause() -> None:
    parsed, table, index = _module()
    ctx, targets, callee_returns, edges, misses = _derive(parsed, table, index, "cmd/tool/main.go")
    assert ctx["go_clauses"] == {"ch": "/"}  # the path element says ch_go; the clause says ch
    assert callee_returns["ch.Dial"] == "Client"
    typer = GoReceiverTyper(parsed["cmd/tool/main.go"], callee_returns)
    typer._import_aliases.update(ctx["go_clauses"])
    assert typer.type_of(5, "c") == "ch.Client"  # qualified by the clause alias
    assert {(e.line, e.to_qualified_name, e.confidence) for e in edges} >= {
        (4, "/.ch::Dial", 1.0),
        (5, "/.ch::Client::Do", 0.9),
        (6, "/.ch::Client::Ping", 0.9),  # ch.Dial().Ping(): a qualified call receiver
    }
    assert [m.callee_name for m in misses] == []


def test_an_alias_target_in_an_unimported_package_is_placed_by_clause() -> None:
    files = {
        "go.mod": b"module example.com/m\n",
        "dynamic.go": b'package root\nimport "example.com/m/lib/chcol"\ntype Dynamic = chcol.Dynamic\n',
        "lib/chcol/variant.go": (
            b'package chcol\ntype Variant struct{}\nfunc (v Variant) Type() string { return "" }\n'
            b"type Dynamic = Variant\n"
        ),
        "lib/column/dynamic.go": b'package column\ntype Dynamic struct{}\nfunc (d Dynamic) Type() string { return "" }\n',
        "tests/dyn_test.go": (
            b'package tests\nimport "example.com/m"\nfunc use(x any) {\n'
            b"\tx.(root.Dynamic).Type()\n"  # 4: root.Dynamic → chcol.Dynamic → Variant::Type
            b"}\n"
        ),
    }
    parsed = {p: parse_file(p, src) for p, src in files.items() if p.endswith(".go")}
    index = go_module_index({"go.mod": files["go.mod"].decode()})
    table: dict[str, list[tuple[str, str, str]]] = {}
    for pf in parsed.values():
        for s in pf.symbols:
            table.setdefault(s.name, []).append((s.id, s.qualified_name, s.kind))
    table = gate_name_table(table, "go")
    pf = parsed["tests/dyn_test.go"]
    packages = go_package_context(pf, index)
    aliases = {
        s.qualified_name: type_alias_target(s.signature)
        for f in parsed.values()
        for s in f.symbols
        if s.kind == "type" and type_alias_target(s.signature)
    }
    assert aliases == {"/.root::Dynamic": "chcol.Dynamic", "lib.chcol.chcol::Dynamic": "Variant"}
    ctx = {
        "go_packages": packages,
        "go_clauses": go_clauses_of(packages, table),
        "go_method_sigs": {},
        "go_type_aliases": aliases,
    }
    edges, misses = extract_edges_and_misses(pf, table, None, None, ctx)
    assert {(e.line, e.to_qualified_name, e.confidence) for e in edges} == {
        (4, "lib.chcol.chcol::Variant::Type", 0.9),  # never lib/column's Dynamic::Type
    }
    assert misses == []


@pytest.mark.parametrize("foreign_first", [False, True])
@pytest.mark.parametrize(
    "receiver,setup",
    [
        ("other.Sheet{}", ""),
        ("r.page", "type Registry struct{ page other.Sheet }"),
        ("Active", "var Active other.Sheet"),
    ],
)
async def test_local_factory_never_hides_an_imported_receiver(receiver, setup, foreign_first):
    from server.code.app.index import ingest_edges as ingest
    from server.code.app.index.ingest_stats import FileIngestStats

    files = {
        "go.mod": b"module example.com/print\n",
        "printer.go": b"""package print
import "example.com/print/other"
type Printer struct{}
func (p *Printer) Print() int { return p.Page().Flush() }
func (p *Printer) Page() *Sheet { return &Sheet{} }
type Good struct{}
func (Good) Flush() int { return 0 }
func Attach(x *Sheet) {}
"""
        + (f"func Load(r Registry) int {{other.Touch();return {receiver}.Flush()}}\n").encode(),
        "other/page.go": b"""package other
type Sheet struct{Remote}
type Remote struct{}
func (Remote) Flush() int {return 2}
func Touch() {}
""",
        "page.go": (
            'package print\nimport "example.com/print/other"\ntype Sheet struct{Good}\n'
            "type Bad struct{}\nfunc (Bad) Flush() int {return 1}\n" + setup + "\n"
        ).encode(),
    }
    if not setup:
        files["page.go"] = files["page.go"].replace(b'import "example.com/print/other"\n', b"")
    if receiver != "r.page":
        files["printer.go"] = files["printer.go"].replace(b"Load(r Registry)", b"Load()")
    parsed, table, _ = _module(files)
    definitions = {(s.qualified_name, s.id): s for f in parsed.values() for s in f.symbols}

    class Repo:
        async def live_paths_under(self, org, ns, prefix):
            return sorted(path for path in files if path.startswith(prefix))

        async def live_paths_named(self, org, ns, what):
            return [path for path in files if path.rsplit("/", 1)[-1] == what]

        async def live_paths_present(self, org, ns, wanted):
            return set(wanted).intersection(files)

        async def live_text_for_path(self, org, ns, path):
            return files[path].decode()

        async def name_candidates(self, org, ns, names):
            return {name: table[name] for name in names if name in table}

        async def symbols_by_keys(self, org, ns, keys, *, independent=()):
            return [
                dict(
                    qualified_name=qn,
                    symbol_id=sid,
                    name=s.name,
                    kind=s.kind,
                    signature=s.signature,
                )
                for qn, sid in sorted(keys, reverse=foreign_first)
                if (s := definitions.get((qn, sid)))
            ]

        async def return_types_for_qualified(self, org, ns, names):
            return {
                q: s.return_type
                for (q, _), s in definitions.items()
                if q in names and s.return_type
            }

    pf = parsed["printer.go"]
    stats = FileIngestStats(pf.path)
    edges, _ = await ingest._derive_edges(Repo(), "o", "ns", pf, pf.path, stats)
    assert not stats.error
    assert {
        e.to_qualified_name
        for e in edges
        if e.line == 9 and e.to_qualified_name.endswith("::Flush")
    } == {"other.other::Remote::Flush"}
    assert all(e.to_qualified_name != "/.print::Bad::Flush" for e in edges)


@pytest.mark.parametrize(
    "declaration", ["type Sheet = lib.Detail", "type Sheet struct{lib.Detail}"]
)
def test_factory_does_not_use_an_import_alias_from_the_wrong_file(declaration):
    parsed, table, _ = _module(
        {
            "go.mod": b"module example.com/print",
            "printer.go": b"""package print
import lib "example.com/print/tools"
type Printer struct{}
func (p *Printer) Print() int {lib.Touch();return p.Page().Flush()}
func (p *Printer) Page() *Sheet {return nil}
""",
            "page.go": (
                'package print\nimport lib "example.com/print/lib"\n' + declaration + "\n"
            ).encode(),
            "tools/dev.go": b"package tools\ntype Detail struct{}\nfunc (Detail) Flush() int{return 1}\nfunc Touch(){}\n",
            "lib/dev.go": b"package lib\ntype Detail struct{}\nfunc (Detail) Flush() int{return 2}\n",
        }
    )
    pf = parsed["printer.go"]
    assert not factory_receivers(pf, table)
    assert candidate_method_keys(pf, table) == []


@pytest.mark.parametrize("disclose", [True, False])
def test_a_factory_neither_adds_nor_removes_a_sibling_alias_target(disclose):
    parsed, table, _ = _module(
        {
            "go.mod": b"module example.com/print",
            "printer.go": b"""package print
type Printer struct{}
func (p *Printer) Print() int {return p.Page().Flush()}
func (p *Printer) Page() *Sheet {return nil}
func Load(x Imported) int {return x.Flush()}
"""
            + (b"func Attach(x *Sheet) int {return x.Flush()}\n" if disclose else b""),
            "page.go": b"""package print
import "example.com/print/other"
type Imported = other.Sheet
type Sheet struct{Good}
type Good struct{}
func (Good) Flush() int {return 1}
""",
            "other/core.go": b"""package other
type Sheet struct{Remote}
type Remote struct{}
func (Remote) Flush() int {return 2}
type Good struct{}
func (Good) Flush() int {return 4}
""",
        }
    )
    pf = parsed["printer.go"]
    names = collect_call_names(pf)
    table = {k: v for k, v in table.items() if k in names}
    assert not factory_receivers(pf, table)
    expected = {"/.print::Imported"}
    if disclose:
        expected |= {"/.print::Sheet", "other.other::Sheet"}
    assert {qn for qn, _ in candidate_method_keys(pf, table)} == expected


@pytest.mark.parametrize(
    "path",
    [
        "lib/forms/print.py",
        "lib.forms/types.go",
        "lib/forms/file_linux.go",
        "lib/forms/file_test.go",
        "lib/forms/_other.go",
        "",
    ],
)
async def test_method_name_alone_cannot_prove_the_declaration_path(monkeypatch, path):
    from server.code.app.index import ingest_edges

    pf = parse_file(
        "lib/forms/printer.go",
        b"""package print
type Printer struct{}
func (p Printer) Print(){p.Next().Flush()}
func (p Printer) Next() *Page {return nil}
""",
    )
    qn = "lib.forms.print::Page::Flush"
    table = {"Flush": [("wrong", qn, "function")]}

    async def modules(*args):
        return []

    monkeypatch.setattr(ingest_edges, "_go_module_index", modules)

    class Repo:
        async def symbols_by_keys(self, org, ns, keys, *, independent=()):
            assert keys == [(qn, "wrong")]
            return [
                dict(
                    tier="treesitter",
                    kind="function",
                    qualified_name=qn,
                    name="Flush",
                    symbol_id="wrong",
                    path=path,
                    signature="func (p Page) Flush()",
                )
            ]

    ctx = await ingest_edges._go_lane_context(Repo(), "o", "n", pf, table)
    assert not ctx.get("go_type_elems")
    table["Flush"].append(("bad", qn, "field"))
    assert not factory_receivers(pf, table)


@pytest.mark.parametrize("sibling", [False, True])
@pytest.mark.parametrize("competing", [False, True])
@pytest.mark.parametrize("wrapper", ["Print", "Flush"])
async def test_existing_direct_factory_method_keeps_its_confidence(
    monkeypatch, sibling, competing, wrapper
):
    from server.code.app.index import ingest_edges

    files = {
        "go.mod": b"module example.com/print\n",
        "printer.go": b"""package print
type Printer struct{}
type Page struct{}
func (p Printer) Print(){p.Next().Flush()}
func (p Printer) Next() *Page{return nil}
func (Page) Flush() {}
""",
    }
    files["printer.go"] = files["printer.go"].replace(b"Print()", wrapper.encode() + b"()")
    if sibling:
        files["sheet.go"] = b"package print\ntype Sheet struct{}\nfunc (Sheet) Flush(){}\n"
    if competing:
        files["printer.go"] += b"type Other struct{}\nfunc (Other) Flush(){}\n"
    parsed, table, index = _module(files)
    pf = parsed["printer.go"]

    async def modules(*args):
        return index

    monkeypatch.setattr(ingest_edges, "_go_module_index", modules)
    ctx = await ingest_edges._go_lane_context(object(), "o", "n", pf, table)
    edges, _ = extract_edges_and_misses(pf, table, None, None, ctx)
    assert {
        (e.to_qualified_name, e.confidence)
        for e in edges
        if e.line == 4 and e.to_qualified_name.endswith("::Flush")
    } == {("/.print::Page::Flush", 0.9 if competing else 1.0)}
