"""The reads a search runs beside its legs keep to the read's user and session bounds.

The `recent_first` / `anchor_first` tier, the reads that give a chunk its parent's entity
overlap, dates and classes on either authority, the entities the mention boost weighs and
the usage rows of `include_usage` each read only rows of the read's user, session and
session set, with the terms the fact leg takes (`search_sql.user_session_bounds`); and the
work estimate counts the entity and graph reads only where they open."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any

import pytest

from server.core import pg
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.memory import store as memory_repo
from server.memory.api.models_search import MemorySearchInput, _MemorySearchHit
from server.memory.app import retrieval
from server.memory.app.retrieval import chunks
from server.memory.app.search import graph, payload, plan, ranking, tiers
from server.memory.domain.query_planner import plan_memory_search
from server.memory.domain.search_types import SearchQuery
from server.memory.store import pg_memory
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl

_SCOPED: dict[str, Any] = {"user_id": "u1", "session_id": "s1", "session_ids": ["s1", "s2"]}
_TERMS = (
    ("user_id = {user_id:String}", "user_id", "u1"),
    ("session_id = {session_id:String}", "session_id", "s1"),
    ("session_id IN {session_ids:Array(String)}", "session_ids", ["s1", "s2"]),
)


class _Statements:
    """A client that keeps each statement with its parameters and answers `rows`."""

    def __init__(self, rows: list[dict[str, Any]] | None = None) -> None:
        self.rows = rows or []
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def query_all(self, sql: str, params: dict[str, Any] | None = None) -> list[Any]:
        self.calls.append((sql, dict(params or {})))
        return self.rows if "FROM loom.memory FINAL" in sql else []


def _input(**extra: Any) -> MemorySearchInput:
    return MemorySearchInput(**{"org": "o", "namespace": "n", "agent": "a", "query": "q", **extra})


# ------------------------------------------------ the recent_first / anchor_first tier


@pytest.mark.parametrize("tier", ["recent_first", "anchor_first"])
@pytest.mark.parametrize(
    ("bound", "session", "sessions"),
    [
        ({"session_id": "s1"}, "s1", []),
        ({"session_ids": ["s1", "s2"]}, "*", ["s1", "s2"]),
        ({"session_id": "s1", "session_ids": ["s1", "s2"]}, "s1", ["s1", "s2"]),
        ({}, "-", []),
    ],
    ids=["session", "session_set", "both", "no_bound"],
)
async def test_the_tier_reads_the_sessions_the_search_is_bounded_to(
    monkeypatch: pytest.MonkeyPatch,
    tier: str,
    bound: dict[str, Any],
    session: str,
    sessions: list[str],
) -> None:
    """Fails when the tier of a search bounded to a session set reads the rows written
    for no session: a set names every session the tier may read, a session alone names
    one, and a search bounded to neither reads the rows of no session."""
    read: list[tuple[str, list[str]]] = []

    async def listed(ident: Any, **kw: Any) -> list[Any]:
        read.append((ident.session_id, list(kw.get("session_ids") or [])))
        return []

    monkeypatch.setattr(memory_repo, "list_by_namespace", listed)
    request = _input(user_id="u1", top_k=3, **{tier: 2}, **bound)
    await tiers._prepend_tier([], request, tier, {}, work={})
    assert read == [(session, sessions)]


async def _listed(**session_ids: Any) -> tuple[str, dict[str, Any]]:
    ch = _Statements()
    ident = memory_repo.Identity(org="o", namespace="n", agent="*", user_id="u1", session_id="*")
    await memory_repo.list_by_namespace(ident, scope=WHOLE_NAMESPACE, ch=ch, **session_ids)  # type: ignore[arg-type]
    ((sql, params),) = ch.calls
    return sql, params


async def test_the_list_statement_takes_a_session_set_as_the_fact_leg_spells_it() -> None:
    """The set is one more term of the list's WHERE; a list that names none issues the
    statement it issued without it."""
    plain, plain_params = await _listed()
    assert "session_id IN {" not in plain and "session_ids" not in plain_params
    assert await _listed(session_ids=[]) == (plain, plain_params)
    bounded, params = await _listed(session_ids=["s1", "s2"])
    term = " AND session_id IN {session_ids:Array(String)}"
    assert bounded.count(term) == 1 and bounded.replace(term, "") == plain
    assert params == {**plain_params, "session_ids": ["s1", "s2"]}


def _memory(key: str, session: str) -> str:
    memory_id = uuid.uuid5(uuid.NAMESPACE_URL, f"{session}/{key}")
    return (
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key,"
        " memory_id, memory_type, value, version, status) VALUES ('o', 'n', 'a', 'u1',"
        f" '{session}', '{key}', '{memory_id}', 'semantic', '\"{key}\"', 1, 'active')"
    )


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_the_tier_of_a_session_set_serves_rows_of_the_set_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """On the table: one user's rows of no session and of three sessions. The tier of a
    search bounded to two of them serves their rows and no other; bounded to no session it
    serves the row of no session."""
    ch = LocalCH(
        ddl("memory"),
        _memory("no_session", "-"),
        _memory("in_s1", "s1"),
        _memory("in_s2", "s2"),
        _memory("in_s3", "s3"),
    )
    monkeypatch.setattr("server.memory.store.reads._default_client", lambda: ch)

    async def nothing(*args: Any, **kwargs: Any) -> int:
        return 0

    # what the tier does with its rows after the read is not this case's subject
    monkeypatch.setattr(tiers, "drop_stated", nothing)
    monkeypatch.setattr("server.memory.app.code_link_reads.annotate_hits", nothing)

    async def served(**bound: Any) -> list[str]:
        request = _input(user_id="u1", agent="*", top_k=10, recent_first=10, **bound)
        hits, _stale = await tiers._prepend_tier([], request, "recent_first", {}, work={})
        return sorted(h.memory_key for h in hits)

    assert await served(session_ids=["s1", "s2"]) == ["in_s1", "in_s2"]
    assert await served(session_id="s3") == ["in_s3"]
    assert await served(session_id="s3", session_ids=["s1", "s2"]) == []
    assert await served() == ["no_session"]


# ------------------------------------------------ a chunk's parent rows


def _query(**bound: Any) -> SearchQuery:
    asked: dict[str, Any] = {
        "org": "o",
        "namespace": "n",
        "scope": "private",
        "agent": "a",
        "embedding_model": "m",
        "query_vec": [0.1],
        "top_k": 5,
        "entity_filter": ["nate"],
    }
    return SearchQuery(**{**asked, **bound})


def _overlap_join(q: SearchQuery, params: dict[str, Any]) -> str:
    return chunks._chunk_overlap_join(q, params)[0]


def _parent_date_join(q: SearchQuery, params: dict[str, Any]) -> str:
    return chunks._parent_date_join(q, params, chunks._PARENT_KEYS)


_CHUNK_JOINS = [_overlap_join, _parent_date_join]


@pytest.mark.parametrize("join", _CHUNK_JOINS)
def test_a_chunk_join_reads_parent_rows_inside_the_reads_bounds(join: Any) -> None:
    """Fails when the rows that give a chunk its parent's entity overlap, or its dates and
    classes, include a row the read cannot reach: one of another agent, user, session or
    run then ranks, dates or classes a chunk the read serves."""
    params: dict[str, Any] = {}
    sql = join(_query(run_id="r1", **_SCOPED), params)
    for term, name, value in (
        *_TERMS,
        ("agent = {agent:String}", "agent", "a"),
        ("run_id = {run_id:String}", "run_id", "r1"),
    ):
        assert sql.count(f"AND {term}") == 1 and params[name] == value


@pytest.mark.parametrize("join", _CHUNK_JOINS)
def test_a_chunk_join_of_a_read_with_no_bound_reads_every_row_of_the_key(join: Any) -> None:
    params: dict[str, Any] = {}
    sql = join(_query(agent="*"), params)
    for column in ("agent", "user_id", "session_id", "run_id"):
        assert f"{column} = {{" not in sql and f"{column} IN {{" not in sql
    assert not {"agent", "user_id", "session_id", "session_ids", "run_id"} & params.keys()


_REACH: dict[str, Any] = {"agent": "a", "run_id": "r1", **_SCOPED}


async def test_the_postgres_parent_heads_are_those_inside_the_reads_bounds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the heads that date and class a chunk under the Postgres authority
    include one the read cannot reach. The bounds are terms of the keys' read alone: a
    parent's own head is read by its whole key. A bound Postgres cannot store names no
    head, so no key is read for it."""
    calls: list[tuple[str, tuple[Any, ...]]] = []

    async def fetch(sql: str, *args: Any) -> list[Any]:
        calls.append((sql, args))
        return []

    monkeypatch.setattr(pg, "fetch", fetch)
    await pg_memory.parent_heads("o", "n", [], ["p"], **_REACH)
    ((sql, args),) = calls
    exact, keyed = sql.split("UNION ALL")
    for column in ("agent", "user_id", "session_id"):
        assert f" AND c.{column} = ${args.index(_REACH[column]) + 1}" in keyed
    assert f" AND c.session_id = ANY(${args.index(['s1', 's2']) + 1}::text[])" in keyed
    assert f" AND coalesce(c.row->>'run_id', '-') = ${args.index('r1') + 1}" in keyed
    for term in ("c.agent =", "c.user_id =", "c.session_id =", "run_id"):
        assert term not in exact
    everyone: dict[str, Any] = dict.fromkeys(("agent", "user_id", "session_id", "run_id"))
    everyone["session_ids"] = []
    await pg_memory.parent_heads("o", "n", [], ["p"], **everyone)
    plain, plain_args = calls[1]
    for term in ("c.agent =", "c.user_id =", "c.session_id =", "run_id"):
        assert term not in plain
    assert plain_args == args[: len(plain_args)] and len(args) - len(plain_args) == 5
    for unstorable in ({"user_id": "bad\x00"}, {"session_ids": ["bad\x00"]}):
        read = await pg_memory.parent_heads("o", "n", [], ["p"], **{**everyone, **unstorable})
        assert read == pg_memory.ParentRead({}, {})
    assert len(calls) == 2


async def test_the_postgres_parent_heads_bind_no_bound_postgres_cannot_store(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A chunk's own parent head is read by its whole key whatever the read's bounds. With
    such a head to read, a bound Postgres cannot store still names no key head and is in
    no argument of the statement, which Postgres would refuse for it. Fails when the
    statement that reads the parent's own head binds the bound."""
    calls: list[tuple[str, tuple[Any, ...]]] = []

    async def fetch(sql: str, *args: Any) -> list[Any]:
        calls.append((sql, args))
        return []

    monkeypatch.setattr(pg, "fetch", fetch)
    everyone: dict[str, Any] = dict.fromkeys(("agent", "user_id", "session_id"))
    own = pg_memory.RowKey("n", "a", "-", "-", "p")
    read = await pg_memory.parent_heads(
        "o", "n", [own], ["p"], session_ids=[], run_id="bad\x00", **everyone
    )
    assert read == pg_memory.ParentRead({}, {})
    ((sql, args),) = calls
    assert "bad\x00" not in args and [] in args
    assert "run_id" not in sql.split("UNION ALL")[1]


@pytest.mark.parametrize(
    ("named", "agent"),
    [({}, "a"), ({"agent": "*"}, None), ({"scope": "shared"}, None)],
    ids=["private_agent", "every_agent", "shared"],
)
async def test_under_postgres_the_chunk_leg_reads_its_parents_heads_inside_the_reads_bounds(
    monkeypatch: pytest.MonkeyPatch, named: dict[str, Any], agent: str | None
) -> None:
    """The heads take the bounds the ClickHouse joins take (`_parent_reach`)."""
    asked: list[dict[str, Any]] = []

    async def parent_heads(org: str, namespace: str, keys: Any, memory_keys: Any, **reach: Any):
        asked.append(reach)
        return pg_memory.ParentRead({}, {})

    monkeypatch.setattr(pg_memory, "parent_heads", parent_heads)
    heads = chunks._ParentHeads(_query(run_id="r1", **_SCOPED, **named))
    chunk = {"namespace": "n", "agent": "a", "user_id": "u1", "session_id": "s1"}
    await heads.keep([{**chunk, "parent_memory_key": "p"}])
    assert asked == [{**_REACH, "agent": agent}]


# ------------------------------------------------ the mention boost's entities


async def _mention_boost(monkeypatch: pytest.MonkeyPatch, **bound: Any) -> tuple[str, dict]:
    ch = _Statements()
    monkeypatch.setattr(ranking, "get_client", lambda: ch)
    hit = SimpleNamespace(memory_key="k", entities=None)
    ctx = SimpleNamespace(
        input=_input(mention_boost=0.5, **bound), all_hits=[hit], namespaces=["n"], actual_work={}
    )
    await ranking._apply_mention_boost(ctx)  # type: ignore[arg-type]
    ((sql, params),) = ch.calls
    return sql, params


async def test_the_mention_boost_weighs_entities_of_rows_inside_the_reads_bounds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the entities a hit is boosted by come from a row of its key the read
    cannot reach: one under another user, session or run than the read's, or another
    agent's private row. The agent's own rows and the shared rows are read, as the
    additive legs read them."""
    sql, params = await _mention_boost(monkeypatch, run_id="r1", **_SCOPED)
    for term, name, value in (
        *_TERMS,
        ("(agent = {agent:String} OR scope = 'shared')", "agent", "a"),
        ("run_id = {run_id:String}", "run_id", "r1"),
    ):
        assert sql.count(f"AND {term}") == 1 and params[name] == value
    plain, plain_params = await _mention_boost(monkeypatch, agent="*")
    for column in ("agent", "user_id", "session_id", "run_id"):
        assert f"{column} = {{" not in plain and f"{column} IN {{" not in plain
    assert not {"agent", "user_id", "session_id", "session_ids", "run_id"} & plain_params.keys()


# ------------------------------------------------ include_usage


@pytest.fixture
def postgres(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pg, "enabled", lambda: True)


_USAGE_ROW = {
    "namespace": "n",
    "memory_key": "k1",
    "mids": ["a"],
    "pinned": 0,
    "evidence_count": 1,
    "reinforcement_base": 1,
}


async def _usage(monkeypatch: pytest.MonkeyPatch, ch: _Statements, **bound: Any) -> None:
    monkeypatch.setattr(payload, "get_client", lambda: ch)
    hit = _MemorySearchHit(
        memory_key="k1",
        memory_type="semantic",
        content_excerpt="x",
        distance=0.1,
        similarity=0.9,
        namespace="n",
    )
    assert await payload._fill_hit_usage([hit], _input(include_usage=True, **bound), ["n"]) == 1


async def test_the_usage_rows_are_those_of_the_reads_user_session_and_session_set(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a hit's counters sum the rows of its key in a session outside the set
    the read is bounded to."""
    ch = _Statements([_USAGE_ROW])
    await _usage(monkeypatch, ch, **_SCOPED)
    sql, params = ch.calls[0]
    assert "FROM loom.memory FINAL" in sql
    for term, name, value in _TERMS:
        assert sql.count(f" AND {term}") == 1 and params[name] == value
    plain = _Statements([_USAGE_ROW])
    await _usage(monkeypatch, plain)
    sql, params = plain.calls[0]
    # each copy read names its user (`copies`), which bounds nothing
    bounds = sql.rpartition("WHERE ")[2]
    assert "user_id" not in bounds and "session_id" not in bounds
    assert not {"user_id", "session_id", "session_ids"} & params.keys()


async def test_under_postgres_the_usage_rows_take_the_same_bounds(
    postgres: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked: list[dict[str, Any]] = []

    async def usage_rows(org: str, nss: Any, keys: Any, **scope: Any) -> Any:
        asked.append(scope)
        return [_USAGE_ROW]

    monkeypatch.setattr(pg_memory, "usage_rows", usage_rows)
    await _usage(monkeypatch, _Statements(), **_SCOPED)
    assert asked == [{"agent": "a", **_SCOPED, "run_id": None}]


async def test_the_postgres_usage_statement_binds_the_session_set(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The heads counted are those of the read's user, session and session set; a set none
    of whose sessions Postgres can store names no head, so nothing is read for it."""
    calls: list[tuple[str, tuple[Any, ...]]] = []

    async def fetch(sql: str, *args: Any) -> list[Any]:
        calls.append((sql, args))
        return []

    monkeypatch.setattr(pg, "fetch", fetch)
    await pg_memory.usage_rows("o", ["n"], ["k"], agent=None, run_id=None, **_SCOPED)
    ((sql, args),) = calls
    for column, value in (("user_id", "u1"), ("session_id", "s1")):
        assert f"AND c.{column} = ${args.index(value) + 1}" in sql
    assert f"AND c.session_id = ANY(${args.index(['s1', 's2']) + 1}::text[])" in sql
    everyone: dict[str, Any] = {
        "agent": None,
        "user_id": None,
        "session_id": None,
        "session_ids": [],
        "run_id": None,
    }
    await pg_memory.usage_rows("o", ["n"], ["k"], **everyone)
    plain, plain_args = calls[1]
    # each head read names its user (`copies`), which bounds nothing
    bounds = plain.rpartition("WHERE ")[2]
    assert "c.user_id" not in bounds and "c.session_id" not in bounds
    assert len(plain_args) < len(args)
    unstorable = {**everyone, "session_ids": ["bad\x00"]}
    assert await pg_memory.usage_rows("o", ["n"], ["k"], **unstorable) == []
    assert len(calls) == 2
    # the bounds are required: a caller that names none fails instead of counting every row
    with pytest.raises(TypeError, match="user_id"):
        await pg_memory.usage_rows("o", ["n"], ["k"])


# ------------------------------------------------ the legs' required bounds


async def test_the_aggregate_and_the_digest_leg_refuse_a_call_with_no_session_bound() -> None:
    """The session and the session set are required on both reads: a caller that names
    neither fails instead of reading every session."""
    ch = _Statements()
    with pytest.raises(TypeError, match="session_id"):
        await retrieval.fetch_derived_aggregate(ch, org="o", namespace="n", user_id="u1", agent="*")
    with pytest.raises(TypeError, match="session_id"):
        await retrieval.fetch_session_summaries(
            ch,
            org="o",
            namespace="n",
            agent="a",
            user_id="u1",
            query_vec=[0.1],
            embedding_model="m",
        )
    assert ch.calls == []


# ------------------------------------------------ the work estimate


def _estimate(monkeypatch: pytest.MonkeyPatch, **bound: Any) -> dict[str, Any]:
    monkeypatch.setattr(plan, "_is_llm_free", lambda _input: False)
    request = _input(search_mode="graph", agent="*", **bound)
    search_plan = plan_memory_search(
        current_search_mode="graph",
        current_hyde=False,
        current_include_top_n_unmatched=0,
        current_rerank="",
        query_shape="",
        resolved_dates=[],
        entity_count=2,
    )
    run = SimpleNamespace(namespaces=["n", "n2"], effective_entity_filter=["nate", "trip"])
    _plan, _pool, estimate = plan._size_candidate_pool(
        request,
        search_plan,
        run,
        "",
        [],
        "",
        {},  # type: ignore[arg-type]
    )
    return estimate


def test_the_estimate_counts_the_entity_and_graph_reads_of_an_unbounded_search(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    estimate = _estimate(monkeypatch)
    assert (estimate["vector_queries"], estimate["embedding_calls"]) == (4, 3)
    assert (estimate["graph_queries"], estimate["llm_calls"]) == (2, 1)


@pytest.mark.parametrize("bound", [{"session_id": "s1"}, {"session_ids": ["s1", "s2"]}])
def test_the_estimate_of_a_session_bound_counts_no_entity_or_graph_read(
    monkeypatch: pytest.MonkeyPatch, bound: dict[str, Any]
) -> None:
    """A search bounded to a session or a session set reads no entity vector and runs no
    graph stage, so the estimate counts one vector query per namespace, the query's own
    embedding call, and no graph query or triple call."""
    estimate = _estimate(monkeypatch, **bound)
    assert (estimate["vector_queries"], estimate["embedding_calls"]) == (2, 1)
    assert (estimate["graph_queries"], estimate["llm_calls"]) == (0, 0)
    assert estimate["entity_count"] == 0


def test_the_estimate_of_a_user_bound_counts_its_entity_reads_and_no_graph_stage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    estimate = _estimate(monkeypatch, user_id="u1")
    assert (estimate["vector_queries"], estimate["embedding_calls"]) == (4, 3)
    assert (estimate["graph_queries"], estimate["llm_calls"]) == (0, 0)


@pytest.mark.parametrize(
    ("bound", "open"),
    [
        ({}, True),
        ({"user_id": "u1"}, False),
        ({"session_id": "s1"}, False),
        ({"session_ids": ["s1"]}, False),
        ({"run_id": "r1"}, False),
        ({"agent": "a"}, False),
        ({"agent": "a", "scope": "shared"}, True),
    ],
)
def test_the_graph_stages_open_for_a_read_of_every_row_of_its_namespaces(
    bound: dict[str, Any], open: bool
) -> None:
    assert graph.graph_stages_open(_input(**{"agent": "*", **bound})) is open
