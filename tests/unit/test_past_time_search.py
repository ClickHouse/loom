"""The search at another time without a store: the fusion of its two legs, the search
when the embedder fails or the history is behind, and the statements it builds."""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from server.core import naming, pg
from server.core.hashing import sha256_text
from server.core.label_scope import LabelScope
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.memory.api.models_search import MemorySearchInput
from server.memory.app import past_time as reads
from server.memory.app.search import past_time
from server.memory.domain.memory_kinds import kind_tags, of_kind
from server.memory.domain.search_sql import _build_where
from server.memory.domain.search_types import SearchQuery
from server.memory.store import past_time_search as store
from server.memory.store.past_time import KeyId, ScopeQuery
from server.memory.store.past_time_search import Candidate, SearchSet
from server.memory.store.rows import MemoryRow
from server.observability import degradations
from tests.unit import clickhouse_local
from tests.unit.test_past_time_read import INSTANTS, KEY, NOW, _bounds, _head, _row, _stub

A, B, C = (("a", "-", "-", key) for key in ("alpha", "beta", "gamma"))


@pytest.fixture(autouse=True)
def _every_head_has_history(monkeypatch: pytest.MonkeyPatch) -> None:
    """The scopes these tests stub hold a history row of every head. A test of a head
    the history holds no row of sets its own heads."""

    async def _none(*_a: Any, **_k: Any) -> dict[Any, Any]:
        return {}

    monkeypatch.setattr(reads.store, "heads_behind", _none)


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


def test_fuse_does_not_add_a_word_match_for_another_versions_cues() -> None:
    vector = Candidate(A, "sha-a", 0.2, ("alpha",))
    words = Candidate(A, "sha-a", 9.0, ("quasar",))
    assert past_time.fuse([vector], [words], 1.0) == past_time.fuse([vector], [], 1.0)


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

    async def _candidates(
        sql: str, params: dict[str, Any], measure: str, **_k: Any
    ) -> list[Candidate]:
        sent.append(measure)
        return [Candidate(KEY, "abc", 0.2 if measure == "value_distance" else 2.0)]

    async def _no_codes(_limit: int) -> str:
        return ""

    async def _shares_nothing(*_a: Any) -> reads.SharedSet:
        return reads.SharedSet()

    monkeypatch.setattr(reads, "shared_at", _shares_nothing)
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


@pytest.mark.parametrize("leg", ["value_distance", "score"])
async def test_world_search_only_serves_the_cues_that_matched(monkeypatch, leg: str) -> None:
    read_candidates = store.candidates
    _one_key_held(monkeypatch, _Embedder(fails=False))
    latest = INSTANTS.record_ns - 1
    rows = [
        _row(latest, valid_at=NOW - timedelta(days=1), applies_when=["quasar"]),
        _row(latest - 1, valid_at=NOW - timedelta(days=3), applies_when=["alpha"]),
    ]

    async def versions(*args, **kwargs):
        return {KEY: rows}

    async def texts(*args, **kwargs):
        return {(KEY, row.version): row for row in rows}

    class Store:
        async def query_all(self, sql, params):
            return [
                dict(
                    agent="a",
                    user_id="-",
                    session_id="-",
                    memory_key="k",
                    sha="abc",
                    applies_when=["quasar"],
                    score=1.0,
                    value_distance=0.2,
                )
            ]

    async def candidates(sql, params, measure, **kwargs):
        if measure != leg:
            return []
        return await read_candidates(sql, params, measure, ch=Store())

    monkeypatch.setattr(reads.store, "versions_at", versions)
    monkeypatch.setattr(reads.store, "version_rows", texts)
    monkeypatch.setattr(store, "candidates", candidates)
    asked = MemorySearchInput(org="o", namespace="ns", agent="a", query="quasar")
    at = replace(INSTANTS, clock="both", world=NOW - timedelta(days=2))
    assert not (await past_time.search_at(asked, at)).results
    current = await past_time.search_at(asked, INSTANTS)
    assert [hit.version for hit in current.results] == [latest]


def _past_the_vector_legs_limit(
    monkeypatch: pytest.MonkeyPatch, stored: float | None
) -> list[dict[str, Any]]:
    """The one key held, which the words leg returns and the vector leg ranks past its
    limit; the stored vector of its text is at the distance `stored`, or there is none.
    The parameters of each read of stored vectors are appended to the list returned."""
    _one_key_held(monkeypatch, _Embedder(fails=False))
    asked: list[dict[str, Any]] = []

    async def _candidates(
        sql: str, params: dict[str, Any], measure: str, **_k: Any
    ) -> list[Candidate]:
        if "{held:Array" in sql:
            asked.append(params)
            return [] if stored is None else [Candidate(KEY, "abc", stored)]
        return [] if measure == "value_distance" else [Candidate(KEY, "abc", 2.0)]

    monkeypatch.setattr(store, "candidates", _candidates)
    return asked


@pytest.mark.parametrize(
    ("stored", "matched_on", "similarity"), [(0.25, "vector", 0.75), (None, "words", 0.0)]
)
async def test_a_hit_only_the_words_leg_returned_takes_its_texts_stored_vector(
    monkeypatch: pytest.MonkeyPatch, stored: float | None, matched_on: str, similarity: float
) -> None:
    """A key whose vector ranks past the vector leg's limit is returned by the words leg
    alone. When its text has its stored vector, the hit is served at that vector's
    similarity as a `vector` hit, in the place its words gave it; with none it
    stays a `words` hit of similarity 0, the one kind the precision floor does not judge.
    Fails when such a hit is served as `words` at 0 although its text has a vector."""
    asked = _past_the_vector_legs_limit(monkeypatch, stored)
    with degradations.unit():
        out = await past_time.search_at(_asked(), INSTANTS)
    [hit] = out.results
    assert (hit.matched_on, hit.similarity) == (matched_on, similarity)
    assert hit.distance == (1.0 if stored is None else stored)
    assert [(p["keys"], p["held"], p["leg_limit"]) for p in asked] == [
        ([KEY], [(*KEY, "abc", [])], 1)
    ]


async def test_refused_words_hit_keeps_its_distance_without_serving_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    asked = _past_the_vector_legs_limit(monkeypatch, 0.25)
    noted: list[MemoryRow] = []

    async def refused(_ch: Any, probes: Any) -> list[bool]:
        return [True for _ in probes]

    monkeypatch.setattr(reads.refusal_store, "refused_sized", refused)
    monkeypatch.setattr("server.memory.app.read_receipts.note_row", noted.append)
    with degradations.unit():
        out = await past_time.search_at(_asked(), INSTANTS)
    [hit] = out.results
    assert (hit.withheld, hit.content_excerpt, noted) == ("refused", "", [])
    assert (hit.matched_on, hit.similarity, hit.distance) == ("vector", 0.75, 0.25)
    assert [p["held"] for p in asked] == [[(*KEY, "abc", [])]]


async def test_a_hit_given_its_stored_vector_keeps_the_place_its_words_gave_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Both legs return `k`; the words leg alone returns `k2`, whose stored vector is
    closer to the query than `k`'s. `k2` is served at that vector's similarity, second,
    where the fusion of the legs put it. Fails when the stored vector's distance reorders
    the hits served."""
    _one_key_held(monkeypatch, _Embedder(fails=False))
    other = (*KEY[:3], "k2")
    version = INSTANTS.record_ns - 1
    rows = {
        KEY: _row(version),
        other: _row(version, memory_key="k2", value="w", content_sha256="def"),
    }

    def _answer(value: Any) -> Any:
        async def _read(*_a: Any, **_k: Any) -> Any:
            return value

        return _read

    monkeypatch.setattr(reads.store, "versions_at", _answer({k: [r] for k, r in rows.items()}))
    monkeypatch.setattr(
        reads.store, "version_rows", _answer({(k, r.version): r for k, r in rows.items()})
    )
    # Each key under the namespace alone (`store.ByName`).
    bounds = {KEY: {"ns": _bounds(version)}, other: {"ns": _bounds(version, newest_sha256="def")}}
    heads = {k: {"ns": _head(version)} for k in rows}
    monkeypatch.setattr(reads.store, "bounds_and_heads", _answer((bounds, heads, None)))

    async def _candidates(
        sql: str, params: dict[str, Any], measure: str, **_k: Any
    ) -> list[Candidate]:
        if "{held:Array" in sql:
            return [Candidate(other, "def", 0.1)]
        if measure == "value_distance":
            return [Candidate(KEY, "abc", 0.5)]
        return [Candidate(KEY, "abc", 2.0), Candidate(other, "def", 1.0)]

    monkeypatch.setattr(store, "candidates", _candidates)
    with degradations.unit():
        out = await past_time.search_at(_asked(), INSTANTS)
    assert [(h.memory_key, h.matched_on, h.similarity) for h in out.results] == [
        ("k", "vector", 0.5),
        ("k2", "vector", 0.9),
    ]


@pytest.mark.parametrize(("agent", "noted"), [("*", False), ("-", False), ("cc", True)])
async def test_a_past_time_search_narrowed_to_an_agent_says_so_when_it_abstains(
    monkeypatch: pytest.MonkeyPatch, agent: str, noted: bool
) -> None:
    from tests.unit.test_search_abstain_score_contract import AGENT_NOTE

    _one_key_held(monkeypatch, _Embedder(fails=False))

    async def _nothing(sql: str, params: dict[str, Any], measure: str) -> list[Candidate]:
        return []

    monkeypatch.setattr(store, "candidates", _nothing)
    with degradations.unit():
        out = await past_time.search_at(_input(agent=agent), INSTANTS)
    base = "nothing recorded at the time asked matches the query"
    assert (out.abstain, out.abstain_code) == (True, "no_match")
    assert out.abstain_reason == (base + AGENT_NOTE if noted else base)


async def test_a_search_counts_a_head_the_history_holds_no_row_of(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The legs rank rows of the history, so a key whose first write was cut off before
    its history row is no candidate. The search reads the heads with no history in its
    scope and lists `pending` with their number; an answer that says it is complete
    while it cannot return the key fails."""
    asked = MemorySearchInput(org="o", namespace="ns", agent="a", query="when does it ship")
    _one_key_held(monkeypatch, _Embedder(fails=False))
    scopes: list[ScopeQuery] = []

    async def _heads(query: ScopeQuery, _record_ns: int, **_k: Any) -> Any:
        scopes.append(query)
        return {("a", "-", "-", "cut"): _head(INSTANTS.record_ns - 1)}

    async def _no_fence(*_a: Any, **_k: Any) -> reads.Fence:
        return reads.Fence()

    monkeypatch.setattr(reads.store, "heads_behind", _heads)
    monkeypatch.setattr(reads, "_fence", _no_fence)
    with degradations.unit():
        out = await past_time.search_at(asked, INSTANTS)
    assert [h.memory_key for h in out.results] == ["k"]
    assert out.coverage is not None and out.coverage.complete is False
    assert [(g.kind, g.reason, g.count) for g in out.coverage.gaps] == [("memory", "pending", 1)]
    assert [(q.namespace, q.agent, q.user_id) for q in scopes] == [("ns", "a", "*")]


async def test_a_search_does_not_count_a_head_of_a_candidate_the_guards_judged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A candidate the guards judged answers as a read of that key does, by the head that
    read serves, so a head of the same key under its other name that the history holds no
    row of is not counted again; a key that is no candidate still is. Fails when the
    search counts every head the heads statement returns: it returns the key and counts
    it `pending` too."""
    asked = MemorySearchInput(org="o", namespace="ns", agent="a", query="when does it ship")
    _one_key_held(monkeypatch, _Embedder(fails=False))

    async def _heads(*_a: Any, **_k: Any) -> Any:
        return {key: _head(INSTANTS.record_ns - 1) for key in (KEY, ("a", "-", "-", "cut"))}

    async def _no_fence(*_a: Any, **_k: Any) -> reads.Fence:
        return reads.Fence()

    monkeypatch.setattr(reads.store, "heads_behind", _heads)
    monkeypatch.setattr(reads, "_fence", _no_fence)
    with degradations.unit():
        out = await past_time.search_at(asked, INSTANTS)
    assert [h.memory_key for h in out.results] == ["k"]
    assert out.coverage is not None
    assert [(g.kind, g.reason, g.count) for g in out.coverage.gaps] == [("memory", "pending", 1)]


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


async def test_a_private_row_under_the_shared_identity_is_no_shared_copy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A private row under the agent of the shared copies, with no user and no session,
    carries the identity a shared copy is ranked under. It is no candidate: the shared
    copies served are those of the shared set alone. Fails when the private candidate
    is taken for a shared copy: its key is then looked up among the shared set's, which
    does not hold it."""
    private = Candidate((*store.SHARED_IDENTITY, "k"), "sha-k", 0.1)
    copy = Candidate((*store.SHARED_IDENTITY, "other"), "", 0.3)
    shared = reads.SharedSet({"other": reads.SharedCopy("other", 300, "current", None)}, 100)
    asked: list[list[reads.SharedCopy]] = []

    async def _private_legs(*_a: Any) -> tuple[list[Candidate], list[Candidate], None]:
        return [private], [private], None

    async def _shared_legs(*_a: Any) -> tuple[list[Candidate], list[Candidate]]:
        return [copy], []

    async def _serve(
        _org: str, _ns: str, copies: list[reads.SharedCopy], _started_s: int, *, limit: int
    ) -> dict[str, reads.SharedServed]:
        asked.append(list(copies))
        return {}

    monkeypatch.setattr(past_time, "_legs", _private_legs)
    monkeypatch.setattr(past_time, "_shared_legs", _shared_legs)
    monkeypatch.setattr(reads, "serve_shared", _serve)
    search, _ = past_time._search_set(_input(), INSTANTS)
    ranked = await past_time._ranked(_input(), INSTANTS, search, shared, None, "m", 0)
    assert [c.key for c in ranked.fused] == [copy.key]
    assert await past_time._shared_hits(_input(), shared, ranked, 0) == (shared, [], 0)
    assert asked == [[shared.copies["other"]]]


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
    waited: list[tuple[str, list[str], int, str]] = []

    async def _behind(
        org: str, namespaces: list[str], *, owed: int, parked: str, **_kw: object
    ) -> bool:
        waited.append((org, namespaces, owed, parked))
        raise ProjectionBehindError("the namespace's rows are not in ClickHouse yet")

    monkeypatch.setattr(pg_validation, "admit", _behind)
    with pytest.raises(ProjectionBehindError) as refused:
        await past_time.search_at(asked, INSTANTS)
    assert (refused.value.status_code, refused.value.code) == (503, "PROJECTION_BEHIND")
    # The same statement looks for a parked revision of any version, which the answer
    # would name: the history holds every version.
    assert waited == [("o", ["ns"], pg_memory.MEMORY_ROW, "history")]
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


_LABEL = LabelScope(targets=("n",))


# A world time a search is asked about.
_WORLD = datetime(2030, 3, 1, tzinfo=UTC)


def _as_of(label: LabelScope = _LABEL, **fields: Any) -> store.AsOfSet:
    """The as-of set of a search of the whole namespace under `label`, about the record
    alone, or about `world` (by default `_WORLD`) when `served` is None, under the
    deployment's window `window_fallback` (by default none)."""
    served = fields.pop("served", ("active", "conflicted"))
    world = fields.pop("world", _WORLD)
    window_fallback = fields.pop("window_fallback", 0)
    search = SearchSet(
        query=ScopeQuery(org="o", namespace="n", agent="*", user_id="*", session_id="*"),
        served=served,
        memory_type=None,
        excluded_types=("episodic",),
        tag_filter=fields.pop("tag_filter", None),
        run_id=None,
        session_ids=(),
        exclude_keys=(),
        **fields,
    )
    return store.as_of_set(
        search,
        1_900_000_000_000_000_000,
        world=world if served is None else None,
        scope=WHOLE_NAMESPACE,
        label=label,
        since_s=0,
        margin_s=0,
        today=store.HeadsToday(0, window_fallback),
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
    # The set names keys by the namespace's names: what it reads of the whole history
    # (`ever_high`) counts a version the request may not see.
    assert "namespace IN {lk_n:Array(String)}" in sql and "/*" not in sql
    # Each parameter the statement names is bound.
    import re

    named = set(re.findall(r"\{(\w+):", sql))
    assert named <= set(as_of.params), named - set(as_of.params)


@pytest.mark.parametrize("served", [("active", "conflicted"), None])
def test_the_as_of_set_reads_a_head_as_two_values_ordered_by_one_number(
    served: tuple[str, ...] | None,
) -> None:
    """Each key's head is read as its embedding inputs and whether it passes the head test,
    in the order of one number. Fails when the statement reads a head column by column
    or orders the rows of a key by a pair again: either form costs every search a
    multiple of the statement's time."""
    sql = _as_of(served=served).sql
    assert sql.count("argMaxIf(") == 2, sql
    assert "AS head_text" in sql and "AS head_passes" in sql
    assert "(head_differs OR head_passes)" in sql
    assert "(version, cityHash64(" not in sql and "(version, bitNot(" not in sql


@pytest.mark.parametrize("served", [("active", "conflicted"), None])
def test_the_as_of_set_of_a_scope_with_nothing_to_leave_out_tests_no_label(
    served: tuple[str, ...] | None,
) -> None:
    """Under a label scope that reads no label column every row the set reads is one the
    condition admits, so it tests no version by label, reads no start for a world time,
    binds no world time, and a consolidation in any version leaves the key out. Fails
    when the set renders the label test whatever the scope: each search reads the label
    columns, and about a world time the start columns, of every version for nothing."""
    plain = _as_of(served=served)
    assert "admitted" not in plain.sql and "temporal_anchor" not in plain.sql
    assert "w_s" not in plain.params
    assert "max(has(tags, 'consolidated')) AS ever_consolidated" in plain.sql


# A scope that reads label columns: it lacks a removal of the namespace's rows.
_LABELLED = LabelScope(targets=("n",), unheld={"n": ("hr#3:default_label",)})


@pytest.mark.parametrize("served", [("active", "conflicted"), None])
def test_the_as_of_set_of_a_labelled_scope_tests_the_deciding_version_in_numbers(
    served: tuple[str, ...] | None,
) -> None:
    """Under a scope that reads label columns the set picks the head from the versions
    the condition admits, tests whether one of them decides, comparing numbers alone,
    binds the world time only about one, and counts a consolidation after the bound
    only where the condition admits it. Fails when the test of the deciding version
    aggregates a pair, which holds more memory over a namespace's range, or when a
    hidden consolidation after the bound leaves the key out."""
    labelled = _as_of(_LABELLED, served=served)
    assert "AS admitted" in labelled.sql and "AND admitted" in labelled.sql
    assert ("w_s" in labelled.params) == (served is None)
    assert "maxIf((" not in labelled.sql and "tupleElement(" not in labelled.sql
    assert "has(tags, 'consolidated') AND (version <= {k:UInt64} OR (" in labelled.sql


@pytest.mark.parametrize("window_fallback", [None, 0, 30])
def test_the_as_of_set_of_a_labelled_scope_reads_the_readable_heads_today(
    window_fallback: int | None,
) -> None:
    """Under a scope that reads label columns the set reads each key's heads today, and
    keeps a key it leaves out for a hidden version, or for a delete that ended it after
    the bound, where a readable head today is above every version it reads or the window
    removes one: the head check answers for that key before the label check and before
    the rule reads the delete, as in a namespace without the hidden version. The heads and
    the versions it reads are judged by label in their aggregates alone, so no filter of
    the statement tests a label column, and the window is tested only where one may
    apply, at the second the search passes (`HeadsToday`), which the set reports
    (`due_by_s`) for the guards' refusal. Fails when the set leaves such a key out whatever
    its readable head today is, judges a hidden head today, or reports a second it did not
    test at."""
    labelled = _as_of(_LABELLED, window_fallback=window_fallback)
    sql, params = labelled.sql, labelled.params
    heads = sql.split("LEFT ANY JOIN (", 1)[1]
    assert "FROM loom.memory FINAL" in heads
    assert "maxIf(version, tombstoned_at IS NULL AND (" in heads
    assert "OR live_head > newest_read" in sql and "maxIf(version, (" in sql
    for gone in ("AS anonymized_read", "AS high_read", "AS consolidated_read"):
        assert gone in sql, gone
    for table in ("FROM loom.memory_versions\n", "FROM loom.memory FINAL\n"):
        filters = sql.split(table, 1)[1].split("GROUP BY", 1)[0]
        assert "reach_removed" not in filters, filters
    assert ("AS due" in heads) == (window_fallback is not None)
    assert ("OR due" in sql) == (window_fallback is not None)
    assert params.get("w_fallback") == window_fallback
    assert ("w_ns" in params) == (window_fallback is not None)
    assert params.get("now_s") == (None if window_fallback is None else 0)
    assert labelled.due_by_s == params.get("now_s")
    # A delete that ended the key leaves it out unless the head check answers for it.
    assert "WHERE (newest_delete < head_version AND " in sql
    assert (
        "newest_delete < head_version"
        not in sql.split("LEFT ANY JOIN (", 1)[0].split("HAVING", 1)[1]
    )


@pytest.mark.parametrize("window_fallback", [None, 0, 30])
def test_the_as_of_set_with_nothing_to_leave_out_lets_no_delete_the_window_removes_end_a_key(
    window_fallback: int | None,
) -> None:
    """For a scope with nothing to leave out the set reads no head today, and a delete the
    retention window removes as a head ends no key: where it is the key's head today the
    guards count the key `retention_window` before they read it. The window is tested only
    where one may apply, at the second the search passes (`HeadsToday`), and the set
    carries no horizon for the guards to refuse past. Fails when every delete above the
    key's head ends it, or when the set reads the heads today."""
    plain = _as_of(window_fallback=window_fallback)
    assert "loom.memory FINAL" not in plain.sql
    windowed = window_fallback is not None
    assert ("tombstoned_at IS NOT NULL AND NOT (w_days > 0 AND (" in plain.sql) == windowed
    assert "newest_delete < head_version AND " in plain.sql
    assert plain.params.get("now_s") == (0 if windowed else None)
    assert plain.due_by_s is None


def _filters(sql: str) -> list[str]:
    """The `PREWHERE` and `WHERE` clauses of `sql`, each up to the next clause or the end
    of its subquery."""
    ends = ("SELECT", "FROM", "GROUP BY", "UNION ALL", "HAVING", "ORDER BY", "LIMIT", ")")
    clauses: list[list[str]] = []
    for line in sql.splitlines():
        stripped = line.strip()
        if stripped.startswith(("PREWHERE ", "WHERE ")):
            clauses.append([stripped])
        elif clauses and clauses[-1] and not stripped.startswith(ends):
            clauses[-1].append(stripped)
        elif clauses and clauses[-1]:
            clauses.append([])
    return [" ".join(clause) for clause in clauses if clause]


@pytest.mark.parametrize("window_fallback", [None, 0, 30])
def test_the_as_of_set_of_a_shadow_reader_reads_each_names_readable_heads_today(
    monkeypatch: pytest.MonkeyPatch, window_fallback: int | None
) -> None:
    """For a request that reads a shadow the statement that judges each name apart keeps
    a key its tests leave out for a hidden version, or for a delete that ended it after
    the bound, where the same tests over the versions the request may read pass and a
    readable head today under a name is above that name's readable versions, or the
    window removes one, with the head those tests pick. Each pick puts first a name
    whose head today the check serves, judged from that name's readable head today and
    newest readable delete, whose head at the bound is of a life the window has not
    passed where one may apply, and which states its start under stated dates alone, and
    the anonymizing expiry is tested against the highest head of the names that count.
    On ClickHouse a row key whose stored head is another person's kept version takes its
    head from its history (`past_time._heads_taken`), judged by label in a selected
    column, and under the Postgres authority the stored heads are judged by label in
    their aggregates; either way no filter tests a label column, and the window is
    tested only where one may apply. Fails when that statement leaves such a key out
    whatever its readable heads today are, compares one name's head with the other's
    versions, picks a name whatever the check answers for its head today, the window for
    the life of its head at the bound or its stated start under stated dates alone,
    tests the anonymizing expiry against the picked head alone, or reads only the stored
    heads on ClickHouse, which gives a row key under a kept version no head."""
    shadowed = _as_of(_SHADOWED, window_fallback=window_fallback)
    sql, params = shadowed.sql, shadowed.params
    heads = sql.split("LEFT ANY JOIN (", 1)[1]
    assert "FROM loom.memory FINAL" in heads and "FROM loom.memory_versions FINAL" in heads
    assert "AS readable" in heads
    assert "AS live_ns" in heads and "AS live_shadow" in heads
    assert "AS head_ns" in heads and "AS head_shadow" in heads
    # The heads are joined onto each name's row, so the test is in aggregates.
    grouped = "HAVING named OR (readable AND (max(live_ns) > newest_ns OR max(live_shadow) >"
    assert grouped in sql
    assert "if(named, named_version, read_version) AS head_version" in sql
    # A name whose head today the check serves goes first in each pick, and the tests of
    # the versions the request may read read no delete that ended the key.
    assert sql.count("argMaxIf(n_head_version, bitOr(bitShiftLeft(toUInt128(") == 2
    # The anonymizing expiry is tested against the highest head, which no pick moves.
    assert "anonymized_through < maxIf(n_head_version, " in sql
    assert "max(n_anonymized_read) < maxIf(n_head_version, " in sql
    # A name is found only where its head at the bound is of a life the window has not
    # passed, where one may apply, and, under stated dates alone, states its start.
    aged = window_fallback is not None
    assert ("AS n_head_aged" in sql) == aged and ("AND NOT n_head_aged" in sql) == aged
    stated = _as_of(_SHADOWED, window_fallback=window_fallback, stated_dates_only=True).sql
    assert "n_head_stated" not in sql and "AND n_head_stated" in stated
    assert "AS n_newest_delete" in sql and ", ns_held)" not in sql
    for read in ("n_newest_read", "n_high_read", "n_consolidated_read", "n_anonymized_read"):
        assert f"AS {read}" in sql, read
    # About the record alone a name's newest readable version at the bound decides there in a
    # namespace without the others; about a world time the condition is asked.
    assert "AS n_admitted_read" not in sql
    assert "AS n_admitted_read" in _as_of(_SHADOWED, served=None).sql
    for clause in _filters(heads):
        assert "reach_removed" not in clause, clause
    assert ("AS due" in heads) == (window_fallback is not None)
    assert params.get("w_fallback") == window_fallback
    assert params.get("now_s") == (None if window_fallback is None else 0)
    assert shadowed.due_by_s == params.get("now_s")
    monkeypatch.setattr(pg, "enabled", lambda: True)
    stored = _as_of(_SHADOWED, window_fallback=window_fallback).sql.split("LEFT ANY JOIN (", 1)
    assert "FROM loom.memory_versions FINAL" not in stored[1].split("USING", 1)[0]
    assert "AS readable" not in stored[1]
    for clause in _filters(stored[1]):
        assert "reach_removed" not in clause, clause


@pytest.mark.skipif(clickhouse_local.CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.parametrize(
    ("namespace_days", "org_days", "fallback"),
    [
        (45, 10, 30),
        (0, 10, 30),
        (0, 0, 30),
        (0, 0, 0),
        (None, 10, 30),
        (None, 0, 30),
        (None, 0, 0),
        (0, 0, -1),
        (None, 10, -1),
    ],
)
def test_the_window_the_as_of_set_judges_is_the_window_the_guards_judge(
    monkeypatch: pytest.MonkeyPatch,
    namespace_days: int | None,
    org_days: int,
    fallback: int,
) -> None:
    """On clickhouse-local: the days of the retention window the set tests a readable
    head today by are those of the window the guards of a read judge it by
    (`app.past_time._window`, over the namespace's directory row), 0 for none: the
    namespace's days, else its org's default, else the deployment's, and the deployment's
    for a namespace with no directory row; a deployment's value below 0 sets no window.
    None (no row) for `namespace_days` registers none."""
    from server.memory.store import past_time as store_past_time
    from server.memory.store.past_time import Registration

    monkeypatch.setattr(reads.pg, "enabled", lambda: False)
    monkeypatch.setattr(reads.settings, "retention_memory_days", fallback)
    setup = [
        clickhouse_local.ddl("namespaces"),
        clickhouse_local.ddl("org_retention"),
        "INSERT INTO loom.org_retention (org, retention_days, version)"
        f" VALUES ('o', {org_days}, 1)",
    ]
    if namespace_days is not None:
        setup.append(
            "INSERT INTO loom.namespaces (org, namespace, owner_email, retention_days,"
            f" created_at) VALUES ('o', 'n', '', {namespace_days}, '2026-01-01 00:00:00')"
        )
    params: dict[str, Any] = {"org": "o", "ns": "n"}
    deployment = reads.window_fallback()
    assert deployment is not None
    days = store_past_time._registered_window_sql(params, "n", deployment)
    judged = clickhouse_local.run(setup, f"SELECT {days} AS days", params)
    rows = clickhouse_local.run(setup, store_past_time._DIRECTORY_LEG_SQL, params)
    registration = (
        Registration(int(rows[0]["newest"]), datetime(2026, 1, 1, tzinfo=UTC)) if rows else None
    )
    window = reads._window(registration, datetime(2026, 2, 1, tzinfo=UTC))
    assert int(judged[0]["days"]) == (0 if window is None else window.days)


@pytest.mark.parametrize(
    ("world", "test"),
    [
        (datetime(1960, 1, 1, tzinfo=UTC), "tombstoned_at IS NULL"),
        (datetime(2200, 1, 1, tzinfo=UTC), ") = maxIf(version"),
    ],
    ids=["before-1970", "after-2106"],
)
def test_the_as_of_set_about_a_world_time_outside_a_datetime_column_binds_no_second(
    world: datetime, test: str
) -> None:
    """About a world time before 1970, which no stored start is at or before, the set
    tests whether the condition admits a live version not below the last delete; past
    the end of a DateTime column, which every stored start is at or before, whether it
    admits a row of the head. Either way it reads no start and binds no world time. Fails
    when the set binds the world time's seconds as they are, which an unsigned 32-bit
    parameter does not hold."""
    as_of = _as_of(_LABELLED, served=None, world=world)
    assert "w_s" not in as_of.params and "temporal_anchor" not in as_of.sql
    admitted = as_of.sql.split(" AS admitted")[0].rsplit("AS anonymized_through,", 1)[1]
    assert test in admitted, admitted
    assert ("tombstoned_at IS NULL" in admitted) == (world.year < 1970)


def test_the_vector_leg_orders_todays_vectors_of_the_set_by_distance() -> None:
    as_of = _as_of()
    sql, params = store.vector_leg(as_of, "o", "n", "m", [0.1, 0.2], 60, label=_LABEL)
    assert "FROM loom.memory_embeddings AS e FINAL" in sql
    assert "ORDER BY value_distance ASC" in sql and "LIMIT {leg_limit:UInt32}" in sql
    assert "e.content_sha256, e.applies_when" in sql
    assert "toStringCutToZero(content_sha256), applies_when" in sql
    assert as_of.by_hash() in sql and params["leg_limit"] == 60
    where = sql.split("WHERE", 1)[1]
    for live in ("e.tombstoned_at", "e.expires_at", "e.status", "e.valid_to"):
        assert live not in where.split(as_of.by_hash())[0], live


# A scope of `n` that leaves out the rows whose removal `gone` lapsed for the reader and
# reads label set 7 of the namespace's shadow.
_SHADOW = naming.shadow_of("n")
_SHADOWED = LabelScope(targets=("n",), unheld={"n": ("gone",)}, shadows={_SHADOW: (7,)})


# A reader of `n` in `o` that reads set 8 of its shadow on its own rows alone, as `sa:x`.
_OWN = LabelScope(targets=("n",), org="o", own_only={_SHADOW: frozenset({8})}, own_actor="sa:x")


def test_the_vector_leg_reads_the_readers_own_rows_by_their_memory_row() -> None:
    """Fails when the vector leg of a search at another time leaves out the documents of
    the rows the caller wrote under a set it reads on its own rows alone: it lets one in by
    the writer of its memory row (`label_scope.OWN_ACTOR_KEYS`), as today's fact leg does."""
    sql, params = store.vector_leg(_as_of(label=_OWN), "o", "n", "m", [0.1, 0.2], 60, label=_OWN)
    assert "FROM loom.memory FINAL" in sql and params["ls_o"] == "sa:x"
    today = SearchQuery(
        org="o",
        namespace="n",
        scope="private",
        agent="*",
        embedding_model="m",
        query_vec=[0.1],
        top_k=10,
        label=_OWN,
    )
    where, _ = _build_where(today)
    assert any("FROM loom.memory FINAL" in term for term in where)


def _own_and_theirs(table: str) -> list[str]:
    """Two rows of set 8 in the shadow, under two identities: `mine`, which `sa:x` wrote,
    and `theirs`, which another writer wrote, as rows of `table`."""
    return [
        f"INSERT INTO {table} (org, namespace, agent, user_id, session_id, memory_key,"
        " memory_id, memory_type, value, status, content_sha256, version, actor, label_set_id,"
        f" created_at) SELECT 'o', '{_SHADOW}', '{agent}', '-', '-', '{key}', generateUUIDv4(),"
        f" 'semantic', 'v', 'active', 's1', 1, '{actor}', 8, toDateTime(0)"
        for key, agent, actor in (("mine", "a", "sa:x"), ("theirs", "b", "other"))
    ]


@pytest.mark.skipif(clickhouse_local.CLICKHOUSE is None, reason="clickhouse binary not installed")
def test_the_words_leg_at_another_time_reads_the_readers_own_version() -> None:
    """On clickhouse-local: the as-of set, with the heads today it reads, and the words leg
    read the shadow's rows of a set the reader reads on its own rows alone, and the leg
    returns the version the reader wrote and not the other writer's. Fails when either
    renders its condition for no table, where such a set reads as none."""
    sql, params = store.words_leg(_as_of(label=_OWN), "1", 10, label=_OWN)
    setup = [
        clickhouse_local.ddl("memory_versions"),
        clickhouse_local.ddl("memory"),
        clickhouse_local.ddl("namespaces"),
        clickhouse_local.ddl("org_retention"),
        clickhouse_local.ddl("erasure_requests"),
        *_own_and_theirs("loom.memory_versions"),
        *_own_and_theirs("loom.memory"),
    ]
    rows = clickhouse_local.run(setup, sql, params)
    assert [(r["memory_key"], r["agent"]) for r in rows] == [("mine", "a")]


@pytest.mark.skipif(clickhouse_local.CLICKHOUSE is None, reason="clickhouse binary not installed")
def test_the_stored_vectors_read_answers_the_readers_own_document() -> None:
    """On clickhouse-local: of two documents of the shadow, of a set the reader reads on its
    own rows alone, the stored vectors read answers the one whose memory row the reader
    wrote. Fails when it renders its condition for no table, or judges the document by
    another writer's row."""
    documents = [
        "INSERT INTO loom.memory_embeddings (org, namespace, agent, user_id, session_id,"
        " memory_key, memory_type, scope, content_excerpt, embedding, memory_key_embedding,"
        " embedding_model, embedding_dim, version, valid_at, created_at, last_reinforced_at,"
        f" content_sha256, label_set_id) SELECT 'o', '{_SHADOW}', '{agent}', '-', '-', '{key}',"
        " 'semantic', 'private', 'text', arrayWithConstant(3072, toFloat32(0.1)),"
        " arrayWithConstant(3072, toFloat32(0.1)), 'm', 3072, 1, toDateTime(0), toDateTime(0),"
        " toDateTime(0), 's1', 8"
        for key, agent in (("mine", "a"), ("theirs", "b"))
    ]
    setup = [
        *clickhouse_local.EMBEDDINGS,
        clickhouse_local.ddl("memory"),
        *documents,
        *_own_and_theirs("loom.memory"),
    ]
    held: list[tuple[KeyId, str, list[str]]] = [
        (("a", "-", "-", "mine"), "s1", []),
        (("b", "-", "-", "theirs"), "s1", []),
    ]
    sql, params = store.stored_vectors("o", "m", [0.1] * 3072, held, label=_OWN)
    rows = clickhouse_local.run(setup, sql, params)
    assert [r["memory_key"] for r in rows] == ["mine"]


@pytest.mark.skipif(clickhouse_local.CLICKHOUSE is None, reason="clickhouse binary not installed")
def test_the_stored_vectors_read_answers_a_text_asked_for_that_has_its_vector() -> None:
    """On clickhouse-local against `loom.memory_embeddings`: of the versions asked for,
    the read answers each whose text has the key's stored vector, at its distance, under
    the request's label scope as the vector leg reads. A key whose text changed since (its
    newest row has another hash), a vector of another model, a row whose removal lapsed
    for the reader, a row of another namespace and a key not asked for answer nothing; a
    row of the namespace's shadow under a label set the reader may read answers."""

    def put(
        key: str, sha: str, version: int, model: str = "m", ns: str = "n", label: str = ""
    ) -> str:
        return (
            "INSERT INTO loom.memory_embeddings (org, namespace, agent, user_id, session_id,"
            " memory_key, memory_type, scope, content_excerpt, embedding, memory_key_embedding,"
            " embedding_model, embedding_dim, version, valid_at, created_at,"
            " last_reinforced_at, content_sha256, label_set_id, reach_removed)"
            f" SELECT 'o', '{ns}', 'a', '-', '-', '{key}', 'semantic', 'private', 'text',"
            " arrayWithConstant(3072, toFloat32(0.1)), arrayWithConstant(3072, toFloat32(0.1)),"
            f" '{model}', 3072, {version}, toDateTime(0), toDateTime(0), toDateTime(0), '{sha}',"
            f" {7 if ns == _SHADOW else 0}, [{label}]"
        )

    setup = [
        *clickhouse_local.EMBEDDINGS,
        put("same", "s1", 1),
        put("cleared", "s2", 1),
        put("changed", "c1", 1),
        put("changed", "c2", 2),
        put("other", "o1", 1, model="m2"),
        put("removed", "r1", 1, label="'gone'"),
        put("elsewhere", "e1", 1, ns="n2"),
        put("shadowed", "h1", 1, ns=_SHADOW),
        put("unasked", "u1", 1),
    ]
    asked = ("same", "s1"), ("changed", "c1"), ("other", "o1"), ("removed", "r1")
    held: list[tuple[KeyId, str, list[str]]] = [
        (("a", "-", "-", key), sha, []) for key, sha in (*asked, ("elsewhere", "e1"))
    ]
    held.append((("a", "-", "-", "shadowed"), "h1", []))
    held.append((("a", "-", "-", "cleared"), "s2", ["old cue"]))
    sql, params = store.stored_vectors("o", "m", [0.1] * 3072, held, label=_SHADOWED)
    rows = clickhouse_local.run(setup, sql, params)
    assert sorted(
        (r["memory_key"], r["sha"], round(float(r["value_distance"]), 2)) for r in rows
    ) == [("same", "s1", 0.0), ("shadowed", "h1", 0.0)]


@pytest.mark.skipif(clickhouse_local.CLICKHOUSE is None, reason="clickhouse binary not installed")
def test_a_version_in_the_namespace_and_its_shadow_answers_once() -> None:
    """On clickhouse-local: `same` is in the namespace and in its shadow under a readable
    label set, with one text; `then` is in the shadow alone; `none` has no stored vector.
    The read answers `same` and `then` once each. Fails when the read has no `LIMIT 1 BY`:
    the three rows fit the limit of one per version asked, in any order the read takes,
    and `same` answers twice, where a fuller page would lose another version's row."""

    def put(key: str, ns: str) -> str:
        return (
            "INSERT INTO loom.memory_embeddings (org, namespace, agent, user_id, session_id,"
            " memory_key, memory_type, scope, content_excerpt, embedding, memory_key_embedding,"
            " embedding_model, embedding_dim, version, valid_at, created_at,"
            " last_reinforced_at, content_sha256, label_set_id)"
            f" SELECT 'o', '{ns}', 'a', '-', '-', '{key}', 'semantic', 'private', 'text',"
            " arrayWithConstant(3072, toFloat32(0.1)), arrayWithConstant(3072, toFloat32(0.1)),"
            f" 'm', 3072, 1, toDateTime(0), toDateTime(0), toDateTime(0), 'h',"
            f" {7 if ns == _SHADOW else 0}"
        )

    setup = [*clickhouse_local.EMBEDDINGS, put("same", "n"), put("same", _SHADOW)]
    setup.append(put("then", _SHADOW))
    held: list[tuple[KeyId, str, list[str]]] = [
        (("a", "-", "-", key), "h", []) for key in ("same", "then", "none")
    ]
    sql, params = store.stored_vectors("o", "m", [0.1] * 3072, held, label=_SHADOWED)
    rows = clickhouse_local.run(setup, sql, params)
    assert sorted(r["memory_key"] for r in rows) == ["same", "then"]


async def test_the_stored_vectors_read_takes_the_request_s_label_scope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The read of a words-only hit's stored vector asks the installed loader for the
    request's scope of the namespace, as the vector leg does: a removal the request does not
    hold is bound in its condition. Fails when `_measure_words_hits` builds a plain scope of
    the namespace."""
    from server.core import label_scope

    async def loader(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return LabelScope(targets=targets, unheld={"ns": ("gone",)})

    label_scope.install(loader)
    asked = _past_the_vector_legs_limit(monkeypatch, 0.25)
    with degradations.unit():
        await past_time.search_at(_asked(), INSTANTS)
    [params] = asked
    assert params["ls_u0"] == ["gone"] and params["lk_n"] == ["ns"]


async def test_the_stored_vectors_of_a_full_page_are_read_a_form_field_at_a_time() -> None:
    """500 served hits (`SEARCH_TOP_K_MAX`), each a key of 120 characters under a user
    and a session id, with its hash and a multibyte cue, past the 128 KiB a ClickHouse
    form field carries. Each statement's two lists fit one field (`ch_params.FIELD_BYTES`),
    its versions those of its keys, and together they name every version once; so for
    shared copies with their versions. Fails when a read binds the whole page in one
    parameter: ClickHouse refuses it and the search fails."""
    from server.core import ch_params
    from tests.unit.ch_fake import RecordingCH

    user, session = "1b4e28ba-2fa1-11d2-883f-0016d3cca427", "6fa459ea-ee8a-3ca4-894e-db77e160355e"
    held = [
        (("a", user, session, f"{i:04d}-" + "k" * 115), f"{i:064x}", ["部署" * 80])
        for i in range(500)
    ]
    # ClickHouse logs parameters. Only the cue digests may leave the caller here.
    versions = [(*key, sha, [sha256_text(c) for c in cues]) for key, sha, cues in held]
    assert len(ch_params.format_bind_value(versions).encode()) > 128 * 1024
    ch = RecordingCH(strict=False)
    await store.stored_distances("o", "m", [0.1], held, label=_LABEL, ch=ch)
    bound = [(s.params["keys"], s.params["held"]) for s in ch.calls]
    assert len(bound) > 1
    assert all(ch_params.fits(keys) and ch_params.fits(part) for keys, part in bound)
    assert all(keys == [v[:4] for v in part] for keys, part in bound)
    assert [v for _keys, part in bound for v in part] == versions

    pairs = [(f"{i:04d}-" + "k" * 300, i) for i in range(500)]
    assert len(ch_params.format_bind_value(pairs).encode()) > 128 * 1024
    ch = RecordingCH(strict=False)
    await store.shared_stored_distances("o", "m", [0.1], pairs, label=_LABEL, ch=ch)
    shared = [(s.params["keys"], s.params["pairs"]) for s in ch.calls]
    assert len(shared) > 1
    assert all(ch_params.fits(keys) and ch_params.fits(part) for keys, part in shared)
    assert all(keys == [key for key, _ in part] for keys, part in shared)
    assert [pair for _keys, part in shared for pair in part] == pairs


@pytest.mark.skipif(clickhouse_local.CLICKHOUSE is None, reason="clickhouse binary not installed")
def test_the_shared_stored_vectors_read_answers_the_served_copies_unchanged_since() -> None:
    """On clickhouse-local against `loom.memory_embeddings`: of the shared copies asked for
    at their versions, the read answers each whose search row is still at that version,
    under the request's label scope as the shared vector leg reads. A copy written again
    since, a private row under the shared identity, another model, a copy whose removal
    lapsed for the reader, a copy of another namespace and a copy not asked for answer
    nothing; a copy in the namespace's shadow under a label set the reader may read
    answers. The shadow and removal rows stand in for the request's whole label
    condition. Each served copy answers once."""

    def put(
        key: str,
        version: int,
        scope: str = "shared",
        model: str = "m",
        ns: str = "n",
        label: str = "",
    ) -> str:
        agent = store.SHARED_IDENTITY[0]
        return (
            "INSERT INTO loom.memory_embeddings (org, namespace, agent, user_id, session_id,"
            " memory_key, memory_type, scope, content_excerpt, embedding, memory_key_embedding,"
            " embedding_model, embedding_dim, version, valid_at, created_at,"
            " last_reinforced_at, content_sha256, label_set_id, reach_removed)"
            f" SELECT 'o', '{ns}', '{agent}', '-', '-', '{key}', 'semantic', '{scope}', 'text',"
            " arrayWithConstant(3072, toFloat32(0.1)), arrayWithConstant(3072, toFloat32(0.1)),"
            f" '{model}', 3072, {version}, toDateTime(0), toDateTime(0), toDateTime(0), 'sha',"
            f" {7 if ns == _SHADOW else 0}, [{label}]"
        )

    setup = [
        *clickhouse_local.EMBEDDINGS,
        put("same", 300),
        put("again", 300),
        put("again", 400),
        put("private", 300, scope="private"),
        put("other", 300, model="m2"),
        put("removed", 300, label="'gone'"),
        put("elsewhere", 300, ns="n2"),
        put("shadowed", 300, ns=_SHADOW),
        put("unasked", 300),
    ]
    asked = ("same", "again", "private", "other", "removed", "elsewhere", "shadowed")
    pairs = [(key, 300) for key in asked]
    sql, params = store.shared_stored_vectors("o", "m", [0.1] * 3072, pairs, label=_SHADOWED)
    rows = clickhouse_local.run(setup, sql, params)
    assert sorted((r["memory_key"], round(float(r["value_distance"]), 2)) for r in rows) == [
        ("same", 0.0),
        ("shadowed", 0.0),
    ]


def _embeddings(agent: str, user: str, key: str, scope: str, rows: int) -> str:
    """`rows` rows of `loom.memory_embeddings` at version 300, from `numbers(rows)`: the
    SQL expressions `user` and `key` may read the row's `number`."""
    return (
        "INSERT INTO loom.memory_embeddings (org, namespace, agent, user_id, session_id,"
        " memory_key, memory_type, scope, content_excerpt, embedding, memory_key_embedding,"
        " embedding_model, embedding_dim, version, valid_at, created_at,"
        " last_reinforced_at, content_sha256)"
        f" SELECT 'o', 'n', '{agent}', {user}, '-', {key}, 'semantic', '{scope}', 'text',"
        " arrayWithConstant(3072, toFloat32(0.1)), arrayWithConstant(3072, toFloat32(0.1)),"
        f" 'm', 3072, 300, toDateTime(0), toDateTime(0), toDateTime(0), 'sha' FROM numbers({rows})"
    )


@pytest.mark.skipif(clickhouse_local.CLICKHOUSE is None, reason="clickhouse binary not installed")
def test_the_stored_vectors_reads_pass_by_the_granules_of_other_users(tmp_path: Path) -> None:
    """On clickhouse-local: 2,000 shared copies and the private rows of 8,000 users, one
    each. The users' rows sort into granules whose identity varies, which a read that
    leaves the identity open cannot pass by its key test. The shared read fixes the
    shared identity, scope and model, and the private read each key's identity, so each
    reads under 3,000 rows. Fails when the shared read narrows by org, namespace and scope
    alone, as the shared vector leg does: that reads over 9,000 rows here."""
    shared = store.SHARED_IDENTITY[0]
    ch = clickhouse_local.KeptCH(
        tmp_path,
        *clickhouse_local.EMBEDDINGS,
        _embeddings(shared, "'-'", "concat('s', toString(number))", "shared", 2000),
        _embeddings("b", "concat('u', toString(number))", "'k'", "private", 8000),
    )
    pairs = [(f"s{i}", 300) for i in (17, 900, 1900)]
    sql, params = store.shared_stored_vectors("o", "m", [0.1] * 3072, pairs, label=_LABEL)
    assert ch.rows_read(sql, params) < 3000
    held: list[tuple[KeyId, str, list[str]]] = [
        (("b", f"u{i}", "-", "k"), "sha", []) for i in (17, 4000, 7900)
    ]
    sql, params = store.stored_vectors("o", "m", [0.1] * 3072, held, label=_LABEL)
    assert ch.rows_read(sql, params) < 3000


def test_the_words_leg_reads_the_text_of_the_versions_of_the_set() -> None:
    as_of = _as_of()
    sql, params = store.words_leg(as_of, "length(content_excerpt)", 60, label=_LABEL)
    assert "arrayPushBack(applies_when, value_preview)" in sql and "loom.memory_versions" in sql
    assert "loom.memory_embeddings" not in sql and "loom.memory " not in sql
    assert "score > 0" in sql and "ORDER BY score DESC" in sql
    assert params["k"] == as_of.params["k"] and params["leg_limit"] == 60
    # The text is read from the head version under the whole condition.
    assert "(namespace = {ls_t0:String})" in sql and params["ls_t0"] == "n"


def test_the_words_leg_filters_its_score_one_level_above_the_alias() -> None:
    """The filter `score > 0` reads the column of the block below it. Fails when the
    alias and the filter share a level, the shape in which ClickHouse resolves a filter
    against the alias before a column of the same name."""
    from tests.unit.test_sql_alias_shadow import _split_subqueries, shadowed_aliases

    sql, _ = store.words_leg(_as_of(), "length(e.content_excerpt)", 60, label=_LABEL)
    assert shadowed_aliases(sql) == []
    outer, scored, *_ = _split_subqueries(sql)
    assert "AS score" not in outer and "WHERE score > 0" in outer
    assert "LIMIT 1 BY" in outer and "LIMIT {leg_limit:UInt32}" in outer
    assert "(length(e.content_excerpt)) AS score" in scored and "WHERE" not in scored


# ------------------------------------------------------------------ the per-key cap

VERSION = INSTANTS.record_ns - 1
OTHER = ("a", "-", "-", "other")


def _session_rows(dates: Sequence[datetime | None]) -> list[tuple[KeyId, MemoryRow]]:
    """One row of the key `k` a session, in rank order, each valid from its date. A row
    with no date carries the epoch an unset date reads as."""
    kept: list[tuple[KeyId, MemoryRow]] = []
    for n, valid_at in enumerate(dates, 1):
        cols: dict[str, Any] = {"session_id": f"s{n}", "valid_at": valid_at}
        if valid_at is None:
            cols["created_at"] = datetime(1970, 1, 1)
        kept.append((("a", "-", f"s{n}", "k"), _row(VERSION, **cols)))
    return kept


def _scores(kept: Sequence[tuple[KeyId, MemoryRow]]) -> dict[KeyId, float]:
    return {key: 1.0 / (60 + rank) for rank, (key, _) in enumerate(kept, 1)}


def _days(count: int) -> list[datetime | None]:
    return [NOW - timedelta(days=30 - day) for day in range(1, count + 1)]


def test_the_cap_keeps_a_keys_best_ranked_rows_and_seats_its_newest() -> None:
    """Five sessions wrote one key and rank oldest first, with another key's row fourth.
    The key keeps three rows: its two best-ranked, then its newest in the third's place
    with that place's score and the three components that say so. Fails when the rows
    the rule keeps are served in fused order alone: the key then holds five places."""
    kept = _session_rows(_days(5))
    kept.insert(3, (OTHER, _row(VERSION, memory_key="other")))
    scores = _scores(kept)
    s1, s2, s3, _other, _s4, s5 = (key for key, _ in kept)
    seats = past_time.seats("ns", kept, scores, 3)
    assert list(seats) == [s1, s2, s5, OTHER]
    assert seats[s5].rank_score == scores[s3]
    assert seats[s5].score_components == {
        "newest_of_key": 1.0,
        "newest_of_key_lift": scores[s3] - scores[s5],
        "rank_score": scores[s3],
    }
    for key in (s1, s2, OTHER):
        assert seats[key].rank_score == scores[key] and seats[key].score_components == {}


def test_the_cap_counts_the_replaced_rows_of_a_key_apart() -> None:
    """Two sessions' rows of one key were replaced and outrank the one that held. Fails when
    a cap of one leaves the row that held out of a search that asks for replaced facts."""
    replaced = {"status": "superseded"}
    rows = _session_rows(_days(3))
    kept = [*((key, row.model_copy(update=replaced)) for key, row in rows[:2]), rows[2]]
    seats = past_time.seats("ns", kept, _scores(kept), 1)
    assert list(seats) == [kept[0][0], kept[2][0]]


def test_a_cap_of_zero_keeps_every_row() -> None:
    kept = _session_rows(_days(5))
    seats = past_time.seats("ns", kept, _scores(kept), 0)
    assert list(seats) == [key for key, _ in kept]
    assert all(seat.score_components == {} for seat in seats.values())


def test_a_key_with_no_date_is_capped_by_rank_alone() -> None:
    """No row of the key carries a date, so none is its newest: the three best-ranked
    are kept, each with its own score."""
    kept = _session_rows([None] * 5)
    scores = _scores(kept)
    seats = past_time.seats("ns", kept, scores, 3)
    assert list(seats) == [key for key, _ in kept[:3]]
    assert all(seat.rank_score == scores[key] for key, seat in seats.items())
    assert all(seat.score_components == {} for seat in seats.values())


def _sessions_held(
    monkeypatch: pytest.MonkeyPatch, kept: Sequence[tuple[KeyId, MemoryRow]]
) -> list[tuple[KeyId, int]]:
    """A namespace whose history holds `kept`, which the vector leg returns in that
    order; each version read with its text is appended to the list returned."""
    _one_key_held(monkeypatch, _Embedder(fails=False))
    rows = dict(kept)
    read: list[tuple[KeyId, int]] = []

    async def _versions_at(*_a: Any, **_k: Any) -> dict[KeyId, list[MemoryRow]]:
        return {key: [row] for key, row in rows.items()}

    async def _bounds_and_heads(*_a: Any, **_k: Any) -> Any:
        return (
            {key: {rows[key].namespace: _bounds(VERSION)} for key in rows},
            {key: {rows[key].namespace: _head(VERSION)} for key in rows},
            None,
        )

    async def _version_rows(
        _org: str, _ns: str, versions: Sequence[tuple[KeyId, int]], **_k: Any
    ) -> dict[tuple[KeyId, int], MemoryRow]:
        read.extend(versions)
        return {(key, version): rows[key] for key, version in versions}

    async def _candidates(sql: str, params: dict[str, Any], measure: str) -> list[Candidate]:
        if measure != "value_distance":
            return []
        return [Candidate(key, "abc", 0.1 * rank) for rank, key in enumerate(rows, 1)]

    monkeypatch.setattr(reads.store, "versions_at", _versions_at)
    monkeypatch.setattr(reads.store, "bounds_and_heads", _bounds_and_heads)
    monkeypatch.setattr(reads.store, "version_rows", _version_rows)
    monkeypatch.setattr(store, "candidates", _candidates)
    return read


async def test_historical_snippets_share_the_whole_value_scan_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    value = "Preamble. " * 7_000 + "Use retry_delay."
    kept = [
        (key, row.model_copy(update={"value": value, "tags": ["kind:summary"]}))
        for key, row in _session_rows(_days(2))
    ]
    _sessions_held(monkeypatch, kept)
    asked = MemorySearchInput(
        org="o",
        namespace="ns",
        agent="a",
        query="retry_delay",
        top_k=2,
        known_as_of=NOW,
        snippet_chars=80,
        short_summaries=True,
    )
    with degradations.unit():
        out = await past_time.search_at(asked, INSTANTS)
    first, second = out.results
    assert "Use retry_delay." in first.content_excerpt
    assert second.content_excerpt == value[:79] + "…"
    assert all(hit.body_truncated and hit.next.startswith("memory.get(") for hit in out.results)
    assert all(f'version="{hit.version}"' in hit.next for hit in out.results)


async def test_a_row_the_cap_leaves_out_is_not_read_and_leaves_no_record(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Five sessions wrote one key; another key ranks last. A search for three rows
    serves the key's two best-ranked rows and its newest in the third's place. The two
    rows the cap leaves out are not read with their text, get no receipt and are not in
    the exposure row; the other key, past `top_k`, is not either. The count is of the
    six candidates the rule kept. Fails when the cap is applied to the hits after the
    guards: every row of the key is then read with its text."""
    from server.memory.app import read_receipts
    from server.settings import settings

    kept = [*_session_rows(_days(5)), (OTHER, _row(VERSION, memory_key="other"))]
    s1, s2, _s3, _s4, s5, _other = (key for key, _ in kept)
    read = _sessions_held(monkeypatch, kept)
    receipts: list[str] = []
    exposed: list[str] = []
    monkeypatch.setattr(settings, "memory_search_per_key_cap", 3)
    monkeypatch.setattr(read_receipts, "note_row", lambda row: receipts.append(row.session_id))
    monkeypatch.setattr(
        past_time, "_schedule_exposure", lambda _i, hits: exposed.extend(h.session_id for h in hits)
    )
    asked = MemorySearchInput(org="o", namespace="ns", agent="a", query="where is it", top_k=3)
    with degradations.unit():
        out = await past_time.search_at(asked, INSTANTS)
    served = ["s1", "s2", "s5"]
    assert [h.session_id for h in out.results] == served
    assert sorted(read) == sorted((key, VERSION) for key in (s1, s2, s5))
    assert receipts == served and exposed == served
    newest = out.results[2]
    assert newest.rank_score == pytest.approx(1 / 63)
    assert newest.score_components["newest_of_key"] == 1.0
    assert newest.score_components["rank_score"] == newest.rank_score
    assert newest.score_components["newest_of_key_lift"] == pytest.approx(1 / 63 - 1 / 65)
    assert [h.score_components for h in out.results[:2]] == [{}, {}]
    assert out.candidates_total == 6
    assert out.coverage is not None and out.coverage.complete is True


async def test_a_query_that_counts_is_served_every_row_of_a_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An aggregational query reads every row of a key, as it does with no time field."""
    from server.settings import settings

    _sessions_held(monkeypatch, _session_rows(_days(5)))
    monkeypatch.setattr(settings, "memory_search_per_key_cap", 3)
    asked = MemorySearchInput(
        org="o", namespace="ns", agent="a", query="how many cities did I visit", top_k=5
    )
    with degradations.unit():
        out = await past_time.search_at(asked, INSTANTS)
    assert [h.session_id for h in out.results] == ["s1", "s2", "s3", "s4", "s5"]


@pytest.mark.parametrize("explain", [None, False, True])
async def test_a_past_time_hit_sends_its_ranking_terms_only_under_explain(
    monkeypatch: pytest.MonkeyPatch, explain: bool | None
) -> None:
    """The newest row the cap seats carries the components that say so. They and the
    explanation ride the wire only under `explain: true`, as with no time field; the hit
    in process keeps them. Fails when the search at another time serves its hits
    unelided."""
    from server.settings import settings

    _sessions_held(monkeypatch, _session_rows(_days(5)))
    monkeypatch.setattr(settings, "memory_search_per_key_cap", 3)
    sent = {} if explain is None else {"explain": explain}
    asked = MemorySearchInput(
        org="o", namespace="ns", agent="a", query="where is it", top_k=3, **sent
    )
    with degradations.unit():
        out = await past_time.search_at(asked, INSTANTS)
    assert out.results[2].score_components["newest_of_key"] == 1.0
    newest = out.model_dump(mode="json")["results"][2]
    if explain:
        assert newest["score_components"]["newest_of_key"] == 1.0 and "explanation" in newest
    else:
        assert "score_components" not in newest and "explanation" not in newest


@pytest.mark.parametrize("include_tags", [True, False])
async def test_a_hit_without_its_text_carries_no_field_a_read_by_key_serves_only_with_it(
    monkeypatch: pytest.MonkeyPatch, include_tags: bool
) -> None:
    """A hit whose text matches a deletion is served without it, with `temporal_anchor`,
    `temporal_confidence`, `valid_at`, `source_resource_id` and `verified` at their
    defaults and no tag, on the wire or for a later stage, which reads it as a row of no
    kind; its `valid_from` and `valid_basis` stay, as on the marker of a read by key. A
    hit served with its text carries each, and no hit lists tags unasked. Fails when the
    hit without its text carries one of the first seven, or loses its `valid_from`."""
    named = NOW - timedelta(days=40)
    about = {
        "tags": ["team:support", "attribute:a", "kind:runbook"],
        "temporal_anchor": named,
        "temporal_confidence": 0.8,
        "source_resource_id": "doc-1",
        "verified_by": "human:reviewer",
        "verified_sha256": "abc",
    }
    stated = _days(2)
    kept = [(key, row.model_copy(update=about)) for key, row in _session_rows(stated)]
    _sessions_held(monkeypatch, kept)

    async def _first_refused(_org: str, _ns: str, answers: dict[Any, Any], _sized: Any) -> set[Any]:
        return set(list(answers)[:1])

    monkeypatch.setattr(reads, "_refused", _first_refused)
    asked = MemorySearchInput(
        org="o", namespace="ns", agent="a", query="where is it", top_k=2, include_tags=include_tags
    )
    with degradations.unit():
        out = await past_time.search_at(asked, INSTANTS)
    hits = {h.withheld: h for h in out.results}
    assert set(hits) == {"refused", None}
    without, served = hits["refused"], hits[None]
    assert (without.content_excerpt, bool(served.content_excerpt)) == ("", True)
    assert (without.temporal_anchor, served.temporal_anchor) == ("", named.isoformat())
    assert (without.temporal_confidence, served.temporal_confidence) == (0.0, 0.8)
    assert stated[1] is not None
    assert stated[0] is not None
    assert (without.valid_at, served.valid_at) == ("", stated[1].isoformat())
    assert (without.valid_from, without.valid_basis) == (stated[0], "stated")
    assert (without.source_resource_id, served.source_resource_id) == ("", "doc-1")
    assert (without.verified, served.verified) == (False, True)
    assert (without._row_tags, served._row_tags) == ((), tuple(about["tags"]))
    runbooks = kind_tags(["runbook"])
    assert (of_kind(without, runbooks), of_kind(served, runbooks)) == (False, True)
    sent = next(h for h in out.model_dump(mode="json")["results"] if h["withheld"])
    if include_tags:
        assert (without.tags, served.tags, sent["tags"]) == ([], about["tags"], [])
    else:
        assert (without.tags, served.tags) == (None, None) and "tags" not in sent


async def test_the_guards_serve_what_the_chooser_names_and_count_what_the_rule_kept(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The chooser is handed the candidates the rule kept, in rank order, each with the
    version judged. The guards serve the first `limit` of the keys it returns, in its
    order, read the text of those alone, and count every kept candidate."""
    kept = _session_rows(_days(4))
    read = _sessions_held(monkeypatch, kept)
    handed: list[tuple[KeyId, MemoryRow]] = []

    def choose(candidates: Sequence[tuple[KeyId, MemoryRow]]) -> list[KeyId]:
        handed.extend(candidates)
        return [key for key, _ in reversed(candidates)][:3]

    served = ("active", "conflicted")
    ranked = await reads.read_ranked(
        "o",
        "ns",
        INSTANTS,
        [(key, "abc", ()) for key, _ in kept],
        limit=2,
        stated_dates_only=False,
        rule=reads.ReadRule(served, served, expiry_applies=True, ends_apply=True),
        matches=lambda _row: True,
        choose=choose,
        horizon_s=None,
    )
    assert handed == kept
    assert list(ranked.served) == [kept[3][0], kept[2][0]]
    assert sorted(read) == sorted((key, VERSION) for key in ranked.served)
    assert ranked.pool == 4


def _user_rows(users: Sequence[str]) -> list[tuple[KeyId, MemoryRow]]:
    """One key a user, `k1` upward in rank order."""
    return [
        (("a", user, "-", f"k{n}"), _row(VERSION, user_id=user, memory_key=f"k{n}"))
        for n, user in enumerate(users, 1)
    ]


def _guards_see(
    monkeypatch: pytest.MonkeyPatch,
    kept: Sequence[tuple[KeyId, MemoryRow]],
    *,
    erased: Sequence[str] = (),
    gone: Sequence[str] = (),
    whole: bool = False,
) -> list[list[str]]:
    """A namespace whose history holds `kept`, which the vector leg returns in that
    order, as the guards find it after the legs ran: the erasure ledger names the users
    in `erased`, and with `whole` the namespace; the versions of the keys in `gone` have
    left the history. The keys of each read of text are appended to the list returned,
    and `ledger` for each read of the ledger."""
    _sessions_held(monkeypatch, kept)
    rows = dict(kept)
    sent: list[list[str]] = []

    async def _version_rows(
        _org: str, _ns: str, versions: Sequence[tuple[KeyId, int]], **_k: Any
    ) -> dict[tuple[KeyId, int], MemoryRow]:
        sent.append([key[3] for key, _ in versions])
        return {(key, v): rows[key] for key, v in versions if key[3] not in gone}

    async def _ledger(_org: str, _ns: str, _since: int, _margin: int, probes: Any) -> Any:
        sent.append(["ledger"])
        reaching = [("user_id", user) for user in erased]
        return reaching + [("namespace", "ns")] * whole, [[] for _ in probes]

    monkeypatch.setattr(reads.store, "version_rows", _version_rows)
    monkeypatch.setattr(reads.store, "ledger_and_sizes", _ledger)
    return sent


@pytest.mark.parametrize("held", [{"erased": ["u1"]}, {"gone": ["k1"]}], ids=["fenced", "gone"])
async def test_a_chosen_row_the_guards_drop_gives_its_place_to_the_next_kept(
    monkeypatch: pytest.MonkeyPatch, held: dict[str, Any]
) -> None:
    """Three rows match a search for two. After the legs ranked them the guards drop the
    best-ranked: an erasure of its user reached the ledger, or its version left the
    history. The search answers the two others in rank order, counts the two, lists no
    gap and names the dropped key nowhere. Fails when the chosen rows are not replaced:
    the answer is then one hit, with no gap, while a third row matches."""
    sent = _guards_see(monkeypatch, _user_rows(["u1", "-", "-"]), **held)
    asked = MemorySearchInput(org="o", namespace="ns", agent="a", query="where is it", top_k=2)
    with degradations.unit():
        out = await past_time.search_at(asked, INSTANTS)
    assert [h.memory_key for h in out.results] == ["k2", "k3"]
    assert out.candidates_total == 2
    assert out.coverage is not None and out.coverage.complete is True
    assert _gaps(out) == []
    assert "k1" not in out.model_dump_json()
    assert sent == [["k1", "k2"], ["ledger"], ["k3"], ["ledger"]]


async def test_a_search_whose_chosen_rows_are_all_served_reads_the_guards_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Three rows match a search for two and the guards drop none: one read of the text
    of the two chosen rows and one read of the ledger. Fails when the rows past `top_k`
    are read in case a chosen one is dropped."""
    sent = _guards_see(monkeypatch, _user_rows(["u1", "-", "-"]))
    asked = MemorySearchInput(org="o", namespace="ns", agent="a", query="where is it", top_k=2)
    with degradations.unit():
        out = await past_time.search_at(asked, INSTANTS)
    assert [h.memory_key for h in out.results] == ["k1", "k2"]
    assert out.candidates_total == 3
    assert sent == [["k1", "k2"], ["ledger"]]


async def _two_of(kept: Sequence[tuple[KeyId, MemoryRow]]) -> reads.RankedRead:
    """The guards over `kept`, every row a candidate, for a search that serves two."""
    served = ("active", "conflicted")
    return await reads.read_ranked(
        "o",
        "ns",
        INSTANTS,
        [(key, "abc", ()) for key, _ in kept],
        limit=2,
        stated_dates_only=False,
        rule=reads.ReadRule(served, served, expiry_applies=True, ends_apply=True),
        matches=lambda _row: True,
        horizon_s=None,
    )


async def test_the_guards_are_read_once_more_over_at_most_limit_rows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Five rows match a search for two and the versions of the first, the third and
    the fourth have left the history. The guards drop the first chosen row, then both
    rows of the one further read, which names the next two rows and no more: the fifth
    row is not read and the answer is one hit. The pool is the five less the three
    dropped. Fails when the search reads on until `top_k` rows are served: the
    statements of one request then grow with the rows the guards drop."""
    kept = _user_rows(["-"] * 5)
    sent = _guards_see(monkeypatch, kept, gone=["k1", "k3", "k4"])
    ranked = await _two_of(kept)
    assert [key[3] for key in ranked.served] == ["k2"]
    assert sent == [["k1", "k2"], ["ledger"], ["k3", "k4"], ["ledger"]]
    assert ranked.pool == 2


async def test_a_refill_passes_the_rows_the_fence_already_hides(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Six rows match a search for two and an erasure reaches the user of the first,
    the third, the fourth and the fifth. The fence the first read found drops the first
    row; the further read names the sixth row alone, which takes the empty place, and
    reads no text of the user's other rows. Fails when the further read names the next
    two rows whoever wrote them: both are dropped and the answer is one hit."""
    kept = _user_rows(["u1", "-", "u1", "u1", "u1", "-"])
    sent = _guards_see(monkeypatch, kept, erased=["u1"])
    ranked = await _two_of(kept)
    assert [key[3] for key in ranked.served] == ["k2", "k6"]
    assert sent == [["k1", "k2"], ["ledger"], ["k6"], ["ledger"]]


async def test_a_further_read_whose_ledger_fails_fails_the_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The guards drop a chosen row and the ledger cannot be read after the text of the
    rows that would take its place: the request fails. Fails when the rows of the first
    read are answered alone, or the further rows are served under no fence."""
    kept = _user_rows(["u1", "-", "-"])
    sent = _guards_see(monkeypatch, kept, erased=["u1"])
    ledger = reads.store.ledger_and_sizes

    async def _down_after_the_first(*args: Any) -> Any:
        if ["ledger"] in sent:
            raise RuntimeError("ledger down")
        return await ledger(*args)

    monkeypatch.setattr(reads.store, "ledger_and_sizes", _down_after_the_first)
    with pytest.raises(RuntimeError, match="ledger down"):
        await _two_of(kept)
    assert sent == [["k1", "k2"], ["ledger"], ["k3"]]


async def test_a_namespace_under_erasure_is_not_read_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Three rows match a search for two while an erasure may reach the whole namespace.
    The guards drop both chosen rows and the third is not read: the fence that dropped
    them drops it too. Fails when the search reads the next rows: two statements that
    can serve nothing."""
    sent = _guards_see(monkeypatch, _user_rows(["u1", "-", "-"]), whole=True)
    asked = MemorySearchInput(org="o", namespace="ns", agent="a", query="where is it", top_k=2)
    with degradations.unit():
        out = await past_time.search_at(asked, INSTANTS)
    assert out.results == [] and _gaps(out) == []
    assert sent == [["k1", "k2"], ["ledger"]]


async def test_a_refill_serves_no_more_than_the_places_the_guards_emptied(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Four rows match a search for two and the guards drop the first. The further read
    names the next two; the first of them takes the empty place and the other, which the
    guards keep too, is no hit and stays in the pool. Fails when every row of the
    further read is served: the answer then holds more than `top_k` rows."""
    kept = _user_rows(["u1", "-", "-", "-"])
    sent = _guards_see(monkeypatch, kept, erased=["u1"])
    ranked = await _two_of(kept)
    assert [key[3] for key in ranked.served] == ["k2", "k3"]
    assert sent == [["k1", "k2"], ["ledger"], ["k3", "k4"], ["ledger"]]
    assert ranked.pool == 3


def _copies_held(
    monkeypatch: pytest.MonkeyPatch,
    count: int = 0,
    *,
    gone: Sequence[str] = (),
    erasure: bool = False,
    embedder: _Embedder | None = None,
    best: float = 1.0,
    names: Sequence[str] = (),
) -> list[list[tuple[str, int]]]:
    """A namespace that holds one private key and shares `count` copies, `s00` upward, or
    the copies `names`. The words leg returns the copies in that order from the score
    `best` down: below the private key, whose score is 2, unless `best` is above it. The
    history serves no row of the copies in `gone`: it no longer holds them, or a redaction
    scrubbed them. With `erasure` an unfinished erasure may reach the namespace. The pairs
    each read of the copies' text asks for are appended to the list returned."""
    from server.erasure.app import ledger_reads

    _one_key_held(monkeypatch, embedder or _Embedder(fails=False))
    copies = {
        name: reads.SharedCopy(name, 300, "current", None)
        for name in (names or [f"s{n:02d}" for n in range(count)])
    }
    asked: list[list[tuple[str, int]]] = []

    async def _shared_at(*_a: Any) -> reads.SharedSet:
        return reads.SharedSet(copies, oldest=100)

    async def _shared_candidates(
        sql: str, params: dict[str, Any], pairs: Any, measure: str
    ) -> list[Candidate]:
        if measure != "score":
            return []
        ranked = [
            Candidate((*store.SHARED_IDENTITY, name), "", best - rank / 1000)
            for rank, name in enumerate(copies)
        ]
        return ranked[: int(params["leg_limit"])]

    async def _rows(
        _org: str, _ns: str, pairs: Sequence[tuple[str, int]], limit: int | None = None
    ) -> dict[tuple[str, int], dict[str, Any]]:
        asked.append(list(pairs))
        row = {
            "value": '"the plan ships in May"',
            "memory_type": "semantic",
            "promoted_by": "human:pat",
            "promoted_from": ["o/ns/a/u1/-/k"],
        }
        return {pair: row for pair in [p for p in pairs if p[0] not in gone][:limit]}

    async def _erasures(*_a: Any, **_k: Any) -> list[dict[str, Any]]:
        return [{"scope_type": "user_id", "scope_value": "u9"}] if erasure else []

    monkeypatch.setattr(reads, "shared_at", _shared_at)
    monkeypatch.setattr(store, "shared_candidates", _shared_candidates)
    monkeypatch.setattr(reads.store, "shared_rows", _rows)
    monkeypatch.setattr(ledger_reads, "unfinished_reaching", _erasures)
    monkeypatch.setattr(reads, "get_client", lambda: None)
    return asked


def _asked(**fields: Any) -> MemorySearchInput:
    return MemorySearchInput(
        org="o", namespace="ns", agent="a", query="when does it ship", **fields
    )


def _gaps(out: Any) -> list[tuple[str, str]]:
    return [(g.kind, g.reason) for g in out.coverage.gaps]


async def test_a_copy_the_history_no_longer_serves_gives_its_place_to_the_next_ranked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Five copies match and the history no longer serves the second. A search for three
    returns the first, the third and the fourth, reads the text of the ranked copies in
    one statement, and counts the four copies left. Fails when the first three ranked
    copies alone are read: the answer is then two hits, with no gap, while the fourth
    copy matches."""
    asked = _copies_held(monkeypatch, 5, gone=["s01"])
    with degradations.unit():
        out = await past_time.search_at(_asked(scope="shared", top_k=3), INSTANTS)
    assert [h.memory_key for h in out.results] == ["s00", "s02", "s03"]
    assert [[key for key, _ in pairs] for pairs in asked] == [["s00", "s01", "s02", "s03", "s04"]]
    assert out.candidates_total == 4
    assert out.coverage is not None and out.coverage.complete is True


@pytest.mark.parametrize("stored", [0.25, None])
async def test_a_copy_only_the_words_leg_returned_takes_its_texts_stored_vector(
    monkeypatch: pytest.MonkeyPatch, stored: float | None
) -> None:
    """Shared copies the words leg alone returns, the vector leg having ranked them past
    its limit: the stored vectors of the served copies alone are read, and a copy whose
    text has one is served at its similarity as a `vector` hit; with none it stays
    a `words` hit of similarity 0."""
    _copies_held(monkeypatch, 5)
    legs = store.candidates
    asked: list[list[tuple[str, int]]] = []

    async def _candidates(
        sql: str, params: dict[str, Any], measure: str, **_k: Any
    ) -> list[Candidate]:
        if "{keys:Array(String)}" in sql:
            asked.append(list(params["pairs"]))
            if stored is None:
                return []
            pairs = params["pairs"]
            return [Candidate((*store.SHARED_IDENTITY, key), "", stored) for key, _ in pairs]
        return await legs(sql, params, measure)

    monkeypatch.setattr(store, "candidates", _candidates)
    with degradations.unit():
        out = await past_time.search_at(_asked(scope="shared", top_k=2), INSTANTS)
    assert asked == [[("s00", 300), ("s01", 300)]]
    matched = ("words", 0.0) if stored is None else ("vector", 0.75)
    assert [(h.memory_key, h.matched_on, h.similarity) for h in out.results] == [
        ("s00", *matched),
        ("s01", *matched),
    ]


async def test_a_private_hit_and_a_shared_copy_of_one_key_take_each_its_own_stored_vector(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With the private scope the words leg alone returns the private key `k` and the
    namespace's shared copy of `k`, the vector legs having ranked both past their limit.
    Each is served at its own text's stored vector: the private hit from the read of the
    identity's versions, the copy from the read of the served copies. Fails when the two
    hits are split or matched by their key alone, which gives both one distance or reads
    the copy as a private version."""
    _copies_held(monkeypatch, names=["k"])
    shared_key = (*store.SHARED_IDENTITY, "k")
    read: list[tuple[str, Any]] = []

    async def _candidates(
        sql: str, params: dict[str, Any], measure: str, **_k: Any
    ) -> list[Candidate]:
        if "{held:Array" in sql:
            read.append(("held", params["held"]))
            return [Candidate(KEY, "abc", 0.2)]
        if "{keys:Array(String)}" in sql:
            read.append(("copies", params["pairs"]))
            return [Candidate(shared_key, "", 0.4)]
        return [] if measure == "value_distance" else [Candidate(KEY, "abc", 2.0)]

    monkeypatch.setattr(store, "candidates", _candidates)
    with degradations.unit():
        out = await past_time.search_at(_asked(), INSTANTS)
    assert read == [("held", [(*KEY, "abc", [])]), ("copies", [("k", 300)])]
    served = [
        (h.agent, h.user_id, h.session_id, h.memory_key, h.matched_on, h.similarity, h.distance)
        for h in out.results
    ]
    assert served == [(*KEY, "vector", 0.8, 0.2), (*shared_key, "vector", 0.6, 0.4)]


async def test_candidates_total_counts_the_ranked_shared_copies(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Thirty copies match a search for two: the pool is the thirty, beside the private
    key in the private scope, as the private candidates count the whole judged pool.
    Fails when the pool counts the shared hits, which `top_k` bounds."""
    _copies_held(monkeypatch, 30)
    with degradations.unit():
        alone = await past_time.search_at(_asked(scope="shared", top_k=2), INSTANTS)
        beside = await past_time.search_at(_asked(top_k=2), INSTANTS)
    assert [h.memory_key for h in alone.results] == ["s00", "s01"]
    assert alone.candidates_total == 30
    assert [h.memory_key for h in beside.results] == ["k", "s00"]
    assert beside.candidates_total == 31


async def test_cut_names_the_kind_whose_candidates_may_be_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The words leg over the shared copies returns as many as it may and the history
    serves three of the copies judged, so the answer is short of `top_k`: `cut` is a
    gap of the shared copies, and the private rows, whose legs returned one key, have
    none. Fails when one flag for every leg is listed on the memory."""
    gone = [f"s{n:02d}" for n in range(3, 60)]
    _copies_held(monkeypatch, 60, gone=gone)
    with degradations.unit():
        out = await past_time.search_at(_asked(top_k=10), INSTANTS)
    assert [h.memory_key for h in out.results] == ["k", "s00", "s01", "s02"]
    assert _gaps(out) == [("shared", "cut")]


async def test_an_embedder_that_fails_cuts_each_kind_it_ranks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With the embedder failing no vector leg ran, over the private rows or over the
    shared copies: `cut` is a gap of both."""
    _copies_held(monkeypatch, 2, embedder=_Embedder(fails=True))
    with degradations.unit():
        out = await past_time.search_at(_asked(top_k=10), INSTANTS)
    assert [h.memory_key for h in out.results] == ["k", "s00", "s01"]
    assert _gaps(out) == [("memory", "cut"), ("shared", "cut")]


@pytest.mark.parametrize("scope", ["private", "shared"])
async def test_a_fenced_namespace_answers_as_one_that_shares_nothing(
    monkeypatch: pytest.MonkeyPatch, scope: str
) -> None:
    """While an erasure may reach the namespace no shared copy is a hit, and the answer
    is that of a namespace that shares nothing: no gap and no copy in the pool, although
    the words leg over the copies was full and copies stayed unjudged. Fails when the
    full leg is listed as `cut`, or the unjudged copies are counted: either tells the
    caller that copies matched."""
    _copies_held(monkeypatch, 60, erasure=True)
    with degradations.unit():
        out = await past_time.search_at(_asked(scope=scope, top_k=10), INSTANTS)
    private = scope == "private"
    assert [h.memory_key for h in out.results] == (["k"] if private else [])
    assert _gaps(out) == [] and out.coverage.complete is True
    assert out.candidates_total == (1 if private else 0)
    assert [(k.kind, k.retained_from) for k in out.coverage.kinds if k.kind == "shared"] == [
        ("shared", None)
    ]


@pytest.mark.parametrize(
    ("held", "hits", "gaps", "pool"),
    [
        ({}, [f"s{n:02d}" for n in range(10)], [], 41),
        ({"erasure": True}, ["k"], [], 1),
        ({"gone": [f"s{n:02d}" for n in range(40)]}, ["k"], [("shared", "cut")], 11),
    ],
    ids=["served", "fenced", "gone"],
)
async def test_a_shared_copy_takes_no_judged_place_from_a_private_row(
    monkeypatch: pytest.MonkeyPatch,
    held: dict[str, Any],
    hits: list[str],
    gaps: list[tuple[str, str]],
    pool: int,
) -> None:
    """Forty copies outrank the one private key in a search by words for ten. Each kind
    is judged to its own reach, so the private key is judged behind them: the copies
    are the hits when the history serves them, and the private key is the hit when an
    erasure fences the copies or the history no longer serves them. Fenced, the answer
    lists no gap and counts the private key alone. Fails when one reach bounds both kinds:
    the copies fill it, the private key is never judged, and the answer is empty with
    `cut` listed on the memory."""
    _copies_held(monkeypatch, 40, best=3.0, **held)
    with degradations.unit():
        out = await past_time.search_at(_asked(top_k=10, search_mode="lexical"), INSTANTS)
    assert [h.memory_key for h in out.results] == hits
    assert _gaps(out) == gaps
    assert out.candidates_total == pool


async def test_an_unjudged_copy_that_outranks_the_hit_is_a_cut_of_the_shared_copies(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Forty copies outrank the one private key in a search by words for one, and the
    history no longer serves the 21 copies judged. The private key fills `top_k`, so
    the answer is not short, but the 22nd copy outranks it and was never judged: `cut`
    is a gap of the shared copies. Fails when `cut` is listed for a short answer alone:
    the block then reads complete while a copy that should be the hit is left out."""
    _copies_held(monkeypatch, 40, best=3.0, gone=[f"s{n:02d}" for n in range(21)])
    with degradations.unit():
        out = await past_time.search_at(_asked(top_k=1, search_mode="lexical"), INSTANTS)
    assert [h.memory_key for h in out.results] == ["k"]
    assert _gaps(out) == [("shared", "cut")]
    assert out.candidates_total == 20


async def test_an_unjudged_private_row_that_outranks_the_hit_is_a_cut_of_the_memory(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Twenty-one private candidates the history does not hold outrank the private key
    in a search by words for one, and two copies rank below it. The guards turn the 21
    judged candidates down and a copy fills `top_k`, but the private key outranks it
    and was never judged: `cut` is a gap of the memory. Fails when `cut` is listed for
    a short answer alone."""
    _copies_held(monkeypatch, 2)
    unheld = [Candidate(("a", "-", "-", f"p{n:02d}"), "abc", 5.0 - n / 1000) for n in range(21)]

    async def _candidates(sql: str, params: dict[str, Any], measure: str) -> list[Candidate]:
        return [*unheld, Candidate(KEY, "abc", 2.0)]

    monkeypatch.setattr(store, "candidates", _candidates)
    with degradations.unit():
        out = await past_time.search_at(_asked(top_k=1, search_mode="lexical"), INSTANTS)
    assert [h.memory_key for h in out.results] == ["s00"]
    assert _gaps(out) == [("memory", "cut")]


async def test_a_row_past_a_full_legs_limit_that_may_reach_the_hit_is_a_cut_of_the_memory(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """About a world time every candidate is judged. The words leg over the private
    rows returns as many candidates as it may, the guards turn each one down, and a
    copy that ranks below them fills `top_k`. A private row past the leg's limit may
    outrank the copy: `cut` is a gap of the memory. Fails when `cut` is listed for a
    short answer and for an unjudged candidate alone."""
    from server.core.past_time import Instants

    about = Instants(clock="world", record_ns=INSTANTS.record_ns, world=NOW - timedelta(days=90))
    _copies_held(monkeypatch, 1)
    asked = _asked(top_k=1, search_mode="lexical")
    limit = past_time._leg_limit(asked, about)
    unheld = [Candidate(("a", "-", "-", f"p{n:03d}"), "abc", 5.0 - n / 1000) for n in range(limit)]

    async def _candidates(sql: str, params: dict[str, Any], measure: str) -> list[Candidate]:
        return unheld

    monkeypatch.setattr(store, "candidates", _candidates)
    with degradations.unit():
        out = await past_time.search_at(asked, about)
    assert [h.memory_key for h in out.results] == ["s00"]
    assert ("memory", "cut") in _gaps(out) and ("shared", "cut") not in _gaps(out)


async def test_a_private_answer_that_fills_top_k_above_its_unjudged_rows_is_not_cut(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Sixty private rows match a search for three, as many as a leg returns: 23 are
    judged, the three best are the hits, and the unjudged rows and a row past the leg's
    limit rank below them, so no gap is listed."""
    kept = [
        (("a", "-", f"s{n:02d}", f"key-{n:02d}"), _row(VERSION, memory_key=f"key-{n:02d}"))
        for n in range(60)
    ]
    _sessions_held(monkeypatch, kept)
    with degradations.unit():
        out = await past_time.search_at(_asked(top_k=3), INSTANTS)
    assert [h.memory_key for h in out.results] == ["key-00", "key-01", "key-02"]
    assert _gaps(out) == [] and out.candidates_total == 60


@pytest.mark.parametrize(
    ("unseen", "score", "cuts"),
    [
        # A candidate past a full leg's limit can score what the last hit scores.
        ((0.5, None), 0.5, (True, False)),
        ((None, 0.5), 0.5, (False, True)),
        # The last hit outranks every candidate past the limit.
        ((0.5, 0.5), 0.51, (False, False)),
        ((None, None), 0.1, (False, False)),
    ],
)
def test_a_candidate_past_a_full_legs_limit_that_may_reach_the_hit_is_a_cut_of_its_kind(
    unseen: tuple[float | None, float | None], score: float, cuts: tuple[bool, bool]
) -> None:
    ranked = past_time._Ranked(
        [], [], unseen_private=unseen[0], unseen_shared=unseen[1], horizon_s=None
    )
    hit = past_time._MemorySearchHit.model_construct(rank_score=score)
    assert past_time._cuts(ranked, [hit], 1, False) == cuts


async def test_a_full_leg_or_an_unjudged_candidate_is_of_its_own_kind(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A leg that returned as many candidates as it may, and a candidate past the
    judged reach, mark the kind they are of: the private rows or the shared copies. A
    full leg's mark is the most a candidate past its limit scores from that leg: the
    term of the rank after the kind's last candidate."""
    names = [f"s{n:02d}" for n in range(60)]
    shared = reads.SharedSet({n: reads.SharedCopy(n, 300, "current", None) for n in names}, 100)
    copies = [
        Candidate((*store.SHARED_IDENTITY, n), "", 0.5 - i / 1000) for i, n in enumerate(names)
    ]
    rows = [Candidate(("a", "-", "-", f"p{n:02d}"), "sha", 2.0 - n / 1000) for n in range(60)]
    below = [replace(c, measure=c.measure - 1.9) for c in rows]
    found: dict[str, list[Candidate]] = {}

    async def _private_legs(*_a: Any) -> tuple[list[Candidate], list[Candidate], None]:
        return found.get("vector", []), found["private"], None

    async def _shared_legs(*_a: Any) -> tuple[list[Candidate], list[Candidate]]:
        return found.get("shared_vector", []), found["shared"]

    monkeypatch.setattr(past_time, "_legs", _private_legs)
    monkeypatch.setattr(past_time, "_shared_legs", _shared_legs)
    search, _ = past_time._search_set(_asked(), INSTANTS)

    prose = _asked(top_k=5)

    async def ranked(
        private: list[Candidate], copies: list[Candidate], asked: MemorySearchInput = prose
    ) -> past_time._Ranked:
        found.update(private=private, shared=copies)
        return await past_time._ranked(asked, INSTANTS, search, shared, None, "m", 0)

    async def full(private: list[Candidate], copies: list[Candidate]) -> tuple[bool, bool]:
        out = await ranked(private, copies)
        return (
            out.unseen_private is not None or bool(out.unjudged(shared=False)),
            out.unseen_shared is not None or bool(out.unjudged(shared=True)),
        )

    assert await full(rows[:3], copies[:3]) == (False, False)
    # 25 candidates of each kind are judged, whichever kind ranks first.
    assert await full(rows[:20], copies[:20]) == (False, False)
    assert await full(below[:40], copies[:3]) == (True, False)
    assert await full(rows[:40], copies[:3]) == (True, False)
    assert await full(rows[:3], copies[:40]) == (False, True)
    # A leg that is full, with every candidate of the other kind judged.
    assert await full(below, copies[:3]) == (True, False)
    assert await full(rows[:3], copies) == (False, True)
    assert await full(rows, copies) == (True, True)
    # Only a leg that is full sets what a candidate past its limit may score. The
    # words leg ranks the rows 1 to 60 and the copies after them.
    w_lex = past_time._rrf_lexical_weight(past_time._words_query(prose, "m"))
    out = await ranked(rows[:40], copies)
    assert (out.unseen_private, out.unseen_shared) == (None, w_lex / (60 + 101))
    out = await ranked(rows, copies)
    assert (out.unseen_private, out.unseen_shared) == (w_lex / (60 + 61), w_lex / (60 + 121))
    # A private row under the shared identity is no candidate: it fills the leg and
    # sets no score, whatever copy has its key.
    stray = Candidate((*store.SHARED_IDENTITY, "s59"), "sha", 0.0)
    out = await ranked([*rows[:59], stray], copies)
    assert out.unseen_private == w_lex / (60 + 60)
    # Both legs over the private rows are full and the copies rank first in each: 60
    # copies in the vector leg, which is full, and three in the words leg. Each term
    # carries its leg's weight, and the better one is kept: the words leg's for prose,
    # the vector leg's for a query shaped like code, whose words weigh less.
    found.update(vector=rows, shared_vector=[replace(c, measure=c.measure - 1) for c in copies])
    code = prose.model_copy(update={"query": "server/memory/app/past_time.py"})
    w_code = past_time._rrf_lexical_weight(past_time._words_query(code, "m"))
    assert w_code < 0.5 < w_lex == 1.0
    out = await ranked(below, copies[:3])
    assert (out.unseen_private, out.unseen_shared) == (1.0 / (60 + 64), 1.0 / (60 + 61))
    out = await ranked(below, copies[:3], code)
    assert (out.unseen_private, out.unseen_shared) == (1.0 / (60 + 121), 1.0 / (60 + 61))


def test_the_as_of_set_tests_every_tag_and_the_excluded_ones_on_the_head() -> None:
    from server.core.tag_sql import TagFilter

    as_of = _as_of(tag_filter=TagFilter(("a", "b"), "exact_all", ("wip",)))
    assert (
        "(hasAll(tags, {tags:Array(String)}) AND NOT hasAny(tags, {exclude_tags:Array(String)}))"
        in as_of.sql
    )
    assert as_of.params["tags"] == ["a", "b"] and as_of.params["exclude_tags"] == ["wip"]
    assert "tags" not in _as_of().params


def test_a_search_at_another_time_reads_the_hard_tag_filter_of_its_request() -> None:
    from server.core.tag_sql import TagFilter

    def tags_of(**fields: Any) -> TagFilter | None:
        search, _ = past_time._search_set(_input(**fields), INSTANTS)
        return search.tag_filter

    assert tags_of() is None
    assert tags_of(tags=["a", "b"], tags_every=True, exclude_tags=["wip"]) == TagFilter(
        ("a", "b"), "exact_all", ("wip",)
    )
    assert tags_of(tags=["a"], tags_soft=True, exclude_tags=["wip"]) == TagFilter(
        (), "exact_any", ("wip",)
    )
    search, _ = past_time._search_set(_input(tags=["a", "b"], exclude_tags=["wip"]), INSTANTS)
    matches = past_time._matches(search)
    assert matches(_row(1, tags=["a"]))
    assert not matches(_row(1, tags=["a", "wip"]))
    assert not matches(_row(1, tags=["c"]))
    every, _ = past_time._search_set(_input(tags=["a", "b"], tags_every=True), INSTANTS)
    assert past_time._matches(every)(_row(1, tags=["b", "a"]))
    assert not past_time._matches(every)(_row(1, tags=["a"]))


async def test_a_shared_copy_carries_no_tag_so_an_exclusion_keeps_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    held = reads.SharedSet({"s": reads.SharedCopy("s", 300, "current", None)}, oldest=100)

    async def _shared_at(*_a: Any) -> reads.SharedSet:
        return held

    monkeypatch.setattr(reads, "shared_at", _shared_at)

    async def shared(**fields: Any) -> reads.SharedSet:
        input = _input(**fields)
        search, _ = past_time._search_set(input, INSTANTS)
        return await past_time._shared_set(input, search, INSTANTS)

    assert await shared(exclude_tags=["wip"]) is held
    assert await shared(tags=["a"], tags_soft=True) is held
    assert not (await shared(tags=["a"])).copies
    assert not (await shared(tags=["a"], exclude_tags=["wip"])).copies
