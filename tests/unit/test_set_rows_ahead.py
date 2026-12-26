"""The rows behind a pooled memory.set chunk are read beside the chunk leg's stage 2:
stage 1 names the writers (`pool.set_chunk_writers`), `pool.SetRowsAhead` starts the read,
and the private-scope fold takes it up (`pool._set_chunk_rows`)."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from server.memory.app.retrieval import pool, search
from server.memory.app.retrieval.chunks import _search_memory_chunks
from server.memory.app.retrieval.pool import SetRows, SetRowsAhead, set_chunk_writers
from server.memory.domain.search_types import SearchHit, SearchQuery, _CHClient
from server.observability import degradations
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
    """The writers the chunk leg hands over, and how many statements had run by then."""

    def __init__(self, ch: StubCH) -> None:
        super().__init__()
        self.ch = ch
        self.started: list[tuple[set[pool.Writer], int]] = []

    def start(self, ch: _CHClient, q: SearchQuery, writers: set[pool.Writer]) -> None:
        self.started.append((writers, len(self.ch.query_all_calls)))


@pytest.mark.asyncio
async def test_stage_one_hands_its_set_chunk_writers_to_the_read_before_stage_two() -> None:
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
    select = ch.query_all_calls[0][0].split("FROM", 1)[0]
    assert "c.agent AS agent" in select and "c.user_id AS user_id" in select


def test_only_a_memory_set_chunk_with_a_parent_names_a_writer() -> None:
    rows = [
        _candidate("memory.set:lesson_a", 0, "lesson_a"),
        _candidate("memory.set:lesson_b", 2, ""),
        _candidate("s1", 0, "fact_b"),
    ]
    assert set_chunk_writers(rows) == {("bot", "u", "lesson_a")}


@pytest.mark.asyncio
async def test_the_read_starts_for_a_private_scope_with_writers_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    read: list[Any] = []

    async def counted(ch: Any, q: Any, writers: Any) -> SetRows:
        read.append(writers)
        return SetRows(frozenset(writers), [], {})

    monkeypatch.setattr(pool, "read_set_rows", counted)
    for q, writers in (
        (_q(scope="shared"), {("bot", "u", "lesson_a")}),
        (_q(scope="private"), set()),
    ):
        ahead = SetRowsAhead()
        ahead.start(StubCH(), q, writers)
        assert ahead.task is None
    ahead = SetRowsAhead()
    ahead.start(StubCH(), _q(scope="private"), {("bot", "u", "lesson_a")})
    assert ahead.task is not None and (await ahead.task).writers == {("bot", "u", "lesson_a")}
    assert read == [{("bot", "u", "lesson_a")}]


@pytest.mark.asyncio
@pytest.mark.parametrize("fails", [False, True])
async def test_a_read_the_fold_did_not_take_up_is_stopped_when_the_search_ends(
    monkeypatch: pytest.MonkeyPatch, fails: bool
) -> None:
    """No pooled set chunk, or a leg failed: the read is still running when the search
    ends, and the search stops it rather than leave its statement behind."""
    started: list[SetRowsAhead] = []

    async def never(ch: Any, q: Any, writers: Any) -> SetRows:
        await asyncio.Event().wait()
        raise AssertionError("unreachable")

    async def legs(
        ch: Any, q: Any, params: Any, rows_task: Any, ahead: SetRowsAhead
    ) -> tuple[list[Any], list[Any], list[Any], list[Any]]:
        await rows_task
        ahead.start(ch, q, {("bot", "u", "lesson_a")})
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

    async def ready(ch: Any, q: Any, writers: Any) -> SetRows:
        return SetRows(frozenset(writers), [], {})

    async def legs(
        ch: Any, q: Any, params: Any, rows_task: Any, ahead: SetRowsAhead
    ) -> tuple[list[Any], list[Any], list[Any], list[Any]]:
        await rows_task
        ahead.start(ch, q, {("bot", "u", "lesson_a")})
        return [], [], [], []

    async def finish(ch: Any, hits: Any, q: Any, set_rows: Any) -> list[SearchHit]:
        folded.append(await set_rows)
        return []

    monkeypatch.setattr(pool, "read_set_rows", ready)
    monkeypatch.setattr(search, "_gather_legs", legs)
    monkeypatch.setattr(search, "_finish_pool", finish)
    await search.vector_search(_q(scope="private"), ch=StubCH())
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
