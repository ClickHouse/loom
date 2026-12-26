"""SCIP `is_implementation` relationships become overrides/inherits edges, and
code.callers prefers them over the name-based dispatch heuristic."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

_SPEC = importlib.util.spec_from_file_location(
    "scip_to_delta", Path(__file__).resolve().parents[2] / "scripts/scip_harness/scip_to_delta.py"
)
scip_to_delta = importlib.util.module_from_spec(_SPEC)
assert _SPEC.loader is not None
sys.modules["scip_to_delta"] = scip_to_delta
_SPEC.loader.exec_module(scip_to_delta)

# scip-clang symbol grammar as the converter's _parse_symbol expects it
BASE_M = "cxx . . $ DB/IStorage#read(a81648bb8024aece)."
OVR_M = "cxx . . $ DB/StorageReplicatedMergeTree#read(a81648bb8024aece)."
BASE_T = "cxx . . $ DB/IStorage#"
DER_T = "cxx . . $ DB/StorageReplicatedMergeTree#"


def _si(symbol: str, *impl: str) -> NS:
    return NS(
        symbol=symbol,
        relationships=[NS(symbol=s, is_implementation=True) for s in impl],
        documentation=[],
    )


def test_relationship_edges_split_overrides_and_inherits() -> None:
    parsed = scip_to_delta._parse_symbol(OVR_M)
    assert parsed is not None and parsed[1] == "function", parsed
    edges = scip_to_delta._relationship_edges(
        [_si(OVR_M, BASE_M), _si(DER_T, BASE_T), _si(BASE_M)],
        {OVR_M: 4200, DER_T: 40},
    )
    kinds = {
        (e["edge_kind"], e["from_qualified_name"], e["to_qualified_name"], e["line"]) for e in edges
    }
    assert (
        "overrides",
        "DB::StorageReplicatedMergeTree::read",
        "DB::IStorage::read",
        4200,
    ) in kinds
    assert ("inherits", "DB::StorageReplicatedMergeTree", "DB::IStorage", 40) in kinds
    assert len(edges) == 2  # a symbol without relationships contributes nothing


def test_relationship_edges_skip_mixed_and_unparseable() -> None:
    edges = scip_to_delta._relationship_edges(
        [_si(OVR_M, BASE_T), _si("local 3", BASE_M), _si(OVR_M, "cxx . . $ DB/")],
        {},
    )
    assert edges == []


class _Repo:
    """An exact override edge resolves the base without a hierarchy walk."""

    async def edges_for_symbols(self, org, ns, ids, *, direction, edge_kinds=None, limit=200):
        if edge_kinds == ["overrides"] and ids == ["ovr"] and direction == "callees":
            return [
                {
                    "to_symbol_id": "base1",
                    "to_qualified_name": "DB::IStorage::read",
                    "path": "src/Storages/IStorage.h",
                }
            ]
        return []

    async def symbols_by_name(self, org, ns, name, *, limit=50):
        raise AssertionError("the hierarchy walk must not run when override edges exist")


@pytest.mark.asyncio
async def test_dispatch_prefers_exact_overrides_edges() -> None:
    from server.code.app.symbol import dispatch as m

    seeds = [
        {
            "symbol_id": "ovr",
            "qualified_name": "DB::StorageReplicatedMergeTree::read",
            "kind": "function",
            "signature": "(scip:a81648bb8024aece)",
        }
    ]
    out = await m._dispatch_seeds(_Repo(), "o", "n", seeds)  # type: ignore[arg-type]
    assert [(r["qualified_name"], r["via"]) for r in out] == [("DB::IStorage::read", "overrides")]


TS_A = "scip-typescript npm pkg 1.0.0 src/`q.ts`/EventsQueryBuilder#"
TS_B = "scip-typescript npm pkg 1.0.0 src/`q.ts`/BaseEventsQueryBuilder#"
TS_C = "scip-typescript npm pkg 1.0.0 src/`q.ts`/AbstractCTEQueryBuilder#"
TS_D = "scip-typescript npm pkg 1.0.0 src/`q.ts`/AbstractQueryBuilder#"


def test_only_the_declared_base_survives_when_the_emitter_lists_every_ancestor() -> None:
    # Scip-typescript relates a class to ALL its ancestors;
    # the edge is the declared clause only, the walk re-derives the rest
    ancestors = {TS_A: {TS_B, TS_C, TS_D}, TS_B: {TS_C, TS_D}, TS_C: {TS_D}}
    assert scip_to_delta._direct_targets({TS_B, TS_C, TS_D}, ancestors) == {TS_B}
    assert scip_to_delta._direct_targets({TS_C, TS_D}, ancestors) == {TS_C}
    # a cycle keeps everything rather than nothing
    assert scip_to_delta._direct_targets({"x", "y"}, {"x": {"y"}, "y": {"x"}}) == {"x", "y"}
    # a single base: nothing is implied, nothing is dropped
    assert scip_to_delta._direct_targets({BASE_T}, {DER_T: {BASE_T}}) == {BASE_T}
    # end to end on the C++ grammar the parser knows: a grandchild whose
    # emitter listed both its parent and its grandparent keeps the parent
    grand = "cxx . . $ DB/IStorage#"
    parent = "cxx . . $ DB/MergeTreeData#"
    child = "cxx . . $ DB/StorageMergeTree#"
    edges = scip_to_delta._relationship_edges(
        [_si(child, parent, grand)],
        {child: 70},
        {child: {parent, grand}, parent: {grand}},
    )
    assert [(e["from_qualified_name"], e["to_qualified_name"]) for e in edges] == [
        ("DB::StorageMergeTree", "DB::MergeTreeData"),
    ]


def test_a_symbol_with_several_bases_fails_its_document_on_an_incomplete_ancestor_map() -> None:
    """An ancestor scan that skipped a document may lack the relation showing that one
    base reaches another. A method that overrides members of two bases fails its document
    (the converter lists it as skipped). One whose bases the map narrows to one converts:
    a fuller map could only drop more. So does a symbol whose bases give it no edge."""
    mid = "cxx . . $ DB/MergeTreeData#read(a81648bb8024aece)."
    with pytest.raises(scip_to_delta._AncestorsIncomplete):
        scip_to_delta._relationship_edges(
            [_si(OVR_M, mid, BASE_M)], {}, {}, ancestors_complete=False
        )
    edges = scip_to_delta._relationship_edges(
        [_si(OVR_M, mid, BASE_M)], {OVR_M: 7}, {mid: {BASE_M}}, ancestors_complete=False
    )
    assert [(e["edge_kind"], e["to_qualified_name"]) for e in edges] == [
        ("overrides", "DB::MergeTreeData::read")
    ]
    # a method related to two types: mixed pairs are skipped, so nothing is unsure
    assert (
        scip_to_delta._relationship_edges(
            [_si(OVR_M, BASE_T, DER_T)], {}, {}, ancestors_complete=False
        )
        == []
    )


@pytest.mark.asyncio
async def test_an_overload_a_location_resolved_reads_the_overrides_edges_of_its_lent_ids() -> None:
    """A location's overload row keeps its parser id and carries its file's compiler ids in
    `overload_ids`; the compiler tier's `overrides` edges hang on those ids."""
    from server.code.app.symbol import dispatch as m

    seeds = [
        {
            "symbol_id": "parsed",
            "qualified_name": "DB::StorageReplicatedMergeTree::read",
            "kind": "function",
            "overload_ids": ["ovr", "other"],
        }
    ]

    class _Lent(_Repo):
        async def edges_for_symbols(self, org, ns, ids, *, direction, edge_kinds=None, limit=200):
            lent = ["ovr"] if "ovr" in ids else ids
            return await super().edges_for_symbols(
                org, ns, lent, direction=direction, edge_kinds=edge_kinds, limit=limit
            )

    out = await m._dispatch_seeds(_Lent(), "o", "n", seeds)  # type: ignore[arg-type]
    assert [(r["symbol_id"], r["via"]) for r in out] == [("base1", "overrides")]


@pytest.mark.parametrize("reverse", [False, True])
async def test_a_method_name_follows_both_overloads_but_an_id_only_its_own(reverse: bool) -> None:
    from server.code.app.symbol import dispatch
    from server.code.domain.extract.treesitter import symbol_id

    other = "b1f04f8cf2aa1170"
    edges = scip_to_delta._relationship_edges(
        [
            _si(OVR_M, BASE_M),
            _si(
                OVR_M.replace("a81648bb8024aece", other), BASE_M.replace("a81648bb8024aece", other)
            ),
        ],
        {},
    )
    for edge in edges:
        for side in ("from", "to"):
            edge[f"{side}_symbol_id"] = symbol_id(
                edge[f"{side}_qualified_name"], edge[f"{side}_signature"]
            )
    assert len({e["from_symbol_id"] for e in edges}) == len({e["to_symbol_id"] for e in edges}) == 2
    seeds = [
        {
            "symbol_id": e["from_symbol_id"],
            "qualified_name": e["from_qualified_name"],
            "kind": "function",
            "tier": "scip",
            "path": "src/Store.cpp",
        }
        for e in edges
    ]
    if reverse:
        seeds.reverse()

    reads: list[list[str]] = []

    class _Overloads(_Repo):
        async def edges_for_symbols(self, org, ns, ids, *, direction, edge_kinds=None, limit=200):
            assert direction == "callees" and edge_kinds == ["overrides"]
            reads.append(ids)
            return [e for e in edges if e["from_symbol_id"] in ids]

    repo = _Overloads()
    all_bases = await dispatch._dispatch_seeds(repo, "o", "n", seeds)  # type: ignore[arg-type]
    assert reads == [[s["symbol_id"] for s in seeds]]
    assert {r["symbol_id"] for r in all_bases} == {e["to_symbol_id"] for e in edges}
    one = await dispatch._dispatch_seeds(repo, "o", "n", seeds[:1])  # type: ignore[arg-type]
    [expected] = [e for e in edges if e["from_symbol_id"] == seeds[0]["symbol_id"]]
    assert [(r["symbol_id"], r["via"]) for r in one] == [(expected["to_symbol_id"], "overrides")]

    # A refresh can remove just one relationship while both definitions remain.
    edges.remove(expected)
    remaining = await dispatch._dispatch_seeds(repo, "o", "n", seeds)  # type: ignore[arg-type]
    assert [(r["symbol_id"], r["via"]) for r in remaining] == [
        (edges[0]["to_symbol_id"], "overrides")
    ]
