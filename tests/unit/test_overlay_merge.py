"""One changed file's index rows merged with its sent text (`overlay_merge`), on real parses."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import replace
from typing import Any

import pytest

from server.code.app.index import pr_overlay as po
from server.code.app.index.ingest_parse import _code_sql_units, parse_for_ingest
from server.code.domain.extract import lang_ts_islands
from server.code.domain.extract.lang_sql_objects import sql_edges
from server.code.domain.extract.overlay_sites import lists_calls
from server.code.domain.index.overlay_merge import (
    CallSite,
    Definition,
    FileMerge,
    SentText,
    build_constrained,
    lost_definitions,
    merge_file,
    norm,
    one_target,
    pair_lines,
)
from server.code.store.index import prefer_scip_edges

# (caller, callee, line) or (caller, callee, line, kind) of an index edge
_Row = tuple[Any, ...]


def _row(row: _Row, *, tier: str = "treesitter", confidence: float = 1.0) -> dict[str, Any]:
    caller, callee, line, *kind = row
    return {
        "tier": tier,
        "edge_kind": kind[0] if kind else "calls",
        "from_symbol_id": f"id:{norm(caller)}",
        "to_symbol_id": f"id:{norm(callee)}",
        "from_qualified_name": caller,
        "to_qualified_name": callee,
        "path": "",
        "line": line,
        "confidence": confidence,
    }


def _definitions(path: str, text: str, *, indexed: bool) -> list[Definition]:
    pf, err = parse_for_ingest(path, text.encode())
    assert pf is not None and not err
    defs = [po._sent_definition(s) for s in pf.symbols]
    if indexed:  # the ids `_row` gives the index
        defs = [replace(d, symbol_id=f"id:{d.name}") for d in defs]
    return defs


def _merge(
    path: str,
    was: str,
    now: str,
    parser: Sequence[_Row] = (),
    compiler: Sequence[_Row] = (),
    *,
    table: dict[str, list[tuple[str, str, str]]] | None = None,
    declined: tuple[CallSite, ...] = (),
    added: tuple[Definition, ...] = (),
) -> FileMerge:
    """The merge of `now` with the rows the index holds of `was`. `table` is the index's
    definitions outside the file, `added` those of the file that its parse does not have."""
    got = po._parsed_facts(path, now.encode())
    assert got is not None
    pf, facts = got
    assert facts.sites is not None and not facts.calls_failed
    own = po.classify_symbols(list(facts.symbols), set(), [])
    edges = po._file_edges(pf, po._Names(po.merge_name_table(table or {}, own)))
    assert not edges.failed
    twins = [_row(r) for r in parser]
    return merge_file(
        path,
        rows=prefer_scip_edges([*(_row(r, tier="scip") for r in compiler), *twins]),
        twins=twins,
        parsed=edges.found,
        sites=facts.sites,
        missed=edges.misses,
        declined=declined,
        was=[*_definitions(path, was, indexed=True), *added],
        now=[po._sent_definition(s) for s in facts.symbols],
        text=facts.text,
    )


def _edges(m: FileMerge) -> list[tuple[str, str, int]]:
    return sorted((e.from_qualified_name, e.to_qualified_name, e.line) for e in m.edges)


def _changes(m: FileMerge) -> list[tuple[str, str, int, int]]:
    return [(c.change, c.callee, c.was_line, c.line) for c in m.changes]


def test_pair_lines_pairs_the_whole_shorter_side_with_the_nearest() -> None:
    assert pair_lines([88, 120], [131], 0) == [(120, 131)]
    assert pair_lines([131], [88, 120], 0) == [(131, 120)]
    assert pair_lines([10, 20], [30, 40], 0) == [(10, 30), (20, 40)]  # as many: in order
    assert pair_lines([10, 20, 30], [15, 25], 5) == [(10, 15), (20, 25)]
    assert pair_lines([], [3], 0) == []
    many = list(range(1, 101))  # past the bound of the exact pairing: in order
    assert pair_lines(many, [500], 0) == [(1, 500)]


@pytest.mark.parametrize("tag", ["", "//go:build linux\n\n"])
@pytest.mark.parametrize(
    ("was", "now", "stays"),
    [
        ("type A struct{ B }", "type A struct{}", False),
        ("type A struct{ B }", "type A struct{ b B }", False),  # a named field
        ("type A struct{ x.B }", "// a note\ntype A struct{ x.B }", True),
        ("type A interface{ B }", "type A interface{ Run() }", False),
        ("type A interface{ B }", "type A interface{ B; Run() }", True),
        # the row of an interface that `A` satisfies, whose name it does not write
        ("type A struct{}", "// a note\ntype A struct{ n int }", True),
    ],
)
def test_the_base_of_a_go_type_leaves_with_its_embedding(
    was: str, now: str, stays: bool, tag: str
) -> None:
    head = f"{tag}package jobs\n\n"
    row = ("m.jobs::A", "x.x::B", head.count("\n") + 1, "inherits")
    m = _merge("m/a.go", f"{head}{was}\n", f"{head}{now}\n", [row])
    line = row[2] + now.count("\n")
    assert _edges(m) == ([("m.jobs::A", "x.x::B", line)] if stays else [])


def test_a_go_type_that_embeds_a_namesake_leaves_its_old_base() -> None:
    was = "package jobs\n\ntype A struct{ x.B }\n"
    now = "package jobs\n\ntype A struct{ B }\n\ntype B struct{}\n"
    m = _merge("m/a.go", was, now, [("m.jobs::A", "x.x::B", 3, "inherits")])
    assert _edges(m) == [("m.jobs::A", "m.jobs::B", 3)]


GO_EMBEDS = """package m

import (
	{}"example.com/a/x"
	"example.com/a/y"
)

type B struct{{}}

type A struct{{ {} }}
"""


@pytest.mark.parametrize("compiled", [False, True])
@pytest.mark.parametrize(
    ("was", "now", "bases", "kept"),
    [
        (("", "x.B"), ("", "y.B"), ["a/x"], []),
        # the row to `y.B` is that of an interface `A` satisfies
        (("", "x.B"), ("", "n int"), ["a/x", "a/y"], ["a/y"]),
        (("", "B"), ("", "n int"), ["m", "a/y"], ["a/y"]),
        (("", "B"), ("", "B; n int"), ["m", "a/y"], ["a/y", "m"]),
        (("", "x.B"), ("st ", "st.B"), ["a/x"], ["a/x"]),
        (("st ", "st.B"), ("st ", "n int"), ["a/x", "a/y"], ["a/y"]),
        (("st ", "st.B"), ("", "y.B"), ["a/x"], []),  # its alias left too
    ],
)
def test_the_base_of_a_go_type_is_told_from_a_namesake_by_its_package(
    was: tuple[str, str], now: tuple[str, str], bases: list[str], kept: list[str], compiled: bool
) -> None:
    def names(packages: list[str], *, compiled: bool) -> list[str]:
        if compiled:
            return [f"example.com/{p}::B" for p in packages]
        return [f"{p.replace('/', '.')}.{p[-1]}::B" for p in packages]

    parser = [("m.m::A", b, 10, "inherits") for b in names(bases, compiled=False)]
    compiler = [("example.com/m::A", b, 10, "inherits") for b in names(bases, compiled=True)]
    sent = "// a note\n" + GO_EMBEDS.format(*now)
    m = _merge("m/a.go", GO_EMBEDS.format(*was), sent, parser, compiler if compiled else ())
    assert [e[1:] for e in _edges(m)] == [(b, 11) for b in names(kept, compiled=compiled)]


@pytest.mark.parametrize(
    ("satisfied", "bases"),
    [
        ("example.com/m::B", ["example.com/m::B"]),
        # another package `m`: the embedded `B` is a new base
        ("example.com/b/m::B", ["example.com/b/m::B", "m.m::B"]),
    ],
)
def test_a_go_type_that_embeds_a_type_it_satisfied_has_one_row_of_it(
    satisfied: str, bases: list[str]
) -> None:
    """The parser row of the old base, `x.B`, is on the line of the compiler row."""
    parser = [("m.m::A", "a.x.x::B", 10, "inherits")]
    compiler = [("example.com/m::A", satisfied, 10, "inherits")]
    was, now = GO_EMBEDS.format("", "x.B"), GO_EMBEDS.format("", "B")
    m = _merge("m/a.go", was, now, parser, compiler)
    assert [e[1:] for e in _edges(m)] == [(b, 10) for b in bases]


@pytest.mark.parametrize(
    "compiler", [[], [("example.com/m::A", "example.com/m::B", 3, "inherits")]]
)
def test_a_go_type_of_a_renamed_package_leaves_its_base_of_the_old_one(
    compiler: list[_Row],
) -> None:
    was = "package jobs\n\ntype A struct{ B }\n\ntype B struct{}\n"
    now = was.replace("jobs", "work")
    m = _merge("m/a.go", was, now, [("m.jobs::A", "m.jobs::B", 3, "inherits")], compiler)
    assert _edges(m) == [("m.work::A", "m.work::B", 3)]


def test_a_go_interface_keeps_the_types_of_other_files_that_satisfy_it() -> None:
    """The index writes such a row in the file of the interface, on its line."""
    was = "package jobs\n\ntype Store interface{ Get() }\n"
    rows = [("x.x::Disk", "m.jobs::Store", 3, "inherits")]
    m = _merge("m/a.go", was, was.replace("type", "// a note\ntype"), rows)
    assert _edges(m) == [("x.x::Disk", "m.jobs::Store", 4)]
    assert _edges(_merge("m/a.go", was, "package jobs\n", rows)) == []


def test_names_are_compared_as_the_source_writes_them() -> None:
    assert norm("DB::f(int, std::pair<A(), B>)") == "DB::f"
    assert norm("app.(admin).page::Foo") == "app.(admin).page::Foo"
    assert norm("DB::Call::operator()") == "DB::Call::operator()"
    assert one_target("a.b.util::Recv.Name", "example.com/a/b::Recv::Name")
    assert one_target("src/foo.c::helper", "helper")
    assert one_target("m::Widget::constructor", "Widget")
    assert not one_target("DB::Lock::flush", "DB::Buffer::flush")
    assert one_target("DB::$anonymous_namespace_src/IO/Foo.cpp::Lock::flush", "DB::Lock::flush")
    # two modules of one file name, and two namespaces
    assert not one_target("pkg.old.util::load", "pkg.new.util::load")
    assert not one_target("web.utils::load", "web.admin.utils::load")
    assert not one_target("DB::Lock::flush", "Coordination::Lock::flush")


def test_a_deleted_call_leaves_and_its_neighbour_moves() -> None:
    def text(calls: set[int]) -> str:
        body = [f"    {'helper()' if n in calls else 'x = ' + str(n)}" for n in range(6, 141)]
        return "\n".join(["def helper():", "    return 1", "", "", "def run():", *body, ""])

    m = _merge(
        "pkg/m.py",
        text({88, 120}),
        text({131}),
        [("pkg.m::run", "pkg.m::helper", 88), ("pkg.m::run", "pkg.m::helper", 120)],
    )
    assert _edges(m) == [("pkg.m::run", "pkg.m::helper", 131)]
    assert _changes(m) == [
        ("removed", "pkg.m::helper", 88, 88),
        ("moved", "pkg.m::helper", 120, 131),
    ]


TSX = """\
import { Button } from "./button";
import { load as fetchAll } from "./api";

export function Page() {
  fetchAll();
  return <Button kind="a" />;
}
"""
CPP = """\
#include "widget.h"

void build()
{
    Widget w(1);
    auto p = std::make_shared<Gadget>(2);
    run(onDone);
}
"""
PY = """\
from pkg.util import load as fetch
from pkg.base import Base


class Job(Base):
    registry = make_registry()

    def run(self):
        fetch()
        return map(convert, [1])


fetch()
"""
C = """\
static int helper(int x) { return x; }

int run(void)
{
    return helper(1);
}
"""
PHP = """\
<?php
class Job {
    function run() {
        $this->store->save(1);
        load_all();
    }
}
"""
RUBY = """\
class Job
  def run
    store.save(1)
    load_all
  end
end
"""
PROPS = """\
import { Calendar } from "./calendar";
export function DateRange({ from, to }: Props) {
  return <Calendar />;
}
"""
CSHARP = """\
using System;
class Job {
    void Run() {
        using (var s = Open()) {
            Watch(OnDone);
        }
    }
}
"""
HOLDER = """\
#include "holder.h"

Holder::Holder()
    : count_(0)
    , widget_(3)
{
}

void Holder::add(std::unique_ptr<Gadget> * out)
{
    items_.emplace_back(9);
    *out = std::make_unique<Gadget>(1);
}
"""
DEFAULT = """\
import fetchAll from "./api";
export function Page() {
  fetchAll();
}
"""
SVELTE = """\
<script>
  import BlockViewerCode from './block-viewer-code.svelte';
</script>
<BlockViewerCode />
"""
VUE = """\
<template>
  <data-view />
</template>
<script setup lang="ts">
import DataView from "./DataView.vue";
</script>
"""
ANGULAR = """\
@Component({
  selector: "app-page",
  template: `
    <app-user-card></app-user-card>
  `,
})
export class PageComponent {}
"""
DOCSTRING = '''\
def run():
    """Two things:

    * the second item"""
    return map(convert, [1])
'''


@pytest.mark.parametrize(
    ("path", "text", "after", "note", "parser", "compiler"),
    [
        pytest.param(
            "web/page.tsx",
            TSX,
            3,
            "// a note",
            [],
            [("web.page::Page", "web.button::Button", 6)],
            id="jsx element",
        ),
        pytest.param(
            "web/page.tsx",
            TSX,
            3,
            "// a note",
            [],
            [("web.page::Page", "web.api::load", 5)],
            id="typescript import alias",
        ),
        pytest.param(
            "src/a.cpp",
            CPP,
            3,
            "/* a note on Widget */",
            [],
            [("DB::build()", "DB::Widget::Widget(int)", 5)],
            id="constructor declaration",
        ),
        pytest.param(
            "src/a.cpp",
            CPP,
            4,
            "    // Gadget",
            [],
            [("build", "Gadget::Gadget", 6)],
            id="make_shared",
        ),
        pytest.param(
            "src/a.cpp",
            CPP,
            4,
            "    // onDone",
            [],
            [("build", "onDone", 7)],
            id="function passed as a value",
        ),
        pytest.param(
            "pkg/job.py",
            PY,
            3,
            "# a note",
            [("pkg.job::Job::run", "pkg.util::load", 9)],
            [],
            id="python import alias",
        ),
        pytest.param(
            "pkg/job.py",
            PY,
            3,
            "# a note",
            [("pkg.job", "pkg.util::load", 13)],
            [],
            id="module level",
        ),
        pytest.param(
            "pkg/job.py",
            PY,
            5,
            "    # make_registry",
            [("pkg.job::Job", "pkg.reg::make_registry", 6)],
            [],
            id="class level",
        ),
        pytest.param(
            "src/foo.c",
            C,
            2,
            "/* helper */",
            [("run", "helper", 5)],
            [("src/foo.c::run", "src/foo.c::helper", 5)],
            id="c static in both tiers",
        ),
        pytest.param(
            "src/foo.c",
            C,
            2,
            "/* helper */",
            [],
            [("src/foo.c::run", "src/foo.c::helper", 5)],
            id="c static in the compiler tier",
        ),
        pytest.param(
            "src/Job.php",
            PHP,
            3,
            "        // load_all",
            [("src.Job::Job::run", "src.util::load_all", 5)],
            [],
            id="php",
        ),
        pytest.param(
            "lib/job.rb",
            RUBY,
            2,
            "    # load_all",
            [("lib.job::Job#run", "lib.util::load_all", 4)],
            [],
            id="ruby",
        ),
        pytest.param(
            "web/range.tsx",
            PROPS,
            1,
            "// a note",
            [("web.range::DateRange", "web.calendar::Calendar", 3)],
            [],
            id="an exported function with a parameter named from",
        ),
        pytest.param(
            "src/Job.cs",
            CSHARP,
            1,
            "// a note",
            [],
            [("src.Job::Job::Run", "src.Hooks::Hooks::OnDone", 5)],
            id="csharp using block",
        ),
        pytest.param(
            "src/holder.cpp",
            HOLDER,
            2,
            "// a note",
            [("Holder::Holder", "Widget::Widget", 5)],
            [],
            id="member initializer of a type the header declares",
        ),
        pytest.param(
            "src/holder.cpp",
            HOLDER,
            2,
            "// a note",
            [("Holder::add", "Widget::Widget", 11)],
            [],
            id="element of a type the header declares",
        ),
        pytest.param(
            "src/holder.cpp",
            HOLDER,
            10,
            "    // a note",
            [],
            [("Holder::add", "Gadget::Gadget", 12)],
            id="assignment through a pointer",
        ),
        pytest.param(
            "web/page.ts",
            DEFAULT,
            1,
            "// a note",
            [("web.page::Page", "web.api::load", 3)],
            [],
            id="default import under another name",
        ),
        pytest.param(
            "web/server.js",
            'function boot() {\n  const server = require("http").createServer(handle);\n}\n',
            1,
            "  // a note",
            [],
            [("web.server::boot()", "web.api::handle()", 2)],
            id="function passed to a call on a required module",
        ),
        pytest.param(
            "web/View.svelte",
            SVELTE,
            3,
            "<!-- a note -->",
            [("web.View::View", "web.block-viewer-code::block-viewer-code", 4)],
            [],
            id="svelte component named after its file",
        ),
        pytest.param(
            "web/Page.vue",
            VUE,
            1,
            "  <!-- data-view -->",
            [("web.Page::Page", "web.DataView::DataView", 2)],
            [],
            id="vue kebab-case tag",
        ),
        pytest.param(
            "web/page.component.ts",
            ANGULAR,
            3,
            "    <p>a note</p>",
            [("web.page.component::PageComponent", "web.card::UserCardComponent", 4)],
            [],
            id="angular selector",
        ),
        pytest.param(
            "pkg/run.py",
            DOCSTRING,
            0,
            "# a note",
            [("pkg.run::run", "pkg.conv::convert", 5)],
            [],
            id="below a docstring line that starts with a star",
        ),
        pytest.param(
            "pkg/app.py",
            "def run(store):\n    from pkg.load import parse\n    parse(store.load())\n",
            0,
            "# a note",
            [],
            [("pkg.app::run", "pkg.store::Store::load", 3)],
            id="method below the import of a module of its name",
        ),
        pytest.param(
            "pkg/app.py",
            "def run(store):\n    from vendor import load\n    load(store.load())\n",
            0,
            "# a note",
            [],
            [("pkg.app::run", "pkg.store::Store::load", 3)],
            id="method below the import of a library's function of its name",
        ),
    ],
)
def test_a_comment_line_above_a_call_the_parse_cannot_bind_only_moves_it(
    path: str,
    text: str,
    after: int,
    note: str,
    parser: list[_Row],
    compiler: list[_Row],
) -> None:
    lines = text.split("\n")
    now = "\n".join([*lines[:after], note, *lines[after:]])
    m = _merge(path, text, now, parser, compiler)
    caller, callee, line = (compiler or parser)[0]
    assert _edges(m) == [(caller, callee, line + 1)]
    assert _changes(m) == [("moved", callee, line, line + 1)]
    assert m.edges[0].to_symbol_id == f"id:{norm(callee)}"  # the index's target


@pytest.mark.parametrize(
    "binding",
    [
        '{ load: fetch } = require("./api")',
        '{ "load": fetch = other } = require("./api")',
        'fetch = require("./api").load',
        'fetch = (require("./api").load)',
        '{ load: fetch } = await import("./api")',
        'fetch = (await import("./api")).load',
        'fetch = (await import("./api")).load as Loader',
    ],
)
def test_the_calls_of_a_name_that_an_expression_imports_move_and_leave(binding: str) -> None:
    """Two functions import it, which makes no two sites of one call."""
    path = "web/app.ts" if " as " in binding else "web/app.js"
    imports = f"  const {binding};\n"
    was = "async function run() {\n" + imports + "  fetch();\n  fetch();\n}\n"
    was += "async function stop() {\n" + imports + "}\n"
    load = "web.api::load()"
    rows = [("web.app::run()", load, line) for line in (2, 3, 4)]
    moved = _merge(path, was, f"// a note\n{was}", compiler=rows)
    assert _changes(moved) == [("moved", load, line, line + 1) for line in (2, 3, 4)]
    left = _merge(path, was, was.replace("  fetch();\n", "", 1), compiler=rows)
    assert _changes(left) == [("removed", load, 4, 4)]


@pytest.mark.parametrize(
    ("path", "was"),
    [
        (
            "web/app.ts",
            'async function run() {\n  const { load } = await import("./api");\n  load();\n}\n',
        ),
        ("web/app.py", "def run():\n    from web.api import load\n    load()\n"),
    ],
)
def test_the_compiler_row_of_an_import_in_a_function_stays_while_it_imports_the_name(
    path: str, was: str
) -> None:
    run, load, other = "web.app::run", "web.api::load", "web.other::load"
    table = {"load": [(f"id:{name}", name, "function") for name in (load, other)]}
    call = was.splitlines(keepends=True)[2]

    def changes(now: str) -> list[tuple[str, str, int, int]]:
        return _changes(_merge(path, was, now, [(run, load, 3)], [(run, load, 2)], table=table))

    assert changes(f"\n{was}") == [("moved", load, 2, 3), ("moved", load, 3, 4)]
    assert changes(was.replace(call, "")) == [("removed", load, 3, 3)]
    assert changes(was.replace(call, call * 2)) == [("added", load, 0, 4)]
    assert changes(was.replace("api", "other")) == [
        ("removed", load, 2, 2),
        ("removed", load, 3, 3),
        ("added", other, 0, 3),
    ]


def test_the_compiler_row_of_a_default_import_by_an_expression_stays_with_it() -> None:
    row = ("web.app::run", "web.load::load")
    head = 'async function run() {\n  const load = (await import("./load")).default;\n'
    was = f"{head}  load();\n}}\n"

    def changes(now: str, parser: list[_Row]) -> list[tuple[str, str, int, int]]:
        return _changes(_merge("web/app.ts", was, now, parser, [(*row, 2)]))

    imported, called = ("moved", row[1], 2, 3), ("moved", row[1], 3, 4)
    assert changes(f"\n{was}", [(*row, 3)]) == [imported, called]
    assert changes(f"\n{was}", []) == [imported]
    assert changes(f"{head}}}\n", [(*row, 3)]) == [("removed", row[1], 3, 3)]


def test_the_row_of_one_of_two_imports_of_a_name_leaves_with_its_import() -> None:
    run, fast, slow = "pkg.app::run", "pkg.fast::load", "pkg.slow::load"
    table = {"load": [(f"id:{name}", name, "function") for name in (fast, slow)]}
    imports = (
        "    try:\n        from pkg.fast import load\n    except ImportError:\n"
        "        from pkg.slow import load\n"
    )
    was = f"def run():\n{imports}    load(xs[0])\n"
    compiler = [(run, fast, 3), (run, slow, 5), (run, slow, 6)]

    def changes(was: str, now: str, compiler: list[_Row]) -> list[tuple[str, str, int, int]]:
        return _changes(_merge("pkg/app.py", was, now, [(run, slow, 6)], compiler, table=table))

    # a function passed as a value has a row of the compiler alone, as an import has
    passed = f"{was}    return map(load, xs)\n"
    assert changes(passed, f"# a note\n{passed}", [*compiler, (run, slow, 7)]) == [
        ("moved", fast, 3, 4),
        ("moved", slow, 5, 6),
        ("moved", slow, 6, 7),
        ("moved", slow, 7, 8),
    ]
    one = was.replace(imports, "    from pkg.slow import load\n")
    assert changes(was, one, compiler) == [
        ("moved", slow, 5, 2),
        ("removed", fast, 3, 3),
        ("moved", slow, 6, 3),
    ]


@pytest.mark.parametrize(
    ("path", "head", "call"),
    [
        ("web/app.ts", 'const mod = await import("@acme/api/load");', "mod.load()"),
        ("web/app.ts", 'const load = await import("@acme/api/load");', "load.load()"),
        ("web/app.py", "from vendor.load import parse", "parse(load())"),
        ("web/app.py", "import vendor.load", "vendor.load.load()"),
    ],
)
def test_a_module_named_like_a_function_is_no_import_of_it(path: str, head: str, call: str) -> None:
    """The parser binds none of these calls, so each goes by its own line."""
    opening = "def run():" if path.endswith(".py") else "async function run() {"
    was = f"{opening}\n    {head}\n    return {call}\n" + "}\n" * path.endswith(".ts")
    load = "web.api::load"
    rows = [("web.app::run", load, 3)]
    assert _changes(_merge(path, was, f"\n{was}", compiler=rows)) == [("moved", load, 3, 4)]
    left = _merge(path, was, was.replace(call, "0"), compiler=rows)
    assert _edges(left) == [] and _changes(left) == [("removed", load, 3, 3)]


def test_what_a_script_gives_an_import_as_its_module_is_code() -> None:
    was = "async function run() {\n  const mod = await import(ENTRY);\n}\n"
    row = ("web.app::run", "web.entries::ENTRY", 2, "reads")
    assert _edges(_merge("web/app.ts", was, f"// a note\n{was}", [row])) == [(*row[:2], 3)]


@pytest.mark.parametrize(
    ("kind", "caller", "callee", "line"),
    [
        ("inherits", "pkg.job::Job", "pkg.base::Base", 5),
        ("fixture_use", "pkg.job::Job::run", "pkg.conv::convert", 10),
        ("overrides", "pkg.job::Job::run", "pkg.base::Base::run", 8),
    ],
)
def test_another_kind_of_edge_moves_with_its_line_and_is_no_changed_call(
    kind: str, caller: str, callee: str, line: int
) -> None:
    lines = PY.split("\n")
    now = "\n".join([*lines[:3], "# a note on Base and convert", *lines[3:]])
    m = _merge("pkg/job.py", PY, now, [(caller, callee, line, kind)])
    assert [(e.edge_kind, e.to_qualified_name, e.line) for e in m.edges] == [
        (kind, callee, line + 1)
    ]
    assert m.changes == ()


def test_a_name_in_a_string_is_no_call_and_an_sql_statement_holds_its_table() -> None:
    was = "def run(ch):\n    log(load)\n    ch.query('SELECT 1 FROM events')\n"
    now = (
        "def run(ch):\n"
        '    """Runs `load` once\n'
        "    and then load again.\n"
        '    """\n'
        "    log(\"load failed\", 'load failed')  # was log(load())\n"
        "    ch.query('SELECT 1 FROM events')\n"
    )
    statement = Definition("m::stmt_0001", "id:m::stmt_0001", "statement", 3, 3)
    rows = [("m::run", "pkg.api::load", 2), (statement.name, "db.events", 3, "reads")]
    m = _merge("m.py", was, now, rows, added=(statement,))
    assert [(e.edge_kind, e.to_qualified_name, e.line) for e in m.edges] == [
        ("reads", "db.events", 6)
    ]
    assert _changes(m) == [("removed", "pkg.api::load", 2, 2)]


GO_SQL = """\
package jobs

func (s *Store) Load() {
	s.db.Query("SELECT id FROM events")
}

func (s *Store) Clear(events []Event) {
	s.db.Exec("DELETE FROM events")
	s.db.Query("SELECT refresh_totals()")
}
"""
JAVA_SQL = """\
class Store {
  static final String ALL = "SELECT id FROM events";

  void load() {
    db.prepareStatement("SELECT id FROM events");
  }
}
"""
TS_SQL = """\
const all = `
  SELECT id FROM events`;

export function load() {
  return queryClickhouse(`SELECT refresh_totals() FROM events`);
}
"""


def _sql_rows(path: str, text: str) -> tuple[list[_Row], tuple[Definition, ...]]:
    """The rows the ingest writes for the SQL in the strings of `text`, and the definitions
    of its statements, which for a script the parse does not have."""
    pf, _ = parse_for_ingest(path, text.encode())
    assert pf is not None
    table = {
        "events": [("id:db.schema::events", "db.schema::events", "table")],
        "refresh_totals": [
            ("id:db.schema::refresh_totals", "db.schema::refresh_totals", "function")
        ],
    }
    if pf.lang == "typescript":
        statements, scopes, _ = lang_ts_islands.island_records(pf)
        edges = lang_ts_islands.island_edges(pf, statements, scopes, table, rw_kinds=True)
        symbols = lang_ts_islands.ts_units(pf, []).symbols
    else:
        units = _code_sql_units(pf)
        edges = sql_edges(path, units.scope, units.statements, pf.symbols, table, rw_kinds=True)
        symbols = []
    return (
        [(e.from_qualified_name, e.to_qualified_name, e.line, e.edge_kind) for e in edges],
        tuple(map(po._sent_definition, symbols)),
    )


@pytest.mark.parametrize(
    ("path", "was", "at", "inserted", "n"),
    [
        ("jobs/store.go", GO_SQL, "	s.db.Query", '	s.db.Query("SELECT id FROM users")\n', 3),
        ("src/Store.java", JAVA_SQL, "  static", '  String u = "SELECT id FROM users";\n', 2),
        ("src/store.ts", TS_SQL, "const all", "const u = `SELECT id FROM users`;\n", 5),
    ],
)
def test_an_sql_statement_keeps_its_rows_where_its_text_is(
    path: str, was: str, at: str, inserted: str, n: int
) -> None:
    """A statement calls the table, and one inserted above it changes its number."""
    rows, statements = _sql_rows(path, was)
    assert len(rows) == n
    m = _merge(path, was, was.replace(at, inserted + at, 1), rows, added=statements)
    assert _edges(m) == sorted((caller, callee, line + 1) for caller, callee, line, _ in rows)
    assert {c.change for c in m.changes} <= {"moved"}


def test_a_deleted_sql_statement_takes_its_rows_with_it() -> None:
    rows, _ = _sql_rows("jobs/store.go", GO_SQL)
    [loads, clears, refreshes] = rows
    now = GO_SQL.replace('	s.db.Exec("DELETE FROM events")\n', "	drop(events)\n")
    m = _merge("jobs/store.go", GO_SQL, now, rows)
    assert _edges(m) == sorted([loads[:3], refreshes[:3]]) and m.changes == ()
    now = GO_SQL.replace("SELECT refresh_totals()", "SELECT 1")
    m = _merge("jobs/store.go", GO_SQL, now, rows)
    assert _edges(m) == sorted([loads[:3], clears[:3]])
    assert _changes(m) == [("removed", "db.schema::refresh_totals", 9, 9)]
    # of two at the top of a file, the one whose text is left stays
    two = (
        'class A {\n  String a = "SELECT 1 FROM events";\n  String b = "SELECT 2 FROM events";\n}\n'
    )
    rows, _ = _sql_rows("src/A.java", two)
    m = _merge("src/A.java", two, two.replace('  String a = "SELECT 1 FROM events";\n', "\n"), rows)
    assert _edges(m) == [("src.A::stmt_0002", "db.schema::events", 3)]


def test_a_statement_keeps_its_name_in_a_renamed_function() -> None:
    rows, statements = _sql_rows("src/store.ts", TS_SQL)
    m = _merge("src/store.ts", TS_SQL, TS_SQL.replace("load", "fetchAll"), rows, added=statements)
    assert {e.from_qualified_name for e in m.edges} == {
        "src.store::stmt_0001",
        "src.store::load::stmt_0002",
        "src.store::fetchAll",
    }


def test_a_deleted_element_does_not_move_to_the_closing_tag_of_another() -> None:
    def text(*cards: str) -> str:
        body = "".join(f"    <Card>\n      {c}\n    </Card>\n" for c in cards)
        return f"export function Page() {{\n  return (<div>\n{body}  </div>);\n}}\n"

    rows = [("web.p::Page", "web.card::Card", line) for line in (3, 6)]
    m = _merge("web/p.tsx", text("a", "b"), text("a"), rows)
    assert _edges(m) == [("web.p::Page", "web.card::Card", 3)]
    assert _changes(m) == [("removed", "web.card::Card", 6, 6)]


SUPER = """\
class Job(Mid):
    def __init__(self):
        super().__init__()
        self.lock = Lock()
"""


def test_a_call_of_an_inherited_constructor_stays() -> None:
    """The text names neither the class nor, through `Mid`, where its constructor is."""
    root, lock = "pkg.root::Root::__init__", "pkg.lock::Lock::__init__"
    calls = [("/m.py::Job::__init__", root, 3), ("/m.py::Job::__init__", lock, 4)]
    heir = ("/m.py::Job", "pkg.mid::Mid", 1, "inherits")
    m = _merge("m.py", SUPER, "# a note\n" + SUPER, [*calls, heir])
    assert _changes(m) == [("moved", root, 3, 4), ("moved", lock, 4, 5)]
    without = SUPER.replace("        self.lock = Lock()\n", "")
    assert _changes(_merge("m.py", SUPER, without, [*calls, heir])) == [("removed", lock, 4, 4)]
    # the base is no definition of the index: its constructor's call is no other's
    assert _changes(_merge("m.py", SUPER, without, calls[1:])) == [("removed", lock, 4, 4)]


def test_a_deleted_construction_does_not_move_to_one_whose_type_is_unknown() -> None:
    was = "void f(H & h)\n{\n    Widget w(1);\n    run();\n    h.ids.emplace_back(9);\n}\n"
    m = _merge(
        "src/f.cpp", was, was.replace("    Widget w(1);\n", ""), [("f", "Widget::Widget", 3)]
    )
    assert m.edges == () and _changes(m) == [("removed", "Widget::Widget", 3, 3)]


CLASS = """\
class Lock:
    def flush(self):
        pass

    def close(self, b):
        b.flush()
"""


def test_a_call_that_changes_its_receiver_is_one_removed_and_one_added() -> None:
    m = _merge(
        "pkg/lock.py",
        CLASS,
        CLASS.replace("b.flush()", "self.flush()"),
        [("pkg.lock::Lock::close", "pkg.buf::Buffer::flush", 6)],
    )
    assert _edges(m) == [("pkg.lock::Lock::close", "pkg.lock::Lock::flush", 6)]
    assert sorted(_changes(m)) == [
        ("added", "pkg.lock::Lock::flush", 0, 6),
        ("removed", "pkg.buf::Buffer::flush", 6, 6),
    ]
    assert m.edges[0].to_symbol_id == "id:pkg.lock::Lock::flush"  # the index holds it


def test_two_calls_of_one_name_on_one_line_are_two_calls() -> None:
    """Each class has its own `load`, and both calls bind in both texts."""
    text = "def run(a: A, b: B):\n    return a.load() + b.load()\n"
    ends = ("m.a::A::load", "m.b::B::load")
    m = _merge(
        "m.py",
        text,
        "\n" + text,
        [("m::run", callee, 2) for callee in ends],
        [("m::run", callee, 2) for callee in ends],
        table={"load": [(f"id:{callee}", callee, "function") for callee in ends]},
    )
    assert _edges(m) == [("m::run", callee, 3) for callee in ends]
    assert _changes(m) == [("moved", callee, 2, 3) for callee in ends]


TEMPLATE = """\
{{- define "chart.name" -}}
web
{{- end }}

{{- define "chart.labels" -}}
app: {{ include "chart.name" . }}
lib: {{ include "common.name" . }}
{{- end }}
"""


def test_a_deleted_include_of_a_template_leaves_and_one_the_parse_cannot_bind_moves() -> None:
    """A template has no syntax tree, and its includes write the whole name: another chart's
    `common.name` is no include of `chart.name`."""
    path, helpers = "chart/templates/_helpers.tpl", "chart.templates._helpers"
    labels, name = f"{helpers}::chart.labels", f"{helpers}::chart.name"
    common = "common.templates._names::common.name"
    rows = [(labels, name, 6), (labels, common, 7)]
    now = TEMPLATE.replace('app: {{ include "chart.name" . }}\n', "")
    m = _merge(path, TEMPLATE, now, rows)
    assert _edges(m) == [(labels, common, 6)]
    assert _changes(m) == [("removed", name, 6, 6), ("moved", common, 7, 6)]
    m = _merge(path, TEMPLATE, "# a note\n" + TEMPLATE, rows)
    assert _changes(m) == [("moved", name, 6, 7), ("moved", common, 7, 8)]


CALLERS = """\
def first():
    return 1


def second(b):
    b.save()


def third():
    return 3
"""


@pytest.mark.parametrize(
    ("now", "caller", "line"),
    [
        pytest.param(CALLERS.replace("second", "renamed"), "pkg.c::renamed", 6, id="renamed"),
        pytest.param(
            CALLERS.replace(
                "def second(b):\n    b.save()",
                "class Box:\n    def second(self, b):\n        b.save()",
            ),
            "pkg.c::Box::second",
            7,
            id="moved into a class",
        ),
        pytest.param(
            "def second(b):\n    b.save()\n\n\n"
            + CALLERS.replace("def second(b):\n    b.save()", ""),
            "pkg.c::second",
            2,
            id="moved up",
        ),
    ],
)
def test_a_caller_that_moves_or_is_renamed_keeps_its_calls(
    now: str, caller: str, line: int
) -> None:
    m = _merge("pkg/c.py", CALLERS, now, [("pkg.c::second", "pkg.store::Store::save", 6)])
    assert _edges(m) == [(caller, "pkg.store::Store::save", line)]
    [edge] = m.edges
    sent = {d.name: d.symbol_id for d in _definitions("pkg/c.py", now, indexed=False)}
    kept_name = caller == "pkg.c::second"
    # a walk from the caller starts at the id the overlay or the index gives it
    assert edge.from_symbol_id == ("id:pkg.c::second" if kept_name else sent[caller])
    assert [c.change for c in m.changes] == ([] if line == 6 else ["moved"])


def test_a_caller_the_index_files_under_its_header_keeps_its_calls() -> None:
    """A name that a header and a source share is one index row, under one of the two paths."""
    m = merge_file(
        "src/foo.c",
        rows=[_row(("src/foo.c::run", "src/bar.c::outside", 5), tier="scip")],
        twins=[],
        parsed=(),
        sites=[CallSite("run", "outside", 6)],
        missed=(),
        declined=(),
        was=[],
        now=_definitions("src/foo.c", "\n" + C, indexed=False),
        text=SentText("\n" + C.replace("helper(1)", "outside(1)")),
    )
    assert _edges(m) == [("src/foo.c::run", "src/bar.c::outside", 6)]


def test_a_deleted_caller_takes_its_calls_with_it() -> None:
    now = CALLERS.replace("def second(b):\n    b.save()\n\n\n", "")
    m = _merge("pkg/c.py", CALLERS, now, [("pkg.c::second", "pkg.store::Store::save", 6)])
    assert m.edges == () and _changes(m) == [("removed", "pkg.store::Store::save", 6, 6)]


def test_a_deleted_file_has_no_edge_left() -> None:
    m = merge_file(
        "pkg/c.py",
        rows=[_row(("pkg.c::second", "pkg.store::Store::save", 6))],
        twins=[],
        parsed=(),
        sites=(),
        missed=(),
        declined=(),
        was=_definitions("pkg/c.py", CALLERS, indexed=True),
        now=(),
        text=SentText(),
    )
    assert m.edges == () and _changes(m) == [("removed", "pkg.store::Store::save", 6, 6)]


SAVE = {"save": [("id:pkg.store::Store::save", "pkg.store::Store::save", "function")]}


def test_a_call_the_index_declined_is_a_miss_and_not_an_added_call() -> None:
    """The parse alone guesses `save` by its name; the index had more to go on."""
    was = CALLERS.replace("b.save()", "return b.save()")
    guess = _merge("pkg/c.py", was, CALLERS, table=SAVE)
    assert [(e.to_qualified_name, e.confidence < 0.8) for e in guess.edges] == [
        ("pkg.store::Store::save", True)
    ]
    assert _changes(guess) == [("added", "pkg.store::Store::save", 0, 6)]
    declined = CallSite("pkg.c::second", "save", 6, "b.save", "ambiguous", 3)
    m = _merge("pkg/c.py", was, CALLERS, table=SAVE, declined=(declined,))
    assert m.edges == () and m.changes == () and m.misses == (declined,)


def test_a_call_added_to_a_function_whose_signature_changed_is_found_from_both_ends() -> None:
    was = "def helper():\n    return 1\n\n\ndef run():\n    return 2\n"
    now = was.replace("def run():\n    return 2", "def run(flag):\n    return helper()")
    m = _merge("pkg/m.py", was, now)
    assert _changes(m) == [("added", "pkg.m::helper", 0, 6)]
    [edge] = m.edges
    assert (edge.from_symbol_id, edge.to_symbol_id) == ("id:pkg.m::run", "id:pkg.m::helper")


def _symbol(name: str, start: int, end: int, kind: str = "function") -> dict[str, Any]:
    return {
        "qualified_name": name,
        "symbol_id": f"id:{name}",
        "kind": kind,
        "start_line": start,
        "end_line": end,
    }


def test_a_definition_is_lost_when_no_sent_file_defines_its_name() -> None:
    """The compiler tier writes a C `static` under its file, so its own name never says it
    is gone; the parser's definition around its line does."""
    parser = [_symbol("helper", 1, 3), _symbol("run", 5, 9)]
    compiler = [_symbol("src/foo.c::helper", 1, 1), _symbol("src/foo.c::OTHER", 4, 4)]
    assert lost_definitions(parser, compiler, {"helper", "run"}) == []
    assert lost_definitions(parser, compiler, {"run"}) == [
        ("helper", "id:helper"),
        ("src/foo.c::helper", "id:src/foo.c::helper"),
    ]
    assert lost_definitions(parser, compiler, set())[1] == ("run", "id:run")
    # nothing calls an SQL statement, and the sent text of a script does not list its own
    assert lost_definitions([_symbol("m::stmt_0001", 2, 2, "statement")], [], set()) == []


@pytest.mark.parametrize(
    ("path", "constrained"),
    [
        ("os/open_linux.go", True),
        ("os/open_windows_arm64.go", True),
        ("os/open_linux_test.go", True),
        ("os/linux.go", False),
        ("os/open_linux_helper.go", False),
        ("linux_arm64/open.go", False),
        ("os/open_linux.c", False),
    ],
)
def test_a_go_file_of_one_platform_is_told_by_its_name(path: str, constrained: bool) -> None:
    assert (
        build_constrained(path, [{**_symbol("os.os::Open", 3, 3), "signature": "()"}])
        is constrained
    )


def test_the_languages_whose_calls_can_be_listed() -> None:
    assert all(map(lists_calls, ("python", "cpp", "typescript", "go", "php", "ruby", "csharp")))
    assert not any(map(lists_calls, ("sql", "terraform", "markdown", "config", "")))
