"""A search can use bounded graph evidence without changing exact or failed routes."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from server.code.api.models_search import CodeSearchInput
from server.code.app import search_cursor, search_memo
from server.code.app.search import connectivity as graph
from server.code.app.search.state import CodeSearchResult, _SearchState
from server.code.app.search.window import _order_window
from server.code.domain.deadline import Budget
from server.code.domain.units import CodeUnit, unit_from_chunk
from server.settings import settings

_HEAD = "b" * 40
_QUERY = "how does handler reach writer"
_ORDER = ["handler", "noise", "writer"]


def _row(name: str, path: str = "") -> dict[str, Any]:
    return {
        "chunk_id": "chunk-" + name,
        "symbol_ids": [name],
        "path": path or f"src/{name}.py",
        "scope": name,
        "start_line": 1,
        "end_line": 4,
        "kind": "function",
        "content": f"def {name}(): ...",
    }


def _site(u: str, v: str, tier: str = "treesitter") -> dict[str, Any]:
    return {
        "from_symbol_id": u,
        "to_symbol_id": v,
        "from_qualified_name": u,
        "to_qualified_name": v,
        "tier": tier,
        "edge_kind": "calls",
        "path": f"src/{u}.py",
        "line": 3,
        "confidence": 1.0,
        "indexed_commit": _HEAD,
    }


class _Repo:
    def __init__(self) -> None:
        self.sites = [_site("handler", "check"), _site("check", "writer")]
        self.calls: list[list[str]] = []
        self.rows: dict[str, dict[str, Any]] = {}
        self.failure: Exception | None = None
        self.stale: set[str] = set()
        self.pause = False
        self.cancelled = False

    async def get_state(self, org, ns, key):
        assert (org, ns, key) == ("org", "ns", "git_head")
        return _HEAD

    async def edges_for_symbols(self, org, ns, ids, **kw):
        assert (org, ns) == ("org", "ns")
        self.calls.append(ids)
        if self.failure:
            raise self.failure
        if self.pause:
            try:
                await asyncio.Future()
            finally:
                self.cancelled = True
        assert kw["min_confidence"] == 0.8
        assert kw["with_revision"] and kw["edge_kinds"] == ["calls"]
        assert kw["per_match"] == 33 and 0 < kw["limit"] <= 1025
        key = "to_symbol_id" if kw["direction"] == "callers" else "from_symbol_id"
        return [site for site in self.sites if site[key] in ids][: kw["limit"]]

    async def symbol_spans_by_ids(self, org, ns, ids, *, source_only):
        assert source_only and (org, ns) == ("org", "ns")
        return [
            dict(symbol_id=s, qualified_name=s, extent_commit=_HEAD, **self.rows.get(s, _row(s)))
            for s in ids
        ]

    async def file_rows_for_paths(self, org, ns, paths):
        assert (org, ns) == ("org", "ns")
        return {p: dict(indexed_commit=_HEAD, index_error="", loc=10) for p in paths}

    async def scip_stale_paths(self, org, ns, paths):
        return self.stale.intersection(paths)

    async def definition_chunks(self, org, ns, model, definitions):
        assert (org, ns, model) == ("org", "ns", "model")
        return [_row(s) for _, s in definitions]


def _state() -> _SearchState:
    result = CodeSearchResult()
    return _SearchState(
        result, result.retrieval_work, "model", None, False, "hybrid", "hybrid", True, True
    )


async def _run(
    repo: Any,
    st: _SearchState,
    *,
    method: str = "support",
    query: str = _QUERY,
    prefix: str = "",
) -> list[CodeUnit]:
    rows = [_row(s) for s in _ORDER]
    return await graph.rank_connected(
        repo,
        "org",
        "ns",
        st,
        [unit_from_chunk(row) for row in rows],
        {row["chunk_id"]: row["symbol_ids"] for row in rows},
        query=query,
        method=method,
        path_prefix=prefix,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["support", "pagerank", "weighted"])
async def test_exact_matches_survive_a_batched_walk_to_an_unmatched_helper(method: str) -> None:
    repo, st = _Repo(), _state()
    repo.sites += [_site("handler", "check", tier="scip"), _site("handler", "check")]
    units = await _run(repo, st, method=method)
    assert [u.symbol for u in units] == ["handler", "writer", "check", "noise"]
    assert units[2].via == "connectivity"
    units[1].score, units[3].score = 0.1, 0.9
    await _order_window(
        repo,
        "org",
        "ns",
        st,
        units,
        query=_QUERY,
        top_k=3,
        path_prefix="",
        sort_by="score",
        min_fan_in=0,
        exclude_unit_ids=None,
    )
    assert [u.symbol for u in st.result.pool[:3]] == ["handler", "writer", "check"]
    assert st.work["connectivity_edges"] == 2
    assert st.work["connectivity_compiler"] == 1
    assert st.work["connectivity_" + method] == 1
    assert repo.calls == [["handler", "writer"]] * 2 + [["check"]] * 2
    assert not st.result.partial


@pytest.mark.asyncio
async def test_shared_sink_and_duplicate_sites_cannot_outvote_a_directed_bridge() -> None:
    repo, st = _Repo(), _state()
    repo.sites += [_site("handler", "logger"), _site("writer", "logger")] * 3
    repo.sites += [_site(f"caller{i}", "logger") for i in range(8)]
    units = await _run(repo, st)
    assert units[2].symbol == "check"
    assert st.work["connectivity_compiler"] == 0
    assert st.work["connectivity_nodes"] == 12


@pytest.mark.asyncio
async def test_skip_without_independent_seeds_or_when_order_is_protected() -> None:
    repo = _Repo()
    for query in ("handler handler", "handler writer src/handler.py:32", "handler"):
        assert [u.symbol for u in await _run(repo, _state(), query=query)] == _ORDER
    for attribute, value in (
        ("constrained", True),
        ("reranked", frozenset({"x"})),
        ("shape", "symbol"),
    ):
        st = _state()
        setattr(st, attribute, value)
        await _run(repo, st)
    st = _state()
    st.result.abstain = True
    await _run(repo, st)
    assert not repo.calls


@pytest.mark.asyncio
@pytest.mark.parametrize("gap", ["disconnected", "low_confidence", "wrong_owner", "other_path"])
async def test_unsupported_edges_do_not_supply_or_reorder_hits(gap: str) -> None:
    repo, st = _Repo(), _state()
    if gap == "disconnected":
        repo.sites.pop()
    elif gap == "low_confidence":
        repo.sites[0]["confidence"] = 0.6
    elif gap == "wrong_owner":
        repo.sites[0]["line"] = 50
    else:
        repo.rows["check"] = _row("check", "outside/check.py")
    units = await _run(repo, st, prefix="src/")
    assert [u.symbol for u in units] == _ORDER
    assert not st.result.partial
    assert not st.work.get("connectivity_candidates")


@pytest.mark.asyncio
@pytest.mark.parametrize("gap", ["stale", "compiler", "cap", "storage", "deadline", "timeout"])
async def test_incomplete_graph_keeps_fused_order_and_discloses_a_gap(
    gap: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, st = _Repo(), _state()
    if gap == "stale":
        repo.sites[1]["indexed_commit"] = "a" * 40
    elif gap == "compiler":
        repo.sites[0]["tier"] = "scip"
        repo.stale.add("src/handler.py")
    elif gap == "cap":
        repo.sites += [_site("handler", f"hub{i}") for i in range(32)]
    elif gap == "storage":
        repo.failure = OSError("private diagnostic")
    elif gap == "deadline":
        st.result.budget = Budget(ms=1)
    elif gap == "timeout":
        repo.pause = True
        monkeypatch.setattr(graph, "_MAX_SECONDS", 0.01)
    units = await _run(repo, st)
    assert [u.symbol for u in units] == _ORDER
    assert st.result.partial and st.result.epistemic == "partial"
    assert "connectivity" in st.result.partial_reason
    assert "private" not in st.result.partial_reason
    assert repo.cancelled == (gap == "timeout")
    if gap == "deadline":
        assert not repo.calls


@pytest.mark.asyncio
async def test_denial_is_not_partial_evidence() -> None:
    repo = _Repo()
    repo.failure = PermissionError()
    with pytest.raises(PermissionError):
        await _run(repo, _state())


def test_connectivity_bypasses_the_memo_and_binds_the_cursor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "code_search_memo_enabled", True)
    plain = CodeSearchInput(query=_QUERY)
    assert plain.connectivity == "off" and search_memo.enabled(plain)
    modes = [
        plain.model_copy(update={"connectivity": m}) for m in ("support", "pagerank", "weighted")
    ]
    assert all(not search_memo.enabled(mode) for mode in modes)
    assert (
        len(
            {
                search_cursor.params_hash(inp, rerank="", embedding_model="model")
                for inp in [plain, *modes]
            }
        )
        == 4
    )
