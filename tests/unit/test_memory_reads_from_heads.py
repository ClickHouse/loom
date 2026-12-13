"""Under Postgres, the reads of a duplicate's canonical, a superseded row's successor, the
ids a scoped read may show, a 'high' row's entities and a copied key's sensitivity come
from the heads (`pg_memory.heads_by_ids`, `heads_by_keys`), with the read scope applied
to the heads read; ClickHouse is sent nothing. Under ClickHouse each still reads
`loom.memory FINAL` and Postgres is sent nothing."""

from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace
from typing import Any

import pytest

from server.core import pg
from server.identity.domain.read_scope import WHOLE_NAMESPACE, ReadFilters
from server.memory.app import edge_links
from server.memory.domain.search_types import RowKey
from server.memory.store import dedup, embeddings, pg_memory
from server.memory.store.dedup import SupersededSuccessor
from server.memory.store.rows import IdentityKey, identity_key

OWN_SESSION = ReadFilters(scope="own_session", user_id="u", session_id="s")
CREATED = datetime(2026, 1, 2, 3, 4, 5)
UPDATED = datetime(2026, 2, 3, 4, 5, 6)


def _mid(n: int) -> str:
    return f"00000000-0000-0000-0000-{n:012d}"


def _head(mid: str, key: str, **over: Any) -> dict[str, Any]:
    """A head as `pg_memory` returns it: stored sparse, decoded with every default."""
    row = {
        "org": "o",
        "namespace": "n",
        "agent": "a",
        "user_id": "u",
        "session_id": "s",
        "memory_key": key,
        "memory_id": mid,
        "memory_type": "semantic",
        "value": f"value of {key}",
        "version": 3,
        "source_class": "user",
        "content_sha256": "c" * 64,
        "created_at": CREATED,
        "updated_at": UPDATED,
        "last_reinforced_at": UPDATED,
        **over,
    }
    return pg_memory.decode_row(pg_memory.sparse_row(pg_memory.encode_row(row)))


class _Heads:
    """`pg_memory`'s head readers over `heads`, recording each call."""

    def __init__(self, heads: list[dict[str, Any]]) -> None:
        self.heads = heads
        self.calls: list[tuple[Any, ...]] = []

    async def heads_by_ids(
        self,
        org: str,
        namespace: str,
        memory_ids: list[str],
        *,
        include_tombstoned: bool = False,
        durable: bool = False,
    ) -> dict[str, dict[str, Any]]:
        self.calls.append(("ids", namespace, list(memory_ids), include_tombstoned, durable))
        return {
            h["memory_id"]: h
            for h in self.heads
            if (h["org"], h["namespace"]) == (org, namespace)
            and h["memory_id"] in memory_ids
            and (include_tombstoned or h["tombstoned_at"] is None)
        }

    async def heads_by_keys(
        self, keys: list[IdentityKey], *, durable: bool = False
    ) -> dict[IdentityKey, dict[str, Any]]:
        self.calls.append(("keys", list(keys), durable))
        return {
            identity_key(h): h
            for h in self.heads
            if identity_key(h) in keys and h["tombstoned_at"] is None
        }


class _NoClickHouse:
    async def query_all(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
        raise AssertionError(f"a ClickHouse statement under Postgres: {sql}")


class _ClickHouse:
    def __init__(self) -> None:
        self.sql: list[str] = []

    async def query_all(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
        self.sql.append(sql)
        return []


async def _no_postgres(*args: Any, **kwargs: Any) -> Any:
    raise AssertionError("a Postgres read under ClickHouse")


def _postgres(monkeypatch: pytest.MonkeyPatch, heads: list[dict[str, Any]]) -> _Heads:
    store = _Heads(heads)
    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg_memory, "heads_by_ids", store.heads_by_ids)
    monkeypatch.setattr(pg_memory, "heads_by_keys", store.heads_by_keys)
    return store


def _clickhouse(monkeypatch: pytest.MonkeyPatch) -> _ClickHouse:
    monkeypatch.setattr(pg, "enabled", lambda: False)
    monkeypatch.setattr(pg_memory, "heads_by_ids", _no_postgres)
    monkeypatch.setattr(pg_memory, "heads_by_keys", _no_postgres)
    return _ClickHouse()


@pytest.mark.asyncio
async def test_canonicals_under_postgres_are_active_heads_inside_the_scope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = _postgres(
        monkeypatch,
        [
            _head(_mid(1), "k1", tags=["t"], valid_at=datetime(2025, 5, 6)),
            _head(_mid(2), "k2", user_id="other"),
            _head(_mid(3), "k3", session_id="other"),
            _head(_mid(4), "k4", status="duplicate", duplicate_of=_mid(1)),
            _head(_mid(5), "k5", namespace="n2", sensitivity="high"),
        ],
    )
    ids = [_mid(n) for n in (5, 4, 3, 2, 1)] + ["not-a-uuid"]
    rows = await dedup.canonical_rows_by_ids(
        "o", ["n2", "n", ""], ids, scope=OWN_SESSION, ch=_NoClickHouse()
    )
    assert sorted((r.namespace, r.canonical_id) for r in rows) == [
        ("n", _mid(1)),
        ("n2", _mid(5)),
    ]
    one = next(r for r in rows if r.canonical_id == _mid(1))
    assert (one.memory_key, one.value, one.tags, one.version) == ("k1", "value of k1", ("t",), 3)
    assert (one.agent, one.user_id, one.session_id) == ("a", "u", "s")
    assert (one.source_class, one.content_sha256) == ("user", "c" * 64)
    # Times as ClickHouse's toString writes them, a missing valid_at at the epoch.
    assert (one.created_at, one.valid_at) == ("2026-01-02 03:04:05", "2025-05-06 00:00:00")
    five = next(r for r in rows if r.canonical_id == _mid(5))
    assert (five.sensitivity, five.valid_at) == ("high", "1970-01-01 00:00:00")
    wanted = sorted(_mid(n) for n in range(1, 6))
    # A read's answer goes to the caller, not to ClickHouse: no standby wait.
    assert store.calls == [("ids", "n", wanted, False, False), ("ids", "n2", wanted, False, False)]


@pytest.mark.asyncio
async def test_live_ids_under_postgres_are_heads_of_any_status_inside_the_scope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _postgres(
        monkeypatch,
        [
            _head(_mid(1), "k1", status="superseded", superseded_by=_mid(9)),
            _head(_mid(2), "k2", session_id="other"),
            _head(_mid(3), "k3", tombstoned_at=UPDATED),
        ],
    )
    ids = [_mid(1), _mid(2), _mid(3), "junk"]
    got = await dedup.live_ids_in_scope("o", ["n"], ids, scope=OWN_SESSION, ch=_NoClickHouse())
    assert got == {_mid(1)}
    whole = await dedup.live_ids_in_scope("o", ["n"], ids, scope=WHOLE_NAMESPACE)
    assert whole == {_mid(1), _mid(2)}


@pytest.mark.asyncio
async def test_successors_under_postgres_name_a_live_successor_inside_the_scope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    retired = datetime(2026, 3, 1, 12, 0, 0)
    store = _postgres(
        monkeypatch,
        [
            _head(_mid(1), "old1", status="superseded", superseded_by=_mid(11), invalid_at=retired),
            _head(_mid(2), "old2", status="superseded", superseded_by=_mid(12)),
            _head(_mid(3), "old3"),
            _head(_mid(4), "old4", user_id="other", status="superseded", superseded_by=_mid(11)),
            _head(_mid(5), "old5", status="superseded", superseded_by="not-an-id"),
            _head(_mid(11), "new1"),
            _head(_mid(12), "new2", user_id="other"),
        ],
    )
    pooled = [RowKey("n", "a", "u", "s", f"old{n}") for n in (1, 2, 3, 5)]
    pooled += [RowKey("n", "a", "other", "s", "old4"), RowKey("n", "a", "u", "s", "")]
    got = await dedup.superseded_successors("o", pooled, scope=OWN_SESSION, ch=_NoClickHouse())
    assert sorted(got, key=lambda s: s.memory_key) == [
        SupersededSuccessor("n", "a", "u", "s", "old1", _mid(11), "new1", "2026-03-01 12:00:00"),
        # A successor outside the scope is unnamed; with no invalid_at, the row's update.
        SupersededSuccessor("n", "a", "u", "s", "old2", _mid(12), "", "2026-02-03 04:05:06"),
        SupersededSuccessor("n", "a", "u", "s", "old5", "not-an-id", "", "2026-02-03 04:05:06"),
    ]
    assert store.calls == [
        ("keys", [("o", *r) for r in sorted(pooled) if r.memory_key], False),
        ("ids", "n", [_mid(11), _mid(12)], False, False),
    ]


@pytest.mark.asyncio
async def test_rows_still_high_under_postgres_read_the_heads_deleted_ones_too(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = _postgres(
        monkeypatch,
        [
            _head(_mid(1), "k1", sensitivity="high", entities=["Alice", "Bob"]),
            _head(_mid(2), "k2", entities=["Carol", "Dave"]),
            _head(_mid(3), "k3", sensitivity="high", entities=["Eve"], tombstoned_at=UPDATED),
        ],
    )
    write = SimpleNamespace(org="o", namespace="n")
    ids = [_mid(1), _mid(2), _mid(3)]
    high = await edge_links._rows_still_high(write, ids, ch=_NoClickHouse())
    assert high == {_mid(1): {"alice", "bob"}, _mid(3): {"eve"}}
    # ClickHouse's read kept a deleted head that is still 'high', and read only what was
    # published: the answer decides a ClickHouse delete, so it waits for the standbys.
    assert store.calls == [("ids", "n", ids, True, True)]


@pytest.mark.asyncio
async def test_head_sensitivities_under_postgres_read_each_live_head(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = _postgres(
        monkeypatch,
        [
            _head(_mid(1), "k1", sensitivity="high"),
            _head(_mid(2), "k2"),
            _head(_mid(3), "k3", sensitivity="high", tombstoned_at=UPDATED),
        ],
    )
    keys = [("o", "n", "a", "u", "s", k) for k in ("k1", "k2", "k3", "k4")]
    got = await embeddings.head_sensitivities(keys, ch=_NoClickHouse(), sequential=True)
    assert got == {keys[0]: "high", keys[1]: ""}
    # The answer decides ClickHouse tombstones, so it waits for the standbys.
    assert store.calls == [("keys", keys, True)]


@pytest.mark.asyncio
async def test_each_reader_under_clickhouse_reads_loom_memory_final(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ch = _clickhouse(monkeypatch)
    ids = [_mid(1)]
    await dedup.canonical_rows_by_ids("o", ["n"], ids, scope=OWN_SESSION, ch=ch)
    await dedup.live_ids_in_scope("o", ["n"], ids, scope=OWN_SESSION, ch=ch)
    await dedup.superseded_successors(
        "o", [RowKey("n", "a", "u", "s", "k")], scope=OWN_SESSION, ch=ch
    )
    await edge_links._rows_still_high(SimpleNamespace(org="o", namespace="n"), ids, ch=ch)
    await embeddings.head_sensitivities([("o", "n", "a", "u", "s", "k")], ch=ch, sequential=True)
    assert len(ch.sql) == 5
    assert all("FROM loom.memory FINAL" in sql for sql in ch.sql)
    # The two write-path reads keep their sequential consistency.
    assert all("select_sequential_consistency = 1" in sql for sql in ch.sql[3:])
