"""Reverse walks must agree with compiler corrections at the same source occurrence."""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from server.code.api.models_symbol import CodeCallersInput
from server.code.app.symbol import graph
from server.code.store.index import CodeRepo
from server.core.errors import BACKEND_NOT_NOW

_SHA = "7" * 40
_PATH = "api.go"


def _edge(tier="treesitter", *, target="Group", spans=((23, 42),), **kw):
    return (
        dict(
            tier=tier,
            path=_PATH,
            line=9,
            from_symbol_id=tier + "-start",
            from_qualified_name="mod::Client::Start",
            to_symbol_id=tier + "-" + target,
            to_qualified_name=f"mod::{target}::Open",
            edge_kind="calls",
            indexed_commit=_SHA,
            site_ranges=list(spans),
            confidence=1.0,
        )
        | kw
    )


class _Repo:
    def __init__(self, *rows, stale=()):
        self.rows = rows
        self.compiler_calls_at_sites = AsyncMock(
            return_value=[r for r in rows if r["tier"] == "scip"]
        )
        self.scip_stale_paths = AsyncMock(return_value=set(stale))

    async def edges_for_symbols(self, org, ns, ids, *, direction, limit, **kw):
        assert (org, ns) == ("org", "ns")
        side = "to" if direction == "callers" else "from"
        return [r for r in self.rows if r[side + "_symbol_id"] in ids][:limit]


async def _walk(monkeypatch, repo, *, name="Group", mixed=True, direction="callers"):
    ids = ["treesitter-" + name]
    if mixed:
        ids.insert(0, "scip-" + name)
    seed = dict(
        symbol_id=ids[0],
        qualified_name=f"mod::{name}::Open",
        name="Open",
        path=_PATH,
        kind="function",
        tier="scip" if mixed else "treesitter",
    )
    if mixed:
        seed["tier_ids"] = ids
    monkeypatch.setattr(graph, "_base_dispatch", AsyncMock(return_value=([], [], ids, "")))
    monkeypatch.setattr(graph, "_fold_members", AsyncMock(return_value=({}, ids, "")))
    monkeypatch.setattr(
        graph, "_floor_reads", AsyncMock(return_value=((0, 0), {_PATH}, False, set(), False))
    )
    result = await graph.graph_walk(
        repo,
        "org",
        "ns",
        CodeCallersInput(name=seed["qualified_name"], edge_kinds=["calls"]),
        direction=direction,
        seeds=[seed],
        overlay=None,
    )
    return [(e.from_symbol, e.to_symbol, e.tier) for e in result.edges]


async def test_corrected_receiver_is_consistent_in_either_direction(monkeypatch):
    repo = _Repo(_edge(), _edge("scip", target="Item"))
    corrected = [("mod::Client::Start", "mod::Item::Open", "scip")]
    assert await _walk(monkeypatch, repo, name="start", direction="callees") == corrected
    assert await _walk(monkeypatch, repo, name="Item") == corrected
    repo.compiler_calls_at_sites.assert_not_awaited()
    assert await _walk(monkeypatch, repo) == []
    repo.compiler_calls_at_sites.assert_awaited_once_with("org", "ns", [(_PATH, 9)])
    repo.scip_stale_paths.assert_awaited_once_with("org", "ns", [_PATH])


@pytest.mark.parametrize(
    "change",
    [
        {"path": "other.go"},
        {"line": 10},
        {"indexed_commit": "8" * 40},
        {"site_ranges": []},
        {"site_ranges": [(23, 41)]},
        {"site_ranges": [(31, 41)]},
        {"site_ranges": [(23, 23)]},
        {"site_ranges": [(0, 30)] * 32 + [(23, 42)]},
        {"from_qualified_name": "mod::Other::Start"},
        {"to_qualified_name": "mod::Item::Close"},
        {"to_qualified_name": "mod::Group::Open"},
        {"confidence": 0.5},
        {"edge_kind": "reads"},
    ],
)
async def test_only_unambiguous_compiler_ownership_can_overrule_a_parser(monkeypatch, change):
    repo = _Repo(_edge(), _edge("scip", target="Item") | change)
    assert await _walk(monkeypatch, repo) == [
        ("mod::Client::Start", "mod::Group::Open", "treesitter")
    ]


@pytest.mark.parametrize(
    "extra",
    [
        [_edge("scip", target="Other")],
        [_edge("scip", target="Other", spans=())],
    ],
)
async def test_conflicting_compiler_targets_keep_the_original_evidence(monkeypatch, extra):
    repo = _Repo(_edge(), _edge("scip", target="Item"), *extra)
    assert await _walk(monkeypatch, repo)


async def test_partial_coverage_on_one_line_cannot_remove_the_other_call(monkeypatch):
    first = _edge(spans=[(23, 42), (56, 72)])
    other = _edge("scip", target="Item")
    assert await _walk(monkeypatch, _Repo(first, other))
    assert not await _walk(
        monkeypatch, _Repo(first, _edge("scip", target="Item", spans=first["site_ranges"]))
    )
    calls = await _walk(monkeypatch, _Repo(first, other), name="start", direction="callees")
    assert {target for _, target, _ in calls} == {"mod::Group::Open", "mod::Item::Open"}


async def test_single_tier_incomplete_or_stale_evidence_keeps_the_caller(monkeypatch):
    for first in (_edge(spans=[]), _edge(indexed_commit=""), _edge(spans=[(23, 42)] * 33)):
        repo = _Repo(first, _edge("scip", target="Item"))
        assert await _walk(monkeypatch, repo)
        repo.compiler_calls_at_sites.assert_not_awaited()
    repo = _Repo(_edge(), _edge("scip", target="Item"), stale={_PATH})
    assert await _walk(monkeypatch, repo, mixed=False)
    repo.compiler_calls_at_sites.assert_not_awaited()
    assert await _walk(monkeypatch, repo)
    repo.scip_stale_paths.assert_awaited_once()


async def test_compiler_site_read_is_bounded_and_tenant_scoped():
    ch = AsyncMock()
    repo = CodeRepo(ch)
    assert await repo.compiler_calls_at_sites("org", "ns", []) == []
    ch.query_all.assert_not_awaited()
    ch.query_all.return_value = [_edge("scip", target="Item")] * 257
    assert await repo.compiler_calls_at_sites("org", "ns", [(_PATH, 9)]) == []
    sql, params = ch.query_all.await_args.args
    assert "org = {org:String} AND namespace = {ns:String}" in sql
    assert "tier = 'scip'" in sql and "edge_kind = 'calls'" in sql
    assert "HAVING is_live = 1" in sql and "LIMIT 257" in sql
    assert "arraySlice(site_ranges, 1, 33)" in sql
    assert params == {"org": "org", "ns": "ns", "paths": [_PATH], "sites": [(_PATH, 9)]}


async def test_a_different_call_on_the_same_line_survives_different_caller_spellings(monkeypatch):
    parser = _edge(from_qualified_name="mod::Client.Start", to_qualified_name="mod::Group.Open")
    compiler = _edge("scip", target="Item", spans=[(56, 72)])
    calls = await _walk(monkeypatch, _Repo(parser, compiler), name="start", direction="callees")
    assert {r[1] for r in calls} == {"mod::Group.Open", "mod::Item::Open"}


@pytest.mark.parametrize("target", ["mod::Open", "pkg.alpha::Open"])
async def test_module_prefixes_alone_are_not_receiver_evidence(monkeypatch, target):
    repo = _Repo(
        _edge(to_qualified_name=target),
        _edge("scip", target="Item", to_qualified_name="pkg.beta::Open"),
    )
    assert await _walk(monkeypatch, repo)
    repo.compiler_calls_at_sites.assert_not_awaited()


async def test_other_owner_at_the_same_span_makes_the_target_ambiguous(monkeypatch):
    other = _edge(
        "scip", target="Peer", from_qualified_name="mod::Client.Start", from_symbol_id="s2"
    )
    repo = _Repo(_edge(), _edge("scip", target="Item"), other)
    assert await _walk(monkeypatch, repo)


@pytest.mark.parametrize("method", ["compiler_calls_at_sites", "scip_stale_paths"])
@pytest.mark.parametrize("failure", [TimeoutError, ConnectionError, *BACKEND_NOT_NOW])
async def test_optional_checks_keep_the_ordinary_evidence_when_unavailable(
    monkeypatch, method, failure
):
    from server.observability import degradations

    notes = []
    monkeypatch.setattr(degradations, "partial", lambda *args: notes.append(args))
    repo = _Repo(_edge(), _edge("scip", target="Item"))
    getattr(repo, method).side_effect = failure("store unavailable")
    assert await _walk(monkeypatch, repo)
    assert len(notes) == 1 and notes[0][0] == "code_index"
    getattr(repo, method).side_effect = PermissionError()
    with pytest.raises(PermissionError):
        await _walk(monkeypatch, repo)


async def test_incomplete_store_batches_are_never_split_into_separate_decisions():
    ch = AsyncMock()
    repo = CodeRepo(ch)
    assert not await repo.compiler_calls_at_sites("org", "ns", [(_PATH, i) for i in range(65)])
    assert not await repo.compiler_calls_at_sites(
        "org", "ns", [("src/" + "x" * 900, i) for i in range(50)]
    )
    ch.query_all.assert_not_awaited()
