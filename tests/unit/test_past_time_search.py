"""The search at another time without a store: the fusion of its two legs, the query
vector when the embedder fails, and the statements it builds."""

from __future__ import annotations

from typing import Any

import pytest

from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.memory.api.models_search import MemorySearchInput
from server.memory.app.search import past_time
from server.memory.store import past_time_search as store
from server.memory.store.past_time import ScopeQuery
from server.memory.store.past_time_search import Candidate, SearchSet
from server.observability import degradations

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


async def test_embedder_down_words_leg_answers() -> None:
    """With the embedder failing the search does not fail: it has no query vector, so
    the words leg answers alone, and `degraded` names the provider."""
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
