"""The rows behind a pooled memory.set chunk are read beside the chunk leg's stage 2:
`pool.SetRowsAhead` starts the read for the writer keys of the set chunks among stage 1's
candidates (`pool.set_chunk_keys`), and the private-scope fold takes it up
(`pool._set_chunk_rows`)."""

from __future__ import annotations

import asyncio
from collections.abc import Iterable, Mapping
from dataclasses import replace
from typing import Any

import pytest

import server.core.ch as ch_mod
from server.core import naming, pg, scan_slots
from server.core.hashing import canonical_json, sha256_value
from server.core.label_scope import LabelScope
from server.memory.app.retrieval import pool, search
from server.memory.app.retrieval.chunks import _search_memory_chunks
from server.memory.app.retrieval.pool import SetRows, SetRowsAhead, set_chunk_keys
from server.memory.app.set_chunks import set_chunk_identities
from server.memory.domain.search_types import SearchHit, SearchQuery, _CHClient, row_key_of
from server.memory.store import pg_memory
from server.observability import degradations
from tests.unit.test_chunk_leg_pg_heads import _head, _Heads
from tests.unit.test_memory_search_service import StubCH, _q


def _candidate(session: str, index: int, parent: str, user: str = "u") -> dict[str, Any]:
    return {
        "namespace": "ns",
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
        row_namespace="ns",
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
            ("ns", "bot", "v", "memory.set:lesson_b", "lesson_b"): _head("superseded"),
            ("ns", "bot", "u", "s1", "live"): _head(),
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
@pytest.mark.parametrize("authority", ["clickhouse", "postgres"])
async def test_the_read_is_sent_read_only_on_the_searchs_account(
    monkeypatch: pytest.MonkeyPatch, authority: str
) -> None:
    """The read's statements are sent read-only, so ClickHouse stops one the search
    cancels, in a search that runs in no cut block too; under Postgres they count on the
    search's scan account, as the legs' do."""
    seen: list[tuple[Any, Any]] = []

    async def read(ch: Any, q: Any, keys: Any) -> SetRows:
        readonly = ch_mod.statement_settings("SELECT 1").get("readonly")
        seen.append((readonly, scan_slots.current_account()))
        return SetRows(frozenset(keys), [], {})

    monkeypatch.setattr(pool, "read_set_rows", read)
    monkeypatch.setattr(pg, "enabled", lambda: authority == "postgres")
    ahead = SetRowsAhead()
    with scan_slots.counting("o"):
        account = scan_slots.current_account()
        ahead.start(StubCH(), _q(scope="private"), LESSON_A)
        assert ahead.task is not None
        await ahead.task
    assert (account is None) == (authority == "clickhouse")
    assert seen == [(2, account)]
    assert ch_mod.statement_settings("SELECT 1").get("readonly") is None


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
@pytest.mark.parametrize(
    ("ch_free", "authority"), [(0, "clickhouse"), (1, "clickhouse"), (2, "postgres")]
)
async def test_without_room_for_the_read_and_stage_two_the_fold_reads_after_the_legs(
    monkeypatch: pytest.MonkeyPatch, ch_free: int, authority: str
) -> None:
    """Work beside the legs waits for no ClickHouse slot, nor under Postgres for a
    connection to read the heads with. With fewer than two slots free, one for the read and
    one for stage 2, or no free connection, the fold reads the pooled writer keys after the
    legs."""
    read: list[Any] = []

    async def counted(ch: Any, q: Any, keys: Any) -> SetRows:
        read.append(set(keys))
        return SetRows(frozenset(keys), [], {})

    monkeypatch.setattr(pool, "read_set_rows", counted)
    monkeypatch.setattr(pool, "pool_has_room", lambda slots: slots <= ch_free)
    monkeypatch.setattr(pg, "enabled", lambda: authority == "postgres")
    monkeypatch.setattr(pg, "pool_has_room", lambda places: places < 1)
    ahead = SetRowsAhead()
    ahead.start(StubCH(), _q(scope="private"), LESSON_A)
    assert ahead.task is None
    await pool._set_chunk_rows(StubCH(), _q(), [_set_chunk()], ahead.task)
    assert read == [{("bot", "u", "lesson_a")}]


@pytest.mark.asyncio
@pytest.mark.parametrize("authority", ["clickhouse", "postgres"])
async def test_two_free_slots_start_the_read(
    monkeypatch: pytest.MonkeyPatch, authority: str
) -> None:
    """The read's slot and the one stage 2 takes next: with both free, and under Postgres
    one free connection for the heads, the read starts."""

    async def read(ch: Any, q: Any, keys: Any) -> SetRows:
        return SetRows(frozenset(keys), [], {})

    monkeypatch.setattr(pool, "read_set_rows", read)
    monkeypatch.setattr(pool, "pool_has_room", lambda slots: slots <= 2)
    monkeypatch.setattr(pg, "enabled", lambda: authority == "postgres")
    monkeypatch.setattr(pg, "pool_has_room", lambda places: places <= 1)
    ahead = SetRowsAhead()
    ahead.start(StubCH(), _q(scope="private"), LESSON_A)
    assert ahead.task is not None
    await ahead.close()


def _served(user: str) -> dict[str, Any]:
    return {
        "agent": "bot",
        "user_id": user,
        "session_id": "s1",
        "memory_key": "lesson_a",
        "version": 7,
        "tags": [],
    }


def _named_by(user: str) -> SetRows:
    """A read of writer `user`'s key whose row's value cuts the chunk `_set_chunk(user)`."""
    row = row_key_of("ns", _served(user))
    return SetRows(
        frozenset({("bot", user, "lesson_a")}), [_served(user)], {row: ("v", "semantic")}
    )


@pytest.mark.asyncio
async def test_a_failed_read_beside_stage_two_is_read_again_after_the_legs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    noted: list[str] = []
    monkeypatch.setattr(degradations, "partial", lambda op, reason, err=None: noted.append(reason))
    monkeypatch.setattr(pool, "set_chunk_identities", lambda value, kind, key: {(0, "sha")})

    async def failed() -> SetRows:
        raise RuntimeError("read failed")

    async def again(ch: Any, q: Any, keys: Any) -> SetRows:
        assert set(keys) == {("bot", "u", "lesson_a")}
        return _named_by("u")

    monkeypatch.setattr(pool, "read_set_rows", again)
    rows = await pool._set_chunk_rows(StubCH(), _q(), [_set_chunk()], failed())
    assert [row.identity for row in rows.values()] == [("bot", "u", "s1")] and noted == []


@pytest.mark.asyncio
async def test_a_failed_read_after_the_legs_drops_only_the_chunks_of_its_keys(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The early read named writer u's chunk; the read of writer v's key, which it did not
    take, fails: v's chunk names no row and the drop is noted, and u's keeps its row."""
    noted: list[str] = []
    monkeypatch.setattr(degradations, "partial", lambda op, reason, err=None: noted.append(reason))
    monkeypatch.setattr(pool, "set_chunk_identities", lambda value, kind, key: {(0, "sha")})

    async def early() -> SetRows:
        return _named_by("u")

    async def failed(ch: Any, q: Any, keys: Any) -> SetRows:
        assert set(keys) == {("bot", "v", "lesson_a")}
        raise RuntimeError("read failed")

    monkeypatch.setattr(pool, "read_set_rows", failed)
    rows = await pool._set_chunk_rows(StubCH(), _q(), [_set_chunk("u"), _set_chunk("v")], early())
    assert [row.identity for row in rows.values()] == [("bot", "u", "s1")]
    assert noted == ["set_chunks_dropped"]


_SHARED_BODY = "The replica lagged after the merge storm. " * 80


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "kept_body",
    [
        "The tier was resized and the lag cleared. " * 80,
        # an edit that keeps the shared row's first passages: chunk 0 has one index and
        # hash under both names, and the kept value, served first, cuts both
        _SHARED_BODY + "The kept copy adds a closing line of its own.",
    ],
    ids=["another_text", "an_edit"],
)
async def test_under_postgres_a_shared_row_and_its_kept_version_each_take_their_own_value(
    monkeypatch: pytest.MonkeyPatch, kept_body: str
) -> None:
    """One identity holds `lesson_a` in the namespace, shared, and in its shadow, a person's
    kept version under label set 7, each with its own value. For a reader of both, each
    served row's value comes from its own head, and each chunk is named by the row stored
    where the chunk is, even when the kept value also cuts the shared row's chunk."""
    shadow = naming.shadow_of("ns")
    bodies = {"ns": _SHARED_BODY, shadow: kept_body}
    heads: dict[tuple[str, ...], dict[str, Any]] = {
        ("clickhouse", ns, "bot", "u", "s1", "lesson_a"): {
            "namespace": ns,
            "label_set_id": 7 if ns == shadow else 0,
            "reach_removed": [],
            "value": canonical_json(body),
            "memory_type": "semantic",
        }
        for ns, body in bodies.items()
    }

    async def heads_by_keys(keys: Any, **_: Any) -> dict[Any, Any]:
        return {k: heads[k] for k in keys if k in heads}

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg_memory, "heads_by_keys", heads_by_keys)
    ch = StubCH()
    ch.query_all_returns.append(
        [
            {
                "namespace": ns,
                "agent": "bot",
                "user_id": "u",
                "session_id": "s1",
                "memory_key": "lesson_a",
                "version": version,
                "tags": [],
                "source_class": "",
                "verified": 0,
                "memory_type": "semantic",
                "content_sha256": "",
            }
            for ns, version in ((shadow, 2), ("ns", 1))  # newest first, as the read orders
        ]
    )
    chunks = {
        ns: replace(
            _set_chunk(),
            row_namespace=ns,
            chunk_sha256=min(set_chunk_identities(body, "semantic", "lesson_a"))[1],
        )
        for ns, body in bodies.items()
    }
    reader = LabelScope(targets=("ns",), org="clickhouse", shadows={shadow: (7,)})
    named = await pool._set_chunk_rows(ch, _q(label=reader), list(chunks.values()))
    assert {
        (chunk.namespace, chunk.sha): (row.version, row.content_sha256)
        for chunk, row in named.items()
    } == {
        (ns, chunks[ns].chunk_sha256): (version, sha256_value(bodies[ns]))
        for ns, version in (("ns", 1), (shadow, 2))
    }
