"""How a memory search's fact statement ranks a scope by its vector method
(`memory_vector_leg`), through fakes of the state, the graph read and ClickHouse.

A defect these fail on: a scope whose method is not `hnsw` whose statement changes, or a
scan named otherwise than the statement reads it; a graph read for a mode that ranks by
more than the distance, a widened status or type, a readable shadow whose derived scope
is scanned, an unbuilt, unvouched or failing graph, a statement whose rows pass half the
candidate ceiling or rows past the rescoring bound; a readable shadow's clusters read
outside the label sets the reader holds there or whole, read only once the namespace's
graph read ended, sent beside a plan that scans on what the process holds, kept or read
on beside a plan that scans, or a failed read of them served; a reader of a shadow
whose clusters do not serve named one a graph would serve on a scope a scan serves; a
count of the shadow's heads whose filter reads the shadow's categories rather than the
request's; a read of the copy of a shadow the reader may read no head of;
filters or label removals that keep a small share of the scope's index rows read through
the graph, removals named as filters, a count that found no row or failed read as a
share, one past its time limit that turns the graph off rather than serve it with the
filtered candidate count and the scan behind a short page, a share counted again for a
search that sends the same filters with another query, the scope's rows counted again
for other filters, a count sent again by searches that miss it while it runs on their
scan slot account, or one shared by the searches of two accounts, a removals' count
that waits for the scope's rows, a count or graph read outside its span,
or filters counted outside the statement's `WHERE`; a read that asks for fewer than four
candidates a row, or one past the ceiling, whether its page is a standard search's pool
or a reranked one, that scans instead of being clamped; a graph's keys ranked from the
codes, outside the identity `PREWHERE`, in another order than the scan's, or sent with a
statement that does not name them; a short page of a graph that had more to give served
as it is, or noted in `degraded` when only the terms every search carries filtered it;
the search's other legs held back until the plan's reads end; a report that names none
of it, or that a supplemental leg over the namespace rewrites; a search at a past record
time named otherwise than its scan, reading a graph, or not saying that a graph would
have served the scope.
"""

from __future__ import annotations

import asyncio
import dataclasses
from typing import Any

import pytest

from server.core import instances, label_scope, naming, per_item_scope, scan_slots
from server.core.per_item_scope import Items, PerItemScope, Rows
from server.core.vectors import patch_parts
from server.core.vectors.index import access_sets, methods
from server.core.vectors.index import domain as vi
from server.core.vectors.index import state as index_state
from server.knowledge.app import vector_index_read
from server.knowledge.app.vector_index_read import LegPlan
from server.memory.app.retrieval import memory_vector_leg as leg
from server.memory.app.retrieval import vector_search
from server.memory.app.retrieval.fact_rank import _FactRankTerms
from server.memory.app.retrieval.fact_sql import _fact_leg_sql, fact_limit
from server.memory.domain.search_sql import _build_where, fact_table, names_sql
from server.memory.domain.search_types import SearchQuery
from server.observability import degradations
from server.settings import settings

ORG, NS = "acme", "team"
KEYS = [("_shared", "-", "-", "deploy_window"), ("_shared", "-", "-", "release_day")]
# A label scope whose removals the caller does not hold: they leave rows of the
# namespace itself out.
REMOVALS = label_scope.LabelScope(targets=(NS,), unheld={NS: ("restricted",)})


def _q(**over: Any) -> SearchQuery:
    base: dict[str, Any] = {
        "org": ORG,
        "namespace": NS,
        "scope": "shared",
        "agent": "bot",
        "embedding_model": "m",
        "query_vec": [0.1] * 8,
        "top_k": 10,
    }
    return SearchQuery(**{**base, **over})


class _Verified:
    """Each scope's build unit, vouched for or refused with `why`."""

    def __init__(self, why: str = "", rescored: int = 100) -> None:
        self.why, self.rescored = why, rescored
        self.states = {(NS, scope): self for scope in ("private", "shared")}

    def refusal(self, namespace: str, scope: str = "", *, model: str, width: int) -> str:
        assert (namespace, scope) in self.states
        return self.why

    def rescored_rows(self) -> int:
        return self.rescored


# The text of the count of the scope's index rows, and of the count of the heads a
# request's terms keep.
ROWS = "SELECT count() AS n FROM loom.memory_vectors "
KEPT = "SELECT count() AS n FROM loom.memory_embeddings AS e FINAL "


class _CH:
    """Answers the count of the scope's index rows with `n`, the count of the heads the
    label removals alone keep with `readable` and the one under a filter with `kept`, or
    raises `fail` at the counts whose text holds `failing`, and every other read with
    `rows`, recording each statement."""

    def __init__(
        self,
        kept: int = 0,
        n: int = 0,
        rows: list[list[dict]] | None = None,
        readable: int | None = None,
        fail: Exception | None = None,
        failing: str = "",
    ) -> None:
        self.kept, self.n, self.fail, self.failing = kept, n, fail, failing
        self.readable = n if readable is None else readable
        self.rows = list(rows or [])
        self.calls: list[tuple[str, dict[str, Any], dict[str, Any]]] = []

    async def query_all(self, sql: str, params: Any = None, **kw: Any) -> list[dict[str, Any]]:
        self.calls.append((sql, dict(params or {}), dict(kw.get("settings") or {})))
        if ROWS in sql or KEPT in sql:
            if self.fail is not None and self.failing in sql:
                raise self.fail
            if ROWS in sql:
                return [{"n": self.n}]
            return [{"n": self.kept if "{user_id:String}" in sql else self.readable}]
        return self.rows.pop(0) if self.rows else []

    def counts(self, of: str = "") -> list[tuple[str, dict[str, Any], dict[str, Any]]]:
        """The count statements sent, or those whose text holds `of`."""
        return [c for c in self.calls if (ROWS in c[0] or KEPT in c[0]) and of in c[0]]


# Each scope's own build, ready: the build a scope's graph serves by.
_BUILT = {("team", f"build/memory/{scope}"): vi.READY for scope in ("private", "shared")}


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch):
    """A namespace whose method row says `hnsw`, its build `ready` and vouched for, and a
    graph that proposes `KEYS`, each from two rows, out of `count` asked. The fact
    statement reads the codes first: the last reading of the table found no patch
    part."""
    leg.reset_caches()
    patch_parts.set_reading(0)
    held: dict[str, Any] = {
        "values": {("team", "method"): "hnsw", **_BUILT},
        "verified": _Verified(),
        "rows": [
            {"agent": a, "user_id": u, "session_id": s, "memory_key": k, "n": 2}
            for a, u, s, k in KEYS
        ],
        "reads": [],
        "fail": None,
    }

    async def slot_values(spec: Any, org: str) -> index_state.SlotValues:
        return index_state.SlotValues(held["values"], clustered=held.get("clustered", ()))

    async def verified_states(spec: Any, org: str) -> Any:
        return held["verified"]

    async def candidates(org: str, namespace: str, **kw: Any) -> list[dict[str, Any]]:
        held["reads"].append({"org": org, "namespace": namespace, **kw})
        if held["fail"] is not None:
            raise held["fail"]
        return held["rows"]

    monkeypatch.setattr(index_state, "slot_values", slot_values)
    monkeypatch.setattr(index_state, "verified_states", verified_states)
    monkeypatch.setattr(leg.repo, "candidates", candidates)
    monkeypatch.setattr(settings, "vector_index_memory_budget_bytes", None)
    monkeypatch.setattr(settings, "vector_search_quantized_codes", True)
    yield held
    leg.reset_caches()


async def _plan(q: SearchQuery, ch: _CH | None = None) -> leg.MemoryLegPlan:
    where, params = _build_where(q)
    return await leg.plan_leg(q, where, params, ch=ch or _CH())  # type: ignore[arg-type]


def _asked(q: SearchQuery) -> int:
    """The candidates the read of a graph asks for, with no filter."""
    count = vi.candidate_count(fact_limit(q.top_k), settings.vector_hnsw_rescore_multiplier)
    return min(2 * count, settings.vector_index_candidate_ceiling)


async def test_a_ready_graph_proposes_its_keys_nearest_first(world: dict[str, Any]) -> None:
    plan = await _plan(_q())
    assert plan.fact_keys == tuple(KEYS) and plan.full is False
    assert (plan.leg.method, plan.leg.skipped, plan.leg.fallback) == ("hnsw", None, None)
    (read,) = world["reads"]
    count = _asked(_q())
    assert (read["scope"], read["model"], read["count"]) == ("shared", "m", count)
    assert read["candidate_list"] == max(settings.vector_hnsw_ef_search, count)
    assert read["seconds"] == vi.SEARCH_READ_SECONDS


@pytest.mark.parametrize(
    ("top_k", "multiplier", "count"),
    [
        (10, 8.0, 960),  # a page of ten: a statement of 60 rows
        (30, 8.0, 1000),  # the pool of a standard search of ten: clamped
        (60, 8.0, 1000),  # the pool of a reranked search of ten
        (125, 8.0, 1000),  # a statement of half the ceiling's rows
        (10, 1.5, 240),  # four candidates a row of the statement at least
    ],
    ids=["page", "pool", "reranked-pool", "half-ceiling-rows", "low-multiplier"],
)
@pytest.mark.parametrize("key_axis", [False, True])
async def test_the_graph_is_asked_for_twice_the_candidates_on_either_axis(
    world: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    top_k: int,
    multiplier: float,
    count: int,
    key_axis: bool,
) -> None:
    """A key's value row and key row can both be candidates, and the statement orders by
    the value distance on either axis, where a key row ranks nothing: twice the
    candidates a read of value rows would ask for. The ceiling clamps the read, and the
    graph still serves."""
    monkeypatch.setattr(settings, "vector_hnsw_rescore_multiplier", multiplier)
    monkeypatch.setattr(settings, "vector_index_candidate_ceiling", 1000)
    plan = await _plan(_q(top_k=top_k, key_axis=key_axis))
    assert (plan.leg.method, plan.leg.count) == ("hnsw", count)
    assert world["reads"][-1]["count"] == count


@pytest.mark.parametrize(
    ("values", "default", "method", "skipped"),
    [
        ({}, "codes_first", "codes_first", None),
        ({}, "exact", "exact", None),
        ({}, "hnsw", "codes_first", None),  # a class default no build begins for
        # The fact statement follows the class default, not a scope's `exact` row.
        ({("team", "method"): "exact"}, "codes_first", "codes_first", None),
        (
            {("team", "method"): vi.BRUTE_FORCE, ("team", "build"): vi.READY},
            "codes_first",
            "codes_first",
            None,
        ),
        # The row the key leg's migration writes over a selection row.
        (
            {("team", "method"): vi.DEFAULT, ("team", "build"): vi.READY},
            "codes_first",
            "codes_first",
            None,
        ),
        ({("team", "method"): "hnsw"}, "codes_first", "codes_first", vi.SKIP_BUILDING),
    ],
    ids=["default", "exact-default", "hnsw-default", "exact-row", "cleared", "reset", "building"],
)
async def test_a_scope_no_graph_serves_is_scanned_as_the_statement_reads(
    world: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    values: dict,
    default: str,
    method: str,
    skipped: str | None,
) -> None:
    monkeypatch.setattr(settings, "vector_method_default_memory", default)
    world["values"] = values
    plan = await _plan(_q())
    assert (plan.leg.method, plan.scan, plan.leg.skipped) == (method, method, skipped)
    assert plan.fact_keys is None and world["reads"] == []


async def test_a_table_with_a_patch_part_is_named_the_exact_scan(world: dict[str, Any]) -> None:
    """The codes are off while the table holds a patch part: the statement reads full
    precision, and the leg names it so."""
    patch_parts.set_reading(1)
    world["values"] = {}
    assert (await _plan(_q())).leg.method == "exact"


@pytest.mark.parametrize(
    ("over", "skipped"),
    [
        ({"search_mode": "lexical"}, vi.SKIP_FILTERED),
        ({"search_mode": "bm25_hybrid"}, vi.SKIP_FILTERED),
        ({"search_mode": "graph"}, vi.SKIP_FILTERED),
        ({"search_mode": "temporal"}, vi.SKIP_FILTERED),
        ({"include_superseded": True}, vi.SKIP_FILTERED),
        ({"memory_type": "reflection"}, vi.SKIP_FILTERED),
        # A statement of 504 rows: a read of the ceiling's candidates, half of them key
        # rows, names fewer keys.
        ({"top_k": 126}, vi.SKIP_PAGE_SIZE),
    ],
)
async def test_a_request_the_graph_cannot_answer_is_scanned_with_why(
    world: dict[str, Any], over: dict[str, Any], skipped: str
) -> None:
    plan = await _plan(_q(**over))
    assert (plan.leg.method, plan.leg.skipped, plan.fact_keys) == ("codes_first", skipped, None)
    assert world["reads"] == []


@pytest.mark.parametrize(("own", "skipped"), [({7}, vi.SKIP_FILTERED), (set(), None)])
async def test_a_read_of_the_callers_own_rows_of_a_shadow_is_scanned(
    world: dict[str, Any], own: set[int], skipped: str | None
) -> None:
    """The graph holds none of a shadow's rows: a request that serves its own per-item rows
    alone (`include_per_item: "own"`) is scanned, named `filtered`, when its scope reads
    a set of the namespace's shadow on the caller's rows, and reads the graph when the
    caller holds no row of such a set."""
    scope = label_scope.LabelScope(
        targets=(NS,), own_only={naming.shadow_of(NS): frozenset(own)}, own_actor="human:x"
    )
    with per_item_scope.bound(PerItemScope(Items.NONE, Rows.OWN, own_actor="human:x")):
        plan = await _plan(_q(label=scope))
    assert plan.leg.skipped == skipped and (plan.fact_keys is None) == bool(own)


@pytest.mark.parametrize(
    ("verified", "skipped"),
    [
        (None, vi.SKIP_UNVERIFIED),
        (_Verified(why=vi.SKIP_UNVERIFIED), vi.SKIP_UNVERIFIED),
        (_Verified(rescored=vi.RESCORING_BOUND_ROWS), vi.SKIP_MERGING),
    ],
    ids=["unread", "stale", "merging"],
)
async def test_a_graph_nothing_vouches_for_is_scanned_with_why(
    world: dict[str, Any], verified: Any, skipped: str
) -> None:
    world["verified"] = verified
    plan = await _plan(_q())
    assert (plan.leg.skipped, plan.fact_keys) == (skipped, None)


async def test_a_failed_read_is_scanned_and_the_scope_skipped_a_while(
    world: dict[str, Any],
) -> None:
    world["fail"] = TimeoutError("past the limit")
    assert (await _plan(_q())).leg.skipped == vi.SKIP_FAILED
    world["fail"] = None
    assert (await _plan(_q())).leg.skipped == vi.SKIP_FAILED
    assert len(world["reads"]) == 1
    # Another scope of the namespace is read.
    assert (await _plan(_q(scope="private", agent="*"))).leg.method == "hnsw"


async def test_a_scan_counts_every_filter_and_a_serving_graph_only_its_own(
    world: dict[str, Any],
) -> None:
    """A filtered read the plan takes from a serving graph inside its failure window is
    one the graph would serve: no would-skip. On a scope a scan serves, a scan runs no
    share count: a filter, or label removals the caller does not hold, name one."""
    world["fail"] = TimeoutError("past the limit")
    await _plan(_q())
    plan = await _plan(_q(user_id="u1"))
    assert (plan.leg.skipped, plan.leg.would_skip) == (vi.SKIP_FAILED, None)
    world["values"] = {("team", "method"): "codes_first"}
    plan = await _plan(_q(user_id="u1"))
    assert (plan.leg.skipped, plan.leg.would_skip) == (None, vi.SKIP_FILTERED)
    assert (await _plan(_q(label=REMOVALS))).leg.would_skip == vi.SKIP_PERMISSION
    assert (await _plan(_q())).leg.would_skip is None


SHADOW = naming.shadow_of(NS)
# A reader of label set 3 of the namespace's derived shadow.
SHADOW_READER = label_scope.LabelScope(targets=(NS,), shadows={SHADOW: (3,)})
SHADOW_KEYS = [("bot", "u-9", "-", "rollout_note")]


@pytest.fixture
def shadow(world: dict[str, Any], monkeypatch: pytest.MonkeyPatch):
    """The namespace's derived scope `ivf`, its build `ready` of the current reset and
    served as one cluster, every process past the shadow clusters' migration, and a
    shadow copy that proposes `SHADOW_KEYS`."""
    built = (NS, methods.MEMORY_SHADOW_BUILD_SLOT)
    world["values"] = {
        **world["values"],
        (NS, methods.MEMORY_SHADOW_METHOD_SLOT): vi.IVF,
        built: vi.READY,
    }
    world["clustered"] = [built]
    held: dict[str, Any] = {"reads": [], "fail": None, "fleet": True}

    async def shadow_candidates(org: str, **kw: Any) -> list[dict[str, Any]]:
        held["reads"].append(kw)
        if held["fail"] is not None:
            raise held["fail"]
        return [
            {"agent": a, "user_id": u, "session_id": s, "memory_key": k, "n": 2}
            for a, u, s, k in SHADOW_KEYS
        ]

    async def fleet_at_cached(migration: int) -> bool:
        return held["fleet"]

    monkeypatch.setattr(leg.copy_repo, "shadow_candidates", shadow_candidates)
    monkeypatch.setattr(instances, "fleet_at_cached", fleet_at_cached)
    yield held


async def test_a_readable_shadow_s_clusters_propose_keys_beside_the_graph(
    world: dict[str, Any], shadow: dict[str, Any]
) -> None:
    """The shadow's copy rows of the scope are read within the key ranges of set 0 and
    the sets the reader holds there, and their keys join the graph's."""
    plan = await _plan(_q(label=SHADOW_READER))

    assert (plan.leg.method, plan.leg.skipped) == ("hnsw", None)
    assert plan.fact_keys == (*KEYS, *SHADOW_KEYS)
    (read,) = shadow["reads"]
    assert (read["scope"], read["pairs"], read["clusters"]) == (
        "shared",
        [(SHADOW, 0), (SHADOW, 3)],
        [],
    )
    assert read["multiplier"] == settings.vector_ivf_codes_multiplier
    assert read["count"] == world["reads"][0]["count"]


async def test_a_readable_shadow_s_read_is_sent_beside_the_namespace_s_graph_read(
    world: dict[str, Any], shadow: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The shadow's read goes out while the namespace's graph read is still out, so it
    adds no round trip to the plan, and its keys still follow the graph's."""
    sent = asyncio.Event()
    graph_read, shadow_read = leg.repo.candidates, leg.copy_repo.shadow_candidates

    async def candidates(org: str, namespace: str, **kw: Any) -> list[dict[str, Any]]:
        await asyncio.wait_for(sent.wait(), 1)
        return await graph_read(org, namespace, **kw)

    async def shadow_candidates(org: str, **kw: Any) -> list[dict[str, Any]]:
        sent.set()
        return await shadow_read(org, **kw)

    monkeypatch.setattr(leg.repo, "candidates", candidates)
    monkeypatch.setattr(leg.copy_repo, "shadow_candidates", shadow_candidates)

    plan = await _plan(_q(label=SHADOW_READER))

    assert (plan.leg.method, plan.leg.skipped) == ("hnsw", None)
    assert plan.fact_keys == (*KEYS, *SHADOW_KEYS)


@pytest.mark.parametrize(
    "case", ["scan", "older_reset", "fleet", "unread", "capped", "past_set_ranges"]
)
async def test_a_readable_shadow_without_clusters_it_may_read_is_scanned(
    world: dict[str, Any], shadow: dict[str, Any], case: str
) -> None:
    """A shadow whose derived scope is a scan, whose build is of an older reset, beside a
    process below the shadow clusters' migration, or whose label sets were not read:
    neither the graph nor the copies hold its rows, so the scan serves. So it does for a
    shadow the read would take whole, whose sets the loader could not read whole or
    which the reader holds past `MAX_SET_RANGES` sets of: a copy row carries no label
    column, so the read's candidates would be the nearest rows of every set."""
    label = SHADOW_READER
    if case == "scan":
        world["values"][(NS, methods.MEMORY_SHADOW_METHOD_SLOT)] = "exact"
    elif case == "older_reset":
        world["clustered"] = []
    elif case == "fleet":
        shadow["fleet"] = False
    elif case == "unread":
        label = dataclasses.replace(SHADOW_READER, shadows_unread=True)
    elif case == "capped":
        label = dataclasses.replace(SHADOW_READER, capped=frozenset({SHADOW}))
    else:
        sets = tuple(range(1, access_sets.MAX_SET_RANGES + 2))
        label = dataclasses.replace(SHADOW_READER, shadows={SHADOW: sets})

    plan = await _plan(_q(label=label))

    assert (plan.leg.skipped, plan.fact_keys) == (vi.SKIP_FILTERED, None)
    assert world["reads"] == [] and shadow["reads"] == []


@pytest.mark.parametrize(
    ("case", "would"),
    [("served", None), ("scan", vi.SKIP_FILTERED), ("older_reset", vi.SKIP_FILTERED)],
)
async def test_a_scanned_scope_s_shadow_reader_would_take_a_graph_beside_served_clusters(
    world: dict[str, Any], shadow: dict[str, Any], case: str, would: str | None
) -> None:
    """On a scope a scan serves, a graph would serve a reader of the namespace's shadow
    only while the shadow's clusters serve: until then no index reaches the shadow's
    rows, and the request is one a graph does not serve (`filtered`)."""
    world["values"][(NS, "method")] = "codes_first"
    if case == "scan":
        world["values"][(NS, methods.MEMORY_SHADOW_METHOD_SLOT)] = "exact"
    elif case == "older_reset":
        world["clustered"] = []

    plan = await _plan(_q(label=SHADOW_READER))

    assert (plan.leg.method, plan.leg.skipped, plan.leg.would_skip) == ("codes_first", None, would)
    assert world["reads"] == [] and shadow["reads"] == []


async def test_a_failed_read_of_a_shadow_is_scanned_and_its_shadows_skipped_a_while(
    world: dict[str, Any], shadow: dict[str, Any]
) -> None:
    """While the shadow is skipped the request is scanned before the graph is read."""
    shadow["fail"] = TimeoutError("past the limit")
    assert (await _plan(_q(label=SHADOW_READER))).leg.skipped == vi.SKIP_FAILED
    shadow["fail"] = None
    assert (await _plan(_q(label=SHADOW_READER))).leg.skipped == vi.SKIP_FAILED
    assert len(shadow["reads"]) == 1 and len(world["reads"]) == 1
    # A request that reads no shadow is served by the graph.
    assert (await _plan(_q())).leg.method == "hnsw"


class _ShadowCH(_CH):
    """Counts the namespace's heads as `_CH` does, and the shadow's as `shadow`: the heads
    the reader may read there, then those the user filter keeps too; with `after`, the
    shadow's counts answer once it is set."""

    def __init__(
        self, shadow: tuple[int, int], *, after: asyncio.Event | None = None, **kw: Any
    ) -> None:
        super().__init__(**kw)
        self.shadow, self.after = shadow, after

    async def query_all(self, sql: str, params: Any = None, **kw: Any) -> list[dict[str, Any]]:
        if KEPT in sql and (params or {}).get("counted_ns") == SHADOW:
            self.calls.append((sql, dict(params), dict(kw.get("settings") or {})))
            if self.after is not None:
                await asyncio.wait_for(self.after.wait(), 1)
            readable, kept = self.shadow
            return [{"n": kept if "{user_id:String}" in sql else readable}]
        return await super().query_all(sql, params, **kw)


async def test_a_readable_shadow_leaves_the_namespace_s_share_its_own(
    world: dict[str, Any], shadow: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The namespace's counts read its own heads alone, as its graph holds its own rows:
    a filter that keeps a small share of them is scanned, however many of the shadow's
    heads it keeps. The shadow's counts go out beside them, answered once the plan is
    made here, and the plan that scans stops the shadow's read before it reads the copy."""
    monkeypatch.setattr(settings, "vector_filter_postfilter_min_share", 0.1)
    planned = asyncio.Event()
    indexed = leg._indexed

    async def indexed_then(*a: Any) -> leg.MemoryLegPlan:
        try:
            return await indexed(*a)
        finally:
            planned.set()

    monkeypatch.setattr(leg, "_indexed", indexed_then)
    ch = _ShadowCH(shadow=(100, 100), after=planned, kept=5, n=100)

    plan = await _plan(_q(user_id="u1", label=SHADOW_READER), ch)

    assert (plan.leg.method, plan.leg.skipped) == ("codes_first", vi.SKIP_FILTERED)
    assert plan.fact_keys is None
    assert sorted(c[1]["counted_ns"] for c in ch.counts(KEPT)) == sorted([NS, SHADOW, SHADOW])
    assert world["reads"] == [] and shadow["reads"] == []


@pytest.mark.parametrize(
    ("verified", "over", "skipped"),
    [
        (None, {}, vi.SKIP_UNVERIFIED),
        (_Verified(why=vi.SKIP_UNVERIFIED), {}, vi.SKIP_UNVERIFIED),
        (_Verified(), {"top_k": 126}, vi.SKIP_PAGE_SIZE),
    ],
    ids=["unread", "refused", "page-size"],
)
async def test_a_namespace_scanned_on_what_the_process_holds_sends_nothing_to_its_shadow(
    world: dict[str, Any],
    shadow: dict[str, Any],
    verified: Any,
    over: dict[str, Any],
    skipped: str,
) -> None:
    """A namespace's plan that turns to the scan on the state this process holds stops
    the shadow's read before it sends a statement: no count of the shadow's heads and no
    read of its copy."""
    world["verified"] = verified
    ch = _ShadowCH(shadow=(100, 50), kept=100, n=100)

    plan = await _plan(_q(user_id="u1", label=SHADOW_READER, **over), ch)

    assert (plan.leg.skipped, plan.fact_keys) == (skipped, None)
    assert ch.counts() == [] and shadow["reads"] == []


@pytest.mark.parametrize(
    ("heads", "skipped", "raised"),
    [((100, 5), vi.SKIP_FILTERED, False), ((100, 50), None, True), ((0, 0), None, False)],
    ids=["small-share", "part", "none-readable"],
)
async def test_a_readable_shadow_s_read_weighs_its_own_share(
    world: dict[str, Any],
    shadow: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    heads: tuple[int, int],
    skipped: str | None,
    raised: bool,
) -> None:
    """The shadow's read asks for the candidates the share of its heads the reader may
    read that the filters keep calls for, counted under the request's label condition:
    below the cut the scan serves, below all of them its read asks for the filtered
    count. A filtered request by a reader of none of its heads is proposed no key, with
    no read of the copy, and the graph's keys serve alone."""
    monkeypatch.setattr(settings, "vector_filter_postfilter_min_share", 0.1)
    ch = _ShadowCH(shadow=heads, kept=100, n=100)
    q = _q(user_id="u1", label=SHADOW_READER)

    plan = await _plan(q, ch)

    assert plan.leg.skipped == skipped
    counted = [c for c in ch.counts(KEPT) if c[1]["counted_ns"] == SHADOW]
    assert len(counted) == 2
    label = names_sql(q, {}, table=fact_table(q))
    assert all(label in sql for sql, _params, _settings in counted)
    if skipped:
        assert shadow["reads"] == []
        return
    if not heads[0]:
        assert shadow["reads"] == [] and plan.fact_keys == (*KEYS,)
        return
    wanted = _asked(q)
    filtered, _ = vi.postfilter_count(
        wanted, settings.vector_filter_fetch_multiplier, settings.vector_index_candidate_ceiling
    )
    (read,) = shadow["reads"]
    assert read["count"] == (filtered if raised else wanted)
    assert world["reads"][0]["count"] == wanted


async def test_a_readable_shadow_s_counts_keep_the_request_s_category_filter(
    world: dict[str, Any], shadow: dict[str, Any]
) -> None:
    """A category filter reads the categories of the request's namespace, in the fact
    statement and in the counts of the shadow's heads alike: each count binds the
    namespace whose heads it counts apart from `ns`, which the filter names."""
    ch = _ShadowCH(shadow=(100, 100), kept=100, n=100)

    plan = await _plan(_q(category="runbooks", label=SHADOW_READER), ch)

    assert (plan.leg.method, plan.leg.skipped) == ("hnsw", None)
    assert plan.fact_keys == (*KEYS, *SHADOW_KEYS)
    filtered = [c for c in ch.counts(KEPT) if "{category:String}" in c[0]]
    assert sorted(c[1]["counted_ns"] for c in filtered) == sorted([NS, SHADOW])
    assert all(c[1]["ns"] == NS for c in filtered)


async def test_filters_that_keep_a_small_share_are_scanned(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "vector_filter_postfilter_min_share", 0.1)
    ch = _CH(kept=5, n=100)
    plan = await _plan(_q(user_id="u1"), ch)
    assert (plan.leg.method, plan.leg.skipped) == ("codes_first", vi.SKIP_FILTERED)
    (rows, held, _), (kept, params, _) = ch.counts()
    # The base: the scope's value rows in the index, the rows its graph proposes from,
    # with no filter, so every set of filters shares the count.
    assert rows.startswith(f"{ROWS}WHERE org = {{org:String}} AND namespace = {{ns:String}}")
    assert "AND scope = {scope:String} AND leg = 'value' SETTINGS" in rows
    assert "user_id" not in rows and "user_id" not in held
    # The heads the filter keeps: the filter in the WHERE, where the primary key narrows
    # the read to the user's granules.
    assert kept.startswith(f"{KEPT}PREWHERE e.org = {{org:String}}")
    assert " AND e.user_id = {user_id:String} SETTINGS " in kept
    assert "optimize_move_to_prewhere_if_final = 0" in kept
    assert params["user_id"] == "u1"
    for sql, bound, _ in ch.counts():
        # The count binds what its terms name, and nothing a search ranks by.
        assert not {"q", "top_k", "internal_limit"} & bound.keys()
        # Past its time a count fails: a stopped count holds the users that sort first.
        stop = f"max_execution_time = {vi.FILTER_COUNT_SECONDS}, timeout_overflow_mode = 'throw'"
        assert stop in sql
    # The counts are kept: the same filters send none again, and other filters count
    # their own rows alone.
    await _plan(_q(user_id="u1"), ch)
    assert len(ch.counts()) == 2
    await _plan(_q(user_id="u2"), ch)
    assert len(ch.counts(ROWS)) == 1 and len(ch.counts(KEPT)) == 2


_TIMED_OUT = RuntimeError("Code: 159. DB::Exception: Timeout exceeded (TIMEOUT_EXCEEDED)")


@pytest.mark.parametrize(
    ("over", "ch", "skipped", "sent"),
    [
        # The scope holds no index row: no share, though no removal narrows the read. The
        # removals' count is sent beside the base.
        ({"user_id": "u1"}, _CH(kept=0, n=0), vi.SKIP_FILTERED, 1),
        ({"label": REMOVALS}, _CH(kept=0, n=0), vi.SKIP_PERMISSION, 2),
        # A failure other than the time limit is counted again by the next search.
        ({"user_id": "u1"}, _CH(fail=ConnectionError("reset"), failing=ROWS), vi.SKIP_FILTERED, 2),
        (
            {"user_id": "u1"},
            _CH(n=100, fail=ConnectionError("reset"), failing=KEPT),
            vi.SKIP_FILTERED,
            3,
        ),
    ],
    ids=["no-row", "no-row-removals", "failed", "kept-failed"],
)
async def test_a_count_that_gives_no_share_is_scanned_with_the_terms_reason(
    world: dict[str, Any], over: dict[str, Any], ch: _CH, skipped: str, sent: int
) -> None:
    for _ in range(2):
        plan = await _plan(_q(**over), ch)
        assert (plan.leg.method, plan.leg.skipped) == ("codes_first", skipped)
    assert len(ch.counts()) == sent and world["reads"] == []


@pytest.mark.parametrize(
    ("over", "ch", "fallback", "sent"),
    [
        ({"user_id": "u1"}, _CH(fail=_TIMED_OUT, failing=ROWS), vi.SKIP_FILTERED, 1),
        ({"user_id": "u1"}, _CH(n=100, fail=_TIMED_OUT, failing=KEPT), vi.SKIP_FILTERED, 2),
        ({"label": REMOVALS}, _CH(n=100, fail=_TIMED_OUT, failing=KEPT), vi.SKIP_PERMISSION, 2),
    ],
    ids=["rows", "kept", "removals"],
)
async def test_a_count_past_its_time_serves_the_graph_with_the_scan_behind_it(
    world: dict[str, Any], over: dict[str, Any], ch: _CH, fallback: str, sent: int
) -> None:
    """A scope too large to count in time is the one a graph serves best: the share is
    unknown for the period, so the read asks for the filtered candidate count, and a
    short page falls to the scan under the terms' reason."""
    for _ in range(2):
        plan = await _plan(_q(**over), ch)
        assert (plan.leg.method, plan.leg.skipped, plan.leg.fallback) == ("hnsw", None, fallback)
    assert len(ch.counts()) == sent
    filtered, _ = vi.postfilter_count(
        _asked(_q()),
        settings.vector_filter_fetch_multiplier,
        settings.vector_index_candidate_ceiling,
    )
    assert [r["count"] for r in world["reads"]] == [filtered] * 2


@pytest.mark.parametrize("accounts", ["each its own", "one", "none"])
async def test_a_count_is_shared_only_by_the_reads_of_one_scan_slot_account(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch, accounts: str
) -> None:
    """Under the Postgres authority each search sends its count on its own account, so
    no search waits for another's claim or takes its refusal; a search's own tasks (its
    main pass and a deferred child) hold one account and share it. Reads on no account
    (the ClickHouse authority, a write's conflict read) share one as well."""
    monkeypatch.setattr(settings, "vector_filter_postfilter_min_share", 0.1)
    gate = asyncio.Event()
    sent: list[tuple[str, Any]] = []

    class _Held(_CH):
        async def query_all(self, sql: str, params: Any = None, **kw: Any) -> list[dict]:
            if ROWS in sql or KEPT in sql:
                sent.append((ROWS if ROWS in sql else KEPT, scan_slots.current_account()))
                await gate.wait()
            return await super().query_all(sql, params, **kw)

    one = scan_slots.Account(ORG, admitted=True, permits=0)

    def _account() -> Any:
        if accounts == "each its own":
            return scan_slots.Account(ORG, admitted=True, permits=0)
        return one if accounts == "one" else None

    ch = _Held(kept=50, n=100)

    async def _search(account: Any) -> leg.MemoryLegPlan:
        scan_slots.ACCOUNT.set(account)
        return await _plan(_q(user_id="u1"), ch)

    searching = [_account() for _ in range(3)]
    plans = [asyncio.create_task(_search(account)) for account in searching]
    for _ in range(5):
        await asyncio.sleep(0)
    gate.set()
    assert [p.leg.method for p in await asyncio.gather(*plans)] == ["hnsw"] * 3
    # One count of each kind per account, sent on that account.
    for kind in (ROWS, KEPT):
        assert sorted(id(a) for k, a in sent if k == kind) == sorted({id(a) for a in searching})


async def test_the_removals_count_is_sent_beside_the_base_count(world: dict[str, Any]) -> None:
    """The heads the label removals keep do not wait for the scope's rows: both counts
    hold the fact leg back, so they run together."""
    gate = asyncio.Event()

    class _Held(_CH):
        async def query_all(self, sql: str, params: Any = None, **kw: Any) -> list[dict[str, Any]]:
            if ROWS in sql:
                await gate.wait()
            return await super().query_all(sql, params, **kw)

    ch = _Held(readable=50, n=100)
    plan = asyncio.create_task(_plan(_q(label=REMOVALS), ch))
    for _ in range(5):
        await asyncio.sleep(0)
    assert len(ch.counts(KEPT)) == 1 and ch.counts(ROWS) == []
    gate.set()
    assert (await plan).leg.method == "hnsw"
    assert len(ch.counts(ROWS)) == 1


async def test_the_plans_counts_and_graph_read_each_run_in_a_span(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    names: list[str] = []

    async def spanned(name: str, coro: Any) -> Any:
        names.append(name)
        return await coro

    monkeypatch.setattr(leg, "_spanned", spanned)
    await _plan(_q(user_id="u1"), _CH(kept=50, n=100))
    assert names == ["ch.query.memory_vector_counts", "ch.query.memory_vectors"]


async def test_filters_that_keep_enough_ask_for_more_candidates(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "vector_filter_postfilter_min_share", 0.1)
    monkeypatch.setattr(settings, "vector_filter_fetch_multiplier", 2.0)
    plan = await _plan(_q(user_id="u1"), _CH(kept=50, n=100))
    assert (plan.leg.method, plan.leg.fallback) == ("hnsw", vi.SKIP_FILTERED)
    ceiling = settings.vector_index_candidate_ceiling
    assert world["reads"][0]["count"] == min(_asked(_q()) * 2, ceiling)
    # The graph serves the filtered read: nothing would keep it from a graph.
    assert plan.leg.would_skip is None


@pytest.mark.parametrize(
    ("over", "readable", "kept", "method", "skipped", "fallback"),
    [
        ({}, 5, 5, "codes_first", vi.SKIP_PERMISSION, None),
        ({}, 50, 50, "hnsw", None, vi.SKIP_PERMISSION),
        ({"user_id": "u1"}, 5, 5, "codes_first", vi.SKIP_PERMISSION, None),
        ({"user_id": "u1"}, 50, 5, "codes_first", vi.SKIP_FILTERED, None),
        ({"user_id": "u1"}, 50, 40, "hnsw", None, vi.SKIP_FILTERED),
    ],
    ids=["removals-few", "removals-enough", "both-few-readable", "both-few-kept", "both-enough"],
)
async def test_label_removals_are_counted_apart_and_named_permission(
    world: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    over: dict[str, Any],
    readable: int,
    kept: int,
    method: str,
    skipped: str | None,
    fallback: str | None,
) -> None:
    """The namespace term of a request that does not hold every removal leaves rows of
    the namespace out: one count of the scope's heads weighs it alone, the filters'
    count weighs it with them, each against the scope's index rows, and a share the
    removals alone leave too small, or a short page under them alone, is `permission`,
    with no count of the filters."""
    monkeypatch.setattr(settings, "vector_filter_postfilter_min_share", 0.1)
    ch = _CH(readable=readable, kept=kept, n=100)
    q = _q(label=REMOVALS, **over)
    plan = await _plan(q, ch)
    assert (plan.leg.method, plan.leg.skipped, plan.leg.fallback) == (method, skipped, fallback)
    narrowing = leg._narrowing(q, _build_where(q)[0])
    assert narrowing.removals is not None and narrowing.removals not in narrowing.filters
    (rows, _, _), (sql, params, _), *counted = ch.counts()
    assert rows.startswith(ROWS) and narrowing.removals not in rows
    assert sql.startswith(KEPT) and f" AND {narrowing.removals} SETTINGS " in sql
    assert params["ls_u0"] == ["restricted"]
    if not narrowing.filters or readable < 10:
        assert counted == []
    else:
        ((sql, params, _),) = counted
        assert f" AND {' AND '.join(narrowing.terms())} SETTINGS " in sql
        assert params["ls_u0"] == ["restricted"] and params["user_id"] == "u1"


async def test_the_terms_every_search_carries_are_no_filter(world: dict[str, Any]) -> None:
    """The identity, the model, the index's own row terms, the clock's and the plain
    namespace term: no count, and a graph read of the base count."""
    q = _q()
    where, _ = _build_where(q)
    assert leg._narrowing(q, where) == leg.Narrowing([], None)
    ch = _CH()
    plan = await _plan(q, ch)
    assert plan.leg.method == "hnsw" and ch.counts() == []


def _terms() -> _FactRankTerms:
    from server.memory.app.retrieval.fact_rank import _fact_boost_terms, _fact_rank_tail

    q = _q()
    _, params = _build_where(q)
    t = _fact_boost_terms(q, params)
    t.rank_score_expr = "1.0 - distance"
    _fact_rank_tail(q, params, t)
    return t


@pytest.mark.parametrize("key_axis", [False, True])
async def test_the_keys_are_ranked_exactly_inside_the_identity_prewhere(
    monkeypatch: pytest.MonkeyPatch, key_axis: bool
) -> None:
    """The keyed statement reads no codes and orders as the scan does, by the bare value
    distance, so a scope's page moves with its method only where the graph's candidates
    leave a row out; the keys are its reader's to bind, and the key's ngram index, which
    drops none of their granules, is not read."""
    monkeypatch.setattr(settings, "vector_search_quantized_codes", True)
    q = _q()
    where, params = _build_where(q)
    sql = await _fact_leg_sql(q, _CH(), where, params, _terms(), key_axis, keyed=True)  # type: ignore[arg-type]
    prewhere = sql.split("PREWHERE", 1)[1].split("WHERE", 1)[0]
    assert "(e.agent, e.user_id, e.session_id, e.memory_key) IN {fact_keys:" in prewhere
    assert "fact_keys" not in params
    assert "vector_search_use_quantized_codes" not in sql
    assert "ORDER BY value_distance ASC" in sql and "LIMIT {internal_limit:UInt32}" in sql
    assert ("e.memory_key_embedding" in sql) is key_axis
    unread = "ignore_data_skipping_indices = 'memory_key_ngram'"
    assert unread in sql
    scan = await _fact_leg_sql(q, _CH(), where, params, _terms(), key_axis)  # type: ignore[arg-type]
    assert "ORDER BY value_distance ASC" in scan and "fact_keys" not in scan
    assert unread not in scan


def _plan_of(full: bool, fallback: str | None = None) -> leg.MemoryLegPlan:
    return leg.MemoryLegPlan(
        LegPlan(NS, "hnsw", count=480, fallback=fallback),
        "codes_first",
        tuple(KEYS),
        full,
        scope="shared",
    )


@pytest.mark.parametrize(
    ("full", "fallback", "rows", "reads", "method", "skipped"),
    [
        # Only the terms every search carries filtered it: the clock's, a head's state.
        (True, None, 1, 2, "codes_first", vi.SKIP_FILTERED),
        (True, vi.SKIP_FILTERED, 1, 2, "codes_first", vi.SKIP_FILTERED),
        (True, vi.SKIP_PERMISSION, 1, 2, "codes_first", vi.SKIP_PERMISSION),
        (False, None, 1, 1, "hnsw", None),  # the graph gave every row it holds
        (True, None, 3, 1, "hnsw", None),
    ],
)
async def test_a_short_page_of_a_graph_with_more_to_give_is_scanned(
    full: bool, fallback: str | None, rows: int, reads: int, method: str, skipped: str | None
) -> None:
    """A short page is no fault of the graph: the index keeps versions whose end passed
    and dead versions until the audit. It is named in coverage, not in `degraded`, and
    the next search reads the graph again."""
    sent: list[tuple[str, dict[str, Any]]] = []

    async def read(sql: str, own: Any) -> list[dict[str, Any]]:
        sent.append((sql, dict(own)))
        return [{"memory_key": "k"}] * (rows if sql == "graph" else 3)

    async def keyed_sql() -> str:
        return "graph"

    got = await leg.fact_rows(_plan_of(full, fallback), read, "scan", keyed_sql, limit=3)
    assert len(sent) == reads and len(got.rows) == (3 if reads == 2 else rows)
    assert (got.plan.fact_keys is not None) is (reads == 1)
    # The keys go with the keyed statement alone.
    assert sent[0] == ("graph", {"fact_keys": KEYS})
    assert all(own == {} for _, own in sent[1:])
    with vector_index_read.reporting() as report, degradations.scoped() as notes:
        leg.record(got.plan)
    assert report.ranked == {NS: method}
    assert report.skipped == ({NS: skipped} if skipped else {})
    # A page the filters left short is a read the graph does not serve.
    assert got.plan.leg.would_skip == skipped
    assert [v.model_dump(exclude_none=True) for v in report.vector_legs()] == [
        {"namespace": NS, "method": method, **({"skipped": skipped} if skipped else {})}
    ]
    assert notes == []


async def test_a_scanned_scope_reads_the_scan_and_builds_no_keyed_statement() -> None:
    sent: list[tuple[str, dict[str, Any]]] = []

    async def read(sql: str, own: Any) -> list[dict[str, Any]]:
        sent.append((sql, dict(own)))
        return []

    async def keyed_sql() -> str:
        raise AssertionError("a scanned scope builds no keyed statement")

    plan = leg.MemoryLegPlan(
        LegPlan(NS, "codes_first", vi.SKIP_BUILDING), "codes_first", scope="shared"
    )
    got = await leg.fact_rows(plan, read, "scan", keyed_sql, limit=3)
    assert sent == [("scan", {})]
    assert got.plan is plan


async def test_the_other_legs_run_beside_the_plans_graph_read(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The plan runs inside the fact leg's read: the record leg starts while the graph
    read is still waiting, and the graph's keys are ranked once it answers."""
    from server.memory.app.retrieval import search as search_module

    started = asyncio.Event()
    proposed = leg.repo.candidates

    async def records(*_: Any, **__: Any) -> list[Any]:
        started.set()
        return []

    async def candidates(*args: Any, **kw: Any) -> list[dict[str, Any]]:
        await asyncio.wait_for(started.wait(), 5)
        return await proposed(*args, **kw)

    monkeypatch.setattr(search_module, "_search_memory_records", records)
    monkeypatch.setattr(leg.repo, "candidates", candidates)
    hit = {"memory_key": "deploy_window", "memory_type": "preference", "content_excerpt": "x"}
    ch = _CH(rows=[[{**hit, "distance": 0.2, "rank_score": 0.8}]])
    with vector_index_read.reporting() as report:
        await vector_search(_q(execution_planes=["fact", "record"]), ch=ch)  # type: ignore[arg-type]
    assert report.ranked == {NS: "hnsw"}
    assert [c for c in ch.calls if "fact_keys" in c[1]]


async def test_a_search_ranks_the_graphs_keys_and_reports_it(world: dict[str, Any]) -> None:
    hit = {"memory_key": "deploy_window", "memory_type": "preference", "content_excerpt": "x"}
    ch = _CH(rows=[[{**hit, "distance": 0.2, "rank_score": 0.8}]])
    with vector_index_read.reporting() as report:
        await vector_search(_q(execution_planes=["fact"]), ch=ch)  # type: ignore[arg-type]
    fact = [c for c in ch.calls if "loom.memory_embeddings AS e" in c[0]]
    assert len(fact) == 1
    sql, params, _ = fact[0]
    assert "IN {fact_keys:" in sql and params["fact_keys"] == KEYS
    assert [c for c in ch.calls if "fact_keys" in c[1]] == fact
    assert report.ranked == {NS: "hnsw"} and report.skipped == {}


async def test_a_supplemental_leg_leaves_the_main_legs_report(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A sub-query or a set-expansion phrase searches the namespace the main leg
    searched: the report and its notes keep how the main leg's statement was ranked."""
    hit = {"memory_key": "deploy_window", "memory_type": "preference", "content_excerpt": "x"}
    main = _q(execution_planes=["fact"])
    with vector_index_read.reporting() as report, degradations.scoped() as notes:
        await vector_search(main, ch=_CH(rows=[[{**hit, "distance": 0.2, "rank_score": 0.8}]]))  # type: ignore[arg-type]
        world["fail"] = TimeoutError("past the limit")
        sub = dataclasses.replace(main, top_k=251, reports_vector_leg=False)
        await vector_search(sub, ch=_CH())  # type: ignore[arg-type]
        await vector_search(dataclasses.replace(sub, top_k=10), ch=_CH())  # type: ignore[arg-type]
    assert report.ranked == {NS: "hnsw"} and report.skipped == {} and notes == []


async def test_searches_with_the_same_filters_and_other_queries_count_once(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The count weighs the filters alone: the query text, its tokens and the vector
    that the rank terms of the default mode bind name no part of it, so a search with
    the same filters and another query plans from the kept share."""
    monkeypatch.setattr(settings, "vector_filter_postfilter_min_share", 0.1)
    ch = _CH(kept=50, n=100)
    for text, vector in (("when is the deploy window", 0.1), ("release day plans", 0.3)):
        q = _q(
            user_id="u1",
            query_text=text,
            query_vec=[vector] * 8,
            search_mode="rrf",
            execution_planes=["fact", "lexical"],
            key_axis=True,
        )
        with vector_index_read.reporting() as report:
            await vector_search(q, ch=ch)  # type: ignore[arg-type]
        assert report.ranked == {NS: "hnsw"}
    assert len(ch.counts(ROWS)) == 1 and len(ch.counts(KEPT)) == 1


@pytest.mark.parametrize(
    ("values", "skipped"),
    [
        (
            {("team", "method"): "hnsw", ("team", "build/memory/shared"): vi.READY},
            vi.SKIP_VERSION_RESOLVED,
        ),
        (
            {
                ("team", "method/memory/shared"): "hnsw",
                ("team", "build/memory/shared"): vi.BUILDING,
            },
            vi.SKIP_BUILDING,
        ),
        # The other scope's graph is none of this scope's.
        (
            {
                ("team", "method"): "hnsw",
                ("team", "method/memory/shared"): "exact",
                ("team", "build/memory/private"): vi.READY,
            },
            None,
        ),
        ({}, None),
    ],
    ids=["ready", "building", "other-scope", "default"],
)
async def test_a_search_at_a_past_time_names_its_scan_and_the_graph_it_does_not_read(
    world: dict[str, Any], values: dict, skipped: str | None
) -> None:
    """A search at a past record time ranks by its own statement over the versions held
    then: the report names its scan, `version_resolved` for a scope whose graph would
    have served it, and no degradation; no graph is read."""
    world["values"] = values
    with vector_index_read.reporting() as report, degradations.scoped() as notes:
        plan = await leg.past_leg(ORG, NS, "shared", ch=_CH())  # type: ignore[arg-type]
        leg.record(plan)
    assert (plan.leg.method, plan.scan, plan.leg.skipped) == ("codes_first", "codes_first", skipped)
    assert report.ranked == {NS: "codes_first"}
    assert report.skipped == ({NS: skipped} if skipped else {})
    assert world["reads"] == [] and notes == []


async def test_a_search_at_a_past_time_over_a_patch_part_names_the_exact_scan(
    world: dict[str, Any],
) -> None:
    patch_parts.set_reading(1)
    plan = await leg.past_leg(ORG, NS, "private", ch=_CH())  # type: ignore[arg-type]
    assert (plan.leg.method, plan.leg.skipped) == ("exact", vi.SKIP_VERSION_RESOLVED)
