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
    GoCalleeReturns,
    GoReceiverTyper,
    go_value_spelling,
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
    ctx = {
        "go_packages": packages,
        "go_clauses": go_clauses_of(packages, table),
        "go_method_sigs": {},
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
    declaration, attach, foreign_first, monkeypatch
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
    keys = candidate_method_keys(pf, table, go_package_context(pf, index))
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
    returns = GoCalleeReturns(returns or {}, pf, ctx["go_struct_embeds"])
    edges, _ = extract_edges_and_misses(pf, table, None, returns, ctx)
    if attach == "mixed":
        assert GoReceiverTyper(pf, returns).type_of(4, "p.Page()") == ""
        assert {(e.line, e.to_qualified_name, e.confidence) for e in edges if e.line >= 8} >= {
            (8, "/.print::Good::Flush", 0.9),
            (9, "other.other::Remote::Flush", 0.9),
        }
        return
    if attach in ("touch", "return_value"):
        # Both packages embed a base on Sheet. The unscoped lookup must not
        # promote a different method on the strength of the factory.
        assert GoReceiverTyper(pf, returns).type_of(4, "p.Page()") == ""
        assert {
            (e.to_qualified_name, e.confidence)
            for e in edges
            if e.line == 4 and e.to_qualified_name.endswith("::Flush")
        } == {("/.print::Good::Flush", 1.0)}
        monkeypatch.setattr(GoReceiverTyper, "_bind_factories", lambda *_args: None)
        baseline, _ = extract_edges_and_misses(pf, table, None, returns, ctx)
        assert {(e.line, e.to_qualified_name, e.confidence) for e in edges} == {
            (e.line, e.to_qualified_name, e.confidence) for e in baseline
        }
        return
    if attach == "other_import":
        assert {
            (e.line, e.to_qualified_name, e.confidence)
            for e in edges
            if e.to_qualified_name.endswith("::Flush")
        } == {
            (4, "/.print::Good::Flush", 0.9),
            (8, "/.print::Good::Flush", 0.9),
        }
        return
    if attach == "call":
        assert not any(e.line == 8 and e.to_qualified_name.endswith("::Good::Flush") for e in edges)
        return
    if attach == "imported":
        assert GoReceiverTyper(pf).type_of(4, "p.Page()") == ""
        assert any(e.line == 8 and e.to_qualified_name == "other.other::Bad::Flush" for e in edges)
        return
    assert {(e.to_qualified_name, e.confidence) for e in edges if e.line == 3} == {
        ("/.print::Printer::Page", 0.9),
        ("/.print::Good::Flush", 0.9),
    }
    assert [q for q, _ in keys] == ["/.print::Sheet"]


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
    assert GoReceiverTyper(pf).type_of(source.count("\n"), "c.New()") == ""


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

        async def symbols_by_keys(self, org, ns, keys):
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
