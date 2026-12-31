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
kept version and the shared one both. The heads are written to a Postgres database of the
test's own, each as a commit stores it."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from server.core import label_scope, naming, pg
from server.core.label_scope import LabelScope, RequestedRow
from server.identity.domain.read_scope import WHOLE_NAMESPACE, ReadFilters
from server.memory.app.past_time import served_head
from server.memory.store import past_time, pg_memory, reads
from tests.integration._pg_database import own_database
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
    statement keeps: by default a head in a served status that has neither expired (a
    demoted one still serves) nor passed its validity, with `held` every head that holds
    its value; at most `KIND_HEADS_PER_KEY` a key, by identity, the identity named first
    leading its key. The cut is six here, which every held head of `h` fits in. Fails when
    the statement filters or cuts otherwise, or cuts before its status filter; the unit pin
    test holds the expiry and validity test inside the ranked rows."""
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
    held = await agents(["h"], held=True)
    assert held == ["demoted", "ended", "expired", "live", "proposed", "unexpired"]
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
