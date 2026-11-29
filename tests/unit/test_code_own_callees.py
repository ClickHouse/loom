"""Callee lists name the repository's own definitions under the compiler tier.

The compiler tier writes a `calls` edge for every reference it resolves, so the one-hop
callees of a Python method lead with `builtins::getattr` and `builtins::set::add`, names
the index holds no definition for. The parser tier writes an edge only when it binds the
call to a definition. Pinned here, on rows in the order and shape the edge read returns
for one method of a web framework's model class: the callee slice of code.search's risk
block, the precomputed row and the neighbours block each keep the compiler rows whose
target the namespace defines; rows of the parser tier alone pass through unread; a
parser guess at a call site the compiler bound to a library stays out.
"""

from __future__ import annotations

import asyncio
from typing import Any

from server.code.app import unit_risk as code_unit_risk
from server.code.app.own_callees import own_callees
from server.code.app.risk import annotate_units, reserve_for
from server.code.app.symbol.neighbours import _attach_enclosing_neighbours
from server.code.domain.units import CodeUnit

PATH = "app/models/base.py"
SAVE = "app.models.base::Model::save"
SAVE_SCIP, SAVE_PARSER = "save-scip", "save-parser"


def _edge(to_id: str, to_name: str, line: int, *, tier: str = "scip", conf: float = 1.0) -> dict:
    return {
        "tier": tier,
        "edge_kind": "calls",
        "from_symbol_id": SAVE_SCIP if tier == "scip" else SAVE_PARSER,
        "to_symbol_id": to_id,
        "from_qualified_name": SAVE,
        "to_qualified_name": to_name,
        "path": PATH,
        "line": line,
        "confidence": conf,
    }


# The method's live `calls` rows, compiler tier first and by line, as the edge read
# orders them: eight of the eleven compiler rows go to a built-in.
EDGES = [
    _edge("b-getattr", "builtins::getattr", 664),
    _edge("b-getattr", "builtins::getattr", 681),
    _edge("b-class", "builtins::object::__class__", 684),
    _edge("own-deferred", "app.models.base::Model::get_deferred_fields", 688),
    _edge("b-add", "builtins::set::add", 701),
    _edge("b-add", "builtins::set::add", 704),
    _edge("b-difference", "builtins::frozenset::difference", 706),
    _edge("b-join", "builtins::str::join", 711),
    _edge("b-add", "builtins::set::add", 719),
    _edge("b-set-difference", "builtins::set::difference", 720),
    _edge("own-save-base", "app.models.base::Model::save_base", 724),
    _edge(
        "p-deferred",
        "app.models.base::Model::get_deferred_fields",
        688,
        tier="treesitter",
        conf=0.8,
    ),
    _edge("p-save-base", "app.models.base::Model::save_base", 724, tier="treesitter", conf=0.8),
    _edge(
        "p-cached",
        "app.models.mixins::FieldCacheMixin::delete_cached_value",
        674,
        tier="treesitter",
        conf=0.6,
    ),
]
# What the namespace defines: the compiler rows of the two methods the class holds.
DEFINED = {"own-deferred", "own-save-base"}
OWN = [
    "app.models.base::Model::get_deferred_fields",
    "app.models.base::Model::save_base",
]


class _Repo:
    """The reads of the three callee sites, each filtering by the keys asked for."""

    def __init__(self) -> None:
        self.definition_reads: list[list[str]] = []
        # The function symbols of the file as their read returns them on a namespace
        # with a compiler tier: the parser row is folded into the compiler row.
        self.symbols = [
            {
                "symbol_id": SAVE_SCIP,
                "qualified_name": SAVE,
                "name": "save",
                "signature": "()",
                "path": PATH,
                "start_line": 647,
                "end_line": 725,
                "tier": "scip",
                "kind": "function",
                "tier_ids": [SAVE_SCIP, SAVE_PARSER],
            }
        ]

    async def symbol_spans_by_ids(self, org, ns, ids):
        self.definition_reads.append(list(ids))
        return [{"symbol_id": i, "tier": "scip"} for i in ids if i in DEFINED]

    async def edges_for_symbols(self, org, ns, ids, *, direction, min_confidence=0.0, **_kw):
        if direction != "callees":
            return []
        return [
            r for r in EDGES if r["from_symbol_id"] in ids and r["confidence"] >= min_confidence
        ]

    async def functions_for_paths(self, org, ns, paths, **_kw):
        return [s for s in self.symbols if s["path"] in paths]

    async def pr_churn_for(self, org, ns, paths, *, days=365):
        return {}

    async def tested_paths(self, org, ns, paths=None):
        return set()

    async def unit_risk_rows(self, org, ns, unit_ids):
        return {}

    async def chunk_units_for_paths(self, org, ns, model, paths, *, per_statement=50):
        chunk = {"chunk_id": "chunk-save", "path": PATH, "kind": "function"}
        return [{**chunk, "start_line": 647, "end_line": 725}]

    async def test_map_for(self, org, ns, paths, *, limit=30):
        return []

    async def call_misses_for_names(self, org, ns, names):
        return {}

    async def scip_covered_paths(self, org, ns, paths):
        return set(paths)


def _names(callees: list[dict[str, Any]]) -> list[str]:
    return [str(c["name"]) for c in callees]


def test_search_annotation_names_the_repositorys_callees() -> None:
    unit = CodeUnit(
        unit_id="chunk-save", path=PATH, start_line=647, end_line=725, symbol=SAVE, kind="function"
    )
    repo = _Repo()
    asyncio.run(annotate_units(repo, "o", "n", [unit], reserve_tokens=reserve_for(8)))
    assert _names(unit.callees) == OWN
    assert [c["line"] for c in unit.callees] == [688, 724], "the call sites, as before"
    assert len(repo.definition_reads) == 1, "one keyed read beside the callee read"


def test_precomputed_row_carries_the_same_slice() -> None:
    rows = asyncio.run(code_unit_risk.build_rows(_Repo(), "o", "n", "m", [PATH]))
    by_unit = {r["unit_id"]: _names(code_unit_risk.parse_callees(r["callees"])) for r in rows}
    assert by_unit == {"chunk-save": OWN, SAVE_SCIP: OWN}


def test_neighbours_block_names_the_repositorys_callees() -> None:
    repo = _Repo()
    anchor = {**repo.symbols[0], "symbol": "save"}
    entries, _capped, _tokens = asyncio.run(
        _attach_enclosing_neighbours(repo, "o", "n", [anchor], repo.symbols, 5)
    )
    assert entries[0]["callees"] == OWN


def test_parser_rows_pass_through_without_a_read() -> None:
    parser = [r for r in EDGES if r["tier"] == "treesitter"]
    repo = _Repo()
    assert asyncio.run(own_callees(repo, "o", "n", parser)) == parser
    assert repo.definition_reads == []


def test_a_parser_guess_the_compiler_bound_to_a_library_stays_out() -> None:
    # One call site: the compiler resolved it to a built-in, the parser matched the
    # repository's only definition of that bare name.
    rows = [
        _edge("b-getattr", "builtins::getattr", 664),
        _edge("p-getattr", "app.utils::getattr", 664, tier="treesitter", conf=0.6),
    ]
    assert asyncio.run(own_callees(_Repo(), "o", "n", rows)) == []


def test_targets_are_read_500_a_statement_each_once() -> None:
    rows = [_edge(f"t{i % 501}", f"lib::f{i % 501}", i + 1) for i in range(600)]
    rows.append(_edge("own-save-base", OWN[1], 700))
    repo = _Repo()
    kept = asyncio.run(own_callees(repo, "o", "n", rows))
    assert [r["to_qualified_name"] for r in kept] == [OWN[1]]
    assert [len(batch) for batch in repo.definition_reads] == [500, 2]
