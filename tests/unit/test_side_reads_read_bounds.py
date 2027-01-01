"""The reads a search or an ask runs beside its legs name every bound of the read.

The key-match pre-check reads the rows its arm may reach; the stored answer of an ask
filtered to a run is keyed by the run; the current-state observation, the derived-fact
aggregate and the ask's finders take the read's run where their rows store one; a chunk
is dated by a digest of the read's agent and user; the `include_usage` rows are those of
the read's agent and run; a `chunk:` point read classes its passage inside the read's user
bound; and a reader takes each bound off the search input itself, with `*`, the empty
string and `-` read as the legs read them."""

from __future__ import annotations

import hashlib
import inspect
import json
from collections.abc import Awaitable, Callable
from types import SimpleNamespace
from typing import Any

import pytest

import server.memory.store as memory_repo
from server.core import pg
from server.core.label_scope import LabelScope
from server.memory.api.models_ask import MemoryAskInput
from server.memory.api.models_crud import MemoryGetInput
from server.memory.api.models_search import MemorySearchInput
from server.memory.app import ask_when_evidence as awe
from server.memory.app import handlers
from server.memory.app.ask import completion
from server.memory.app.ask.handler import ask_shape_sha256
from server.memory.app.ask.identity import memory_identity_where
from server.memory.app.retrieval import chunks, derived
from server.memory.app.search import computed, payload, tiers
from server.memory.app.search import sql as arm_sql
from server.memory.domain.search_types import SearchQuery
from server.memory.store import lookups, pg_memory
from server.settings import Settings
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl, ddl_less_vector_codec

_RUN = "run_id = {run_id:String}"
_local = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")


class _Statements:
    """A client that keeps each statement with its parameters and answers `rows`."""

    def __init__(self, rows: list[dict[str, Any]] | None = None) -> None:
        self.rows = rows or []
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def query_all(self, sql: str, params: dict[str, Any] | None = None, **_: Any) -> list:
        self.calls.append((sql, dict(params or {})))
        return self.rows


def _search(**named: Any) -> MemorySearchInput:
    return MemorySearchInput(**{"org": "o", "namespace": "n", "agent": "a", "query": "q", **named})


def _query(**named: Any) -> SearchQuery:
    base: dict[str, Any] = {
        "org": "o",
        "namespace": "n",
        "scope": "private",
        "agent": "a",
        "embedding_model": "m",
        "query_vec": [0.1],
        "top_k": 5,
    }
    return SearchQuery(**{**base, **named})


# ------------------------------------------------ the key-match pre-check

_NAMES = "namespace = {ns:String}"
_REACH = [
    "(agent = {agent:String} OR scope = 'shared')",
    "user_id = {user_id:String}",
    "session_id = {session_id:String}",
    "session_id IN {session_ids:Array(String)}",
]


def test_the_key_match_precheck_reads_the_rows_its_arm_may_reach() -> None:
    """Fails when the keys-only pass before the key-match arm answers for a key held only
    by rows of another agent, user or session than the read's."""
    read = _search(user_id="u1", session_id="s1", session_ids=["s1", "s2"])
    params: dict[str, Any] = {}
    reach = arm_sql.key_match_precheck_where(read, params)
    assert reach == _REACH
    assert params == {
        "agent": "a",
        "user_id": "u1",
        "session_id": "s1",
        "session_ids": ["s1", "s2"],
    }
    sql = arm_sql.key_match_precheck_sql(_NAMES, reach)
    inner = sql.rpartition("FROM loom.memory_embeddings")[2]
    assert all(inner.count(f" AND {term}") == 1 for term in reach)
    # a read of every agent, bounded to no user or session, reads the statement less them
    assert arm_sql.key_match_precheck_where(_search(agent="*"), {}) == []
    for term in reach:
        sql = sql.replace(f" AND {term}", "")
    assert sql == arm_sql.key_match_precheck_sql(_NAMES, [])


def _embedding(key: str, *, user: str, session: str, run: str = "-", agent: str = "a") -> str:
    return (
        "INSERT INTO loom.memory_embeddings (org, namespace, agent, user_id, session_id, "
        "memory_key, memory_type, scope, content_excerpt, embedding, embedding_model, "
        "embedding_dim, status, run_id) VALUES "
        f"('o', 'n', '{agent}', '{user}', '{session}', '{key}', 'semantic', 'private', "
        f"'PR-1 as {key} said it', [0.1, 0.2], 'm', 2, 'active', '{run}')"
    )


@_local
async def test_the_precheck_answers_for_no_key_that_only_another_user_holds() -> None:
    """On the table: the one key the stems match is another user's. The pass answers for
    it to a read of the namespace and to that user's read, and for nothing to a read
    bounded to a user who holds no such key."""
    ch = LocalCH(
        ddl_less_vector_codec("memory_embeddings"),
        _embedding("user_task_worktree", user="u2", session="s9"),
    )

    async def answered(read: MemorySearchInput) -> list[dict[str, Any]]:
        params: dict[str, Any] = {"org": "o", "ns": "n", "stems": ["task", "worktre"]}
        reach = arm_sql.key_match_precheck_where(read, params)
        return await ch.query_all(arm_sql.key_match_precheck_sql(_NAMES, reach), params)

    assert await answered(_search(agent="*")) == [{"any_key": 1}]
    assert await answered(_search(user_id="u2", session_id="s9")) == [{"any_key": 1}]
    assert await answered(_search(user_id="u1")) == []
    assert await answered(_search(user_id="u2", session_id="s1")) == []
    assert await answered(_search(agent="b", user_id="u2")) == []


# ------------------------------------------------ the stored answer of an ask


async def test_an_ask_filtered_to_a_run_is_keyed_by_the_run() -> None:
    """Fails when an ask filtered to one run can be served the answer stored for another
    run, or for an ask of every run. An ask that names no run, by the empty string or
    `-` too, has one key, which holds no run."""
    live = Settings(_env_file=None)  # type: ignore[call-arg]

    async def keyed(**named: Any) -> str:
        asked = MemoryAskInput(org="o", namespace="n", agent="a", query="q", **named)
        return await ask_shape_sha256(asked, live, held_out=True)

    every = await keyed()
    assert await keyed(run_id="-") == every == await keyed(run_id="")
    first, second = await keyed(run_id="r1"), await keyed(run_id="r2")
    assert len({every, first, second}) == 3
    assert await keyed(run_id="r1") == first


async def test_an_answer_keyed_without_the_bounds_of_the_side_reads_matches_no_ask() -> None:
    """Fails when an ask can be served an answer stored under a key without the mark of
    these bounds: one a build wrote whose reads beside its searches ran outside the
    read's agent, user or run, and which names no row it read."""
    live = Settings(_env_file=None)  # type: ignore[call-arg]
    asked = MemoryAskInput(org="o", namespace="n", agent="a", query="q")
    excluded = {"query", "org", "namespace", "run_id", "precedents", "user_id", "session_id"}
    unmarked = asked.model_dump(exclude=excluded, exclude_defaults=True)
    unmarked["label_scope"] = {"beside": []}
    for mark in ("held_turns", "read_no_turn", "side_reads_in_bounds", "ranked_rows_in_scope"):
        unmarked[mark] = True

    def digest(shape: dict[str, Any]) -> str:
        canonical = json.dumps(shape, sort_keys=True, default=str, separators=(",", ":"))
        return hashlib.sha256(canonical.encode()).hexdigest()

    scopes = {"n": LabelScope(targets=("n",))}
    hashed = await ask_shape_sha256(asked, live, scopes, held_out=True)
    assert hashed == digest({**unmarked, "side_reads_in_every_bound": True})
    assert hashed != digest(unmarked)


# ------------------------------------------------ the run on the reads beside the legs


async def test_the_current_state_observation_reads_rows_of_the_reads_run() -> None:
    """Fails when the value served as current comes from a row written under another run
    than the one the read is filtered to."""

    async def statement(run_id: str | None) -> tuple[str, dict[str, Any]]:
        ch = _Statements()
        await derived.fetch_current_state_observation(
            ch,
            org="o",
            namespace="n",
            agent="a",
            user_id="u1",
            session_id=None,
            session_ids=[],
            run_id=run_id,
            query_vec=[0.1],
            embedding_model="m",
            entity_filter=["nate"],
        )
        ((sql, params),) = ch.calls
        return sql, params

    sql, params = await statement("r1")
    assert sql.count(_RUN) == 1 and params["run_id"] == "r1"
    plain, plain_params = await statement(None)
    assert "run_id" not in plain and "run_id" not in plain_params
    with pytest.raises(TypeError, match="run_id"):
        await derived.fetch_current_state_observation(
            _Statements(),
            org="o",
            namespace="n",
            agent="a",
            user_id="u1",
            session_id=None,
            session_ids=[],
            query_vec=[0.1],
            embedding_model="m",
            entity_filter=["nate"],
        )


async def test_the_aggregate_counts_operands_of_the_runs_memories() -> None:
    """An operand stores no run: the memory at its key is tested for it. Fails when a read
    filtered to a run counts the operands of another run's memories."""

    async def statement(**bound: Any) -> tuple[str, dict[str, Any]]:
        ch = _Statements([{"cnt": 0}])
        await derived.fetch_derived_aggregate(
            ch,
            org="o",
            namespace="n",
            subject="user",
            agent="*",
            user_id=None,
            session_id=None,
            session_ids=[],
            **bound,
        )
        return ch.calls[0]

    sql, params = await statement(run_id="r1")
    # every read of the memories behind the operands takes the run
    memories = sql.count("FROM loom.memory FINAL")
    assert memories >= 1 and sql.count(f" AND {_RUN}") == memories and params["run_id"] == "r1"
    plain, plain_params = await statement(run_id=None)
    assert "run_id" not in plain and "run_id" not in plain_params
    assert sql.replace(f" AND {_RUN}", "") == plain
    with pytest.raises(TypeError, match="run_id"):
        await statement()
    # the search hands the aggregate its own run
    assert computed._read_identity(_search(run_id="r1"))["run_id"] == "r1"
    assert computed._read_identity(_search())["run_id"] is None


def _dated(key: str, *, run: str, vector: list[float]) -> str:
    """A user's dated row about one entity, written under `run`."""
    return (
        "INSERT INTO loom.memory_embeddings (org, namespace, agent, user_id, session_id, "
        "memory_key, memory_type, scope, content_excerpt, embedding, embedding_model, "
        "embedding_dim, status, run_id, entities, valid_at) VALUES "
        f"('o', 'n', 'a', 'u1', 's1', '{key}', 'semantic', 'private', 'lives in {key}', "
        f"{vector}, 'm', 2, 'active', '{run}', ['nate'], '2026-01-10 00:00:00')"
    )


@_local
async def test_the_observation_quotes_a_row_of_the_reads_run() -> None:
    """On the table: a user's dated rows about one entity under two runs, the first the
    nearer to the query. Filtered to a run the observation quotes that run's row, and
    none for a run that wrote no row; with no run it quotes the nearest of both."""
    ch = LocalCH(
        ddl_less_vector_codec("memory_embeddings"),
        _dated("lisbon", run="r1", vector=[0.1, 0.2]),
        _dated("porto", run="r2", vector=[0.2, 0.1]),
    )

    async def quoted(run_id: str | None) -> list[list[str]]:
        hits = await derived.fetch_current_state_observation(
            ch,
            org="o",
            namespace="n",
            agent="a",
            user_id="u1",
            session_id=None,
            session_ids=[],
            run_id=run_id,
            query_vec=[0.1, 0.2],
            embedding_model="m",
            entity_filter=["nate"],
        )
        return [hit.derived_from for hit in hits]

    assert await quoted("r1") == [["lisbon"]]
    assert await quoted("r2") == [["porto"]]
    assert await quoted("r3") == []
    assert await quoted(None) == [["lisbon"]]


def _operand(key: str, run: str) -> list[str]:
    """A memory written under `run`, and the one operand derived from it."""
    return [
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key, "
        "memory_type, value, status, version, source_class, content_sha256, run_id) VALUES "
        f"('o', 'n', 'a', '-', '-', '{key}', 'semantic', 'v', 'active', 1, 'asserted', 'abc', "
        f"'{run}')",
        "INSERT INTO loom.derived_facts (org, namespace, agent, user_id, session_id, "
        "memory_key, subject, predicate, object, category, numeric_value) VALUES ('o', 'n', "
        f"'a', '-', '-', '{key}', 'user', 'drink', 'a cup of {key}', 'drink', 2)",
    ]


@_local
async def test_the_aggregate_of_a_run_lists_the_operands_of_that_runs_memories() -> None:
    """On the table: two memories, each with one operand, written under two runs. Filtered
    to a run the aggregate lists that run's operand, and nothing for a run that wrote no
    memory; with no run it lists both."""
    ch = LocalCH(
        ddl("memory"), ddl("derived_facts"), *_operand("tea", "r1"), *_operand("mate", "r2")
    )

    async def listed(run_id: str | None) -> list[str] | None:
        out = await derived.fetch_derived_aggregate(
            ch,
            org="o",
            namespace="n",
            agent="a",
            category="drinks",
            session_id=None,
            session_ids=[],
            run_id=run_id,
            user_id=None,
        )
        return None if out is None else sorted(item["memory_key"] for item in out["items"])

    assert await listed("r1") == ["tea"]
    assert await listed("r2") == ["mate"]
    assert await listed("r3") is None
    assert await listed(None) == ["mate", "tea"]


_Finder = Callable[..., Awaitable[list[dict[str, Any]]]]
_FINDERS: list[tuple[_Finder, dict[str, Any], str]] = [
    (lookups.find_by_identifier, {"identifiers": ["PR-1"]}, ""),
    (lookups.find_by_identifier, {"identifiers": ["PR-1"], "query_embedding": [0.1]}, ""),
    (lookups.find_chunks_by_identifier, {"identifiers": ["PR-1"]}, ""),
    (
        lookups.find_chunks_by_session_date,
        {"start_date": "2026-01-01", "end_date": "2026-01-31"},
        "c.",
    ),
    (lookups.find_by_key_facet, {"facets": ["age"]}, ""),
    (lookups.find_by_key_prefix, {"prefixes": ["user_mom"]}, ""),
    (lookups.find_by_content_terms, {"terms": ["italy"]}, ""),
]
_FINDER_IDS = [
    "identifier",
    "identifier_by_cosine",
    "chunks_by_identifier",
    "chunks_by_session_date",
    "key_facet",
    "key_prefix",
    "content_terms",
]


async def _found(finder: _Finder, asked: dict[str, Any], **bound: Any) -> tuple[str, dict]:
    ch = _Statements()
    await finder(
        org="o",
        namespace="n",
        agent="a",
        user_id="u1",
        session_id=None,
        session_ids=[],
        ch=ch,
        **asked,
        **bound,
    )
    ((sql, params),) = ch.calls
    return sql, params


@pytest.mark.parametrize(("finder", "asked", "col"), _FINDERS, ids=_FINDER_IDS)
async def test_a_finder_binds_the_reads_run_wherever_it_binds_its_user(
    finder: _Finder, asked: dict[str, Any], col: str
) -> None:
    """Fails when a finder's statement, or the keyed subquery inside it, reads rows or
    chunks of another run than the one the ask is filtered to. A read of every run issues
    the statement less the term, and a caller that names no run is refused."""
    sql, params = await _found(finder, asked, run_id="r1")
    users = sql.count(f"{col}user_id = {{user_id:String}}")
    # the session-date finder's digests take the user and no run: a digest dates a session
    rows = sql.count(" AND c.user_id = {user_id:String}") if col else users
    assert rows >= 1 and sql.count(f" AND {col}{_RUN}") == rows
    assert params["run_id"] == "r1"
    plain, plain_params = await _found(finder, asked, run_id=None)
    assert "run_id = {" not in plain and "run_id" not in plain_params
    assert sql.replace(f" AND {col}{_RUN}", "") == plain
    with pytest.raises(TypeError, match="run_id"):
        await _found(finder, asked)


def test_the_asks_reads_are_handed_the_run_of_its_search() -> None:
    assert completion._identity_kwargs(_search(run_id="r1"))["run_id"] == "r1"
    assert completion._identity_kwargs(_search())["run_id"] is None


@_local
async def test_a_finder_filtered_to_a_run_serves_rows_of_that_run_alone() -> None:
    """On the table: a user's rows under two runs and under none all cite the identifier.
    Filtered to a run the read serves that run's row, and with no run every row."""
    ch = LocalCH(
        ddl_less_vector_codec("memory_embeddings"),
        _embedding("in_r1", user="u1", session="s1", run="r1"),
        _embedding("in_r2", user="u1", session="s1", run="r2"),
        _embedding("in_none", user="u1", session="s1"),
    )

    async def served(run_id: str | None) -> list[str]:
        rows = await lookups.find_by_identifier(
            org="o",
            namespace="n",
            identifiers=["PR-1"],
            user_id="u1",
            session_id=None,
            session_ids=[],
            run_id=run_id,
            ch=ch,
            agent="*",
        )
        return sorted(r["memory_key"] for r in rows)

    assert await served("r1") == ["in_r1"]
    assert await served(None) == ["in_none", "in_r1", "in_r2"]


# ------------------------------------------------ the digest that dates a chunk

_DIGEST_KEY = "AND session_id IN {all_sess:Array(String)}"


def test_the_chunk_legs_digest_join_takes_the_reads_agent_and_user() -> None:
    """Fails when a chunk is dated by the digest another agent or user wrote for a session
    of the same name. A read of every agent and user joins the digests by session alone."""
    params: dict[str, Any] = {}
    _, join = chunks._chunk_date_sql(
        _query(user_id="u1", session_id="s1", session_ids=["s1"], run_id="r1"),
        params,
        "session",
        keys=chunks._PARENT_KEYS,
    )
    digests = join.partition("FROM loom.session_summaries FINAL")[2].partition("GROUP BY")[0]
    assert digests.count("AND agent = {agent:String}") == 1
    assert digests.count("AND user_id = {user_id:String}") == 1
    assert (params["agent"], params["user_id"]) == ("a", "u1")
    # a digest dates its session under any run, and the sessions are the join's key
    assert "run_id" not in digests and digests.count("session_id") == 1
    every: dict[str, Any] = {}
    _, plain = chunks._chunk_date_sql(_query(agent="*"), every, "session", keys=chunks._PARENT_KEYS)
    digests = plain.partition("FROM loom.session_summaries FINAL")[2].partition("GROUP BY")[0]
    assert "agent" not in digests and "user_id" not in digests and _DIGEST_KEY in digests


def _chunk(user: str) -> str:
    return (
        "INSERT INTO loom.memory_chunks (org, namespace, agent, user_id, session_id, "
        "chunk_index, content_sha256, content, embedding, embedding_model, embedding_dim) "
        f"VALUES ('o', 'n', 'a', '{user}', 's1', 0, '{user[-1] * 64}', 'said by {user}', "
        "[0.1, 0.2], 'm', 2)"
    )


def _digest(user: str, day: str) -> str:
    return (
        "INSERT INTO loom.session_summaries (org, namespace, agent, user_id, session_id, "
        "summary_text, summary_embedding, embedding_model, embedding_dim, valid_at) VALUES "
        f"('o', 'n', 'a', '{user}', 's1', 'd', [0.1, 0.2], 'm', 2, '{day} 00:00:00')"
    )


async def _chunks_dated(ch: LocalCH, user: str | None, month: str) -> list[tuple[str, str]]:
    """The (user, session date) of the chunks a read bounded to `user` finds in `month`."""
    rows = await lookups.find_chunks_by_session_date(
        org="o",
        namespace="n",
        start_date=f"2026-{month}-01",
        end_date=f"2026-{month}-28",
        user_id=user,
        session_id=None,
        session_ids=[],
        run_id=None,
        ch=ch,
        agent="*",
    )
    return sorted((r["user_id"], r["valid_at"][:10]) for r in rows)


@_local
async def test_a_chunk_is_dated_by_a_digest_of_the_reads_user() -> None:
    """On the table: two users each hold a session `s1`, with digests a month apart. A read
    bounded to one user finds its chunk on its own digest's day and not on the other's."""
    ch = LocalCH(
        ddl_less_vector_codec("memory_chunks"),
        ddl_less_vector_codec("session_summaries"),
        _chunk("u1"),
        _chunk("u2"),
        _digest("u1", "2026-01-10"),
        _digest("u2", "2026-02-10"),
    )
    assert await _chunks_dated(ch, "u1", "01") == [("u1", "2026-01-10")]
    assert await _chunks_dated(ch, "u1", "02") == []
    assert await _chunks_dated(ch, "u2", "02") == [("u2", "2026-02-10")]


@_local
async def test_a_digest_stored_under_another_user_than_its_chunk_dates_it_for_no_bounded_read() -> (
    None
):
    """On the table: a session whose digest is stored under no user, as a capture that
    names none stores it, and whose chunk is stored under a person, as one kept for that
    person is. A read of every user finds the chunk on the digest's day. A read bounded
    to the person is served no digest of the session, so it finds no chunk by that day."""
    ch = LocalCH(
        ddl_less_vector_codec("memory_chunks"),
        ddl_less_vector_codec("session_summaries"),
        _chunk("u1"),
        _digest("-", "2026-01-10"),
    )
    assert await _chunks_dated(ch, None, "01") == [("u1", "2026-01-10")]
    assert await _chunks_dated(ch, "u1", "01") == []


# ------------------------------------------------ include_usage


def test_the_usage_rows_are_bounded_as_the_search_is() -> None:
    read = _search(user_id="u1", session_id="s1", session_ids=["s1", "s2"], run_id="r1")
    assert payload._usage_scope(read) == {
        "agent": "a",
        "user_id": "u1",
        "session_id": "s1",
        "session_ids": ["s1", "s2"],
        "run_id": "r1",
    }
    # a read of every agent, and a read of the shared rows, names no agent
    everyone = {"agent": None, "user_id": None, "session_id": None, "session_ids": []}
    assert payload._usage_scope(_search(agent="*")) == {**everyone, "run_id": None}
    assert payload._usage_scope(_search(scope="shared"))["agent"] is None


async def test_the_usage_statement_takes_the_agent_and_the_run() -> None:
    """Fails when a hit's counters sum the rows of its key under another agent or run than
    the read's. A read that names neither issues the statement less the terms."""
    bounded, plain = _Statements(), _Statements()
    every: dict[str, Any] = {"user_id": None, "session_id": None, "session_ids": []}
    await payload._usage_rows(bounded, "o", ["n"], ["k"], agent="a", run_id="r1", **every)  # type: ignore[arg-type]
    await payload._usage_rows(plain, "o", ["n"], ["k"], agent=None, run_id=None, **every)  # type: ignore[arg-type]
    ((sql, params),) = bounded.calls
    for term, name, value in (("agent = {agent:String}", "agent", "a"), (_RUN, "run_id", "r1")):
        assert sql.count(f" AND {term}") == 1 and params[name] == value
        sql = sql.replace(f" AND {term}", "")
    assert [(sql, {k: v for k, v in params.items() if k not in ("agent", "run_id")})] == plain.calls
    with pytest.raises(TypeError, match="agent"):
        await payload._usage_rows(_Statements(), "o", ["n"], ["k"], **every)  # type: ignore[arg-type,call-arg]


async def test_the_postgres_usage_statement_takes_the_agent_and_the_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The heads counted are those of the read's agent and run, a head that stores no run
    read as written for none; a bound Postgres cannot store names no head."""
    calls: list[tuple[str, tuple[Any, ...]]] = []

    async def fetch(sql: str, *args: Any) -> list[Any]:
        calls.append((sql, args))
        return []

    monkeypatch.setattr(pg, "fetch", fetch)
    every: dict[str, Any] = {"user_id": None, "session_id": None, "session_ids": []}
    await pg_memory.usage_rows("o", ["n"], ["k"], agent="a", run_id="r1", **every)
    await pg_memory.usage_rows("o", ["n"], ["k"], agent=None, run_id=None, **every)
    (sql, args), (plain, plain_args) = calls
    assert f" AND c.agent = ${args.index('a') + 1}" in sql
    assert f" AND coalesce(c.row->>'run_id', '-') = ${args.index('r1') + 1}" in sql
    bounds = plain.rpartition("WHERE ")[2]
    assert "c.agent =" not in bounds and "run_id" not in bounds
    assert len(plain_args) == len(args) - 2
    for unstorable in ({"agent": "bad\x00", "run_id": None}, {"agent": None, "run_id": "bad\x00"}):
        assert await pg_memory.usage_rows("o", ["n"], ["k"], **unstorable, **every) == []
    assert len(calls) == 2
    with pytest.raises(TypeError, match="agent"):
        await pg_memory.usage_rows("o", ["n"], ["k"], **every)  # type: ignore[call-arg]


def _memory(memory_id: str, *, agent: str, session: str, run: str) -> str:
    return (
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key, "
        "memory_id, value, version, run_id) VALUES "
        f"('o', 'n', '{agent}', 'u1', '{session}', 'k', '{memory_id}', 'v', 1, '{run}')"
    )


_IDS = [f"00000000-0000-0000-0000-00000000000{n}" for n in "abc"]


@_local
async def test_the_usage_rows_count_the_copies_of_the_reads_agent_and_run() -> None:
    """On the table: one key held by an agent in two sessions, each written under its own
    run, and by another agent. The rows counted are those of the read's agent and run,
    and every copy with no bound."""
    ch = LocalCH(
        ddl("memory"),
        _memory(_IDS[0], agent="a", session="s1", run="r1"),
        _memory(_IDS[1], agent="a", session="s2", run="r2"),
        _memory(_IDS[2], agent="b", session="s1", run="r1"),
    )

    async def counted(agent: str | None, run_id: str | None) -> list[str]:
        every: dict[str, Any] = {"user_id": None, "session_id": None, "session_ids": []}
        rows = await payload._usage_rows(ch, "o", ["n"], ["k"], agent=agent, run_id=run_id, **every)  # type: ignore[arg-type]
        return sorted(mid for r in rows for mid in r["mids"])

    assert await counted("a", "r1") == _IDS[:1]
    assert await counted("a", None) == _IDS[:2]
    assert await counted(None, "r1") == [_IDS[0], _IDS[2]]
    assert await counted(None, None) == _IDS


# ------------------------------------------------ memory.get of a chunk: passage


async def test_a_chunk_passage_is_classed_inside_the_reads_user_bound(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the passage of a `chunk:` key read under a user bound takes its class
    from a row another user holds under the parent key. A read that names no user reads
    the key's rows under any identity."""
    chunk = {
        "chunk_index": 0,
        "content": "the refund window is 30 days",
        "parent_memory_key": "refunds",
        "embedding_dim": 2,
        "source_url": "",
        "namespace": "n",
        "label_set_id": 0,
        "reach_removed": [],
    }

    async def parents(user_id: str | None) -> tuple[str, dict[str, Any]]:
        ch = _Statements()

        async def query_all(sql: str, params: dict[str, Any] | None = None, **_: Any) -> list:
            ch.calls.append((sql, dict(params or {})))
            return [chunk] if "FROM loom.memory_chunks FINAL" in sql else []

        monkeypatch.setattr(ch, "query_all", query_all)
        monkeypatch.setattr(handlers, "get_client", lambda: ch)
        monkeypatch.setattr(lookups.probation, "held_out", lambda: False)
        read = MemoryGetInput(org="o", namespace="n", agent="a", memory_key="chunk:s1:0")
        if user_id is not None:
            read = read.model_copy(update={"user_id": user_id})
        assert (await handlers._get_chunk_with_neighbors(read)).found is True
        _, (sql, params) = ch.calls
        assert "FROM loom.memory_embeddings FINAL" in sql
        return sql, params

    sql, params = await parents("u1")
    assert sql.count(" AND user_id = {user_id:String}") == 1 and params["user_id"] == "u1"
    plain, plain_params = await parents(None)
    assert "user_id" not in plain and "user_id" not in plain_params
    # the passage is one user's, under any agent, session and run of the namespace
    for column in ("agent", "session_id", "run_id"):
        assert f"{column} = {{" not in sql and f"{column} IN {{" not in sql


# ------------------------------------------------ a bound is read off the input itself

_HELD = {
    "org": "o",
    "namespace": "n",
    "scope": "private",
    "agent": "a",
    "user_id": "u1",
    "session_id": None,
    "session_ids": [],
    "run_id": None,
}


@pytest.mark.parametrize(
    "field", ["scope", "agent", "user_id", "session_id", "session_ids", "run_id"]
)
async def test_an_input_that_lacks_a_bound_is_refused_where_the_bound_is_read(field: str) -> None:
    """Fails when a reader fills in a bound its input does not hold: a missing agent, user,
    session or run would read every one of them."""
    bare = SimpleNamespace(**{k: v for k, v in _HELD.items() if k != field})
    with pytest.raises(AttributeError, match=field):
        completion._identity_kwargs(bare)
    with pytest.raises(AttributeError, match=field):
        await memory_identity_where(bare)
    if field != "scope":
        tiered = SimpleNamespace(**vars(bare), recent_first=2, top_k=5)
        with pytest.raises(AttributeError, match=field):
            await tiers._prepend_tier([], tiered, "recent_first", {}, work={})
    with pytest.raises(AttributeError, match=field):
        payload._usage_scope(bare)
    if field in ("agent", "user_id", "session_id", "session_ids"):
        with pytest.raises(AttributeError, match=field):
            arm_sql.key_match_precheck_where(bare, {})


def _hit(**named: Any) -> SimpleNamespace:
    return SimpleNamespace(
        memory_key="k", source="fact", namespace="n", content_excerpt="x", **named
    )


@pytest.mark.parametrize(
    ("bound", "read_under"),
    [
        ({"session_id": "s1", "session_ids": []}, ["s1"]),
        ({"session_id": None, "session_ids": []}, ["-"]),
        ({"session_id": "s1", "session_ids": ["s1", "s2"]}, ["s1"]),
        # under a set alone no one session is the read's: the hit is not read
        ({"session_id": None, "session_ids": ["s1", "s2"]}, []),
    ],
    ids=["session", "no_session", "session_in_a_set", "set_alone"],
)
async def test_a_hit_that_names_no_session_is_read_under_the_reads_own(
    monkeypatch: pytest.MonkeyPatch, bound: dict[str, Any], read_under: list[str]
) -> None:
    """Fails when the body of a hit that names no row and no session is read under the
    rows written for no session (`-`) by a read bounded to a session set alone, which
    serves no such row. A hit that names its session is read under it."""
    sessions: list[str] = []

    async def get_many(identity: Any, keys: list[str], **_: Any) -> list[Any]:
        sessions.append(identity.session_id)
        return []

    monkeypatch.setattr(memory_repo, "get_many_by_keys", get_many)
    read = _search(user_id="u1", bodies="unit", **bound)
    await payload._read_bodies([_hit()], read)
    assert sessions == read_under
    sessions.clear()
    await payload._read_bodies([_hit(session_id="s2")], read)
    assert sessions == ["s2"]
    with pytest.raises(AttributeError, match="session_ids"):
        await payload._read_bodies(
            [_hit()], SimpleNamespace(org="o", namespace="n", session_id=None)
        )


# ------------------------------------------------ a name is a name


@pytest.mark.parametrize(
    ("session_id", "session_ids", "recalled"),
    [
        (None, [], {}),
        ("s1", [], {"session_id": "s1"}),
        ("s1", ["s1", "s2"], {"session_id": "s1"}),
        ("*", [], {"session_id": "*"}),
        ("", [], None),
        ("-", [], None),
        ("s3", ["s1", "s2"], None),
        (None, ["s1", "s2"], None),
    ],
)
def test_a_recall_reads_the_session_the_legs_read(
    session_id: str | None, session_ids: list[str], recalled: dict[str, str] | None
) -> None:
    """The empty string and `-` are names to the legs, of sessions memory.recall cannot
    read alone: fails when a read bounded to one of them recalls the turns of every
    session. None names every session, and any other value the session of that name."""
    assert awe._recalled_session(session_id, session_ids) == recalled


@pytest.mark.parametrize("session_id", ["", "-"])
async def test_a_read_bounded_to_an_unnamed_session_recalls_no_turn(
    monkeypatch: pytest.MonkeyPatch, session_id: str
) -> None:
    async def recall(*args: Any, **kwargs: Any) -> list[Any]:
        raise AssertionError("a recall was made")

    monkeypatch.setattr(awe, "_recall_turns", recall)
    turns = await awe.window_turns(
        org="o",
        namespace="n",
        agent="a",
        user_id="u1",
        session_id=session_id,
        session_ids=[],
        question="what did I bake",
        bounds=("2026-01-01", "2026-01-31"),
        held_out=False,
    )
    assert turns == []


@pytest.mark.parametrize("tier", ["recent_first", "anchor_first"])
@pytest.mark.parametrize("named", [{"session_id": "*"}, {"user_id": "*"}], ids=["session", "user"])
async def test_a_read_that_names_the_wildcard_takes_no_tier_row(
    monkeypatch: pytest.MonkeyPatch, tier: str, named: dict[str, str]
) -> None:
    """To the legs `*` is the name of a user or session that wrote no row; the repository
    the tier reads through takes it as every one. Fails when the tier serves a search
    that names it the rows of every session or user, which its legs cannot serve."""
    listed: list[Any] = []

    async def list_rows(identity: Any, **_: Any) -> list[Any]:
        listed.append(identity)
        return []

    monkeypatch.setattr(memory_repo, "list_by_namespace", list_rows)
    hits = [SimpleNamespace(memory_key="sim")]
    read = _search(**{tier: 2, **named})
    assert await tiers._prepend_tier(hits, read, tier, {}, work={}) == (hits, 0)
    assert listed == []
    # a read that names a session reads the tier, under that session
    await tiers._prepend_tier(hits, _search(**{tier: 2, "session_id": "s1"}), tier, {}, work={})
    assert [identity.session_id for identity in listed] == ["s1"]


# ------------------------------------------------ no bound is left to a default

_BOUNDED_READS = (
    lookups.find_by_identifier,
    lookups.with_parent_classes,
    lookups.find_chunks_by_identifier,
    lookups.find_chunks_by_session_date,
    lookups.find_by_key_facet,
    lookups.find_by_key_prefix,
    lookups.find_by_content_terms,
    derived.fetch_derived_aggregate,
)


@pytest.mark.parametrize("read", _BOUNDED_READS, ids=lambda read: read.__name__)
def test_a_read_beside_the_legs_requires_each_bound(read: Callable[..., Any]) -> None:
    """Fails when a caller can leave out the agent, the user, the session, the set of
    sessions or the run and so read every one without naming it."""
    required = {
        name
        for name, p in inspect.signature(read).parameters.items()
        if p.kind is p.KEYWORD_ONLY and p.default is p.empty
    }
    assert {"agent", "user_id", "session_id", "session_ids", "run_id"} <= required
