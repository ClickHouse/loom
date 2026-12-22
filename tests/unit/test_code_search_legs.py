"""server/code/app/search/ (lexical.py, vector.py, gather.py) — the lexical and
vector legs of code.search run side by side and fuse to the result the serial order
produced, and a failed vector leg returns no query vector but the served model's."""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any
from unittest.mock import patch

import pytest

from server.code.app import search as cs
from server.code.app.index import corpus_stats
from server.code.app.search import vector
from server.core.errors import ModelEndpointInsecure
from server.embedding.prefix import PrefixEmbedder
from server.observability import degradations
from server.settings import settings

_UNIT = dict(
    scope="f",
    kind="function",
    start_line=1,
    end_line=5,
    content="x",
    symbol_ids=[],
    context_description="",
)


def _lex(cid: str, score: float) -> dict[str, Any]:
    return {"chunk_id": cid, "lex_score": score, "path": f"src/{cid}.cpp", **_UNIT}


def _vec(cid: str, distance: float) -> dict[str, Any]:
    return {"chunk_id": cid, "distance": distance, "path": f"src/{cid}.cpp", **_UNIT}


# Each fake read or embed sleeps this long. The vector read starts one sleep (the embed)
# before the lexical read ends; the sleep is that margin, so it stays long under coverage.
_SLEEP = 0.2


class _Repo:
    def __init__(self, *, delay: float = 0.0, vector_fails: bool = False) -> None:
        self.delay = delay
        self.vector_fails = vector_fails
        self.span: list[tuple[str, str, float]] = []

    async def code_corpus_stats(self, org: str, ns: str, tokens: list[str]) -> Any:
        self.span.append(("stats", "start", time.perf_counter()))
        await asyncio.sleep(self.delay)
        self.span.append(("stats", "end", time.perf_counter()))
        return {t: 3 for t in tokens}, 100, 56.0

    async def lexical_search_chunks(self, *a: Any, **k: Any) -> list[dict[str, Any]]:
        self.span.append(("lexical", "start", time.perf_counter()))
        await asyncio.sleep(self.delay)
        self.span.append(("lexical", "end", time.perf_counter()))
        return [_lex("a", 40.0), _lex("b", 10.0)]

    async def vector_search_chunks(self, *a: Any, **k: Any) -> list[dict[str, Any]]:
        self.span.append(("vector", "start", time.perf_counter()))
        await asyncio.sleep(self.delay)
        self.span.append(("vector", "end", time.perf_counter()))
        if self.vector_fails:
            raise RuntimeError("vector index unavailable")
        return [_vec("c", 0.1), _vec("a", 0.2)]

    async def symbols_fuzzy(self, *a: Any, **k: Any) -> list[Any]:
        return []

    async def unit_signals(self, *a: Any, **k: Any) -> dict[str, Any]:
        return {}


class _Embedder:
    model_name = "fake-embed"

    def __init__(self, delay: float = 0.0) -> None:
        self.delay = delay
        self.calls = 0

    async def embed(self, text: str) -> list[float]:
        self.calls += 1
        await asyncio.sleep(self.delay)
        return [0.1, 0.2, 0.3]


def _search(repo: _Repo, embedder: _Embedder | None) -> Any:
    with patch.object(settings, "code_fusion_signals", False):
        return asyncio.run(
            cs.search(
                repo,
                "o",
                "n",
                query="where do we retry uploads",
                top_k=3,
                embedder=embedder,
            )
        )


def _warm_up() -> None:
    """Pay the first search's one-off cost before a recorded one. The first search in a
    process imports the tracing modules on the event loop, which can hold the vector
    chain back a whole sleep; emptying the corpus-stats cache this search filled keeps
    the recorded lexical chain at stats then lexical."""
    _search(_Repo(), _Embedder())
    corpus_stats.reset_for_tests()


def test_lexical_and_vector_legs_run_side_by_side() -> None:
    _warm_up()
    repo, emb = _Repo(delay=_SLEEP), _Embedder(delay=_SLEEP)
    res = _search(repo, emb)
    starts = {n: t for n, ev, t in repo.span if ev == "start"}
    ends = {n: t for n, ev, t in repo.span if ev == "end"}
    # The lexical chain is stats → lexical; the vector leg embeds then reads.
    # The embed overlaps the stats read, the vector read overlaps the lexical
    # read: each read starts before the other ends.
    assert starts["vector"] < ends["lexical"] and starts["lexical"] < ends["vector"]
    assert starts["lexical"] >= ends["stats"]
    assert emb.calls == 1
    # Fused as before: both legs present, the shared chunk ranks first.
    ids = [u.unit_id for u in res.units]
    assert ids[0] == "a" and set(ids) == {"a", "b", "c"}


def test_a_failing_vector_leg_still_degrades_to_lexical_only() -> None:
    repo = _Repo(vector_fails=True)
    res = _search(repo, _Embedder())
    assert [u.unit_id for u in res.units] == ["a", "b"]
    # The vector read was attempted (its span is on the record) and the
    # failure degraded to lexical-only instead of failing the search.
    assert [n for n, ev, t in repo.span if ev == "start"] == ["stats", "vector", "lexical"] or set(
        n for n, ev, t in repo.span
    ) == {"stats", "vector", "lexical"}


def test_no_embedder_means_no_vector_leg() -> None:
    repo = _Repo()
    res = _search(repo, None)
    assert [n for n, ev, t in repo.span if ev == "start"] == ["stats", "lexical"]
    assert [u.unit_id for u in res.units] == ["a", "b"]


class _StatsFailRepo(_Repo):
    async def code_corpus_stats(self, org: str, ns: str, tokens: list[str]) -> Any:
        raise RuntimeError("replica refused the read (code 497)")


def test_a_failing_lexical_leg_degrades_to_the_vector_leg() -> None:
    """A corpus-stats failure (e.g. a replica refusing the user) must not fail
    the whole search: the vector leg still answers
    and retrieval_work says the lexical leg failed."""
    repo, emb = _StatsFailRepo(), _Embedder()
    res = _search(repo, emb)
    ids = [u.unit_id for u in res.units]
    assert set(ids) == {"a", "c"} and emb.calls == 1
    assert res.retrieval_work["lexical_leg_failed"] == 1
    assert res.epistemic == "partial"
    assert not [n for n, ev, _ in repo.span if n == "lexical"]


class _FuzzyRepo(_Repo):
    """Records the fuzzy-symbol vote's span; can be told to fail it."""

    def __init__(self, *, delay: float = 0.0, fuzzy_fails: bool = False) -> None:
        super().__init__(delay=delay)
        self.fuzzy_fails = fuzzy_fails

    async def symbols_fuzzy(self, *a: Any, **k: Any) -> list[Any]:
        self.span.append(("fuzzy", "start", time.perf_counter()))
        await asyncio.sleep(self.delay)
        self.span.append(("fuzzy", "end", time.perf_counter()))
        if self.fuzzy_fails:
            raise RuntimeError("code_symbols scan refused")
        return [{"symbol_id": "s1"}]


def _search_identifier(repo: _Repo, embedder: _Embedder | None) -> Any:
    with patch.object(settings, "code_fusion_signals", False):
        return asyncio.run(
            cs.search(
                repo,
                "o",
                "n",
                query="where do we retry uploadChunk",
                top_k=3,
                embedder=embedder,
            )
        )


def test_the_fuzzy_symbol_vote_runs_beside_the_legs() -> None:
    """The vote needs the query alone, so its scan
    starts with the legs instead of after the slowest one has returned."""
    _warm_up()
    repo, emb = _FuzzyRepo(delay=_SLEEP), _Embedder(delay=_SLEEP)
    res = _search_identifier(repo, emb)
    starts = {n: t for n, ev, t in repo.span if ev == "start"}
    ends = {n: t for n, ev, t in repo.span if ev == "end"}
    # The vote and the stats read (the lexical leg's first step) each start before the
    # other ends: the vote starts with the legs, not before or after them.
    assert starts["fuzzy"] < ends["stats"] and starts["stats"] < ends["fuzzy"]
    assert res.retrieval_work["symbol_queries"] == 1
    assert set(u.unit_id for u in res.units) == {"a", "b", "c"}


def test_a_failing_fuzzy_vote_is_no_vote_not_a_failed_search() -> None:
    repo = _FuzzyRepo(fuzzy_fails=True)
    res = _search_identifier(repo, _Embedder())
    assert set(u.unit_id for u in res.units) == {"a", "b", "c"}
    assert res.retrieval_work["symbol_queries"] == 1


def test_a_failed_vector_leg_marks_the_answer_partial() -> None:
    """A leg that raised is not a leg that found nothing: the answer is partial and
    retrieval_work names the leg."""
    res = _search(_Repo(vector_fails=True), _Embedder())
    assert res.retrieval_work["vector_leg_failed"] == 1
    assert res.epistemic == "partial"
    assert _search(_Repo(), _Embedder()).epistemic == ""


def test_a_query_embedding_held_for_its_endpoint_drops_the_vector_leg(caplog) -> None:
    """A query embedding held for its endpoint sent nothing, and the search answers from
    its lexical leg, partial, as for a failed vector leg, with no log line of the leg's
    own."""
    error = ModelEndpointInsecure("A model endpoint is plain HTTP", hold_s=300.0)

    class _Held(_Embedder):
        async def embed(self, text: str) -> list[float]:
            raise error

    with degradations.unit(), caplog.at_level(logging.INFO, logger=vector.logger.name):
        res = _search(_Repo(), _Held())
        dropped = [n for n in degradations.current() if "vector" in n]
    assert dropped == [f"code_index: vector_leg_dropped (MODEL_ENDPOINT_INSECURE: {error})"]
    assert [u.unit_id for u in res.units] == ["a", "b"]
    assert res.retrieval_work["vector_leg_failed"] == 1 and res.epistemic == "partial"
    assert [r for r in caplog.records if r.name == vector.logger.name] == []


# -- the query vector the vector leg returns -------------------------------------------

_SERVED_VEC = [0.1, 0.2, 0.3]


class _LegRepo:
    """The vector leg's reads; the one named by `fails` raises, and with `shortlist`
    false the shortlist comes back empty."""

    def __init__(self, fails: str = "", *, shortlist: bool = True) -> None:
        self.fails, self.shortlist = fails, shortlist

    def _read(self, name: str, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        if name == self.fails:
            raise RuntimeError(f"{name} read refused")
        return rows

    async def vector_shortlist_ids(self, *a: Any, **k: Any) -> list[dict[str, Any]]:
        hits = [{"chunk_id": "c", "path": "src/c.cpp", "distance": 0.3}]
        return self._read("shortlist", hits if self.shortlist else [])

    async def exact_rerank_by_ids(self, *a: Any, **k: Any) -> list[dict[str, Any]]:
        return self._read("exact", [_vec("c", 0.05)])

    async def vector_search_chunks(self, *a: Any, **k: Any) -> list[dict[str, Any]]:
        return self._read("scan", [_vec("c", 0.1)])


class _LegEmbedder:
    def __init__(self, name: str, vec: list[float], error: Exception | None = None) -> None:
        self.model_name, self.dim, self.vec, self.error = name, len(vec), vec, error

    async def embed(self, text: str) -> list[float]:
        if self.error is not None:
            raise self.error
        return self.vec


async def _leg(
    arm: str, shortlist_n: int, repo: _LegRepo, served_error: Exception | None = None
) -> tuple[list[dict[str, Any]], list[float] | None, dict[str, Any], list[Any]]:
    """The leg's rows, returned vector, work counters and degradation notes, with the
    served model's embedder and the leg's first embedder, which `arm` picks: the served
    model's, a second model's or the twin's."""
    served = _LegEmbedder("served", _SERVED_VEC, served_error)
    vec_embedder: Any = served
    if arm == "second":
        vec_embedder = _LegEmbedder("second", [0.9, 0.8])
    elif arm == "twin":
        vec_embedder = PrefixEmbedder(base=served, spec="prefix:2:served")
    work: dict[str, Any] = {"vector_queries": 0, "embedding_calls": 0}
    query_vec = vector._QueryVecMemo("where do we retry uploads", work)
    with degradations.scoped() as notes:
        try:
            rows, qvec = await vector._vector_leg_rows(
                repo,
                "o",
                "n",
                "served",
                embedder=served,
                vec_embedder=vec_embedder,
                run_vector=True,
                shortlist_n=shortlist_n,
                path_prefix="",
                scope=None,
                query_vec=query_vec,
                work=work,
            )
        finally:
            query_vec.release()
    return rows, qvec, work, list(notes)


@pytest.mark.parametrize(
    ("arm", "shortlist_n", "repo", "served_error", "returned"),
    [
        pytest.param("second", 100, _LegRepo("shortlist"), None, None, id="shortlist-read-raises"),
        pytest.param(
            "twin", 100, _LegRepo("shortlist"), None, None, id="twin-shortlist-read-raises"
        ),
        pytest.param(
            "second",
            100,
            _LegRepo(),
            ModelEndpointInsecure("A model endpoint is plain HTTP", hold_s=300.0),
            None,
            id="served-embed-held",
        ),
        pytest.param(
            "second", 100, _LegRepo(), RuntimeError("embedder down"), None, id="served-embed-fails"
        ),
        pytest.param("second", 0, _LegRepo("scan"), None, None, id="second-model-scan-raises"),
        pytest.param("twin", 0, _LegRepo("scan"), None, None, id="twin-scan-raises"),
        pytest.param(
            "second", 100, _LegRepo("exact"), None, _SERVED_VEC, id="exact-rescore-raises"
        ),
        pytest.param(
            "second",
            100,
            _LegRepo("scan", shortlist=False),
            None,
            _SERVED_VEC,
            id="fallback-scan-raises",
        ),
        pytest.param("served", 0, _LegRepo("scan"), None, _SERVED_VEC, id="served-scan-raises"),
    ],
)
async def test_a_failed_leg_returns_only_the_served_models_query_vector(
    arm: str,
    shortlist_n: int,
    repo: _LegRepo,
    served_error: Exception | None,
    returned: list[float] | None,
) -> None:
    """track_path scores the served model's rows with the vector the leg returns, so a
    failed leg returns the vector of its read on the served model's vectors when it
    reached that read, and None when a read on a second model's or the twin's vectors,
    or the served embed, failed first."""
    rows, qvec, work, notes = await _leg(arm, shortlist_n, repo, served_error)
    assert qvec == returned
    assert rows == [] and work["vector_leg_failed"] == 1
    assert len(notes) == 1 and "code_index: vector_leg_dropped (" in str(notes[0])


@pytest.mark.parametrize(
    ("arm", "shortlist_n", "shortlist", "returned"),
    [
        pytest.param("second", 0, True, None, id="second-model-scan"),
        pytest.param("twin", 0, True, None, id="twin-scan"),
        pytest.param("second", 100, True, _SERVED_VEC, id="shortlist-rescored"),
        pytest.param("second", 100, False, _SERVED_VEC, id="empty-shortlist-scanned"),
        pytest.param("twin", 100, True, _SERVED_VEC, id="twin-shortlist-rescored"),
        pytest.param("served", 0, True, _SERVED_VEC, id="served-scan"),
    ],
)
async def test_a_leg_that_answers_returns_the_vector_of_its_served_read(
    arm: str, shortlist_n: int, shortlist: bool, returned: list[float] | None
) -> None:
    """A scan of a second model's or the twin's vectors reads no served vectors, so it
    returns no vector; every other arm returns the served model's."""
    rows, qvec, work, notes = await _leg(arm, shortlist_n, _LegRepo(shortlist=shortlist))
    assert qvec == returned
    assert rows and "vector_leg_failed" not in work and notes == []
