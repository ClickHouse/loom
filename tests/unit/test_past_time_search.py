"""The search at another time without a store: the fusion of its two legs, the search
when the embedder fails or the history is behind, and the statements it builds."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.memory.api.models_search import MemorySearchInput
from server.memory.app.search import past_time
from server.memory.store import past_time_search as store
from server.memory.store.past_time import ScopeQuery
from server.memory.store.past_time_search import Candidate, SearchSet
from server.observability import degradations
from tests.unit.test_past_time_read import INSTANTS, KEY, _stub

A, B, C = (("a", "-", "-", key) for key in ("alpha", "beta", "gamma"))


def test_fuse_orders_by_reciprocal_rank() -> None:
    """A key both legs return outranks a key one leg returns; a missing leg adds 0; a
    key only the words leg returned has no distance; ties break by key."""
    by_vector = [Candidate(A, "sha-a", 0.1), Candidate(B, "sha-b", 0.4)]
    by_words = [Candidate(B, "sha-b", 9.0), Candidate(C, "sha-c", 3.0)]
    fused = past_time.fuse(by_vector, by_words, 1.0)
    assert [f.key for f in fused] == [B, A, C]
    assert fused[0].score == pytest.approx(1 / 62 + 1 / 61)
    assert fused[1].score == pytest.approx(1 / 61) and fused[2].score == pytest.approx(1 / 62)
    assert [f.distance for f in fused] == [0.4, 0.1, None]
    assert [f.sha for f in fused] == ["sha-b", "sha-a", "sha-c"]
    # The words leg weighs what today's `rrf` mode weighs it.
    assert past_time.fuse([], by_words, 0.5)[0].score == pytest.approx(0.5 / 61)
    assert past_time.fuse([], [], 1.0) == []


class _Embedder:
    model_name = "m"

    def __init__(self, fails: bool) -> None:
        self.fails, self.calls = fails, 0

    async def embed(self, text: str) -> list[float]:
        self.calls += 1
        if self.fails:
            raise RuntimeError("provider down")
        return [0.5, 0.5]


def _input(**fields: Any) -> MemorySearchInput:
    return MemorySearchInput(org="o", namespace="n", query="when does it ship", **fields)


def _one_key_held(monkeypatch: pytest.MonkeyPatch, embedder: _Embedder) -> list[str]:
    """A namespace whose history holds one key, which each leg returns; the measure of
    each leg the search sends is appended to the list returned."""
    _stub(monkeypatch, "none", served=True)
    sent: list[str] = []

    async def _candidates(sql: str, params: dict[str, Any], measure: str) -> list[Candidate]:
        sent.append(measure)
        return [Candidate(KEY, "abc", 0.2 if measure == "value_distance" else 2.0)]

    async def _no_codes() -> str:
        return ""

    monkeypatch.setattr(store, "candidates", _candidates)
    monkeypatch.setattr(store, "codes_settings", _no_codes)
    monkeypatch.setattr(past_time, "get_embedder", lambda: embedder)
    monkeypatch.setattr(past_time, "_schedule_exposure", lambda *_a: None)
    return sent


async def test_embedder_down_words_leg_answers(monkeypatch: pytest.MonkeyPatch) -> None:
    """With the embedder failing the search does not fail: the vector leg is not sent,
    the words leg answers, `degraded` names the provider, and the coverage lists `cut`,
    so `complete` is false. With the embedder up the same search is complete."""
    asked = MemorySearchInput(org="o", namespace="ns", agent="a", query="when does it ship")
    sent = _one_key_held(monkeypatch, _Embedder(fails=True))
    with degradations.unit():
        out = await past_time.search_at(asked, INSTANTS)
    assert sent == ["score"]
    assert [(h.memory_key, h.matched_on, h.content_excerpt) for h in out.results] == [
        ("k", "words", "v (#k)")
    ]
    assert [d for d in out.degraded if d.startswith("embedder: words_leg_only")]
    assert out.coverage is not None and out.coverage.complete is False
    assert [(g.kind, g.reason) for g in out.coverage.gaps] == [("memory", "cut")]

    sent = _one_key_held(monkeypatch, _Embedder(fails=False))
    with degradations.unit():
        out = await past_time.search_at(asked, INSTANTS)
    assert sent == ["value_distance", "score"]
    assert [h.matched_on for h in out.results] == ["vector"] and out.degraded == []
    assert out.coverage is not None and out.coverage.complete is True


async def test_the_two_legs_are_in_flight_together(monkeypatch: pytest.MonkeyPatch) -> None:
    """Each leg waits, inside its statement, until the other has started. Fails by the
    timeout when the legs run one after the other: the first then waits for a leg the
    search has not sent."""
    _one_key_held(monkeypatch, _Embedder(fails=False))
    started = {"value_distance": asyncio.Event(), "score": asyncio.Event()}
    in_flight: list[str] = []
    most = 0

    async def _candidates(sql: str, params: dict[str, Any], measure: str) -> list[Candidate]:
        nonlocal most
        in_flight.append(measure)
        most = max(most, len(in_flight))
        started[measure].set()
        await started["score" if measure == "value_distance" else "value_distance"].wait()
        in_flight.remove(measure)
        return [Candidate(KEY, "abc", 0.2 if measure == "value_distance" else 2.0)]

    monkeypatch.setattr(store, "candidates", _candidates)
    asked = MemorySearchInput(org="o", namespace="ns", agent="a", query="when does it ship")
    with degradations.unit():
        async with asyncio.timeout(1):
            out = await past_time.search_at(asked, INSTANTS)
    assert most == 2 and in_flight == []
    assert [h.memory_key for h in out.results] == ["k"]


async def test_search_projection_behind_503(monkeypatch: pytest.MonkeyPatch) -> None:
    """Under the Postgres authority a search at another time waits until ClickHouse's
    history holds the namespace's committed revisions; past the wait it answers 503
    PROJECTION_BEHIND. Fails when the query is embedded or a leg is sent before the
    wait is met: the history then lacks the write of a moment ago."""
    from server.memory.app.pg_admission import ProjectionBehindError
    from server.memory.app.search import pg_validation
    from server.memory.store import pg_memory

    embedder = _Embedder(fails=False)
    sent = _one_key_held(monkeypatch, embedder)
    asked = MemorySearchInput(org="o", namespace="ns", agent="a", query="when does it ship")
    waited: list[tuple[str, list[str], int]] = []

    async def _behind(org: str, namespaces: list[str], *, owed: int) -> bool:
        waited.append((org, namespaces, owed))
        raise ProjectionBehindError("the namespace's rows are not in ClickHouse yet")

    monkeypatch.setattr(pg_validation, "admit", _behind)
    with pytest.raises(ProjectionBehindError) as refused:
        await past_time.search_at(asked, INSTANTS)
    assert (refused.value.status_code, refused.value.code) == (503, "PROJECTION_BEHIND")
    assert waited == [("o", ["ns"], pg_memory.MEMORY_ROW)]
    assert embedder.calls == 0 and sent == []


async def test_the_query_vector_is_none_when_the_embedder_fails_or_words_are_asked() -> None:
    """A failed embed leaves no query vector and notes the provider; `lexical` asks for
    the words leg alone, with no embed and nothing to note."""
    with degradations.unit():
        down = _Embedder(fails=True)
        assert await past_time._query_vector(_input(), down) is None
        assert down.calls >= 1
        noted = degradations.current()
        assert len(noted) == 1 and noted[0].startswith("embedder: words_leg_only")
    with degradations.unit():
        up = _Embedder(fails=False)
        assert await past_time._query_vector(_input(), up) == [0.5, 0.5]
        assert degradations.current() == []
        # `lexical` asks for the words leg alone: no embed and nothing to note.
        assert await past_time._query_vector(_input(search_mode="lexical"), up) is None
        assert up.calls == 1 and degradations.current() == []


def _as_of(**fields: Any) -> store.AsOfSet:
    search = SearchSet(
        query=ScopeQuery(org="o", namespace="n", agent="*", user_id="*", session_id="*"),
        served=fields.pop("served", ("active", "conflicted")),
        memory_type=None,
        excluded_types=("episodic",),
        tags=(),
        run_id=None,
        session_ids=(),
        exclude_keys=(),
        **fields,
    )
    return store.as_of_set(
        search, 1_900_000_000_000_000_000, scope=WHOLE_NAMESPACE, since_s=0, margin_s=0
    )


def test_the_as_of_set_reads_the_history_alone_and_leaves_out_what_meaning_may_not_return() -> None:
    as_of = _as_of()
    sql = as_of.sql
    assert "FROM loom.memory_versions\n" in sql
    for table in ("loom.memory ", "loom.memory_embeddings", "loom.shared"):
        assert table not in sql, table
    # Deleted since, redacted or anonymized, `high` in any version, written by a
    # consolidation: none is in the set.
    for test in (
        "newest_delete < head_version",
        "anonymized_through < head_version",
        "NOT ever_high",
        "NOT ever_consolidated",
    ):
        assert test in sql, test
    assert as_of.params["k"] == 1_900_000_000_000_000_000
    # Each parameter the statement names is bound.
    import re

    named = set(re.findall(r"\{(\w+):", sql))
    assert named <= set(as_of.params), named - set(as_of.params)


@pytest.mark.parametrize("served", [("active", "conflicted"), None])
def test_the_as_of_set_reads_a_head_as_two_values_ordered_by_one_number(
    served: tuple[str, ...] | None,
) -> None:
    """Each key's head is read as its content hash and whether it passes the head test,
    in the order of one number. Fails when the statement reads a head column by column
    or orders the rows of a key by a pair again: either form costs every search a
    multiple of the statement's time."""
    sql = _as_of(served=served).sql
    assert sql.count("argMaxIf(") == 2, sql
    assert "AS head_sha" in sql and "AS head_passes" in sql
    assert "(head_differs OR head_passes)" in sql
    assert "(version, cityHash64(" not in sql and "(version, bitNot(" not in sql


def test_the_vector_leg_orders_todays_vectors_of_the_set_by_distance() -> None:
    as_of = _as_of()
    sql, params = store.vector_leg(as_of, "o", "n", "m", [0.1, 0.2], 60)
    assert "FROM loom.memory_embeddings AS e FINAL" in sql
    assert "ORDER BY value_distance ASC" in sql and "LIMIT {leg_limit:UInt32}" in sql
    assert as_of.by_hash() in sql and params["leg_limit"] == 60
    where = sql.split("WHERE", 1)[1]
    for live in ("e.tombstoned_at", "e.expires_at", "e.status", "e.valid_to"):
        assert live not in where.split(as_of.by_hash())[0], live


def test_the_words_leg_reads_the_text_of_the_versions_of_the_set() -> None:
    as_of = _as_of()
    sql, params = store.words_leg(as_of, "length(content_excerpt)", 60)
    assert "value_preview AS content_excerpt" in sql and "loom.memory_versions" in sql
    assert "loom.memory_embeddings" not in sql and "loom.memory " not in sql
    assert "score > 0" in sql and "ORDER BY score DESC" in sql
    assert params["k"] == as_of.params["k"] and params["leg_limit"] == 60


def test_the_words_leg_filters_its_score_one_level_above_the_alias() -> None:
    """The filter `score > 0` reads the column of the block below it. Fails when the
    alias and the filter share a level, the shape in which ClickHouse resolves a filter
    against the alias before a column of the same name."""
    from tests.unit.test_sql_alias_shadow import _split_subqueries, shadowed_aliases

    sql, _ = store.words_leg(_as_of(), "length(e.content_excerpt)", 60)
    assert shadowed_aliases(sql) == []
    outer, scored, *_ = _split_subqueries(sql)
    assert "AS score" not in outer and "WHERE score > 0" in outer
    assert "LIMIT 1 BY" in outer and "LIMIT {leg_limit:UInt32}" in outer
    assert "(length(e.content_excerpt)) AS score" in scored and "WHERE" not in scored
