"""The rows behind a pooled memory.set chunk are read beside the chunk leg's stage 2:
`pool.SetRowsAhead` starts the read for the writer keys of the set chunks among stage 1's
candidates (`pool.set_chunk_keys`), and the private-scope fold takes it up
(`pool._set_chunk_rows`)."""

from __future__ import annotations

import asyncio
from collections.abc import Iterable, Mapping
from typing import Any

import pytest

import server.core.ch as ch_mod
from server.core import pg, scan_slots
from server.memory.app.retrieval import pool, search
from server.memory.app.retrieval.chunks import _search_memory_chunks
from server.memory.app.retrieval.pool import SetRows, SetRowsAhead, set_chunk_keys
from server.memory.domain.search_types import SearchHit, SearchQuery, _CHClient
from server.memory.store import pg_memory
from server.observability import degradations
from tests.unit.test_chunk_leg_pg_heads import _head, _Heads
from tests.unit.test_memory_search_service import StubCH, _q


def _candidate(session: str, index: int, parent: str, user: str = "u") -> dict[str, Any]:
    return {
        "agent": "bot",
        "user_id": user,
        "session_id": session,
        "chunk_index": index,
        "parent_memory_key": parent,
        "distance": 0.1,
    }


LESSON_A = [_candidate("memory.set:lesson_a", 0, "lesson_a")]


def _set_chunk(user: str = "u") -> SearchHit:
    return SearchHit(
        memory_key="chunk:memory.set:lesson_a:0",
        memory_type="episodic",
        content_excerpt="t",
        distance=0.2,
        source="chunk",
        parent_memory_key="lesson_a",
        identity=("bot", user, "memory.set:lesson_a"),
        chunk_sha256="sha",
    )


class _Recorded(SetRowsAhead):
    """The writer keys the chunk leg hands over, and how many statements had run by then."""

    def __init__(self, ch: StubCH) -> None:
        super().__init__()
        self.ch = ch
        self.started: list[tuple[set[pool.WriterKey], int]] = []

    def start(self, ch: _CHClient, q: SearchQuery, candidates: Iterable[Mapping[str, Any]]) -> None:
        self.started.append((set_chunk_keys(candidates), len(self.ch.query_all_calls)))


@pytest.mark.asyncio
async def test_stage_one_hands_its_candidates_to_the_read_before_stage_two() -> None:
    ch = StubCH()
    ch.query_all_returns.append(
        [
            _candidate("memory.set:lesson_a", 0, "lesson_a"),
            _candidate("memory.set:lesson_a", 1, "lesson_a", user="v"),
            _candidate("s1", 3, "fact_b"),
        ]
    )
    ch.query_all_returns.append([])
    q = _q(entity_filter=[], query_text="replica lag", top_k=5)
    ahead = _Recorded(ch)
    await _search_memory_chunks(ch, q, {"q": q.query_vec}, ahead)
    assert ahead.started == [({("bot", "u", "lesson_a"), ("bot", "v", "lesson_a")}, 1)]
    assert len(ch.query_all_calls) == 2  # stage 2 ran after the hand-over


@pytest.mark.asyncio
async def test_under_postgres_the_read_takes_the_candidates_the_parent_heads_kept(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # a set chunk's session is not its row's, so its parent has no head and stays; this fake
    # gives writer v's set chunk a retired parent head, to show the read takes only the
    # candidates the heads kept
    monkeypatch.setattr(pg, "enabled", lambda: True)
    heads = _Heads(
        {
            ("bot", "v", "memory.set:lesson_b", "lesson_b"): _head("superseded"),
            ("bot", "u", "s1", "live"): _head(),
        }
    )
    monkeypatch.setattr(pg_memory, "parent_heads", heads)
    ch = StubCH()
    ch.query_all_returns.append(
        [
            _candidate("memory.set:lesson_a", 0, "lesson_a"),
            _candidate("memory.set:lesson_b", 0, "lesson_b", user="v"),
            _candidate("s1", 0, "live"),
        ]
    )
    ch.query_all_returns.append([])
    q = _q(entity_filter=[], query_text="replica lag", top_k=5)
    ahead = _Recorded(ch)
    await _search_memory_chunks(ch, q, {"q": q.query_vec}, ahead)
    assert len(heads.reads) == 1
    assert ahead.started == [({("bot", "u", "lesson_a")}, 1)]
    assert ch.query_all_calls[1][1]["cand_sess"] == ["memory.set:lesson_a", "s1"]


def test_only_a_memory_set_chunk_with_a_parent_names_a_writer_key() -> None:
    rows = [
        _candidate("memory.set:lesson_a", 0, "lesson_a"),
        _candidate("memory.set:lesson_b", 2, ""),
        _candidate("s1", 0, "fact_b"),
    ]
    assert set_chunk_keys(rows) == {("bot", "u", "lesson_a")}


@pytest.mark.asyncio
async def test_the_read_starts_for_a_private_scope_with_a_set_chunk_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    read: list[Any] = []

    async def counted(ch: Any, q: Any, keys: Any) -> SetRows:
        read.append(keys)
        return SetRows(frozenset(keys), [], {})

    monkeypatch.setattr(pool, "read_set_rows", counted)
    for q, candidates in (
        (_q(scope="shared"), LESSON_A),
        (_q(scope="private"), [_candidate("s1", 0, "fact_b")]),
    ):
        ahead = SetRowsAhead()
        ahead.start(StubCH(), q, candidates)
        assert ahead.task is None
    ahead = SetRowsAhead()
    ahead.start(StubCH(), _q(scope="private"), LESSON_A)
    assert ahead.task is not None and (await ahead.task).taken == {("bot", "u", "lesson_a")}
    assert read == [{("bot", "u", "lesson_a")}]


@pytest.mark.asyncio
async def test_the_read_keeps_the_blocks_of_the_search(monkeypatch: pytest.MonkeyPatch) -> None:
    """The read ends inside the search, so it runs in the search's blocks as the legs do:
    under a cut its statements are sent read-only, so ClickHouse stops one the search
    cancels, and under Postgres they count on the search's scan account."""
    seen: list[tuple[Any, Any]] = []

    async def read(ch: Any, q: Any, keys: Any) -> SetRows:
        readonly = ch_mod.statement_settings("SELECT 1").get("readonly")
        seen.append((readonly, scan_slots.current_account()))
        return SetRows(frozenset(keys), [], {})

    monkeypatch.setattr(pool, "read_set_rows", read)
    monkeypatch.setattr(pg, "enabled", lambda: True)
    ahead = SetRowsAhead()
    with ch_mod.stops_when_cut(), scan_slots.counting("o"):
        account = scan_slots.current_account()
        ahead.start(StubCH(), _q(scope="private"), LESSON_A)
        assert ahead.task is not None
        await ahead.task
    assert account is not None and seen == [(2, account)]


@pytest.mark.asyncio
@pytest.mark.parametrize("fails", [False, True])
async def test_a_read_the_fold_did_not_take_up_is_stopped_when_the_search_ends(
    monkeypatch: pytest.MonkeyPatch, fails: bool
) -> None:
    """No pooled set chunk, or a leg failed: the read is still running when the search
    ends, and the search cancels it rather than leave it running past the search."""
    started: list[SetRowsAhead] = []

    async def never(ch: Any, q: Any, keys: Any) -> SetRows:
        await asyncio.Event().wait()
        raise AssertionError("unreachable")

    async def legs(
        ch: Any, q: Any, params: Any, rows_task: Any, ahead: SetRowsAhead
    ) -> tuple[list[Any], list[Any], list[Any], list[Any]]:
        await rows_task
        ahead.start(ch, q, LESSON_A)
        started.append(ahead)
        if fails:
            raise RuntimeError("fact leg failed")
        return [], [], [], []

    monkeypatch.setattr(pool, "read_set_rows", never)
    monkeypatch.setattr(search, "_gather_legs", legs)
    if fails:
        with pytest.raises(RuntimeError, match="fact leg failed"):
            await search.vector_search(_q(scope="private"), ch=StubCH())
    else:
        assert await search.vector_search(_q(scope="private"), ch=StubCH()) == []
    (ahead,) = started
    assert ahead.task is not None and ahead.task.cancelled()


@pytest.mark.asyncio
async def test_the_read_the_chunk_leg_started_reaches_the_fold(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    folded: list[Any] = []

    async def ready(ch: Any, q: Any, keys: Any) -> SetRows:
        return SetRows(frozenset(keys), [], {})

    async def chunk_leg(ch: Any, q: Any, params: Any, ahead: SetRowsAhead) -> list[SearchHit]:
        ahead.start(ch, q, LESSON_A)
        return []

    async def finish(ch: Any, hits: Any, q: Any, set_rows: Any) -> list[SearchHit]:
        folded.append(await set_rows)
        return []

    monkeypatch.setattr(pool, "read_set_rows", ready)
    monkeypatch.setattr(search, "_search_memory_chunks", chunk_leg)
    monkeypatch.setattr(search, "_finish_pool", finish)
    await search.vector_search(_q(scope="private", execution_planes=["fact", "chunk"]), ch=StubCH())
    assert folded == [SetRows(frozenset({("bot", "u", "lesson_a")}), [], {})]


@pytest.mark.asyncio
async def test_a_failed_read_drops_every_set_chunk_of_the_pool_and_says_so(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    noted: list[str] = []
    monkeypatch.setattr(degradations, "partial", lambda op, reason, err=None: noted.append(reason))

    async def failed() -> SetRows:
        raise RuntimeError("read failed")

    ch = StubCH()
    assert await pool._set_chunk_rows(ch, _q(), [_set_chunk()], failed()) == {}
    assert noted == ["set_chunks_dropped"] and ch.query_all_calls == []
