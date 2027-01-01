"""Under the Postgres authority every reader of `loom.memory_current` lays the head's typed
columns over its stored row (`pg_memory.decode_head`): each reads the same row from a head
whose `row` repeats the typed columns and from one whose `row` leaves them out."""

from __future__ import annotations

import contextlib
import json
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import datetime
from typing import Any

import pytest

from server.core import label_scope, pg
from server.core.label_scope import LabelScope
from server.core.naming import shadow_of
from server.erasure.store import consent, steps_pg
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.memory.domain.head_row import TYPED_HEAD_FIELDS
from server.memory.store import pg_memory, restore_backlog
from server.memory.store.reads import _GUIDANCE_COLUMNS
from server.memory.store.rows import IdentityKey
from tests.integration._pg_database import own_database
from tests.integration._stored_memory import seal_as_boot

pytestmark = pytest.mark.asyncio

KEY = ("o", "n", "a", "u1", "s1", "k")
OTHER = ("o", "n", "a", "u1", "s2", "j")
MEMORY_ID = uuid.UUID("00000000-0000-4000-8000-000000000001")
OTHER_ID = uuid.UUID("00000000-0000-4000-8000-000000000002")
PINNED_ID = uuid.UUID("00000000-0000-4000-8000-000000000003")
CREATED = datetime(2026, 1, 2, 3, 4, 5)
UPDATED = datetime(2026, 2, 3, 4, 5, 6)


@pytest.fixture
async def conn(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Any]:
    import asyncpg

    async with own_database() as dsn:
        c = await asyncpg.connect(dsn)

        @contextlib.asynccontextmanager
        async def transaction() -> AsyncIterator[Any]:
            async with c.transaction():
                yield c

        try:
            await pg.init_connection(c)
            monkeypatch.setattr(pg, "enabled", lambda: True)
            monkeypatch.setattr(pg, "fetch", c.fetch)
            monkeypatch.setattr(pg, "fetchrow", c.fetchrow)
            monkeypatch.setattr(pg, "transaction", transaction)
            monkeypatch.setattr(pg, "durable_transaction", transaction)
            await _head(c, KEY, MEMORY_ID, seq=1)
            await _head(c, OTHER, OTHER_ID, seq=2, tags=["t"])
            await seal_as_boot(c)
            yield c
        finally:
            await c.close()


async def _head(
    conn: Any, key: tuple[str, ...], memory_id: uuid.UUID, *, seq: int, **over: Any
) -> None:
    """A head as a commit stores it, before its seal: the whole row, sparse, at
    ClickHouse's precision."""
    org, namespace, agent, user_id, session_id, memory_key = key
    row = {
        **dict(zip(("org", "namespace", "agent", "user_id", "session_id"), key, strict=False)),
        "memory_key": memory_key,
        "memory_id": str(memory_id),
        "memory_type": "semantic",
        "value": f"value of {memory_key}",
        "value_json": "{}",
        "confidence": 0.9,
        "version": 3,
        "actor": "user:a",
        "source_class": "user",
        "content_sha256": "c" * 64,
        "created_at": CREATED,
        "updated_at": UPDATED,
        "last_reinforced_at": UPDATED,
        **over,
    }
    await conn.execute(
        "INSERT INTO loom.memory_current (org, namespace, agent, user_id, session_id, "
        "memory_key, memory_id, version, seq, content_sha256, row) "
        "VALUES ($1, $2, $3, $4, $5, $6, $7, 3, $8, $9, $10)",
        org,
        namespace,
        agent,
        user_id,
        session_id,
        memory_key,
        memory_id,
        seq,
        row["content_sha256"],
        pg_memory.sparse_row(pg_memory.encode_row(row)),
    )


async def _slim(conn: Any) -> None:
    """Every head's `row` without the typed columns."""
    await conn.execute(
        "UPDATE loom.memory_current SET row = row - $1::text[]", list(TYPED_HEAD_FIELDS)
    )
    assert not await conn.fetchval("SELECT count(*) FROM loom.memory_current WHERE row ? 'org'")


async def _same_for_slim_heads(conn: Any, read: Callable[[], Awaitable[Any]]) -> Any:
    full = await read()
    assert full
    await _slim(conn)
    assert await read() == full
    return full


async def _pinned_heads(conn: Any) -> list[dict[str, Any]]:
    """The pinned heads of `k` a write's pin guard reads (`pg_memory.pinned_key_heads`):
    another agent's, labelled, in the shadow of `n`, under a set the guard's scope reads.
    The head is stored on the first read, before `_slim` strips the heads, and sealed as
    the boot seals it: a reader refuses a row stored plain."""
    entries = ("n2#0",)
    label_set_id = label_scope.label_identity(entries, 0)
    if not await conn.fetchval(
        "SELECT count(*) FROM loom.memory_current WHERE memory_id = $1", PINNED_ID
    ):
        await _head(
            conn,
            ("o", shadow_of("n"), "b", "u1", "s1", "k"),
            PINNED_ID,
            seq=3,
            pinned=1,
            label_set_id=label_set_id,
            input_namespaces=list(entries),
        )
        await seal_as_boot(conn)
    guarded = LabelScope(targets=("n",), shadows={shadow_of("n"): (label_set_id,)})
    return await pg_memory.pinned_key_heads("o", guarded, ["k"])


async def _scoped_guidance_heads() -> dict[Any, dict[str, Any]]:
    """The guidance heads a request reads under a scope that reads a set of the shadow and
    another on the reader's own rows alone (`reads.guidance_heads`)."""

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return LabelScope(
            targets=targets,
            shadows={shadow_of("n"): (7,)},
            own_only={shadow_of("n"): frozenset({8})},
            own_actor="human:ana",
        )

    with pytest.MonkeyPatch.context() as m:
        m.setattr(label_scope, "_loader", load)
        return await pg_memory.guidance_heads_in("o", [KEY, OTHER], _GUIDANCE_COLUMNS)


# A scope of "n" whose condition renders every term a page tests: a removal the reader does
# not hold, a readable set of the shadow and a set read on the reader's own rows alone.
_EVERY_TERM = LabelScope(
    targets=("n",),
    unheld={"n": ("finance#0:default_label",)},
    shadows={shadow_of("n"): (7,)},
    own_only={shadow_of("n"): frozenset({8})},
    own_actor="human:ana",
)


async def _backlog_heads(conn: Any) -> list[dict[str, Any]]:
    """The heads a republication after a ClickHouse restore streams on `conn`, opened as it
    opens them before its insert (`restore_backlog._stream`, `_opened`)."""
    lines: list[dict[str, Any]] = []

    @contextlib.asynccontextmanager
    async def on_conn(**_: Any) -> AsyncIterator[Any]:
        yield conn

    async def insert(data: bytes) -> None:
        lines.extend(json.loads(line) for line in restore_backlog._opened(data).splitlines())

    with pytest.MonkeyPatch.context() as m:
        m.setattr(pg, "dedicated", on_conn)
        await restore_backlog._stream(restore_backlog._HEADS, (), insert)
    return sorted(lines, key=lambda line: str(line["memory_id"]))


_READERS: dict[str, Callable[[Any], Awaitable[Any]]] = {
    "head_by_key": lambda c: pg_memory.head_by_key(KEY, scope=WHOLE_NAMESPACE),
    "head_by_key under any agent": lambda c: pg_memory.head_by_key(
        ("o", "n", "*", "-", "-", "k"), scope=WHOLE_NAMESPACE
    ),
    "heads_for_identity": lambda c: pg_memory.heads_for_identity(
        ("o", "n", "a", "*", "*"), ["k", "j"], scope=WHOLE_NAMESPACE
    ),
    "heads_by_keys": lambda c: pg_memory.heads_by_keys([KEY, OTHER], durable=True),
    "heads_on_connection": lambda c: pg_memory.heads_on_connection(c, [KEY, OTHER], lock=True),
    "heads_owing": lambda c: pg_memory.heads_owing([KEY, OTHER]),
    "head_by_id": lambda c: pg_memory.head_by_id(
        str(MEMORY_ID), scope=WHOLE_NAMESPACE, org="o", namespace="n"
    ),
    "heads_by_ids": lambda c: pg_memory.heads_by_ids("o", "n", [str(MEMORY_ID), str(OTHER_ID)]),
    "heads_of_ids": lambda c: pg_memory.heads_of_ids(
        "o", "n", [str(MEMORY_ID), str(OTHER_ID)], include_tombstoned=True
    ),
    "heads_holding_ids": lambda c: pg_memory.heads_holding_ids("o", [str(MEMORY_ID)]),
    "heads_holding_ids_in": lambda c: pg_memory.heads_holding_ids_in(
        [("o", "n", str(MEMORY_ID)), ("o", "n", str(OTHER_ID))]
    ),
    "active_heads_by_ids": lambda c: pg_memory.active_heads_by_ids(
        "o", ["n"], [str(MEMORY_ID)], scope=WHOLE_NAMESPACE
    ),
    "source_heads_by_ids": lambda c: pg_memory.source_heads_by_ids(
        "o", "n", [str(MEMORY_ID), str(OTHER_ID)], scope=WHOLE_NAMESPACE
    ),
    "live_heads_in": lambda c: pg_memory.live_heads_in("o", "n"),
    "served_heads_page": lambda c: pg_memory.served_heads_page("o", "n", _EVERY_TERM),
    "live_key_heads": lambda c: pg_memory.live_key_heads(
        "o", "n", ["k", "j"], scope=WHOLE_NAMESPACE
    ),
    "live_heads_of": lambda c: pg_memory.live_heads_of("o", "n", "a", "u1", "k"),
    "guidance_heads": lambda c: pg_memory.guidance_heads([KEY, OTHER], _GUIDANCE_COLUMNS),
    "pinned_key_heads": _pinned_heads,
    "guidance_heads_in": lambda c: _scoped_guidance_heads(),
    "restore_backlog heads": _backlog_heads,
}


@pytest.mark.parametrize("reader", sorted(_READERS))
async def test_a_reader_serves_the_same_row_from_a_slim_head(conn: Any, reader: str) -> None:
    await _same_for_slim_heads(conn, lambda: _READERS[reader](conn))


async def test_a_pin_guard_reads_the_pinned_heads_of_the_target_and_its_set_alone(
    conn: Any,
) -> None:
    """Fails when `pg_memory.pinned_key_heads` leaves out the target's pinned head of `k`
    beside the one of the shadow's set the guard's scope reads, or reads a pinned head of
    another set of the shadow, of another key, an unpinned head or a tombstoned one: the
    scope reads `n` and the set `n2#0` of its shadow, and the statement keeps the live
    pinned heads of `k` under those names alone, from a full head and a slim one. KEY, the
    fixture's head of `k` in `n`, is live and unpinned too."""
    held, other = ("n2#0",), ("fin#0",)
    held_set, other_set = (label_scope.label_identity(entries, 0) for entries in (held, other))
    shadow = shadow_of("n")
    pinned = {"pinned": 1}
    heads: dict[str, tuple[tuple[str, ...], dict[str, Any]]] = {
        "target": (("o", "n", "b", "u1", "s1", "k"), pinned),
        "shadow": (
            ("o", shadow, "c", "u1", "s1", "k"),
            pinned | {"label_set_id": held_set, "input_namespaces": list(held)},
        ),
        "another set": (
            ("o", shadow, "d", "u1", "s1", "k"),
            pinned | {"label_set_id": other_set, "input_namespaces": list(other)},
        ),
        "another key": (("o", "n", "e", "u1", "s1", "j"), pinned),
        "unpinned": (("o", "n", "f", "u1", "s1", "k"), {"pinned": 0}),
        "tombstoned": (("o", "n", "g", "u1", "s1", "k"), pinned | {"tombstoned_at": UPDATED}),
    }
    ids = {
        name: uuid.UUID(f"00000000-0000-4000-8000-{10 + n:012d}") for n, name in enumerate(heads)
    }
    for n, (name, (key, over)) in enumerate(heads.items()):
        await _head(conn, key, ids[name], seq=10 + n, **over)
    await seal_as_boot(conn)
    guarded = LabelScope(targets=("n",), shadows={shadow: (held_set,)})
    got = await _same_for_slim_heads(conn, lambda: pg_memory.pinned_key_heads("o", guarded, ["k"]))
    assert sorted(str(h["memory_id"]) for h in got) == sorted(
        str(ids[name]) for name in ("target", "shadow")
    )


# A head between KEY and OTHER in key order that carries the removal `_EVERY_TERM` leaves
# out, so a page of it alone serves no head.
HIDDEN = ("o", "n", "a", "u1", "s1", "m")
HIDDEN_ID = uuid.UUID("00000000-0000-4000-8000-000000000003")
# A page's served keys, sorted, and the key it ends at.
Page = tuple[list[str], IdentityKey | None]


@pytest.mark.parametrize(
    ("limit", "pages"),
    [
        (1, [(["k"], KEY), ([], HIDDEN), (["j"], OTHER), ([], None)]),
        (2, [(["k"], HIDDEN), (["j"], OTHER), ([], None)]),
        (3, [(["j", "k"], OTHER), ([], None)]),
    ],
)
async def test_served_pages_take_each_head_once_and_move_past_a_page_that_serves_none(
    conn: Any, limit: int, pages: list[Page]
) -> None:
    """Fails when a page takes its heads in another order than the key's, when the key it
    ends at is not its largest, so the next page repeats a head, or when a page that serves
    no head ends the read: `pg_memory.served_heads_page`, `limit` heads a page, over KEY,
    HIDDEN and OTHER answers each served head once, the page of HIDDEN alone answers no
    head and HIDDEN's key, and the page after the last head answers no head and no key.
    The walk reads the table by a scan of its rows alone, whose order is the rows' order on
    disk, so only the page's own sort puts them in key order: an index scan of the primary
    key would hand them over in key order whether or not the page sorts."""
    await _head(conn, HIDDEN, HIDDEN_ID, seq=3, reach_removed=list(_EVERY_TERM.unheld["n"]))
    await seal_as_boot(conn)
    # The premise: HIDDEN is live, sorts between KEY and OTHER, and is the one head the
    # condition leaves out.
    every = await pg_memory.live_heads_in("o", "n")
    assert [h["memory_key"] for h in every] == ["k", "m", "j"]
    admitted = [label_scope.admits(h, _EVERY_TERM, table="loom.memory") for h in every]
    assert admitted == [True, False, True]
    walked: list[Page] = []
    after: IdentityKey | None = None
    async with conn.transaction():
        for scan in ("enable_indexscan", "enable_indexonlyscan", "enable_bitmapscan"):
            await conn.execute(f"SET LOCAL {scan} = off")
        # The premise of the scan: the rows come in the order they were written, KEY and
        # OTHER before HIDDEN, not in key order.
        on_disk = await conn.fetch(
            "SELECT memory_key FROM loom.memory_current WHERE org = $1 AND namespace = $2 "
            "AND row->>'tombstoned_at' IS NULL",
            "o",
            "n",
        )
        assert [r["memory_key"] for r in on_disk] == ["k", "j", "m"]
        # Bounded, so a cursor that never reaches None fails the comparison, not loops.
        for _ in range(len(pages) + 1):
            heads, after = await pg_memory.served_heads_page(
                "o", "n", _EVERY_TERM, after=after, limit=limit
            )
            assert all(h["value"] == f"value of {h['memory_key']}" for h in heads), heads
            walked.append((sorted(h["memory_key"] for h in heads), after))
            if after is None:
                break
    assert walked == pages


async def test_a_code_link_may_name_only_an_id_a_live_head_holds(conn: Any) -> None:
    """`linkable_ids` keeps an id a live head holds, even when a deleted head in another
    namespace holds it too, and leaves out one held only by a deleted head, by an `obs:`
    head, or by no head."""
    deleted, observed, moved, missing = (uuid.UUID(int=i) for i in range(10, 14))
    await _head(conn, ("o", "n", "a", "u1", "s1", "gone"), deleted, seq=3, tombstoned_at=UPDATED)
    await _head(conn, ("o", "n", "a", "u1", "s1", "obs:tool"), observed, seq=4)
    await _head(conn, ("o", "n", "a", "u1", "s1", "here"), moved, seq=5)
    await _head(conn, ("o", "n2", "a", "u1", "s1", "here"), moved, seq=6, tombstoned_at=UPDATED)
    ids = [("o", str(i)) for i in (MEMORY_ID, deleted, observed, moved, missing)]
    assert await pg_memory.linkable_ids(ids) == {("o", str(MEMORY_ID)), ("o", str(moved))}


async def test_every_head_of_an_id_is_read_at_each_identity_a_deleted_one_too(
    conn: Any,
) -> None:
    """`heads_of_ids` reads each head that holds an id, one per identity and key: one at
    another agent, of which `heads_by_ids` keeps the newest alone, and a deleted one only
    with `include_tombstoned`."""
    await _head(conn, ("o", "n", "b", "u1", "s1", "k"), MEMORY_ID, seq=3)
    await _head(conn, ("o", "n", "c", "u1", "s1", "k"), MEMORY_ID, seq=4, tombstoned_at=UPDATED)
    await _head(conn, ("o", "n2", "d", "u1", "s1", "k"), MEMORY_ID, seq=5)
    await seal_as_boot(conn)
    ids = [str(MEMORY_ID)]
    live = await pg_memory.heads_of_ids("o", "n", ids)
    every = await pg_memory.heads_of_ids("o", "n", ids, include_tombstoned=True)
    assert sorted(h["agent"] for h in live) == ["a", "b"]
    assert sorted(h["agent"] for h in every) == ["a", "b", "c"]
    assert {h["memory_id"] for h in every} == {str(MEMORY_ID)}
    assert list(await pg_memory.heads_by_ids("o", "n", ids)) == [str(MEMORY_ID)]


async def test_a_commit_judges_the_same_locked_head(conn: Any) -> None:
    async def locked() -> dict[Any, dict[str, Any]]:
        async with conn.transaction():
            judged, heads = await pg_memory._judge(conn, [("o", "n")], [KEY, OTHER])
        assert judged == {("o", "n"): None}  # no generation row
        return heads

    heads = await _same_for_slim_heads(conn, locked)
    assert heads[KEY]["memory_id"] == str(MEMORY_ID) and heads[KEY]["version"] == 3


async def test_a_redaction_finds_the_live_head_it_checked(conn: Any) -> None:
    """The redaction reads the key's locked head to check it is the one the caller saw; a
    slim head is that head."""
    await _slim(conn)
    await pg_memory.redact(
        KEY,
        str(MEMORY_ID),
        3,
        when=UPDATED,
        reason_blob="",
        head=(str(MEMORY_ID), 3),
        delivered=[],
        profiles=[],
    )
    scrubbed = await pg_memory.head_by_key(KEY, scope=WHOLE_NAMESPACE)
    assert scrubbed is not None and scrubbed["redacted_at"] == UPDATED
    assert scrubbed["memory_id"] == str(MEMORY_ID) and scrubbed["org"] == "o"


async def test_an_erasure_captures_a_head_under_its_identity(
    conn: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A namespace erasure records the refusal policy of each head under the head's own
    identity."""
    captured: list[list[dict[str, Any]]] = []

    class _Policy:
        async def record_postgres(self, _conn: Any, rows: Any, **_scope: Any) -> list[Any]:
            captured.append([dict(r) for r in rows])
            return []

        async def insert_clickhouse(self, _ch: Any, rows: Any) -> None:
            assert rows == []

    monkeypatch.setattr(consent, "_policy", _Policy())
    pairs = [("n", MEMORY_ID), ("n", OTHER_ID)]
    args = ["o", [ns for ns, _ in pairs], [i for _, i in pairs]]

    async def capture() -> list[list[dict[str, Any]]]:
        captured.clear()
        async with conn.transaction():
            await steps_pg._capture_history(
                conn, steps_pg._page_where("r."), steps_pg._page_where(""), args, None
            )
        return [c for c in captured if c]

    (payloads,) = await _same_for_slim_heads(conn, capture)
    assert {(p["agent"], p["session_id"], p["memory_key"]) for p in payloads} == {
        ("a", "s1", "k"),
        ("a", "s2", "j"),
    }


async def test_the_heads_leave_room_on_each_page_for_an_update(conn: Any) -> None:
    options = await conn.fetchval(
        "SELECT reloptions FROM pg_class WHERE oid = 'loom.memory_current'::regclass"
    )
    assert "fillfactor=80" in options
