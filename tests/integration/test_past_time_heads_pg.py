"""Under the Postgres authority, the head a past-time read by key, `memory.history` and the
check of a `memory.changes` page judge a key by (`past_time._authority_heads`, the
authority's heads, which `bounds_and_heads` returns beside a head it takes from the
history for another person's kept version) is the one a read by key serves: of the key's heads in the
namespace and in the shadow the reader reads, inside its read scope, a served head before
a newer one. A key whose only head is in the shadow has that head, as the ClickHouse
change statement reads it (`past_time._HEAD_BY_KEY`). The heads are written to a Postgres
database of the test's own, each as a commit stores it."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from datetime import datetime
from typing import Any

import pytest

from server.core import label_scope, naming, pg
from server.core.label_scope import LabelScope
from server.identity.domain.read_scope import WHOLE_NAMESPACE, ReadFilters
from server.memory.store import past_time, pg_memory
from server.memory.store.rows import MemoryRow
from tests.integration._pg_database import own_database
from tests.integration._resources import unique_org
from tests.integration._stored_memory import seal_as_boot
from tests.unit.memory_rows import projection_row

pytestmark = pytest.mark.asyncio

NS = "team"
SHADOW = naming.shadow_of(NS)
# The shadow's label set the reader may read, and one it may not.
READ_SET, UNREAD_SET = 7, 8
_DELETED = datetime(2026, 1, 2)


@pytest.fixture
async def heads(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Any]:
    """A Postgres connection the head reads use, under a label scope that reads the
    shadow's `READ_SET`."""
    import asyncpg

    async with own_database() as dsn:
        conn = await asyncpg.connect(dsn)
        try:
            await pg.init_connection(conn)
            monkeypatch.setattr(pg, "fetch", conn.fetch)

            async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
                return LabelScope(targets=targets, shadows={SHADOW: (READ_SET,)})

            monkeypatch.setattr(label_scope, "_loader", load)
            yield conn
        finally:
            await conn.close()


async def _authority_heads(org: str, ids: list[Any], scope: ReadFilters) -> dict[Any, MemoryRow]:
    """The authority's heads of `ids` under the request's label scope of `NS`."""
    label = await label_scope.scope(org, [NS])
    return await past_time._authority_heads(org, NS, ids, scope, label)


async def _write(conn: Any, org: str, rows: list[dict[str, Any]]) -> None:
    """Each row as the Postgres head of its key in its namespace, as a commit stores it,
    sealed."""
    for seq, r in enumerate(rows, start=1):
        full = projection_row(
            org=org,
            namespace=r["namespace"],
            agent="a",
            user_id=r.get("user_id", "-"),
            memory_key=r["key"],
            memory_id=r.get("memory_id") or str(uuid.uuid4()),
            status=r.get("status", "active"),
            memory_type="semantic",
            value=f"v{r['version']}",
            version=r["version"],
            tombstoned_at=_DELETED if r.get("deleted") else None,
            expires_at=_DELETED if r.get("expired") else None,
            label_set_id=r.get("label_set", 0),
        )
        full.pop("value_text")
        await conn.execute(
            "INSERT INTO loom.memory_current (org, namespace, agent, user_id, session_id, "
            "memory_key, memory_id, version, seq, content_sha256, row) "
            "VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, '', $10)",
            *(full[c] for c in ("org", "namespace", "agent", "user_id", "session_id")),
            r["key"],
            uuid.UUID(full["memory_id"]),
            r["version"],
            seq,
            pg_memory.sparse_row(pg_memory.encode_row(full)),
        )
    await seal_as_boot(conn)


_HEADS = [
    # the only head is in the shadow
    {"key": "shadow_only", "namespace": SHADOW, "version": 5, "label_set": READ_SET},
    # the namespace's newer head was stamped deleted; the shadow's older one is live
    {"key": "stamped", "namespace": NS, "version": 9, "deleted": True},
    {"key": "stamped", "namespace": SHADOW, "version": 6, "label_set": READ_SET},
    # both live: the newer is served
    {"key": "both", "namespace": NS, "version": 8},
    {"key": "both", "namespace": SHADOW, "version": 7, "label_set": READ_SET},
    # a deleted head and no other: judged as deleted
    {"key": "deleted", "namespace": NS, "version": 4, "deleted": True},
    # a shadow head of a label set the reader may not read
    {"key": "unread", "namespace": SHADOW, "version": 3, "label_set": UNREAD_SET},
    # another user's head
    {"key": "theirs", "namespace": NS, "version": 2, "user_id": "u2"},
]


async def test_audit_samples_keep_only_visible_heads_including_deleted_ones(
    heads: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.memory.app import finding_evidence

    org = unique_org("audit-sample-pg")
    await _write(heads, org, _HEADS)
    monkeypatch.setattr(pg, "enabled", lambda: True)
    label = await label_scope.scope(org, [NS])
    keys = ["shadow_only", "stamped", "unread", "missing", "both", "deleted"]
    held = await finding_evidence.keys_held(org, label, keys)
    assert held == {"shadow_only", "stamped", "both", "deleted"}


async def test_the_authoritys_head_of_a_key_is_the_one_a_read_by_key_serves(heads: Any) -> None:
    """Fails when the heads are read from the namespace alone (a key whose only head is
    in the shadow then has none and is dropped from every page while still counted), when
    a newer stamped head comes before an older served one, or when a head the reader may
    not read, or one outside its read scope, is returned."""
    org = unique_org("past-time-heads-pg")
    await _write(heads, org, _HEADS)
    ids = [("a", r.get("user_id", "-"), "-", r["key"]) for r in _HEADS]

    def judged(found: dict[Any, MemoryRow]) -> dict[str, tuple[int, bool]]:
        return {k[3]: (h.version, h.tombstoned_at is not None) for k, h in found.items()}

    found = await _authority_heads(org, ids, WHOLE_NAMESPACE)
    assert judged(found) == {
        "shadow_only": (5, False),
        "stamped": (6, False),
        "both": (8, False),
        "deleted": (4, True),
        "theirs": (2, False),
    }
    own = ReadFilters(scope="own_user", user_id="-", session_id=None)
    assert "theirs" not in judged(await _authority_heads(org, ids, own))


@pytest.mark.parametrize("deleted_shadow", [False, True])
async def test_a_newer_deletion_does_not_hide_a_published_duplicate_from_review(
    heads: Any, monkeypatch: pytest.MonkeyPatch, deleted_shadow: bool
) -> None:
    """History includes the deletion. The review has no live, reviewable row."""
    from server.memory.app import stewardship
    from server.memory.app.search import pg_validation
    from server.memory.domain.stewardship import ABSENT
    from server.memory.store import reads
    from tests.unit.ch_fake import RecordingCH

    org = unique_org("review-heads-pg")
    names = [{"namespace": NS}, {"namespace": SHADOW, "label_set": READ_SET}]
    live, deleted = names if deleted_shadow else names[::-1]
    mid = str(uuid.uuid4())
    await _write(
        heads,
        org,
        [
            dict(live, key="limit", memory_id=mid, version=8, status="duplicate"),
            dict(deleted, key="limit", version=9, deleted=True),
        ],
    )
    key = ("a", "-", "-", "limit")
    history = await _authority_heads(org, [key], WHOLE_NAMESPACE)
    assert history[key].version == 9 and history[key].tombstoned_at is not None

    # The projection has published both writes. Its live read omits the deletion.
    def published(_sql: str, _params: Any) -> list[dict[str, Any]]:
        return [
            dict(
                id=mid,
                namespace=live["namespace"],
                memory_key="limit",
                version=8,
                status="duplicate",
                sensitivity="low",
                value_len=2,
                redacted=0,
                agent="a",
                user_id="-",
                session_id="-",
            )
        ]

    async def caught_up(*args: Any, **kwargs: Any) -> bool:
        return False

    ch = RecordingCH().on("FROM loom.memory FINAL", published)
    monkeypatch.setattr(reads, "_default_client", lambda: ch)
    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg_validation, "admit", caught_up)
    target = ("a", "limit")
    current, hidden = await stewardship._memory_heads(org, NS, [target])
    assert current == {target: ABSENT} and not hidden


@pytest.mark.parametrize("expired_shadow", [True, False])
async def test_review_skips_expired_heads_without_waiting_for_a_newer_revision(
    heads: Any, monkeypatch: pytest.MonkeyPatch, expired_shadow: bool
) -> None:
    """An expired head stays in history, even when the other copy is live."""
    from server.core.hashing import served_content_sha256
    from server.memory.app import stewardship
    from server.memory.app.search import pg_validation
    from server.memory.domain.stewardship import ABSENT
    from server.memory.store import reads
    from tests.unit.ch_fake import RecordingCH

    org = unique_org("review-expiry-pg")
    names = [{"namespace": NS}, {"namespace": SHADOW, "label_set": READ_SET}]
    live, expired = names if expired_shadow else names[::-1]
    mid = str(uuid.uuid4())
    await _write(
        heads,
        org,
        [
            dict(live, key="limit", memory_id=mid, version=8),
            dict(expired, key="limit", version=9, expired=True),
            dict(expired, key="gone", version=2, expired=True),
        ],
    )
    key = ("a", "-", "-", "limit")
    history = await _authority_heads(org, [key], WHOLE_NAMESPACE)
    assert history[key].version == 9
    waited: list[str] = []

    async def publish(_org: str, namespaces: list[str]) -> bool:
        waited.extend(namespaces)
        return True

    def published(sql: str, _params: Any) -> list[dict[str, Any]]:
        assert "expires_at" in sql
        return [
            dict(
                id=mid,
                namespace=live["namespace"],
                memory_key="limit",
                version=8,
                status="active",
                sensitivity="low",
                value_len=2,
                redacted=0,
                agent="a",
                user_id="-",
                session_id="-",
            )
        ]

    ch = RecordingCH().on("FROM loom.memory FINAL", published)
    monkeypatch.setattr(reads, "_default_client", lambda: ch)
    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg_validation, "admit", publish)
    target, gone = ("a", "limit"), ("a", "gone")
    async with pg_validation.published_reads(org, [NS]):
        current, hidden = await stewardship._memory_heads(org, NS, [target, gone])
    assert waited == [NS, SHADOW]
    assert not hidden and current[gone] == ABSENT
    assert current[target].version == 8
    assert current[target].content_sha256 == served_content_sha256("v8")
    assert len(ch.calls) == 1


async def _revision(
    conn: Any,
    org: str,
    seq: int,
    version: int,
    label_set: int,
    *,
    last_error: str = "send failed",
    parked: bool = True,
) -> None:
    """A deleted revision of the shadow's key `kept` in the journal, at `seq`, and the
    delivery that points at it, owing the memory row: parked with `last_error`, or owed
    under a lease."""
    at = await conn.fetchval("SELECT now()")
    full = projection_row(
        org=org,
        namespace=SHADOW,
        agent="a",
        memory_key="kept",
        memory_id=str(uuid.uuid4()),
        status="active",
        memory_type="semantic",
        value=f"v{version}",
        version=version,
        tombstoned_at=_DELETED,
        label_set_id=label_set,
    )
    full.pop("value_text")
    await conn.execute(
        f"INSERT INTO loom.memory_journal ({pg_memory.JOURNAL_COLUMNS}) VALUES ($1, $2, $3, "
        "$4, '-', 'a', '-', 'kept', $5, $6, '', 'user:a', 'user', '', $7)",
        org,
        SHADOW,
        seq,
        at,
        uuid.UUID(full["memory_id"]),
        version,
        {"row": pg_memory.sparse_row(pg_memory.encode_row(full)), "audit": {}},
    )
    lease = "'infinity'" if parked else "now() + interval '1 day'"
    await conn.execute(
        "INSERT INTO loom.memory_deliveries (org, namespace, seq, targets, lease_until, "
        f"fenced_until, last_error, committed_at) VALUES ($1, $2, $3, $4, {lease}, now(), "
        "$5, $6)",
        org,
        SHADOW,
        seq,
        pg_memory.MEMORY_ROW,
        last_error,
        at,
    )


async def test_a_kept_shadow_head_carries_the_revisions_its_history_lacks(
    heads: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`pg_memory.heads_with_undelivered` reads, beside each shadow head under a kept set the
    reader does not read, every revision of its row key whose memory row an unsettled
    delivery owes, owed or parked, and `past_time._authority_kept` takes the newest the
    reader does not leave out as the head the history lacks, deleted as it was stored. A
    revision parked with nothing to send, which the history holds, and one under the kept
    set the reader does not read are not taken; an owed one is, since a past-time read
    waits only for its target namespace's deliveries. Once the kept head's own revision is
    owed too, the history need hold no version at or above it (`answer.heads` binds 0).
    `kept_heads_at_keys` reads the same revisions beside a kept head at the asked keys, each
    with its memory id. Neither returns a head outside the read scope. With a kept set the
    reader does not read, the ladder's statement reads the same deliveries and journal rows
    whether the asked keys hold a kept head or not, and with none it reads no delivery.
    Fails when either statement does not run on Postgres, reads parked revisions alone,
    reads a revision the history holds, reads a revision's fields wrong, returns a head
    outside the read scope, or reads the deliveries by whether the asked keys hold a kept
    head rather than by the reader's kept sets."""
    org = unique_org("past-time-undelivered-pg")
    await _write(
        heads,
        org,
        [
            {"key": "kept", "namespace": SHADOW, "version": 9, "label_set": UNREAD_SET},
            {"key": "other", "namespace": SHADOW, "version": 9, "label_set": READ_SET},
        ],
    )
    await _revision(heads, org, 10, 8, READ_SET, parked=False)
    await _revision(heads, org, 11, 7, UNREAD_SET)
    await _revision(heads, org, 12, 6, READ_SET, last_error=pg_memory.PAYLOAD_CLEARED)
    await _revision(heads, org, 13, 5, READ_SET)
    kept, other = ("a", "-", "-", "kept"), ("a", "-", "-", "other")

    def lacking(row: dict[str, Any]) -> list[tuple[int, int, bool]]:
        found = sorted(row["undelivered"], key=lambda r: r["version"])
        return [(r["version"], r["label_set_id"], r["tombstoned_at"] is not None) for r in found]

    expected = [(5, READ_SET, True), (7, UNREAD_SET, True), (8, READ_SET, True)]
    found = {
        r["memory_key"]: r
        for r in await pg_memory.heads_with_undelivered(
            org, SHADOW, [kept, other], [UNREAD_SET], scope=WHOLE_NAMESPACE
        )
    }
    assert list(found) == ["kept"] and lacking(found["kept"]) == expected
    assert {"input_namespaces", "reach_removed"} <= found["kept"]["undelivered"][0].keys()
    elsewhere = ReadFilters(scope="own_user", user_id="u2", session_id=None)
    assert not await pg_memory.heads_with_undelivered(
        org, SHADOW, [kept, other], [UNREAD_SET], scope=elsewhere
    )

    label = LabelScope(
        targets=(NS,), shadows={SHADOW: (READ_SET,)}, kept={SHADOW: frozenset({UNREAD_SET})}
    )
    answer = await past_time._authority_kept(org, NS, [kept, other], WHOLE_NAMESPACE, label)
    assert answer is not None and answer.heads == [(kept, 9)]
    assert list(answer.undelivered) == [kept]
    newest = answer.undelivered[kept]
    assert newest.version == 8 and newest.head is not None
    head, status = newest.head
    assert (head.version, head.tombstoned_at, status) == (8, _DELETED, "active")

    # The kept head's own revision (version 9) still owes its memory row.
    await _revision(heads, org, 14, 9, UNREAD_SET, parked=False)
    answer = await past_time._authority_kept(org, NS, [kept, other], WHOLE_NAMESPACE, label)
    assert answer is not None and answer.heads == [(kept, 0)]
    assert answer.undelivered[kept].version == 8

    (row,) = await pg_memory.kept_heads_at_keys(
        org, SHADOW, ["kept", "other"], [UNREAD_SET], scope=WHOLE_NAMESPACE
    )
    assert (row["memory_key"], row["version"]) == ("kept", 9)
    assert lacking(row) == [*expected, (9, UNREAD_SET, True)]
    assert all(uuid.UUID(r["memory_id"]) for r in [row, *row["undelivered"]])

    # The ladder's statement reads the deliveries and their journal rows by the reader's
    # kept sets alone: the same scans, with the same rows, whether a kept head is asked.
    sent: list[tuple[str, tuple[Any, ...]]] = []
    fetch = pg.fetch

    async def recorded(sql: str, *args: Any) -> Any:
        sent.append((sql, args))
        return await fetch(sql, *args)

    async def backlog_scans(keys: list[str], kept_sets: list[int]) -> list[str]:
        """The plan's scans of the deliveries and the journal for the ladder's statement."""
        sent.clear()
        await pg_memory.kept_heads_at_keys(org, SHADOW, keys, kept_sets, scope=WHOLE_NAMESPACE)
        ((sql, args),) = sent
        explain = f"EXPLAIN (ANALYZE, COSTS OFF, TIMING OFF, SUMMARY OFF) {sql}"
        plan = [r[0] for r in await heads.fetch(explain, *args)]
        return [
            line.strip()
            for line in plan
            if " on memory_deliveries " in line or " on memory_journal" in line
        ]

    monkeypatch.setattr(pg, "fetch", recorded)
    asked = await backlog_scans(["kept"], [UNREAD_SET])
    read = [line for line in asked if " on memory_deliveries " in line]
    assert read and not any("never executed" in line for line in read), asked
    assert await backlog_scans(["other"], [UNREAD_SET]) == asked
    unkept = await backlog_scans(["kept"], [])
    assert all("never executed" in line for line in unkept if " on memory_deliveries " in line)
