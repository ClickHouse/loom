"""A search can use bounded graph evidence without changing exact or failed routes."""

from __future__ import annotations

import asyncio
from itertools import pairwise
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock, patch

import pytest
from clickhouse_connect.driver.exceptions import OperationalError

from server.code.api.models_search import CodeSearchInput
from server.code.app import risk, search_cursor, search_memo
from server.code.app.search import connectivity as graph
from server.code.app.search import handler, search
from server.code.app.search.rerank import _rerank_stage
from server.code.app.search.state import CodeSearchResult, _SearchState
from server.code.app.search.window import _order_window
from server.code.domain.connectivity import connections, support, unique_interior
from server.code.domain.deadline import Budget
from server.code.domain.index.compiler_tiers import WATERMARK_KEYS
from server.code.domain.index.state import NAME_TABLE_KEY, REPAIR_KEYS, SHIPMENT_UNFINISHED_KEY
from server.code.domain.units import CodeUnit, unit_from_chunk
from server.settings import settings
from tests.unit.clock_fake import ManualClock, idle_time
from tests.unit.code_search_world import PickModel
from tests.unit.test_ch_client_hygiene import _NET, _client, _FakeAsync

_HEAD = "b" * 40
_QUERY = "how does handler reach writer"
_ORDER = ["handler", "noise", "writer"]
_CHAIN = ["handler", "validate", "convert", "serialize", "writer"]
_ROUTE = ["handler", "writer", "convert", "validate", "serialize"]
_EIGHT = ["handler", "writer", "validate", "render", "parse", "submit", "archive", "flush"]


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


def _state_read(head=_HEAD, **entries):
    return {"ns": {"git_head": {"value": head, "version": 1}, **entries}}, 99


class _Repo:
    def __init__(self) -> None:
        self.stats_calls: list[list[str]] = []
        self.sites = [_site("handler", "check"), _site("check", "writer")]
        self.calls: list[list[str]] = []
        self.rows: dict[str, dict[str, Any]] = {}
        self.failure: Exception | None = None
        self.stale: set[str] = set()
        self.pause = False
        self.cancelled = False

    async def state_with_clock(self, org, namespaces):
        assert (org, namespaces) == ("org", ["ns"])
        return _state_read()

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

    async def symbol_stats(self, org, ns, ids):
        assert (org, ns) == ("org", "ns")
        self.stats_calls.append(ids)
        return {sid: {"fan_in_nontest": 11} for sid in ids}

    async def chunks_by_keys(self, org, ns, model, keys):
        return [_row(key.removeprefix("chunk-")) for _, key in keys]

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
    rows: list[dict[str, Any]] | None = None,
) -> list[CodeUnit]:
    if rows is None:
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


def _route_repo(names=_ORDER):
    repo = _Repo()
    repo.sites = [_site(u, v, "scip") for u, v in pairwise(_CHAIN)]
    rows = [_row(s) for s in names]
    repo.code_corpus_stats = AsyncMock(return_value=({}, 100, 50.0))
    repo.lexical_search_chunks = AsyncMock(
        return_value=[dict(row, lex_score=10.0 - i) for i, row in enumerate(rows)]
    )
    repo.vector_search_chunks = AsyncMock(
        return_value=[dict(row, distance=0.1 + 0.01 * i) for i, row in enumerate(rows)]
    )
    repo.symbols_fuzzy = AsyncMock(return_value=[])
    repo.symbols_named = AsyncMock(return_value=[])
    repo.definition_chunks = AsyncMock(wraps=repo.definition_chunks)
    repo.pr_corpus_stats = AsyncMock(return_value=([], 0))
    repo.unit_signals = AsyncMock(return_value={})
    return repo


async def _page(repo, *, query=_QUERY, method="support", bodies="none", **options):
    # These in-memory walks test ordering. A pause on the host must not turn
    # one into a partial answer. The timeout and elapsed checks share a clock.
    loop = asyncio.get_running_loop()
    clock = ManualClock(t=loop.time())
    with idle_time(loop, clock), patch.object(graph, "time", clock):
        return await search(
            repo,
            "org",
            "ns",
            query=query,
            bodies=bodies,
            embedder=SimpleNamespace(model="model", embed=AsyncMock(return_value=[1.0, 0.0])),
            embedding_model="model",
            legs="hybrid",
            llm_legs="none",
            rerank_endpoint="none",
            connectivity=method,
            deadline_ms=0,
            **options,
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["support", "pagerank", "weighted"])
@pytest.mark.parametrize("annotate", [False, True])
async def test_page_completes_one_directed_route_in_the_existing_batches(
    method, annotate, monkeypatch
) -> None:
    repo = _route_repo()
    prefetch = risk.RiskPrefetch(repo, "org", "ns", top_k=5) if annotate else None
    reads = AsyncMock(return_value={})
    facts = AsyncMock(side_effect=lambda _repo, _org, _ns, paths: risk._PathFacts(paths=set(paths)))
    monkeypatch.setattr("server.code.app.unit_risk.read_rows", reads)
    monkeypatch.setattr(risk, "_read_path_facts", facts)
    monkeypatch.setattr(risk, "_annotate_from", AsyncMock(return_value=0))
    result = await _page(repo, method=method, risk_prefetch=prefetch)
    if prefetch:
        await prefetch.annotate(result.units, reserve_tokens=1000)
    assert not result.partial and result.retrieval_work["connectivity_edges"] == 4
    assert [u.symbol for u in result.units] == _ROUTE
    assert [u.symbol for u in result.pool[5:]] == ["noise"]
    assert all(u.via == "connectivity" and u.fan_in == 11 for u in result.units[2:])
    assert reads.await_count == facts.await_count == int(annotate)
    assert len(repo.calls) == 4
    repo.definition_chunks.assert_awaited_once()
    assert len(repo.stats_calls) == 2 and sorted(repo.stats_calls[-1]) == sorted(_CHAIN[1:-1])


@pytest.mark.parametrize("steps", [2, 3, 4])
def test_unique_route_has_one_predecessor_at_every_step(steps):
    chain = _CHAIN[: steps + 1]
    start, end = chain[0], chain[-1]
    edges = dict.fromkeys(pairwise(chain), "scip")
    edges[chain[1], start] = "treesitter"
    graph = connections([end, start], edges, limit=32)
    assert unique_interior(graph, edges, start, end) == tuple(chain[1:-1])
    assert not unique_interior(graph, edges, end, start)
    graph.partial = True
    assert not unique_interior(graph, edges, start, end)
    edges[start, "other"] = edges["other", chain[2]] = "scip"
    graph = connections([start, end], edges, limit=32)
    assert not unique_interior(graph, edges, start, end)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "options",
    [
        {"query": "how does writer reach handler"},
        {"query": "how does handler reach writer and who calls it"},
        {"query": "handler writer"},
        {"query": "how does Handler reach writer"},
        {"exclude_unit_ids": ["chunk-convert"]},
        {"exclude_unit_ids": ["chunk-handler"]},
        {"exclude_unit_ids": ["chunk-validate"]},
        {"exclude_unit_ids": ["chunk-serialize"]},
        {"exclude_unit_ids": ["chunk-writer"]},
    ],
)
async def test_page_keeps_the_blend_without_a_clear_direction_or_for_an_exclusion(options):
    repo = _route_repo()
    page = await _page(repo, **options)
    assert not {"validate", "serialize"}.intersection(u.symbol for u in page.pool)
    assert page.retrieval_work["connectivity_candidates"] == 1
    assert len(repo.calls) == 4


@pytest.mark.asyncio
async def test_direction_comes_from_the_query_and_budgets_only_cut_the_page():
    query = "Trace the call path from handler to writer."
    names = list(reversed(_ORDER))
    page = await _page(_route_repo(names), query=query)
    assert [u.symbol for u in page.units] == ["writer", "handler", *_ROUTE[2:]]
    for budget in (1, 100, page.tokens_returned - 1, page.tokens_returned):
        cut = await _page(_route_repo(names), query=query, bodies="auto", token_budget=budget)
        assert [u.symbol for u in cut.pool] == [u.symbol for u in page.pool]
        assert [u.symbol for u in cut.units] == [u.symbol for u in page.units[: len(cut.units)]]
        assert cut.tokens_returned <= budget
        assert (len(cut.units) == len(page.units)) == (budget == page.tokens_returned)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "size,next_size,budget", [(3, 5, 2000), (5, 3, 2000), (5, 5, 170), (3, 3, 2000), (4, 2, 2000)]
)
async def test_research_preserves_the_same_order_across_page_sizes(size, next_size, budget):
    first = await _page(_route_repo(), top_k=size, token_budget=2000)
    page = await _page(_route_repo(), top_k=size + next_size, token_budget=budget, page_offset=size)
    assert [u.symbol for u in first.units + page.units] == [*_ROUTE, "noise"]
    assert [u.symbol for u in first.pool] == [u.symbol for u in page.pool] == [*_ROUTE, "noise"]


@pytest.mark.asyncio
@pytest.mark.parametrize("excluded", ["unrelated", "chunk-noise"])
async def test_research_keeps_the_route_when_only_unrelated_units_are_excluded(excluded):
    first = await _page(_route_repo(), top_k=3)
    repo = _route_repo()
    page = await _page(repo, top_k=6, page_offset=3, exclude_unit_ids=[excluded])
    expected = [u.symbol for u in first.pool if u.unit_id != excluded]
    assert [u.symbol for u in first.units + page.units] == expected
    assert [u.symbol for u in page.pool] == expected
    assert len(repo.calls) == 4
    repo.definition_chunks.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("hop", [0, 1, 3])
@pytest.mark.parametrize("route,other", [("treesitter", "scip"), ("scip", "treesitter")])
async def test_route_defers_on_conflicting_tiers_at_the_same_call_site(hop, reverse, route, other):
    repo = _route_repo()
    repo.sites[hop].update(tier=route, confidence=0.9)
    repo.sites.append(_site(_CHAIN[hop], "Group::" + _CHAIN[hop + 1], other))
    if reverse:
        repo.sites.reverse()
    page = await _page(repo)
    assert [u.symbol for u in page.pool] == ["handler", "writer", "convert", "noise"]
    assert len(repo.calls) == 4
    repo.definition_chunks.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "compiler,watermark,complete",
    [
        (True, "", False),
        (False, "scip_commit_py", False),
        (False, "scip_commit_go", True),
        (False, "", True),
    ],
)
async def test_inbound_only_hop_needs_compiler_agreement_in_a_mixed_graph(
    compiler, watermark, complete
):
    repo = _route_repo()
    if not compiler:
        for edge in repo.sites:
            edge["tier"] = "treesitter"
    repo.sites[2].update(tier="treesitter", confidence=0.9)
    if not complete:
        # The incoming lookup of serialize cannot see this competing target.
        repo.sites.append(_site("convert", "Group::serialize", "scip"))
    if watermark:
        repo.state_with_clock = AsyncMock(return_value=_state_read(**{watermark: {"value": _HEAD}}))
    page = await _page(repo)
    expected = _ROUTE if complete else ["handler", "writer", "convert", "noise"]
    assert [u.symbol for u in page.units] == expected
    assert len(repo.calls) == 4 and all("convert" not in ids for ids in repo.calls)
    repo.definition_chunks.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("owner", ["handler", "serialize"])
async def test_recursive_compiler_call_also_requires_outgoing_coverage(owner):
    repo = _route_repo()
    for site in repo.sites:
        site.update(tier="treesitter", confidence=0.9)
    repo.sites += [_site("convert", "Group::serialize", "scip"), _site(owner, owner, "scip")]
    page = await _page(repo)
    assert [u.symbol for u in page.units] == ["handler", "writer", "convert", "noise"]
    assert page.retrieval_work["connectivity_edges"] == 4
    assert len(repo.calls) == 4 and all("convert" not in ids for ids in repo.calls)


@pytest.mark.asyncio
@pytest.mark.parametrize("hop", [0, 1, 3])
async def test_outbound_coverage_keeps_an_uncontested_parser_hop(hop):
    repo = _route_repo()
    repo.sites[hop].update(tier="treesitter", confidence=0.9)
    assert [u.symbol for u in (await _page(repo)).units] == _ROUTE
    assert len(repo.calls) == 4


@pytest.mark.asyncio
@pytest.mark.parametrize("line", [3, 4])
async def test_recursive_target_can_contradict_a_hop_without_adding_a_link(line):
    repo = _route_repo()
    chain = ["handler", "First::visit", "Second::visit", "serialize", "writer"]
    repo.sites = [_site(u, v, "scip") for u, v in pairwise(chain)]
    repo.sites[1].update(tier="treesitter", confidence=0.9)
    repo.sites.append(dict(_site(chain[1], chain[1], "scip"), line=line))
    page = await _page(repo)
    expected = ["handler", "writer", chain[2]]
    expected += ["noise"] if line == 3 else [chain[1], "serialize"]
    assert [u.symbol for u in page.units] == expected
    assert page.retrieval_work["connectivity_edges"] == 4
    assert len(repo.calls) == 4


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "extra",
    [
        [_site("handler", "validate")],
        [_site("handler", "load"), _site("handler", "Group::load", "scip")],
        [dict(_site("handler", "Group::validate"), line=4)],
        [_site("serialize", "Group::validate")],
    ],
)
async def test_route_accepts_agreeing_tiers_and_unrelated_calls(extra):
    repo = _route_repo()
    repo.sites.extend(extra)
    assert [u.symbol for u in (await _page(repo)).units] == _ROUTE


@pytest.mark.asyncio
async def test_page_does_not_break_ties_or_fill_a_sampled_route():
    repo = _route_repo()
    repo.sites += [_site("handler", "alternate"), _site("alternate", "convert")]
    assert [u.symbol for u in (await _page(repo)).units] == [
        "handler",
        "writer",
        "convert",
        "noise",
    ]
    repo = _route_repo()
    repo.sites += [_site("validate", f"other{i}") for i in range(32)]
    page = await _page(repo)
    assert page.retrieval_work["connectivity_sampled"]
    assert not {"validate", "serialize"}.intersection(u.symbol for u in page.pool)


@pytest.mark.asyncio
@pytest.mark.parametrize("first", [False, True])
@pytest.mark.parametrize("line,confidence", [(2, 0.6), (7, 1.0)])
async def test_a_rejected_site_does_not_hide_a_verified_call_pair(first, line, confidence):
    repo = _route_repo()
    duplicate = dict(_site("handler", "validate"), line=line, confidence=confidence)
    repo.sites.insert(0 if first else len(repo.sites), duplicate)
    page = await _page(repo)
    assert [u.symbol for u in page.units] == _ROUTE
    assert page.retrieval_work["connectivity_edges"] == 4
    assert len(repo.calls) == 4


@pytest.mark.asyncio
@pytest.mark.parametrize("ineligible", [False, True])
@pytest.mark.parametrize("reverse", [False, True])
async def test_filtering_an_alternative_cannot_make_the_route_unique(ineligible, reverse):
    repo = _route_repo()
    if reverse:
        repo.sites += [_site("alternate", "writer"), _site("convert", "alternate")]
    else:
        repo.sites += [_site("handler", "alternate"), _site("alternate", "convert")]
    if ineligible:
        repo.rows["alternate"] = _row("alternate", "tests/alternate.py")
    else:
        repo.sites[-1]["from_qualified_name"] = "wrong_owner"
    page = await _page(repo)
    assert [u.symbol for u in page.units] == ["handler", "writer", "convert", "noise"]


@pytest.mark.asyncio
async def test_an_excluded_test_caller_is_outside_the_requested_direction():
    repo = _route_repo()
    repo.sites.append(_site("check", "handler"))
    repo.rows["check"] = _row("check", "tests/check.py")
    assert [u.symbol for u in (await _page(repo)).units] == _ROUTE


@pytest.mark.asyncio
async def test_route_never_opens_an_extra_definition_or_stats_read():
    repo = _route_repo([*_ORDER, "convert"])
    result = await _page(repo)
    assert len(repo.stats_calls) == 1
    repo.definition_chunks.assert_not_awaited()
    assert "serialize" not in [u.symbol for u in result.pool]

    repo = _route_repo()
    repo.definition_chunks.return_value = [_row("validate"), _row("serialize")]
    result = await _page(repo)
    assert len(repo.stats_calls) == 1
    assert len(result.pool) == len(_ORDER)

    repo = _route_repo()
    repo.rows["validate"] = dict(_row("validate"), start_line=2)
    repo.function_chunk_starts = AsyncMock(return_value={})
    result = await _page(repo)
    repo.function_chunk_starts.assert_not_awaited()
    assert [u.symbol for u in result.units] == ["handler", "writer", "convert", "noise"]


@pytest.mark.asyncio
async def test_page_needs_all_verified_definitions_and_unique_endpoint_spellings():
    repo = _route_repo()
    repo.definition_chunks.return_value = [
        _row("convert"),
        _row("validate"),
        dict(_row("serialize"), symbol_ids=["other"]),
    ]
    assert [u.symbol for u in (await _page(repo)).units] == [
        "handler",
        "writer",
        "convert",
        "noise",
    ]
    repo = _route_repo([*_ORDER, "Another::writer"])
    prefetch = Mock()
    assert "serialize" not in [u.symbol for u in (await _page(repo, risk_prefetch=prefetch)).pool]
    prefetch.start.assert_called_once()
    assert "convert" not in [u.symbol for u in prefetch.start.call_args.args[0]]
    repo = _route_repo()
    repo.sites.append(_site("Another::writer", "handler"))
    assert "serialize" not in [u.symbol for u in (await _page(repo)).pool]


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["support", "pagerank", "weighted"])
async def test_hybrid_keeps_unscored_steps_ahead_of_a_shared_sink_without_a_lookup(method):
    callers = [f"caller{i}" for i in range(6)]
    repo = _route_repo([*_ORDER, "logger", *callers, "serialize", "convert", "validate"])
    repo.lexical_search_chunks.return_value = repo.lexical_search_chunks.return_value[:3]
    repo.sites.extend(_site(name, "logger") for name in ["handler", "writer", *callers])

    page = await _page(repo, method=method)
    assert [u.symbol for u in page.units] == _ROUTE
    assert all(u.via == "vector" for u in page.units[2:])
    assert len(repo.calls) == 4 and len(repo.stats_calls) == 1
    repo.definition_chunks.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["support", "pagerank", "weighted"])
async def test_no_route_override_when_the_ordinary_blend_scores_all_helpers(method):
    repo = _route_repo()
    repo.sites = [
        _site("handler", "check"),
        _site("check", "commit"),
        _site("commit", "writer"),
        _site("handler", "logger", "scip"),
        _site("writer", "logger", "scip"),
    ]
    explicit = await _page(repo, method=method)
    plain = await _page(repo, method=method, query="handler writer")
    assert [u.symbol for u in explicit.pool] == [u.symbol for u in plain.pool]
    assert explicit.units[2].symbol == ("check" if method == "support" else "logger")


@pytest.mark.asyncio
async def test_connectivity_off_keeps_the_original_page():
    repo = _route_repo()
    assert {u.symbol for u in (await _page(repo, method="off")).pool} == set(_ORDER)
    assert not repo.calls
    repo.definition_chunks.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["support", "pagerank", "weighted"])
async def test_exact_matches_survive_a_batched_walk_to_an_unmatched_helper(method: str) -> None:
    repo, st = _Repo(), _state()
    repo.sites += [_site("handler", "check", tier="scip"), _site("handler", "check")]
    units = await _run(repo, st, method=method)
    assert [u.symbol for u in units] == ["handler", "writer", "check", "noise"]
    assert units[2].via == "connectivity"
    assert units[2].fan_in == 11 and repo.stats_calls == [["check"]]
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
    # Each caller is two hops from both seeds through the shared logger.
    assert repo.stats_calls == [[*(f"caller{i}" for i in range(8)), "check", "logger"]]
    assert st.work["connectivity_compiler"] == 0
    assert st.work["connectivity_nodes"] == 12


@pytest.mark.asyncio
async def test_three_calls_beat_an_immediate_shared_sink_but_do_not_change_plain_pagerank() -> None:
    repo = _Repo()
    repo.sites = [
        _site("handler", "check"),
        _site("check", "commit"),
        _site("commit", "writer"),
        _site("handler", "logger", "scip"),
        _site("writer", "logger", "scip"),
    ]
    for _ in range(2):
        units = await _run(repo, _state())
        assert [u.symbol for u in units[:4]] == ["handler", "writer", "check", "commit"]
        assert (await _run(repo, _state(), method="pagerank"))[2].symbol == "logger"
        repo.sites.reverse()


def test_shortest_route_can_pass_through_a_third_seed() -> None:
    edges = dict.fromkeys([("a", "b"), ("b", "c"), ("a", "x"), ("x", "y"), ("y", "c")], "scip")
    assert connections(["a", "b", "c"], edges, limit=32).bridges == set()


def test_only_shortest_simple_directed_connectors_get_priority() -> None:
    pairs = [
        ("a", "x"),
        ("a", "y"),
        ("x", "z"),
        ("y", "z"),
        ("z", "b"),
        ("x", "c"),
        ("c", "x"),
        ("c", "a"),
        ("y", "w"),
        ("w", "z"),
        ("a", "sink"),
        ("b", "sink"),
        ("source", "a"),
        ("source", "b"),
    ]
    edges = dict.fromkeys(pairs, "treesitter")
    graph = connections(["a", "b"], edges, limit=32)
    assert graph.bridges == {"x", "y", "z"}
    values = support(graph)
    assert min(values[x] for x in graph.bridges) > max(values["sink"], values["source"])
    edges["a", "b"] = "scip"
    assert not connections(["a", "b"], edges, limit=32).bridges
    del edges["a", "b"], edges["z", "b"]
    assert not connections(["a", "b"], edges, limit=32).bridges


@pytest.mark.asyncio
@pytest.mark.parametrize("room,peak", [(132, 2), (131, 1)])
async def test_edge_reads_overlap_only_if_both_fit_the_remaining_budget(
    monkeypatch, room, peak
) -> None:
    repo = _Repo()
    fetch = repo.edges_for_symbols
    active = maximum = 0
    limits = []

    async def count(*args, **kwargs):
        nonlocal active, maximum
        limits.append(kwargs["limit"])
        active += 1
        maximum = max(active, maximum)
        try:
            await asyncio.sleep(0)
            return await fetch(*args, **kwargs)
        finally:
            active -= 1

    monkeypatch.setattr(repo, "edges_for_symbols", count)
    rows = await graph._edges(repo, "org", "ns", ["handler", "writer"], room)
    assert [r["from_symbol_id"] for r in rows] == ["check", "handler"]
    assert maximum == peak and active == 0
    assert limits == ([67, 67] if peak == 2 else [132, 131])


@pytest.mark.asyncio
async def test_failed_edge_read_cancels_its_peer_before_returning(monkeypatch) -> None:
    repo, st = _Repo(), _state()
    started = asyncio.Event()
    stopped = asyncio.Event()

    async def fail(*args, direction, **kwargs):
        if direction == "callees":
            await started.wait()
            raise OSError()
        started.set()
        try:
            await asyncio.Future()
        finally:
            stopped.set()

    monkeypatch.setattr(repo, "edges_for_symbols", fail)
    units = await _run(repo, st)
    assert stopped.is_set() and [u.symbol for u in units] == _ORDER
    assert st.result.partial_reason == "connectivity: unavailable"


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["support", "pagerank", "weighted"])
@pytest.mark.parametrize("ninth", ["notify", "notify_client"])
async def test_a_ninth_eligible_seed_marks_the_same_walk_partial(method: str, ninth: str) -> None:
    rows = [_row(name) for name in (*_EIGHT, "Other::handler", "writerFactory", "noise")]
    rows.append(_row("notify", "tests/test_client.py") | {"chunk_id": "test-notify"})
    query = " ".join([*_EIGHT, "notify"])
    for clipped in (False, True):
        if clipped:
            rows.append(_row(ninth))
        repo, st = _Repo(), _state()
        units = await _run(repo, st, query=query, method=method, rows=rows)
        assert repo.calls == [_EIGHT] * 2 + [["check"]] * 2
        assert [u.symbol for u in units[:9]] == [*_EIGHT, "check"]
        assert st.work["connectivity_seeds"] == 8 and st.work[f"connectivity_{method}"] == 1
        assert not st.work.get("connectivity_sampled")
        assert st.result.partial == clipped
        if clipped:
            assert st.work["connectivity_partial"] == 1
            assert st.result.partial_reason == "connectivity: seed limit"
            assert st.result.epistemic == "partial"


@pytest.mark.asyncio
async def test_the_seed_limit_does_not_hide_sampling_or_a_failed_walk(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(globals(), "_ORDER", [*_EIGHT, "notify"])
    query = " ".join(_ORDER)
    repo, st = _Repo(), _state()
    repo.sites.extend(_site(f"a{i}", "handler") for i in range(20))
    repo.sites.extend(_site("handler", f"b{i}") for i in range(20))
    await _run(repo, st, query=query)
    assert st.result.partial_reason == "connectivity: seed limit, neighbors sampled"
    assert st.work["connectivity_sampled"] == 1

    repo.failure = OSError()
    failed = _state()
    assert [u.symbol for u in await _run(repo, failed, query=query)] == _ORDER
    assert failed.result.partial_reason == "connectivity: unavailable"


@pytest.mark.asyncio
async def test_named_functions_start_the_walk_even_when_partial_matches_rank_first(monkeypatch):
    repo = _Repo()
    repo.sites = [_site("handler", "join"), _site("join", "writer")]
    monkeypatch.setitem(
        globals(), "_ORDER", ["handlerFactory", "writerFactory", "handler", "writer"]
    )
    units = await _run(repo, _state())
    assert repo.calls[0] == ["handler", "writer"]
    assert [u.symbol for u in units[:3]] == ["handler", "writer", "join"]


@pytest.mark.parametrize(
    ("query", "exact", "partial"),
    [
        ("handler", "handlerFactory", "handlerOnly"),
        ("factory", "readerFactory", "writerFactory"),
    ],
)
def test_whole_name_keeps_an_independent_term_that_shares_a_subtoken(query, exact, partial):
    units = [unit_from_chunk(_row(name)) for name in (partial, exact)]
    ids = {unit.unit_id: unit.symbol for unit in units}
    for terms in (f"{query} {exact}", f"{exact} {query}"):
        seeds, _, _ = graph._roots(terms, units, ids, lambda _: True)
        assert list(seeds) == [exact, partial]


@pytest.mark.parametrize(
    ("name", "phrase"),
    [("GZipDecoder", "gzip decoder"), ("HTTPClient", "http client"), ("row_limit", "row limit")],
)
def test_a_full_phrase_keeps_one_eligible_type_in_the_head_without_starting_a_walk(name, phrase):
    rows = [
        _row(f"Tests::{name}", "tests/test_type.py"),
        _row(f"Ambiguous::{name}"),
        _row(f"One::{name}"),
        _row(f"Two::{name}"),
        _row("DataModel"),
        _row("LimitRow"),
    ]
    rows.extend(_row(f"Plain{i}") for i in range(graph._MAX_SEEDS))
    rows.append(_row("DeepRecord"))
    units = [unit_from_chunk(row | {"kind": "class_skeleton"}) for row in rows]
    ids = {row["chunk_id"]: row["symbol_ids"][0] for row in rows if "Ambiguous" not in row["scope"]}
    seeds, exact, _ = graph._roots(
        f"where is {phrase} in the data for the model and deep record",
        units,
        ids,
        lambda path: path.startswith("src/"),
    )
    assert not seeds
    assert exact == {f"chunk-One::{name}"}


def test_only_a_selected_whole_function_name_gets_a_reserved_slot():
    rows = [
        _row("Content", "tests/test_payload.py") | {"kind": "class_skeleton"},
        _row("Test::content", "tests/test_payload.py"),
        _row("Unknown::content"),
        _row("Envelope::content"),
        _row("Message::content"),
        _row("decode_body"),
    ]
    units = [unit_from_chunk(row) for row in rows]
    ids = {
        row["chunk_id"]: row["symbol_ids"][0] for row in rows if row["scope"] != "Unknown::content"
    }
    seeds, exact, _ = graph._roots(
        "how does content reach decode", units, ids, lambda path: path.startswith("src/")
    )
    assert list(seeds) == ["Envelope::content", "decode_body"]
    assert exact == {"chunk-Envelope::content"}


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["support", "pagerank", "weighted"])
async def test_homonyms_cannot_crowd_out_a_connector_or_a_named_class(method: str) -> None:
    repo, st = _Repo(), _state()
    st.definition_rows = [_row("DataFrame") | {"kind": "class_skeleton"}]
    rows = [_row("handler"), *st.definition_rows, _row("writer")]
    rows.extend(
        [
            _row("Handler", "tests/test_handler.py") | {"kind": "class_skeleton"},
            _row("Other::writer"),
            _row("Tests::handler", "tests/test_handler.py"),
        ]
    )
    units = await graph.rank_connected(
        repo,
        "org",
        "ns",
        st,
        [unit_from_chunk(row) for row in rows],
        {row["chunk_id"]: row["symbol_ids"] for row in rows},
        query="how does handler reach writer in DataFrame",
        method=method,
        path_prefix="",
    )
    assert [u.symbol for u in units[:4]] == ["handler", "DataFrame", "writer", "check"]
    assert {u.symbol for u in units[4:]} == {"Handler", "Other::writer", "Tests::handler"}
    assert not st.reranked.intersection(u.unit_id for u in units[4:])


@pytest.mark.parametrize("phrase", ["for", "from", "with", "the", "how", "files"])
def test_a_stopword_alone_cannot_connect_an_unrelated_partial_match(phrase):
    names = ["read_headers", f"build_{phrase}", "parse_encoding"]
    units = [unit_from_chunk(_row(name)) for name in names]
    ids = {unit.unit_id: name for unit, name in zip(units, names, strict=True)}
    seeds, _, _ = graph._roots(f"headers {phrase} encoding", units, ids, lambda _: True)
    assert list(seeds) == ["read_headers", "parse_encoding"]
    seeds, exact, _ = graph._roots(f"headers {names[1]}", units, ids, lambda _: True)
    assert list(seeds) == [names[1], "read_headers"]
    assert exact == {units[1].unit_id}


@pytest.mark.parametrize(
    ("first", "second", "query", "expected"),
    [
        ("PACKET_READER", "PacketReader", "PacketReader", "PacketReader"),
        ("PACKET_READER", "PacketReader", "packet reader", "PACKET_READER"),
        ("RowLimit", "row_limit", "row_limit", "row_limit"),
        ("RowLimit", "row_limit", "ROW_LIMIT", "row_limit"),
    ],
)
def test_skeletons_share_a_slot_and_the_literal_spelling_wins(first, second, query, expected):
    units = [unit_from_chunk(_row(name) | {"kind": "class_skeleton"}) for name in (first, second)]
    ids = {unit.unit_id: unit.symbol for unit in units}
    _, exact, _ = graph._roots(query, units, ids, lambda _: True)
    assert exact == {f"chunk-{expected}"}


@pytest.mark.parametrize("phrase", ["encoding and headers", "headers for encoding"])
def test_another_partial_match_needs_a_word_the_first_function_did_not_cover(phrase):
    names = ["get_encoding_from_headers", "default_headers", "adapter_for", "cookies_for_session"]
    units = [unit_from_chunk(_row(name)) for name in names]
    ids = {unit.unit_id: unit.symbol for unit in units}
    seeds, _, _ = graph._roots(phrase, units, ids, lambda _: True)
    assert list(seeds) == names[:1]
    seeds, _, _ = graph._roots(f"{phrase} in session", units, ids, lambda _: True)
    assert list(seeds) == [names[0], names[-1]]
    seeds, _, _ = graph._roots(f"{phrase} and default_headers", units, ids, lambda _: True)
    assert list(seeds) == [names[1], names[0]]


def test_partial_seeds_cannot_reuse_a_part_shared_by_two_query_identifiers():
    names = ["default_headers", "merge_headers", "write_values"]
    units = [unit_from_chunk(_row(name)) for name in names]
    ids = {unit.unit_id: unit.symbol for unit in units}
    for count in (2, 3):
        seeds, _, _ = graph._roots("read_headers write_headers", units[:count], ids, lambda _: True)
        assert list(seeds) == names[:count:2]


def test_partial_seeds_fill_only_missing_allowed_concepts():
    names = ["handlerFactory", "writerFactory", "handler", "writer"]
    units = [unit_from_chunk(_row(name)) for name in names]
    ids = {unit.unit_id: unit.symbol for unit in units}
    seeds, _, _ = graph._roots(_QUERY, units, ids, lambda path: path != "src/handler.py")
    assert list(seeds) == ["writer", "handlerFactory"]
    seeds, _, _ = graph._roots("handlerFactory", units, ids, lambda _: True)
    assert list(seeds) == ["handlerFactory"]
    seeds, _, _ = graph._roots(_QUERY, units[:2], ids, lambda _: True)
    assert list(seeds) == names[:2]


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
async def test_empty_listwise_pick_keeps_the_unit_its_confidence_describes() -> None:
    repo, st = _Repo(), _state()
    rows = [_row(name) for name in ("noise", "handler", "writer")]
    picker = PickModel('{"picks":[],"confidence":"low"}')
    ranked, st.reranked = await _rerank_stage(
        ("builtin:pick", 3, 0, picker),
        _QUERY,
        [unit_from_chunk(row) for row in rows],
        st.work,
        st.result,
        org="org",
    )
    assert not st.reranked and st.result.pick_confidence == "low"
    units = await graph.rank_connected(
        repo,
        "org",
        "ns",
        st,
        ranked,
        {row["chunk_id"]: row["symbol_ids"] for row in rows},
        query=_QUERY,
        method="support",
        path_prefix="",
    )
    assert [u.symbol for u in units] == ["noise", "handler", "writer"]
    assert st.result.pick_confidence == "low" and not repo.calls


@pytest.mark.asyncio
async def test_a_walk_that_spent_its_budget_without_yielding_keeps_the_fused_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, st = _Repo(), _state()
    clock = ManualClock()
    monkeypatch.setattr(graph, "time", clock)
    read = repo.edges_for_symbols

    async def expensive(*args: Any, **kwargs: Any) -> Any:
        if not repo.calls:
            clock.advance(graph._MAX_SECONDS)
        return await read(*args, **kwargs)

    monkeypatch.setattr(repo, "edges_for_symbols", expensive)
    units = await _run(repo, st)
    assert [u.symbol for u in units] == _ORDER
    assert st.result.partial_reason == "connectivity: deadline"
    assert "connectivity_support" not in st.work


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
@pytest.mark.parametrize("retry", [False, True])
async def test_connectivity_refuses_the_seventeenth_select_even_on_retry(
    monkeypatch: pytest.MonkeyPatch, retry: bool
) -> None:
    repo, st = _Repo(), _state()
    plan = {"SELECT": [None] * 15 + [OperationalError(_NET)]} if retry else {}
    client = _client(monkeypatch, _FakeAsync(plan=plan))
    monkeypatch.setattr(graph, "_MAX_SECONDS", 10)

    async def read_stats(org: str, ns: str, ids: list[str]) -> dict[str, Any]:
        for _ in range(16 if retry else 17):
            await client.query_all("SELECT 1")
        return {}

    monkeypatch.setattr(repo, "symbol_stats", read_stats)
    units = await _run(repo, st)
    assert sum(len(driver.calls) for driver in client.fakes) == 16
    assert len(client.fakes) == (2 if retry else 1)
    assert [u.symbol for u in units] == _ORDER
    assert st.result.partial and st.result.partial_reason == "connectivity: read limit"
    assert st.work["connectivity_reads"] == 16
    assert "connectivity_support" not in st.work
    # The next read in this request is outside the walk.
    assert await client.query_one("SELECT 1")
    assert st.work["connectivity_reads"] == 16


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


@pytest.mark.asyncio
@pytest.mark.parametrize("gap", ["edge limit", "seed limit", ""])
async def test_cursor_keeps_graph_gap_or_helper_fan_in(
    monkeypatch: pytest.MonkeyPatch, gap: str
) -> None:
    monkeypatch.setattr(settings, "code_search_cursor_enabled", True)
    monkeypatch.setattr(settings, "code_trace_log_enabled", False)
    put = Mock()
    monkeypatch.setattr(search_cursor, "put_pool", put)
    repo, st = _Repo(), _state()
    query = _QUERY
    if gap == "edge limit":
        repo.sites.extend(_site("handler", f"target{i}") for i in range(32))
    elif gap == "seed limit":
        monkeypatch.setitem(globals(), "_ORDER", [*_EIGHT, "notify"])
        query = " ".join(_ORDER)
    st.result.pool = await _run(repo, st, query=query)
    st.result.units = st.result.pool[:1]
    inp = CodeSearchInput(
        query=query, top_k=1, connectivity="support", annotate=False, embedding_model="model"
    )
    scope = handler._scope_of(inp)
    cursor, _ = handler._issue_search_cursor(
        inp,
        "org",
        "ns",
        st.result,
        run_id="run",
        embedding_model="model",
        indexed_commit=_HEAD,
        scope=scope,
    )
    assert cursor
    row = {"indexed_commit": _HEAD, "payload": put.call_args.args[3]}
    monkeypatch.setattr(handler, "_read_pool_settling", AsyncMock(return_value=row))
    across = Mock(applied_after=None, after=AsyncMock(return_value={"commit": _HEAD}))
    for expected in st.result.pool[1:]:
        page, _, _ = await handler._serve_search_page(
            inp.model_copy(update={"cursor": cursor}),
            "org",
            "ns",
            repo,
            0,
            scope=scope,
            across=across,
        )
        assert page and page.results[0].unit_id == expected.unit_id
        assert page.partial == bool(gap)
        if gap:
            assert page.partial_reason == f"connectivity: {gap}" and page.epistemic == "partial"
        if expected.via == "connectivity":
            assert page.results[0].fan_in == 11
        cursor = page.next_cursor
    assert not cursor


@pytest.mark.asyncio
async def test_a_moving_head_drops_the_walk_before_rereading_edges(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, st = _Repo(), _state()
    monkeypatch.setattr(settings, "code_map_render_attempts", 2)
    monkeypatch.setattr(
        repo, "state_with_clock", AsyncMock(side_effect=[_state_read(), _state_read("c" * 40)])
    )
    units = await _run(repo, st)
    assert [u.symbol for u in units] == _ORDER
    assert st.result.partial_reason == "connectivity: index changed"
    assert len(repo.calls) == 4
    assert "connectivity_support" not in st.work


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "key", [NAME_TABLE_KEY, *REPAIR_KEYS, *WATERMARK_KEYS, "git_head", "clone_head"]
)
async def test_publication_can_move_without_a_new_commit(monkeypatch, key) -> None:
    repo, st = _Repo(), _state()
    value = "0" if key in REPAIR_KEYS else _HEAD
    reads = [_state_read(**{key: {"value": value, "version": v}}) for v in (1, 2)]
    read = AsyncMock(side_effect=reads)
    monkeypatch.setattr(repo, "state_with_clock", read)
    units = await _run(repo, st)
    assert read.await_count == 2 and len(repo.calls) == 4
    if key == "clone_head":
        assert units[2].symbol == "check" and not st.result.partial
    else:
        assert [u.symbol for u in units] == _ORDER
        assert st.result.partial_reason == "connectivity: index changed"
        assert not st.reranked and "connectivity_support" not in st.work


@pytest.mark.asyncio
@pytest.mark.parametrize("key", REPAIR_KEYS)
@pytest.mark.parametrize("before", [True, False])
async def test_repairs_withhold_connections(monkeypatch, key, before) -> None:
    repo, st = _Repo(), _state()
    pending = _state_read(**{key: {"value": "1", "version": 2}})
    reads = [pending] if before else [_state_read(), pending]
    monkeypatch.setattr(repo, "state_with_clock", AsyncMock(side_effect=reads))
    assert [u.symbol for u in await _run(repo, st)] == _ORDER
    assert st.result.partial_reason == "connectivity: repair pending"
    assert len(repo.calls) == (0 if before else 4)


@pytest.mark.asyncio
async def test_shipment_starts_during_a_walk(monkeypatch) -> None:
    repo, st = _Repo(), _state()
    monkeypatch.setattr(graph.shipments, "external", lambda *_: True)
    during = _state_read(**{SHIPMENT_UNFINISHED_KEY: {"value": "sending"}})
    monkeypatch.setattr(repo, "state_with_clock", AsyncMock(side_effect=[_state_read(), during]))
    async with graph.shipments.fan_out_round(repo, "org", ["ns"]):
        assert [u.symbol for u in await _run(repo, st)] == _ORDER
    assert st.result.partial_reason == "connectivity: index changed"
    assert len(repo.calls) == 4


@pytest.mark.asyncio
async def test_mixed_callers_and_callees_share_a_stable_neighbor_sample() -> None:
    repo, st = _Repo(), _state()
    repo.sites.extend(_site(f"a{i}", "handler") for i in range(20))
    repo.sites.extend(_site("handler", f"b{i}") for i in range(20))
    units = await _run(repo, st)
    assert units[2].symbol == "check"
    assert st.work["connectivity_support"] == 1
    assert st.result.partial_reason == "connectivity: neighbors sampled"
    frontier = repo.calls[2]
    assert len(frontier) == 32 and "check" in frontier
    repo.sites.reverse()
    again = await _run(repo, _state())
    assert [u.symbol for u in again] == [u.symbol for u in units]
    assert repo.calls[6] == frontier


class _DecoratedRepo(_Repo):
    def __init__(self, first: int | None = 1) -> None:
        super().__init__()
        self.first = first
        self.lookups: list[set[str]] = []

    async def function_chunk_starts(self, org, ns, model, keys, *, revisions=None):
        assert (org, ns, model) == ("org", "ns", "model")
        assert revisions == {path: _HEAD for path, _, _ in keys}
        self.lookups.append({s for _, s, _ in keys})
        return {key: self.first for key in keys} if self.first else {}


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["support", "pagerank", "weighted"])
async def test_decorated_seeds_share_one_lookup_at_the_file_revision(method):
    repo, st = _DecoratedRepo(), _state()
    repo.rows = {
        name: _row(name) | {"start_line": line} for name, line in (("handler", 2), ("writer", 3))
    }
    units = await _run(repo, st, method=method)
    assert [u.symbol for u in units] == ["handler", "writer", "check", "noise"]
    assert repo.lookups == [{"handler", "writer"}]
    assert not st.result.partial


@pytest.mark.asyncio
async def test_a_connector_can_start_at_its_own_verified_decorator():
    repo, st = _DecoratedRepo(), _state()
    repo.rows["check"] = _row("check") | {"start_line": 2}
    units = await _run(repo, st)
    assert [u.symbol for u in units] == ["handler", "writer", "check", "noise"]
    assert units[2].via == "connectivity"
    assert repo.lookups == [{"check"}]


@pytest.mark.asyncio
@pytest.mark.parametrize("first", [None, 2])
async def test_unproved_or_shifted_decorator_preserves_the_baseline(first):
    repo, st = _DecoratedRepo(first), _state()
    repo.rows["handler"] = _row("handler") | {"start_line": 3}
    units = await _run(repo, st)
    assert [u.symbol for u in units] == _ORDER
    assert st.result.partial_reason == "connectivity: stale seed"
    assert repo.lookups == [{"handler"}]


@pytest.mark.asyncio
async def test_a_decorator_does_not_expand_the_range_of_call_sites():
    repo, st = _DecoratedRepo(), _state()
    repo.rows["handler"] = _row("handler") | {"start_line": 2}
    repo.sites[0]["line"] = 1
    assert [u.symbol for u in await _run(repo, st)] == _ORDER
    assert not st.result.partial


@pytest.mark.asyncio
@pytest.mark.parametrize("change", [{"path": "other.py"}, {"end_line": 3}])
async def test_decorator_cannot_explain_a_different_owner_or_shorter_span(change):
    repo, st = _DecoratedRepo(), _state()
    row = _row("handler") | {"start_line": 2} | change
    repo.rows["handler"] = row
    assert [u.symbol for u in await _run(repo, st)] == _ORDER
    assert st.result.partial_reason == "connectivity: stale seed"
    assert repo.lookups == []
