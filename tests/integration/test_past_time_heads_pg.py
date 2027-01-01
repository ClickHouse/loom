"""Under the Postgres authority, the heads a past-time read by key, `memory.history` and the
check of a `memory.changes` page judge a key by (`past_time._authority_heads`, what
`bounds_and_heads` returns) are the key's heads in the namespace and in the shadow the
reader reads, inside its read scope, one under each name; the one a read by key serves
(`served_head`) is a live head before a deleted or expired one, and a served head before a
newer one. A key whose only head is in the shadow has that head, as the ClickHouse change
statement reads each name's head (`past_time._changes`). Today's rows of a key
(`past_time.rows_today`, one under each name, of which a read by key serves the one
`served_head` picks) and the rows at a kind's keys (`reads.kind_heads`) are read from the
same heads under the reader's condition: a kind's rows are every live head, a person's
kept version and the shared one both. A shadow head under a kept set the reader does not
read is read with each revision of its row key the history lacks, owed or parked
(`pg_memory.heads_with_undelivered`, `pg_memory.kept_heads_at_keys`), by the journal's row
key index and each delivery's primary key, as the statements' executed plans show. The
heads are written to a Postgres database of the test's own, each as a commit stores it."""

from __future__ import annotations

import json
import os
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from server.core import hourly_partitions, label_scope, naming, pg
from server.core.label_scope import LabelScope, RequestedRow
from server.identity.domain.read_scope import WHOLE_NAMESPACE, ReadFilters
from server.memory.app import upstream
from server.memory.app.past_time import served_head
from server.memory.store import past_time, pg_journal, pg_memory, reads
from tests.integration._pg_database import own_database, with_database
from tests.integration._resources import unique_org
from tests.integration._stored_memory import seal_as_boot
from tests.unit.memory_rows import projection_row

pytestmark = pytest.mark.asyncio

NS = "team"
SHADOW = naming.shadow_of(NS)
# The shadow's label set the reader may read, and one it may not.
READ_SET, UNREAD_SET = 7, 8
# A removal entry a head of the namespace carries.
REMOVED = "e1#4:everyone"
# The memory a shared head and a person's kept version of it hold.
KEPT_ID = "00000000-0000-4000-8000-000000000011"
_DELETED = datetime(2026, 1, 2)
# After `_DELETED`: a head that expired then is past its expiry.
_NOW = datetime(2026, 1, 3, tzinfo=UTC)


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


async def _write(conn: Any, org: str, rows: list[dict[str, Any]]) -> None:
    """Each row as the Postgres head of its key in its namespace, as a commit stores it,
    sealed."""
    for seq, r in enumerate(rows, start=1):
        full = projection_row(
            org=org,
            namespace=r["namespace"],
            agent=r.get("agent", "a"),
            user_id=r.get("user_id", "-"),
            memory_key=r["key"],
            memory_id=r.get("memory_id") or str(uuid.uuid4()),
            status=r.get("status", "active"),
            memory_type="semantic",
            value=f"v{r['version']}",
            version=r["version"],
            tombstoned_at=_DELETED if r.get("deleted") else None,
            expires_at=r.get("expires_at", _DELETED if r.get("expired") else None),
            on_expire=r.get("on_expire", ""),
            valid_to=r.get("valid_to"),
            label_set_id=r.get("label_set", 0),
            reach_removed=list(r.get("removed", ())),
            actor=r.get("actor", ""),
            content_sha256=r.get("sha", ""),
        )
        full.pop("value_text")
        await conn.execute(
            "INSERT INTO loom.memory_current (org, namespace, agent, user_id, session_id, "
            "memory_key, memory_id, version, seq, content_sha256, row) "
            "VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11)",
            *(full[c] for c in ("org", "namespace", "agent", "user_id", "session_id")),
            r["key"],
            uuid.UUID(full["memory_id"]),
            r["version"],
            seq,
            r.get("sha", ""),
            pg_memory.sparse_row(pg_memory.encode_row(full)),
        )
    await seal_as_boot(conn)


_HEADS: list[dict[str, Any]] = [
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
    # a person's kept version in the shadow, newer than the shared head at its identity
    {"key": "kept", "namespace": NS, "version": 10, "memory_id": KEPT_ID},
    {
        "key": "kept",
        "namespace": SHADOW,
        "version": 11,
        "label_set": READ_SET,
        "memory_id": KEPT_ID,
    },
    # a head that carries a removal entry, newer than a readable shadow head at its identity
    {"key": "removed", "namespace": NS, "version": 2, "removed": [REMOVED]},
    {"key": "removed", "namespace": SHADOW, "version": 1, "label_set": READ_SET},
]
_IDS = [("a", r.get("user_id", "-"), "-", r["key"]) for r in _HEADS]
_KEYS = sorted({r["key"] for r in _HEADS})
# Under the fixture's scope: today's row of each key, and the rows at the keys, each by its
# name and version.
_TODAY = {
    "shadow_only": (SHADOW, 5),
    "stamped": (SHADOW, 6),
    "both": (NS, 8),
    "theirs": (NS, 2),
    "kept": (SHADOW, 11),
    "removed": (NS, 2),
}
_KINDS = [
    ("both", NS, 8),
    ("both", SHADOW, 7),
    ("kept", NS, 10),
    ("kept", SHADOW, 11),
    ("removed", NS, 2),
    ("removed", SHADOW, 1),
    ("shadow_only", SHADOW, 5),
    ("stamped", SHADOW, 6),
    ("theirs", NS, 2),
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
    ids = _IDS

    def judged(found: dict[Any, past_time.ByName[past_time.Head]]) -> dict[str, tuple[int, bool]]:
        out: dict[str, tuple[int, bool]] = {}
        for k, held in found.items():
            picked = served_head(held, _NOW)
            if picked is not None:
                out[k[3]] = (picked[1].version, picked[1].tombstoned_at is not None)
        return out

    found = await past_time._authority_heads(org, NS, ids, WHOLE_NAMESPACE)
    assert judged(found) == {
        "shadow_only": (5, False),
        "stamped": (6, False),
        "both": (8, False),
        "deleted": (4, True),
        "theirs": (2, False),
        "kept": (11, False),
        "removed": (2, False),
    }
    own = ReadFilters(scope="own_user", user_id="-", session_id=None)
    assert "theirs" not in judged(await past_time._authority_heads(org, NS, ids, own))


async def _three_reads(
    org: str, scope: ReadFilters
) -> tuple[dict[str, tuple[str, int]], list[tuple[str, str, int]], dict[str, int]]:
    """Today's row of each key, the rows at the keys and the version of the head the
    past-time head check judges each key by, as the authority answers them inside `scope`:
    of a key's rows and heads under each name, the one a read by key serves
    (`served_head`)."""
    today = await past_time.rows_today(org, NS, _IDS, scope=scope)
    kinds = await reads.kind_heads(org, NS, _KEYS, scope=scope)
    checked = await past_time._authority_heads(org, NS, _IDS, scope)
    return (
        {k[3]: _served({n: _head_of(r) for n, r in rows.items()}) for k, rows in today.items()},
        sorted((h.memory_key, h.namespace, h.version) for h in kinds),
        {k[3]: _served(held)[1] for k, held in checked.items()},
    )


def _head_of(row: Any) -> past_time.Head:
    return past_time.Head(
        row.version, row.tombstoned_at, row.expires_at, row.created_at, row.status
    )


def _served(held: past_time.ByName[past_time.Head]) -> tuple[str, int]:
    """The name and version of the head a read by key serves of `held`."""
    picked = served_head(held, _NOW)
    assert picked is not None
    return picked[0], picked[1].version


async def test_today_s_rows_and_a_kind_s_rows_are_read_in_the_shadow_the_reader_reads(
    heads: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Today's row of a key (`past_time.rows_today`, the one a read by key serves of its
    rows under each name) is the newest live head of the key in the namespace and the
    shadow under the reader's condition, a person's kept version over the older shared
    head among them, and the rows at a kind's keys (`reads.kind_heads`) are every live head
    there, both of those, as the ClickHouse statements read them. Fails when the rows at a
    kind's keys are read from the namespace alone (no shadow head), or either read serves a
    deleted head, one of a label set the reader may not read, or one outside its read
    scope."""
    org = unique_org("today-kind-heads-pg")
    await _write(heads, org, _HEADS)
    monkeypatch.setattr(pg, "enabled", lambda: True)
    today, kinds, _ = await _three_reads(org, WHOLE_NAMESPACE)
    assert today == _TODAY
    assert kinds == _KINDS
    own = ReadFilters(scope="own_user", user_id="-", session_id=None)
    today, kinds, _ = await _three_reads(org, own)
    assert "theirs" not in today and "theirs" not in {k for k, _, _ in kinds}


@pytest.mark.parametrize(
    "left_out",
    [{"unheld": {NS: (REMOVED,)}}, {"summary_unread": True}],
    ids=["entry_not_held", "removals_unread"],
)
async def test_a_head_carrying_an_entry_the_reader_does_not_hold_is_read_by_none(
    heads: Any, monkeypatch: pytest.MonkeyPatch, left_out: dict[str, Any]
) -> None:
    """A removal entry the reader does not hold, or removals that could not be read, leave
    out the head that carries one from today's rows, a kind's rows and the past-time head
    check alike: the older readable shadow head at its identity is read in its place by
    all three, and every other head reads as it does without them. Fails when the
    condition is not tested, or is tested on the rows a read by the names alone picked, so
    that the hidden newer head ends the key's read before the readable one."""

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return LabelScope(targets=targets, shadows={SHADOW: (READ_SET,)}, **left_out)

    org = unique_org("removal-heads-pg")
    await _write(heads, org, _HEADS)
    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(label_scope, "_loader", load)
    today, kinds, checked = await _three_reads(org, WHOLE_NAMESPACE)
    assert today == {**_TODAY, "removed": (SHADOW, 1)}
    assert kinds == [row for row in _KINDS if row[:2] != ("removed", NS)]
    assert checked["removed"] == 1 and checked["kept"] == 11


async def test_a_kind_s_rows_are_kept_and_cut_in_the_statement_as_under_clickhouse(
    heads: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The rows at a kind's keys (`pg_memory.readable_key_heads`) keep what the ClickHouse
    statement keeps: a head in a served status that has neither expired (a demoted one
    still serves) nor passed its validity; at most `KIND_HEADS_PER_KEY` a key, by identity,
    the identity named first leading its key. The cut is six here, one below the heads of
    `h`, so a cut before the filter drops a served one. Fails when the statement filters or
    cuts otherwise, or cuts before its status filter; the unit pin test holds the expiry and
    validity test inside the ranked rows."""
    later = datetime.now(UTC).replace(tzinfo=None) + timedelta(days=365)
    org = unique_org("kind-heads-cut-pg")
    rows: list[dict[str, Any]] = [
        {"key": "h", "agent": "live"},
        {"key": "h", "agent": "expired", "expired": True},
        {"key": "h", "agent": "demoted", "expired": True, "on_expire": "demote"},
        {"key": "h", "agent": "superseded", "status": "superseded"},
        {"key": "h", "agent": "ended", "valid_to": _DELETED},
        {"key": "h", "agent": "proposed", "status": "proposed"},
        {"key": "h", "agent": "unexpired", "expires_at": later, "valid_to": later},
        *({"key": "many", "agent": f"a{i}"} for i in range(8)),
    ]
    await _write(heads, org, [{"namespace": NS, "version": 1, **r} for r in rows])
    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(reads, "KIND_HEADS_PER_KEY", 6)

    async def agents(keys: list[str], **kw: Any) -> list[str]:
        return [h.agent for h in await reads.kind_heads(org, NS, keys, scope=WHOLE_NAMESPACE, **kw)]

    # A cut taken before the filter would serve demoted and live alone.
    served = ["demoted", "live", "unexpired"]
    assert await agents(["h"]) == served
    assert await agents(["many", "h"]) == [*served, *(f"a{i}" for i in range(6))]
    assert await agents(["many"], first=("a7", "-", "-")) == ["a7", *(f"a{i}" for i in range(5))]


# The shadow's label set the reader reads on its own rows alone, the one an open publication
# request lets it read one version of, the reader, and that version's content hash.
OWN_ONLY_SET, REQUESTED_SET = 9, 10
READER = "human:ana"
ASKED_SHA = "c" * 64
ASKED_IDS = ("00000000-0000-4000-8000-000000000024", "00000000-0000-4000-8000-000000000025")
_LIVE_ONLY: list[dict[str, Any]] = [
    # a shared head and the reader's newer own row at its identity, and that row alone
    {"key": "own_only", "namespace": NS, "version": 20},
    {
        "key": "own_only",
        "namespace": SHADOW,
        "version": 21,
        "label_set": OWN_ONLY_SET,
        "actor": READER,
    },
    {
        "key": "own_only_alone",
        "namespace": SHADOW,
        "version": 22,
        "label_set": OWN_ONLY_SET,
        "actor": READER,
    },
    # a shared head and a newer requested version at its identity, and one alone
    {"key": "requested", "namespace": NS, "version": 23},
    *(
        {
            "key": key,
            "namespace": SHADOW,
            "version": version,
            "label_set": REQUESTED_SET,
            "memory_id": memory_id,
            "sha": ASKED_SHA,
        }
        for key, version, memory_id in zip(
            ("requested", "requested_alone"), (24, 25), ASKED_IDS, strict=True
        )
    ),
]


async def test_the_head_check_reads_the_rows_today_s_read_reads(
    heads: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The reader reads a shadow set on its own rows alone and one version an open
    publication request lets in. A read of the live heads on `loom.memory`'s rules
    (`served_key_heads`) keeps both, so they are stored as such rows. Today's row of each
    key (`rows_today`) and the head the past-time check judges it by (`_authority_heads`)
    read the reader's own rows and no requested version, as their ClickHouse statements
    do: both are the reader's newer own row where it holds one, and the shared head where
    the newer row is a requested version, and a key holding only a requested version has
    neither. Fails when the two reads keep different rows, so `run.reliance` reports a
    version whose text today's read does not serve."""

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        asked = tuple(RequestedRow(m, REQUESTED_SET, ASKED_SHA, NS) for m in ASKED_IDS)
        return LabelScope(
            targets=targets,
            shadows={SHADOW: (READ_SET,)},
            own_only={SHADOW: frozenset({OWN_ONLY_SET})},
            own_actor=READER,
            requested={SHADOW: asked},
        )

    org = unique_org("live-only-heads-pg")
    await _write(heads, org, _LIVE_ONLY)
    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(label_scope, "_loader", load)
    ids = sorted({("a", "-", "-", r["key"]) for r in _LIVE_ONLY})
    label = await label_scope.scope(org, [NS])
    live = await pg_memory.served_key_heads(org, ids, label=label, scope=WHOLE_NAMESPACE)
    assert {k[3]: int(h["version"]) for k, h in live.items()} == {
        "own_only": 21,
        "own_only_alone": 22,
        "requested": 24,
        "requested_alone": 25,
    }
    today = await past_time.rows_today(org, NS, ids, scope=WHOLE_NAMESPACE)
    checked = await past_time._authority_heads(org, NS, ids, WHOLE_NAMESPACE)
    served = {"own_only": (SHADOW, 21), "own_only_alone": (SHADOW, 22), "requested": (NS, 23)}
    assert {
        k[3]: _served({n: _head_of(r) for n, r in rows.items()}) for k, rows in today.items()
    } == served
    assert {k[3]: _served(held) for k, held in checked.items()} == served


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
    history = await past_time._authority_heads(org, NS, [key], WHOLE_NAMESPACE)
    # The history holds the deletion beside the live duplicate, one head under each name;
    # a read by key serves the duplicate, as the live read leaves the deletion out.
    assert {n: (h.version, h.tombstoned_at is not None) for n, h in history[key].items()} == {
        live["namespace"]: (8, False),
        deleted["namespace"]: (9, True),
    }
    picked = served_head(history[key], _NOW)
    assert picked is not None and picked[1].version == 8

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
    history = await past_time._authority_heads(org, NS, [key], WHOLE_NAMESPACE)
    # The history holds the expired head beside the live one, one under each name; a read
    # by key serves the live one, as the live read leaves the expired one out.
    assert {n: h.version for n, h in history[key].items()} == {
        live["namespace"]: 8,
        expired["namespace"]: 9,
    }
    picked = served_head(history[key], _NOW)
    assert picked is not None and picked[1].version == 8
    waited: list[str] = []

    async def publish(_org: str, namespaces: list[str], **_: object) -> bool:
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
    reader does not read, each statement reads the journal rows of the asked key and the
    delivery of each, and tests that backlog against the heads, alike whether the key holds
    a kept head or not; another key's backlog is none of it, and with no such set it reads
    no delivery. Fails when either statement does not run on Postgres, reads parked
    revisions alone, reads a revision the history holds, reads a revision's fields wrong,
    returns a head outside the read scope, reads or tests the backlog by whether the asked
    keys hold a kept head rather than by the reader's kept sets, or reads the backlog of
    keys it was not asked."""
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
    assert {"input_namespaces", "reach_removed", "actor"} <= found["kept"]["undelivered"][0].keys()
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
    head = newest.head
    assert (head.version, head.tombstoned_at, head.status) == (8, _DELETED, "active")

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

    # Each statement reads the asked key's journal rows and their deliveries, and tests
    # that backlog against the heads, by the reader's kept sets and the asked key alone: the
    # same scans, with the same rows, whether the key's head is under a kept set (8) or
    # under none (9 holds no head). The key's four revisions owed or parked with something
    # to send are the backlog; the key "other" has none.
    for read in _KEPT_READS:
        asked = await _kept_heads_plan(heads, monkeypatch, read, org, "kept", [UNREAD_SET])
        reads = _backlog_reads(asked)
        assert [r for r in reads if r[1] == "backlog"] == [("CTE Scan", "backlog", 1, 4)], reads
        delivered = [r for r in reads if r[1].startswith("memory_deliveries")]
        assert delivered and all(loops for _, _, loops, _ in delivered), reads
        unheld = await _kept_heads_plan(heads, monkeypatch, read, org, "kept", [UNREAD_SET + 1])
        assert _backlog_reads(unheld) == reads
        assert any(
            n.get("CTE Name") == "undelivered" and n.get("Actual Loops")
            for n in _nodes(unheld["Plan"])
        )
        unasked = await _kept_heads_plan(heads, monkeypatch, read, org, "other", [UNREAD_SET])
        assert [r for r in _backlog_reads(unasked) if r[1] == "backlog"] == [
            ("CTE Scan", "backlog", 1, 0)
        ]
        unkept = await _kept_heads_plan(heads, monkeypatch, read, org, "kept", [])
        assert not any(loops for _, name, loops, _ in _backlog_reads(unkept) if name != "backlog")


# The kept heads statements: the ladder's, by memory keys, and a past-time read's, by
# identities, each sent for keys of agent "a" under the given kept sets.
_KEPT_READS: dict[str, Callable[[str, list[str], list[int]], Awaitable[Any]]] = {
    "ladder": lambda org, keys, kept_sets: pg_memory.kept_heads_at_keys(
        org, SHADOW, keys, kept_sets, scope=WHOLE_NAMESPACE
    ),
    "past time": lambda org, keys, kept_sets: pg_memory.heads_with_undelivered(
        org, SHADOW, [("a", "-", "-", key) for key in keys], kept_sets, scope=WHOLE_NAMESPACE
    ),
}


async def _kept_heads_plan(
    conn: Any,
    monkeypatch: pytest.MonkeyPatch,
    read: str,
    org: str,
    keys: str | list[str],
    kept_sets: list[int],
    *,
    measured: bool = False,
) -> dict[str, Any]:
    """The executed plan of the kept heads statement `read` for `keys` (one key, or a list
    one statement reads) under `kept_sets`, as `EXPLAIN (ANALYZE, TIMING OFF, FORMAT
    JSON)` returns it, with no clock read at each node: with `measured`, with its costs, its
    buffers and the statement's planning and execution times; otherwise without them, so
    that two runs compare."""
    sent: list[tuple[str, tuple[Any, ...]]] = []

    async def recorded(sql: str, *args: Any) -> list[Any]:
        sent.append((sql, args))
        return []

    with monkeypatch.context() as patched:
        patched.setattr(pg, "fetch", recorded)
        await _KEPT_READS[read](org, [keys] if isinstance(keys, str) else keys, kept_sets)
    ((sql, args),) = sent
    options = "BUFFERS" if measured else "COSTS OFF, SUMMARY OFF"
    explain = f"EXPLAIN (ANALYZE, TIMING OFF, {options}, FORMAT JSON) {sql}"
    value = await conn.fetchval(explain, *args)
    (plan,) = json.loads(value) if isinstance(value, str) else value
    return dict(plan)


def _nodes(node: dict[str, Any]) -> Iterator[dict[str, Any]]:
    """`node` and every node under it, its sub-plans and the plans of its CTEs included."""
    yield node
    for child in node.get("Plans", ()):
        yield from _nodes(child)


def _read_rows(node: dict[str, Any]) -> int:
    """The rows plan node `node` read over all its runs, those its filter removed
    included."""
    rows = node.get("Actual Rows", 0) + node.get("Rows Removed by Filter", 0)
    return round(float(rows) * int(node.get("Actual Loops", 0)))


def _backlog_reads(plan: dict[str, Any]) -> list[tuple[str, str, int, int]]:
    """Each node of `plan` that reads the deliveries, the journal or the stored backlog:
    its type, what it reads, how often it ran, and the rows it read, those its filter
    removed included."""
    reads = []
    for n in _nodes(plan["Plan"]):
        name = n.get("Relation Name") or n.get("CTE Name") or ""
        if name.startswith(("memory_deliveries", "memory_journal")) or name == "backlog":
            reads.append((n["Node Type"], name, int(n.get("Actual Loops", 0)), _read_rows(n)))
    return reads


def _through(node: dict[str, Any], indexes: set[str]) -> bool:
    """Whether scan `node` reads its table through one of `indexes`: an index scan of one,
    or a bitmap heap scan over a bitmap index scan of one."""
    if node.get("Index Name") in indexes:
        return True
    return node["Node Type"] == "Bitmap Heap Scan" and any(
        n["Node Type"] == "Bitmap Index Scan" and n.get("Index Name") in indexes
        for n in _nodes(node)
    )


def _print_plan(plan: dict[str, Any]) -> None:
    """The statement's planning and execution times, then each node of `plan` with its
    runs, rows and buffers (shown under `-s` or `-rP`)."""
    print(f"  planning {plan['Planning Time']} ms, execution {plan['Execution Time']} ms")
    for n in _nodes(plan["Plan"]):
        print(
            f"  {n['Node Type']} {n.get('Relation Name') or n.get('CTE Name') or ''}"
            f" {n.get('Subplan Name') or ''}: loops {n.get('Actual Loops')},"
            f" rows {n.get('Actual Rows')}, removed {n.get('Rows Removed by Filter', 0)},"
            f" shared hit {n.get('Shared Hit Blocks')}, read {n.get('Shared Read Blocks')},"
            f" temp read {n.get('Temp Read Blocks')}, written {n.get('Temp Written Blocks')}"
        )


async def _row_key_indexes(conn: Any) -> set[str]:
    """The partitions' indexes of the journal's row key index."""
    rows = await conn.fetch(
        "SELECT c.relname::text FROM pg_inherits i JOIN pg_class c ON c.oid = i.inhrelid "
        "WHERE i.inhparent = 'loom.memory_journal_by_key'::regclass"
    )
    return {r[0] for r in rows}


# The backlog of the measured case: owed and parked deliveries of other row keys.
_BACKLOG = 10_000


@pytest.mark.parametrize("read", list(_KEPT_READS))
async def test_the_kept_heads_statement_reads_the_asked_keys_backlog_alone(
    heads: Any, monkeypatch: pytest.MonkeyPatch, read: str
) -> None:
    """Over a backlog of `_BACKLOG` owed and parked deliveries of other row keys beside the
    kept head's own two revisions, each kept heads statement reads, for the kept key, those
    two journal rows through the journal's row key index (`memory_journal_by_key`) and
    their deliveries by primary key, and none of the other keys' backlog; it reads the
    same rows whether the key's head is under a kept set or not, and none for a key with
    no revision. It tests each backlog row against the heads by a hashed sub-select, whose
    table also holds a row that matches none, so each row is hashed and looked up either
    way. With no parallel worker, so that the runs take one plan, it prints each plan's
    nodes with their rows and buffers, and the statement's planning and execution times
    with no clock read at each node: the measurement of what such a backlog costs a read
    (shown under `-s` or `-rP`). Fails when a statement reads the journal by anything but
    that index, the deliveries by anything but their primary key, any row of the other
    keys' backlog, different rows by whether a kept head is found, or matches the backlog
    by anything but a hashed sub-select: a plain one, which a marker Postgres folds out of
    the test leaves, scans every head for each row, so its work grows with the heads
    found."""
    org = unique_org("past-time-backlog-pg")
    await _write(
        heads,
        org,
        [
            {"key": "kept", "namespace": SHADOW, "version": 9, "label_set": UNREAD_SET},
            {"key": "other", "namespace": SHADOW, "version": 9, "label_set": READ_SET},
        ],
    )
    await _revision(heads, org, 10, 8, READ_SET, parked=False)
    await _revision(heads, org, 11, 7, READ_SET)
    at = await heads.fetchval("SELECT now()")
    stored = projection_row(
        org=org,
        namespace=SHADOW,
        agent="a",
        memory_key="k",
        memory_id=str(uuid.uuid4()),
        status="active",
        memory_type="semantic",
        value="a stored value of a usual length " * 8,
        version=1,
        label_set_id=READ_SET,
    )
    stored.pop("value_text")
    payload = {"row": pg_memory.sparse_row(pg_memory.encode_row(stored)), "audit": {}}
    await heads.execute(
        f"INSERT INTO loom.memory_journal ({pg_memory.JOURNAL_COLUMNS}) SELECT $1::text, "
        "$2::text, 1000 + g, $3::timestamptz, '-', 'a', '-', 'k' || g, gen_random_uuid(), 1, "
        "'', 'user:a', 'user', '', $4::jsonb FROM generate_series(1, $5::int) AS g",
        org,
        SHADOW,
        at,
        payload,
        _BACKLOG,
    )
    await heads.execute(
        "INSERT INTO loom.memory_deliveries (org, namespace, seq, targets, lease_until, "
        "fenced_until, last_error, committed_at) SELECT $1::text, $2::text, 1000 + g, "
        "$3::smallint, CASE WHEN g % 2 = 0 THEN 'infinity'::timestamptz ELSE now() + "
        "interval '1 day' END, now(), 'send failed', $4::timestamptz "
        "FROM generate_series(1, $5::int) AS g",
        org,
        SHADOW,
        pg_memory.MEMORY_ROW,
        at,
        _BACKLOG,
    )
    for table in ("memory_current", "memory_deliveries", "memory_journal"):
        await heads.execute(f"ANALYZE loom.{table}")
    await heads.execute("SET max_parallel_workers_per_gather = 0")

    measured: dict[str, dict[str, Any]] = {}
    for case, key, kept_sets in (
        ("kept", "kept", [UNREAD_SET]),
        ("unheld", "kept", [UNREAD_SET + 1]),
        ("other", "other", [UNREAD_SET]),
    ):
        plan = await _kept_heads_plan(heads, monkeypatch, read, org, key, kept_sets, measured=True)
        measured[case] = plan
        print(
            f"{read} kept heads statement, key {key!r} under {kept_sets}, backlog {_BACKLOG + 2}:"
        )
        _print_plan(plan)
    reads = _backlog_reads(measured["kept"])
    assert [r for r in reads if r[1] == "backlog"] == [("CTE Scan", "backlog", 1, 2)], reads
    assert _backlog_reads(measured["unheld"]) == reads
    other = _backlog_reads(measured["other"])
    assert [r for r in other if r[1] == "backlog"] == [("CTE Scan", "backlog", 1, 0)], other
    row_key = await _row_key_indexes(heads)
    for case, plan in measured.items():
        nodes = list(_nodes(plan["Plan"]))
        (scan,) = [n for n in nodes if n.get("CTE Name") == "backlog"]
        assert "hashed SubPlan" in scan.get("Filter", ""), scan
        journal = [n for n in nodes if n.get("Relation Name", "").startswith("memory_journal")]
        # The partition holding the rows is read through its row key index; an empty one
        # may be scanned, reading nothing.
        assert any(_through(n, row_key) for n in journal), (case, journal)
        for n in journal:
            assert _through(n, row_key) or not _read_rows(n), (case, n)
        delivered = [n for n in nodes if n.get("Relation Name") == "memory_deliveries"]
        assert all(_through(n, {"memory_deliveries_pkey"}) for n in delivered), delivered
        assert sum(_read_rows(n) for n in [*journal, *delivered]) <= 4, (case, reads)


# The many-keys case: the past hours whose journal partitions hold rows beside the current
# one, the rows of other keys in each, and its owed deliveries of those rows.
_PAST_HOURS, _OTHER_ROWS, _OWED = 49, 1_000, 1_000


@pytest.mark.parametrize("read", list(_KEPT_READS))
async def test_a_kept_heads_statement_of_many_keys_reads_the_partitions_up_to_now(
    heads: Any,
    monkeypatch: pytest.MonkeyPatch,
    record_property: Callable[[str, object], None],
    read: str,
) -> None:
    """With `KEPT_KEYS_MAX` asked keys over a journal of about a hundred hourly partitions,
    the current hour and the `_PAST_HOURS` before it holding rows and the 48 the worker adds
    ahead empty, a kept heads statement reads each partition that holds rows through its
    row key index, each asked key's one revision and no other row, and leaves out each
    partition whose hour starts an hour or more past the statement's start. It records the
    statement's planning and execution times, the journal rows and partitions it read and
    the partitions left out when the plan starts (`Subplans Removed`) in the junit report,
    a passing run's included (`record_property`): the measurement of what the asked keys'
    descents cost a read. It also prints the plan (shown under `-s` or `-rP`). Fails when a
    partition with rows is read by anything but that index, the deliveries by anything but
    their primary key, or a partition ahead is read, and when the ladder's statement, on a
    connection opened after the partitions are made, plans and runs in more than the
    upstream notes give their kept heads' statements in all (`upstream.KEPT_HEADS_S`)."""
    org = unique_org("past-time-many-keys-pg")
    keys = [f"k{n}" for n in range(pg_memory.KEPT_KEYS_MAX)]
    await _write(
        heads, org, [{"key": "k0", "namespace": SHADOW, "version": 9, "label_set": UNREAD_SET}]
    )
    now = await heads.fetchval("SELECT now()")
    current = hourly_partitions.hours_ahead(now)[0]
    hours = [current - timedelta(hours=h) for h in range(1, _PAST_HOURS + 1)]
    # The database holds this hour's partition and the next, or the hour before's if the
    # hour turned since it was made.
    for hour in [*hours, *hourly_partitions.hours_ahead(now)]:
        await heads.execute(
            "CREATE TABLE IF NOT EXISTS "
            f"loom.{hourly_partitions.partition_name(pg_journal.TABLE, hour)} "
            f"PARTITION OF loom.{pg_journal.TABLE} FOR VALUES FROM ('{hour.isoformat()}') "
            f"TO ('{(hour + timedelta(hours=1)).isoformat()}')"
        )
    stored = projection_row(
        org=org,
        namespace=SHADOW,
        agent="a",
        memory_key="k",
        memory_id=str(uuid.uuid4()),
        status="active",
        memory_type="semantic",
        value="a stored value of a usual length " * 8,
        version=1,
        label_set_id=READ_SET,
    )
    stored.pop("value_text")
    payload = {"row": pg_memory.sparse_row(pg_memory.encode_row(stored)), "audit": {}}
    # In each hour with rows, `_OTHER_ROWS` rows of other keys; each asked key's one
    # revision in one of those hours.
    await heads.execute(
        f"INSERT INTO loom.memory_journal ({pg_memory.JOURNAL_COLUMNS}) SELECT $1::text, "
        "$2::text, 1000000 + h * $5::int + g, $3::timestamptz - make_interval(hours => h), "
        "'-', 'a', '-', 'other' || g, gen_random_uuid(), 1, '', 'user:a', 'user', '', "
        "jsonb_build_object('row', jsonb_build_object(), 'audit', jsonb_build_object()) "
        "FROM generate_series(0, $4::int) AS h, generate_series(1, $5::int) AS g",
        org,
        SHADOW,
        now,
        _PAST_HOURS,
        _OTHER_ROWS,
    )
    await heads.execute(
        f"INSERT INTO loom.memory_journal ({pg_memory.JOURNAL_COLUMNS}) SELECT $1::text, "
        "$2::text, 1000 + n, $3::timestamptz - make_interval(hours => n % ($4::int + 1)), "
        "'-', 'a', '-', 'k' || n, gen_random_uuid(), 1, '', 'user:a', 'user', '', $5::jsonb "
        "FROM generate_series(0, $6::int - 1) AS n",
        org,
        SHADOW,
        now,
        _PAST_HOURS,
        payload,
        len(keys),
    )
    # The current hour's owed deliveries of other keys' rows: a backlog the read does not
    # reach, which keeps the deliveries' plan that of a table with rows.
    await heads.execute(
        "INSERT INTO loom.memory_deliveries (org, namespace, seq, targets, lease_until, "
        "fenced_until, last_error, committed_at) SELECT $1::text, $2::text, 1000000 + g, "
        "$3::smallint, now() + interval '1 day', now(), 'send failed', $4::timestamptz "
        "FROM generate_series(1, $5::int) AS g",
        org,
        SHADOW,
        pg_memory.MEMORY_ROW,
        now,
        _OWED,
    )
    for table in ("memory_current", "memory_deliveries", "memory_journal"):
        await heads.execute(f"ANALYZE loom.{table}")

    import asyncpg

    # Measured on a connection of its own, which has planned nothing over these partitions.
    database = await heads.fetchval("SELECT current_database()")
    fresh = await asyncpg.connect(with_database(os.environ["LOOM_PG_DSN"], database))
    try:
        await pg.init_connection(fresh)
        await fresh.execute("SET max_parallel_workers_per_gather = 0")
        before = await fresh.fetchval("SELECT now()")
        plan = await _kept_heads_plan(
            fresh, monkeypatch, read, org, keys, [UNREAD_SET], measured=True
        )
        after = await fresh.fetchval("SELECT now()")
    finally:
        await fresh.close()
    print(f"{read} kept heads statement, {len(keys)} keys, {_PAST_HOURS + 1} hours with rows:")
    _print_plan(plan)
    planning, execution = plan["Planning Time"], plan["Execution Time"]
    tag = "kept_heads_" + read.replace(" ", "_")
    print(f"  {tag}_planning_ms={planning} {tag}_execution_ms={execution}")
    nodes = list(_nodes(plan["Plan"]))
    journal = [n for n in nodes if n.get("Relation Name", "").startswith("memory_journal")]
    read_partitions = {n["Relation Name"] for n in journal}
    removed = sum(int(n.get("Subplans Removed", 0)) for n in nodes)
    print(f"  partitions left out at the plan's start: {removed}")
    for name, value in (
        ("asked_keys", len(keys)),
        ("planning_ms", plan["Planning Time"]),
        ("execution_ms", plan["Execution Time"]),
        ("journal_rows_read", sum(_read_rows(n) for n in journal)),
        ("journal_partitions_read", len(read_partitions)),
        ("journal_partitions_left_out", removed),
    ):
        record_property(f"kept_heads_{read.replace(' ', '_')}_{name}", value)

    partitions = {
        r[0]: hourly_partitions.hour_of(r[0])
        for r in await heads.fetch(
            "SELECT c.relname::text FROM pg_inherits i JOIN pg_class c ON c.oid = i.inhrelid "
            "WHERE i.inhparent = 'loom.memory_journal'::regclass"
        )
    }
    assert len(partitions) == _PAST_HOURS + len(hourly_partitions.hours_ahead(now))
    populated = {p for p, hour in partitions.items() if hour <= current}
    # An hour starting between the two clock reads plus an hour may go either way.
    ahead = {p for p, hour in partitions.items() if hour >= after + timedelta(hours=1)}
    assert len(populated) == _PAST_HOURS + 1 and len(ahead) >= 46
    row_key = await _row_key_indexes(heads)
    behind = {p for p, hour in partitions.items() if hour < before + timedelta(hours=1)}
    assert populated <= behind <= read_partitions, read_partitions
    assert not read_partitions & ahead, read_partitions
    for n in journal:
        if n["Relation Name"] in populated:
            assert _through(n, row_key), n
        else:
            assert _through(n, row_key) or not _read_rows(n), n
    assert sum(_read_rows(n) for n in journal) == len(keys)
    delivered = [n for n in nodes if n.get("Relation Name") == "memory_deliveries"]
    assert delivered and all(_through(n, {"memory_deliveries_pkey"}) for n in delivered)
    if read == "ladder":
        assert planning + execution < upstream.KEPT_HEADS_S * 1000, (planning, execution)
