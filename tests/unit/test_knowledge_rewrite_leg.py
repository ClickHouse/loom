"""The rewrite leg of a document search (`rewrite: "on"`): when it runs, the vector of
the query and the model's hypothetical answer, its statement and its pool; when it
cannot, the request served off with the reason in `applied`, and no model call where none
may be made; and a request resolves it once."""

from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace
from typing import Any

import pytest

from server.core.ch import current_query_tag
from server.knowledge.api.models_knowledge import KnowledgeSearchInput
from server.knowledge.app import bm25 as knowledge_bm25
from server.knowledge.app import lexical_leg, rewrite_leg, search, search_legs
from server.knowledge.app.search import ChunkHit, HybridSearchQuery
from server.llm.embedding_route import Reads
from server.observability import degradations
from server.settings import settings
from tests.unit.fusion_fake import DEFAULT_FUSION

# A search's reads: one standard namespace, which no route of these tests serves.
READS = Reads.of("acme", ("default",))


def _input(**fields: Any) -> KnowledgeSearchInput:
    return KnowledgeSearchInput.model_validate(
        {"org": "acme", "namespace": "team", "query": "how do deploys roll back", **fields}
    )


class _Model:
    """A model whose answer is `answer`, or which raises `error`; counts its calls."""

    def __init__(self, answer: str = "", error: Exception | None = None) -> None:
        self.answer, self.error, self.calls = answer, error, 0

    async def complete(self, **_kwargs: Any) -> SimpleNamespace:
        self.calls += 1
        if self.error is not None:
            raise self.error
        return SimpleNamespace(text=self.answer)


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> tuple[_Model, list[str]]:
    model, embedded = _Model("A deploy rolls back by redeploying the previous image."), []

    async def embed(_embedder: object, text: str, *, reads: object) -> list[float]:
        assert reads == READS  # the answer embeds as the search's own query does
        embedded.append(text)
        return [0.5, 0.5]

    monkeypatch.setattr(settings, "search_rewrite_enabled", True)
    monkeypatch.setattr("server.llm.client.get_llm_client", lambda: model)
    monkeypatch.setattr(rewrite_leg, "get_embedder", object)
    monkeypatch.setattr(rewrite_leg, "bounded_embed", embed)
    return model, embedded


async def test_a_rewrite_ranks_by_the_query_and_its_hypothetical_answer(
    world: tuple[_Model, list[str]],
) -> None:
    """Fails when the leg's vector is not the query embedded with the model's answer, or
    a search that ran it names it served otherwise."""
    model, embedded = world
    assert await rewrite_leg.resolve(_input(rewrite="on"), reads=READS) == ([0.5, 0.5], None)
    assert embedded == [f"how do deploys roll back\n{model.answer}"]
    assert await rewrite_leg.resolve(_input(), reads=READS) == ((), None)
    assert model.calls == 1


@pytest.mark.parametrize(
    ("fields", "setting", "reason"),
    [
        ({"order": "recent"}, None, "order_recent"),
        ({"search_mode": "lexical"}, None, "search_mode"),
    ],
)
async def test_a_search_with_no_vector_ranking_is_served_without_a_rewrite(
    world: tuple[_Model, list[str]], fields: dict[str, str], setting: str | None, reason: str
) -> None:
    """Fails when a search ordered by date, or lexical only, calls the model for a leg
    nothing would rank by, or does not say why it served none."""
    model, _ = world
    vector, off = await rewrite_leg.resolve(_input(rewrite="on", **fields), reads=READS)
    assert vector == () and off is not None
    assert (off.field, off.requested, off.served, off.setting, off.reason) == (
        "rewrite",
        "on",
        "off",
        setting,
        reason,
    )
    assert model.calls == 0


async def test_the_setting_off_serves_no_rewrite_and_names_itself(
    world: tuple[_Model, list[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a deployment that turned the leg off still calls the model, or the
    answer does not name the setting that served it off."""
    model, _ = world
    monkeypatch.setattr(settings, "search_rewrite_enabled", False)
    vector, off = await rewrite_leg.resolve(_input(rewrite="on"), reads=READS)
    assert vector == () and off is not None
    assert (off.served, off.setting, off.reason) == ("off", "search_rewrite_enabled", None)
    assert model.calls == 0


async def test_a_read_that_may_call_no_model_serves_no_rewrite(
    world: tuple[_Model, list[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a read under `reads_llm_free` calls the model for its rewrite."""
    model, _ = world
    monkeypatch.setattr(rewrite_leg, "reads_llm_free", lambda: True)
    vector, off = await rewrite_leg.resolve(_input(rewrite="on"), reads=READS)
    assert vector == () and off is not None and off.setting == "reads_llm_free"
    assert model.calls == 0


async def test_a_deployment_with_no_model_serves_no_rewrite_and_notes_nothing(
    world: tuple[_Model, list[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a search under `LOOM_LLM_PROVIDER=none` asks for the model's answer,
    notes the refused call as a dropped rewrite, or does not name the setting."""
    model, embedded = world
    monkeypatch.setattr(settings, "llm_provider", "none")
    with degradations.scoped():
        vector, off = await rewrite_leg.resolve(_input(rewrite="on"), reads=READS)
        noted = degradations.current()
    assert vector == () and off is not None
    assert (off.served, off.setting, off.reason) == ("off", "llm_provider", None)
    assert (model.calls, embedded, noted) == (0, [], [])


@pytest.mark.parametrize("error", [TimeoutError(), RuntimeError("provider down")])
async def test_a_model_that_fails_or_outlasts_its_bound_serves_the_search_without_it(
    world: tuple[_Model, list[str]], error: Exception, caplog: pytest.LogCaptureFixture
) -> None:
    """Fails when a failed or slow model call fails the search, leaves no degradation
    note, logs the failure as another search's, or the answer reads as rewritten."""
    model, embedded = world
    model.error = error
    with degradations.scoped(), caplog.at_level(logging.WARNING):
        vector, off = await rewrite_leg.resolve(_input(rewrite="on"), reads=READS)
        noted = degradations.current()
    assert vector == () and off is not None and off.reason == "no_answer"
    assert any("knowledge: rewrite_dropped" in note for note in noted)
    assert "knowledge: hypothetical answer failed" in caplog.text
    assert embedded == []


async def test_an_answer_that_cannot_be_embedded_serves_the_search_without_it(
    world: tuple[_Model, list[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an embedder failure on the rewrite fails the search, or leaves no
    degradation note."""

    async def broken(_embedder: object, _text: str, **_k: object) -> list[float]:
        raise RuntimeError("embedder down")

    monkeypatch.setattr(rewrite_leg, "bounded_embed", broken)
    with degradations.scoped():
        vector, off = await rewrite_leg.resolve(_input(rewrite="on"), reads=READS)
        noted = degradations.current()
    assert vector == () and off is not None and off.reason == "embed_failed"
    assert any("knowledge: rewrite_dropped" in note for note in noted)


def test_applied_names_a_leg_served_off_and_one_whose_statement_failed() -> None:
    """Fails when a leg that ran reads as served otherwise, or one whose statement failed
    after the request resolved it reads as served."""
    ran = rewrite_leg.Rewrite([0.5], None)
    assert rewrite_leg.applied(ran, dropped=False) == []
    (entry,) = rewrite_leg.applied(ran, dropped=True)
    assert (entry.field, entry.served, entry.reason) == ("rewrite", "off", "read_failed")
    off = rewrite_leg.clamp(_input(rewrite="on"))
    assert off is not None
    assert rewrite_leg.applied(rewrite_leg.Rewrite([], off), dropped=True) == [off]
    assert rewrite_leg.applied(rewrite_leg.NOT_ASKED, dropped=True) == []


class _Chunks:
    """A ClickHouse whose vector scan answers `rows`, from the copy's ranking and the read
    of the ranked rows at their keys; records each statement and the query tag it ran
    under."""

    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows, self.asked, self.tags = rows, [], []

    async def query_all(self, sql: str, params: Any = None, settings: Any = None) -> Any:
        self.asked.append((sql, params or {}))
        self.tags.append(current_query_tag())
        return self.rows if "ORDER BY distance ASC" in sql or "{keys:" in sql else []


def _row(uri: str, distance: float, query_distance: float) -> dict[str, Any]:
    return {
        "namespace": "team",
        "source_uri": uri,
        "chunk_idx": 0,
        "doc_version": 1,
        "content": f"text of {uri}",
        "context": "",
        "tags": [],
        "chunk_metadata": "{}",
        "distance": distance,
        "query_distance": query_distance,
    }


def _query(**fields: Any) -> HybridSearchQuery:
    return HybridSearchQuery("acme", ("team",), "fake", [1.0, 0.0], 5, **fields)


async def test_the_leg_ranks_by_the_rewrite_and_measures_from_the_query() -> None:
    """Fails when the rewrite leg's statement ranks by the query's vector, measures no
    distance from the query, runs without a rewrite vector, or runs under no tag of its
    own, so the query log cannot tell its cost from the vector leg's."""
    ch = _Chunks([_row("a.md", 0.1, 0.4)])
    assert await search.rewrite_search(_query(), ch=ch) == []
    assert ch.asked == []
    leg = asyncio.create_task(search.rewrite_search(_query(rewrite_vec=[0.0, 1.0]), ch=ch))
    (hit,) = await leg
    assert set(ch.tags) == {"knowledge.search.rewrite"}
    (sql, params) = next(call for call in ch.asked if "ORDER BY distance ASC" in call[0])
    assert (params["q"], params["from_q"]) == ([0.0, 1.0], [1.0, 0.0])
    assert "AS query_distance" in sql
    assert (hit.distance, hit.query_distance) == (0.1, 0.4)
    vector = _Chunks([])
    await search.hybrid_search(_query(), ch=vector)
    plain_sql, plain = next(call for call in vector.asked if "ORDER BY distance ASC" in call[0])
    assert "from_q" not in plain and "query_distance" not in plain_sql


async def test_a_failed_statement_drops_the_leg_and_keeps_the_search(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the rewrite leg's failed statement fails the search, or leaves no trace
    in `degraded` and the leg's report, which serves `rewrite` off."""

    async def broken(*_a: Any, **_k: Any) -> list[ChunkHit]:
        raise TimeoutError()

    monkeypatch.setattr(search, "hybrid_search", broken)
    degradations.begin()
    with lexical_leg.reporting() as report:
        assert await search.rewrite_search(_query(rewrite_vec=[0.0, 1.0])) == []
    assert report.rewrite_dropped
    assert degradations.current() == ["knowledge: rewrite_dropped (TimeoutError)"]


async def test_a_search_with_a_rewrite_fuses_its_pool(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when a search with a rewrite vector leaves the rewrite pool out of its legs,
    ranks it by the query's vector, gives its hits no `meaning` match, or serves a hit it
    alone found with the rewrite's distance."""
    ranked_by: dict[str, list[float]] = {}

    async def vector(q: HybridSearchQuery, **_k: Any) -> list[ChunkHit]:
        leg = "rewrite" if q.measured_from else "semantic"
        ranked_by[leg] = q.query_vec
        if leg == "semantic":
            return [ChunkHit("team", "a.md", 0, "a", [], 0.3)]
        return [
            ChunkHit("team", "b.md", 0, "b", [], 0.1, query_distance=0.5),
            ChunkHit("team", "a.md", 0, "a", [], 0.2, query_distance=0.3),
        ]

    async def none(*_a: Any, **_k: Any) -> list[ChunkHit]:
        return []

    async def stats(_ch: Any, **asked: Any) -> tuple[float, list[float]]:
        return 100.0, [1.0] * len(asked["tokens"])

    monkeypatch.setattr(search, "hybrid_search", vector)
    for attr in ("lexical_search", "keys_search", "literal_scan"):
        monkeypatch.setattr(search, attr, none)
    monkeypatch.setattr(knowledge_bm25, "lexical_stats", stats)
    monkeypatch.setattr(search_legs.ch, "get_client", lambda: None)
    for mode, tokens in (("semantic", []), ("hybrid", ["deploys"])):
        q = _query(tokens=tokens, rewrite_vec=[0.0, 1.0])
        legs = await search_legs.collect(q, mode, fusion=DEFAULT_FUSION)
        fused = await legs.ranked()
        assert "rewrite" in legs.pools, mode
        assert ranked_by == {"semantic": [1.0, 0.0], "rewrite": [0.0, 1.0]}
        by = {h.source_uri: h for h in fused}
        assert by["a.md"].matched == ("meaning",) and by["a.md"].distance == 0.3
        assert by["a.md"].score == 1 / 61 + 1 / 62
        assert by["b.md"].matched == ("meaning",) and by["b.md"].distance == 0.5
    plain = await search_legs.collect(_query(), "semantic", fusion=DEFAULT_FUSION)
    assert set(plain.pools) == {"semantic"}
