"""memory.ask's own legs read ClickHouse after the search's page was checked: under
Postgres the finished pool keeps only the rows the authority still serves."""

from __future__ import annotations

import logging
from types import SimpleNamespace
from typing import Any

import pytest

from server.core import pg, request_work
from server.memory.api.models_search import MemorySearchInput, _MemorySearchHit
from server.memory.app.ask import completion, identifiers, pool
from server.memory.store import pg_memory
from server.settings import settings


def _row(key: str, version: int) -> dict[str, Any]:
    return {
        "agent": "a",
        "user_id": "-",
        "session_id": "-",
        "memory_key": key,
        "memory_type": "semantic",
        "content_excerpt": f"text of {key}",
        "created_at": "2026-09-01",
        "valid_at": "2026-09-01",
        "version": version,
    }


def _chunk() -> Any:
    return _MemorySearchHit(
        memory_key="chunk:s:0",
        memory_type="episodic",
        content_excerpt="a transcript line",
        distance=0.05,
        similarity=0.95,
        rank_score=0.95,
        source="chunk",
    )


def test_a_completion_hit_carries_the_row_it_was_read_from() -> None:
    (hit,) = completion._completion_hits([_row("k1", 5)], [], "facet completion")
    assert hit._row_identity == ("a", "-", "-") and hit.version == 5


def test_a_completion_hit_is_dated_by_its_valid_at_then_by_its_write() -> None:
    written = {"created_at": "2026-12-20 10:00:00"}
    dated = {**_row("k1", 5), **written, "valid_at": "2023-03-01 00:00:00"}
    undated = {**_row("k2", 5), **written, "valid_at": None}
    hits = completion._completion_hits([dated, undated], [], "bridge completion")
    assert [h.valid_at for h in hits] == ["2023-03-01 00:00:00", "2026-12-20 10:00:00"]
    assert [h.created_at for h in hits] == ["2026-12-20"] * 2


@pytest.mark.asyncio
async def test_an_injected_fact_carries_its_row_and_a_chunk_none(monkeypatch) -> None:
    import server.memory.store as memory_repo
    from server.settings import settings

    async def _facts(**_k: Any) -> list[dict[str, Any]]:
        return [_row("user_117831", 7)]

    async def _chunks(**_k: Any) -> list[dict[str, Any]]:
        chunk = {"memory_key": "chunk:s:0", "content_excerpt": "c", "created_at": "2026-09-02"}
        return [{**chunk, "parent_memory_key": ""}]  # a conversation's chunk names no parent

    class _Emb:
        async def embed(self, q: str) -> list[float]:
            return [0.1, 0.2]

    monkeypatch.setattr(memory_repo, "find_by_identifier", _facts)
    monkeypatch.setattr(memory_repo, "find_chunks_by_identifier", _chunks)
    monkeypatch.setattr(settings, "memory_ask_identifier_inject_chunks", 1)
    monkeypatch.setattr("server.embedding.get_embedder", lambda: _Emb())
    si = MemorySearchInput(org="o", namespace="n", agent="a", query="what is 117831")
    hits = await identifiers._inject_identifier_memories(si, ["117831"], [])
    by_key = {h.memory_key: h for h in hits}
    assert by_key["user_117831"]._row_identity == ("a", "-", "-")
    assert by_key["user_117831"].version == 7
    assert by_key["chunk:s:0"]._row_identity is None


def _label(label_set_id: int) -> dict[str, Any]:
    return {"label_set_id": label_set_id, "reach_removed": []}


@pytest.mark.asyncio
async def test_an_injected_labelled_row_is_recorded_where_it_is_stored(monkeypatch) -> None:
    """The identifier lookups read a readable derived shadow with the namespace: an
    injected fact and a chunk of a labelled row are each this answer's item in the shadow
    (a chunk as the memory it was cut from), and the window's note records the label set
    each lookup selected with the row, and the completion rows likewise."""
    import server.memory.store as memory_repo
    from server.memory.app.read_receipts import ask_items, note_window
    from server.settings import settings

    shadow = "n~derived"

    async def _facts(**_k: Any) -> list[dict[str, Any]]:
        return [{**_row("user_117831", 7), "namespace": shadow, **_label(3)}]

    async def _chunks(**_k: Any) -> list[dict[str, Any]]:
        chunk = {"memory_key": "chunk:s:0", "content_excerpt": "c", "created_at": "2026-09-02"}
        return [{**chunk, "namespace": shadow, "parent_memory_key": "user_117831", **_label(4)}]

    class _Emb:
        async def embed(self, q: str) -> list[float]:
            return [0.1, 0.2]

    monkeypatch.setattr(memory_repo, "find_by_identifier", _facts)
    monkeypatch.setattr(memory_repo, "find_chunks_by_identifier", _chunks)
    monkeypatch.setattr(settings, "memory_ask_identifier_inject_chunks", 1)
    monkeypatch.setattr("server.embedding.get_embedder", lambda: _Emb())
    si = MemorySearchInput(org="o", namespace="n", agent="a", query="what is 117831")
    hits = await identifiers._inject_identifier_memories(si, ["117831"], [])
    (completed,) = completion._completion_hits(
        [{**_row("k1", 5), "namespace": shadow, **_label(5)}], [], "facet completion"
    )
    with request_work.collect_served() as served:
        note_window("n", [*hits, completed])
    # The model's window can hold them past the answer's results: the run's record has each
    # row's own set, not every set the request reads in the shadow.
    assert served.label_sets == {(shadow, 3), (shadow, 4), (shadow, 5)}
    assert served.namespaces == {"n"} and not served.fallback_shadows
    out = SimpleNamespace(results=[*hits, completed], _knowledge_passages=[])
    items = {
        (i.namespace, i.key, i.version) for i in ask_items(SimpleNamespace(namespace="n"), out)
    }
    assert items == {(shadow, "user_117831", 7), (shadow, "user_117831", 0), (shadow, "k1", 5)}
    assert all(h.model_dump()["namespace"] != shadow for h in hits)


def test_a_window_hit_that_cannot_be_read_leaves_the_runs_record_unknown() -> None:
    """A hit of the model's window whose row cannot be read marks the run's record unknown
    (`Served.unknown`), on which the record refuses a bot that can write, and the note
    raises nothing: the answer is whole. Fails when the note lets the error through, or
    passes over the hit so that the record reads as if the whole window were noted."""
    from server.memory.app.read_receipts import note_window

    class _Unreadable:
        @property
        def parent_memory_key(self) -> str:
            raise RuntimeError("the hit holds no row")

    read = SimpleNamespace(memory_key="k1", parent_memory_key="", namespace="n")
    with request_work.collect_served() as served:
        note_window("n", [read])
    assert not served.unknown and served.namespaces == {"n"}
    with request_work.collect_served() as served:
        note_window("n", [read, _Unreadable()])
    assert served.unknown


_SET_7 = (7, ("finance#0:default_label",), ())


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("source", "label", "window", "shown"),
    [
        # An anchor-pool or key-match row: its leg reads no label columns.
        ("anchor", None, 15, "text of shadowed"),
        ("chunk", _SET_7, 15, "text of shadowed"),
        # Past the window: the model reads the row's key in the elision line.
        ("anchor", None, 2, "keys: shadowed"),
    ],
)
async def test_a_row_the_model_reads_past_the_answers_results_goes_to_the_runs_record(
    monkeypatch: pytest.MonkeyPatch, source: str, label: Any, window: int, shown: str
) -> None:
    """The ask's receipt names only its `results`, and the model reads more: its window and
    the key and date of each ranked row the window leaves out. A row of a derived shadow
    that the pool ranks past `top_k` goes to the run's record with the label set its leg
    read, or without one as its shadow's fallback, so a write the run makes next takes the
    label."""
    import server.memory.app.search as hsearch
    from server.memory.api.models_search import MemorySearchOutput
    from tests.unit.memory_ask_world import _hit, ask_memory, make_env

    env = make_env(monkeypatch)
    shadowed = _MemorySearchHit(
        memory_key="shadowed",
        memory_type="semantic",
        content_excerpt="text of shadowed",
        distance=0.2,
        similarity=0.8,
        rank_score=0.8,
        source=source,
    )
    shadowed._row_namespace = "ns~derived"
    shadowed._row_label = label

    async def search(search_input: Any) -> MemorySearchOutput:
        hits = [_hit("m1", "met Samantha at the beach"), _hit("m2", "likes hiking"), shadowed]
        return MemorySearchOutput(results=hits, embedding_model="fake-embed")

    monkeypatch.setattr(hsearch, "handle_memory_search", search)
    monkeypatch.setattr(settings, "memory_ask_context_memories", window)
    monkeypatch.setattr(settings, "memory_ask_recency_weight", 0.0)
    with request_work.collect_served() as served:
        out = await ask_memory(top_k=1)
    assert [r.memory_key for r in out.results] == ["m1"]
    assert shown in env.llm.synth_calls()[0][1]
    if label is None:
        assert "ns~derived" in served.fallback_shadows and not served.label_sets
    else:
        assert served.label_sets == {("ns~derived", 7)} and not served.fallback_shadows
        assert served.removals == {"finance#0"}
    assert served.namespaces == {"ns"}


@pytest.mark.asyncio
async def test_the_pool_keeps_only_what_the_authority_serves(monkeypatch) -> None:
    served, deleted = completion._completion_hits(
        [_row("k1", 5), _row("k2", 5)], [], "bridge completion"
    )
    asked: list[Any] = []

    async def _live(org: str, ids: list[Any]) -> tuple[set[Any], set[Any]]:
        asked.extend(ids)
        return {i for i in ids if i[4] == "k1"}, set()

    async def _chunk_heads(org: str, keys: list[Any]) -> tuple[dict[Any, Any], set[Any]]:
        return {}, set()

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg_memory, "live_versions", _live)
    monkeypatch.setattr(pg_memory, "chunk_heads", _chunk_heads)
    chunk = _chunk()
    si = SimpleNamespace(org="o", namespace="n")
    assert await pool._served_pool([served, deleted, chunk], si) == [served, chunk]
    assert sorted(asked) == [("n", "a", "-", "-", k, "semantic", 5, "") for k in ("k1", "k2")]


@pytest.mark.asyncio
async def test_a_row_whose_head_the_scope_leaves_out_is_dropped_unlogged(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Fails when the pool keeps a row of a key whose head the caller's label scope leaves
    out, or logs it as a row the authority no longer serves."""
    served, hidden = completion._completion_hits(
        [_row("k1", 5), _row("k2", 5)], [], "bridge completion"
    )

    async def _live(org: str, ids: list[Any]) -> tuple[set[Any], set[Any]]:
        return {i for i in ids if i[4] == "k1"}, {i for i in ids if i[4] == "k2"}

    async def _chunk_heads(org: str, keys: list[Any]) -> tuple[dict[Any, Any], set[Any]]:
        return {}, set()

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg_memory, "live_versions", _live)
    monkeypatch.setattr(pg_memory, "chunk_heads", _chunk_heads)
    si = SimpleNamespace(org="o", namespace="n")
    with caplog.at_level(logging.INFO, logger=pool.logger.name):
        assert await pool._served_pool([served, hidden], si) == [served]
    assert "no longer serves" not in caplog.text


@pytest.mark.asyncio
async def test_on_clickhouse_the_pool_is_left_as_it_is(monkeypatch) -> None:
    async def _never(*_a: Any) -> Any:
        raise AssertionError("Postgres is not read")

    monkeypatch.setattr(pg, "enabled", lambda: False)
    monkeypatch.setattr(pg_memory, "live_versions", _never)
    hits = completion._completion_hits([_row("k1", 5)], [], "facet completion")
    si = SimpleNamespace(org="o", namespace="n", as_of=None)
    assert await pool._served_pool(hits, si) == hits


@pytest.mark.asyncio
async def test_the_pool_is_checked_after_the_last_leg_that_adds_a_row(monkeypatch) -> None:
    from server.memory.app.ask import pipeline

    served, deleted = completion._completion_hits(
        [_row("k1", 5), _row("k2", 5)], [], "facet completion"
    )

    async def _retrieve(run: Any) -> None:
        run.ranked = [served]

    async def _widen(run: Any, **_k: Any) -> tuple[bool, bool, bool]:
        return False, False, False

    async def _nothing(run: Any, *_a: Any) -> None:
        return None

    async def _facets(run: Any) -> None:
        run.ranked.append(deleted)

    async def _belt(ranked: list[Any], search_input: Any) -> list[Any]:
        return ranked

    async def _live(org: str, ids: list[Any]) -> tuple[set[Any], set[Any]]:
        return {i for i in ids if i[4] == "k1"}, set()

    async def _chunk_heads(org: str, keys: list[Any]) -> tuple[dict[Any, Any], set[Any]]:
        return {}, set()

    for name, fake in {
        "_retrieve": _retrieve,
        "_widen_by_question": _widen,
        "_order_pool": _nothing,
        "_inject_named_evidence": _nothing,
        "_complete_options": _nothing,
        "_complete_bridges": _nothing,
        "_complete_facets": _facets,
        "_tag_belt": _belt,
    }.items():
        monkeypatch.setattr(pipeline, name, fake)
    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg_memory, "live_versions", _live)
    monkeypatch.setattr(pg_memory, "chunk_heads", _chunk_heads)
    run = SimpleNamespace(
        ranked=[],
        target_k=5,
        window=5,
        search_input=SimpleNamespace(org="o", namespace="n", as_of=None, reviewed_only=False),
        # The pool's marks read the ask's settings and its hold, as a real run carries them.
        settings=settings,
        held_out=True,
    )
    await pipeline._fill_pool(run, llm=None, llm_cheap=None, decompose=None)
    assert run.results == [served] and run.synth_pool == [served]
