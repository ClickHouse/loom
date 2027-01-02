"""The revision a correction compares a memory reference with, read from the Postgres
authority's heads (`pg_memory.live_versions_by_ids`): for every id and read scope it is
the version of the row a read by id serves (`head_by_id`, less a head past its expiry), or
absent exactly where that read finds none."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any

import pytest

from server.core import label_scope, pg
from server.core.label_scope import LabelScope
from server.core.naming import shadow_of
from server.identity.domain.read_scope import WHOLE_NAMESPACE, ReadFilters
from server.memory.store import pg_memory
from tests.integration._pg_database import own_database
from tests.integration._stored_memory import seal_as_boot

pytestmark = pytest.mark.asyncio

OWN_USER = ReadFilters(scope="own_user", user_id="u1", session_id=None)
OWN_SESSION = ReadFilters(scope="own_session", user_id="u1", session_id="s1")
PAST, AHEAD = "2000-01-01T00:00:00", "2999-01-01T00:00:00"


@pytest.fixture
async def conn(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Any]:
    import asyncpg

    async with own_database() as dsn:
        c = await asyncpg.connect(dsn)
        try:
            await pg.init_connection(c)
            monkeypatch.setattr(pg, "fetch", c.fetch)
            monkeypatch.setattr(pg, "fetchrow", c.fetchrow)
            yield c
        finally:
            await c.close()


async def _head(
    conn: Any,
    key: str,
    version: int,
    *,
    memory_id: uuid.UUID | None = None,
    user: str = "u1",
    ns: str = "n",
    **row: Any,
) -> str:
    memory_id = memory_id or uuid.uuid4()
    await conn.execute(
        "INSERT INTO loom.memory_current (org, namespace, agent, user_id, session_id, "
        "memory_key, memory_id, version, seq, content_sha256, row) "
        "VALUES ('o', $1, 'a', $2, 's1', $3, $4, $5, $5, '', $6)",
        ns,
        user,
        key,
        memory_id,
        version,
        {"memory_id": str(memory_id), "version": version, **row},
    )
    return str(memory_id)


def _past_expiry(head: dict[str, Any]) -> bool:
    expires_at = head["expires_at"]
    now = datetime.now(UTC).replace(tzinfo=None)
    return expires_at is not None and expires_at <= now


async def test_each_version_is_the_one_a_read_by_id_serves(conn: Any) -> None:
    live = await _head(conn, "live", 7)
    gone = await _head(conn, "gone", 3, tombstoned_at="2026-01-01T00:00:00")
    high_expired = await _head(conn, "high-expired", 2, sensitivity="high", expires_at=PAST)
    kept = await _head(conn, "kept", 5, sensitivity="high", expires_at=AHEAD)
    # past its expiry with no stored sensitivity, and as `medium`: expired as a `high` one
    expired = await _head(conn, "expired", 10, expires_at=PAST)
    medium = await _head(conn, "medium", 10, sensitivity="medium", expires_at=PAST)
    ahead = await _head(conn, "ahead", 11, expires_at=AHEAD)
    theirs = await _head(conn, "theirs", 4, user="u2")
    elsewhere = await _head(conn, "elsewhere", 6, ns="m")
    # one id restored under a second key: the newest head answers
    back = uuid.uuid4()
    await _head(conn, "back-old", 3, memory_id=back)
    await _head(conn, "back-new", 8, memory_id=back)
    # the newest head is past its expiry: the older live copy does not stand in for it
    shadowed = uuid.uuid4()
    await _head(conn, "shadow-old", 1, memory_id=shadowed)
    await _head(conn, "shadow-new", 9, memory_id=shadowed, sensitivity="high", expires_at=PAST)

    await seal_as_boot(conn)
    ids = [live, gone, high_expired, kept, expired, medium, ahead, theirs, elsewhere]
    ids += [str(back), str(shadowed)]
    for scope in (WHOLE_NAMESPACE, OWN_USER, OWN_SESSION):
        expected = {}
        for mid in ids:
            head = await pg_memory.head_by_id(mid, scope=scope, org="o", namespace="n")
            if head is not None and not _past_expiry(head):
                expected[mid] = int(head["version"])
        found = await pg_memory.live_versions_by_ids("o", "n", ids, scope=scope)
        assert found == expected, scope
    whole = await pg_memory.live_versions_by_ids("o", "n", ids, scope=WHOLE_NAMESPACE)
    assert whole == {live: 7, kept: 5, ahead: 11, theirs: 4, str(back): 8}
    own = await pg_memory.live_versions_by_ids("o", "n", ids, scope=OWN_USER)
    assert own == {live: 7, kept: 5, ahead: 11, str(back): 8}


async def test_a_version_tie_between_the_two_names_goes_to_the_namespaces_own_head(
    conn: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a read by id orders the heads of an id under the namespace and its
    derived shadow by version alone: at one version Postgres may answer either. The
    namespace's own answers, whose name sorts first (`COLLATE "C"`): the read of one id,
    the version a correction compares, where a head of the namespace past its expiry
    leaves the id absent whatever its shadow holds, and both picks of a conflict's target
    and peers. A newer head under either name answers before an older one."""
    shadow = shadow_of("n")

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return LabelScope(targets=targets, shadows={shadow: (7,)})

    monkeypatch.setattr(label_scope, "_loader", load)
    tied, ahead, high_expired = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    # The shadow's heads are stored first, so a scan in stored order meets them first.
    in_shadow = {"ns": shadow, "label_set_id": 7, "status": "active"}
    await _head(conn, "tied", 3, memory_id=tied, **in_shadow)
    await _head(conn, "ahead", 5, memory_id=ahead, **in_shadow)
    await _head(conn, "high-expired", 3, memory_id=high_expired, **in_shadow)
    await _head(conn, "tied", 3, memory_id=tied, status="conflicted")
    await _head(conn, "ahead", 4, memory_id=ahead, status="conflicted")
    await _head(
        conn, "high-expired", 3, memory_id=high_expired, sensitivity="high", expires_at=PAST
    )
    await seal_as_boot(conn)

    ids = [str(tied), str(ahead), str(high_expired)]
    heads = {
        mid: await pg_memory.head_by_id(mid, scope=WHOLE_NAMESPACE, org="o", namespace="n")
        for mid in ids
    }
    assert {mid: (h["namespace"], int(h["version"])) for mid, h in heads.items() if h} == {
        str(tied): ("n", 3),
        str(ahead): (shadow, 5),
        str(high_expired): ("n", 3),
    }
    found = await pg_memory.live_versions_by_ids("o", "n", ids, scope=WHOLE_NAMESPACE)
    assert found == {str(tied): 3, str(ahead): 5}
    for mid, namespace in ((tied, "n"), (ahead, shadow)):
        rows = await pg_memory.revision_heads(
            "o", "n", str(mid), peer_id=None, scope=WHOLE_NAMESPACE
        )
        assert [(str(r["memory_id"]), r["namespace"]) for r in rows] == [(str(mid), namespace)]
