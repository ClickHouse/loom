"""The statement a mirrored mail source's turn end reads the copies mail uploads wrote
with (`sources.uploaded_threads`), on clickhouse-local over the production table: which
copies are to be renewed, and the order a page holds them in, so each turn's end renews
the copies the one before left."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from server.knowledge.domain import access_list
from server.knowledge.domain.access_list import AccessList
from server.knowledge.domain.assigned_source import assigned_prefix
from server.knowledge.domain.mail_ingest import MAIL_UPLOAD_KEY
from server.knowledge.domain.sources import SYNC_WORKER_ACTOR
from server.knowledge.store import sources
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

SOURCE = "00000000-0000-4000-8000-000000000001"
MIRROR = "acl-0123456789abcdef01234567"
BOX, OTHER_BOX = "b" * 64, "c" * 64
ANA, BEN = "ana@example.com", "ben@example.com"
NOW = datetime(2026, 2, 3, 12, 0, tzinfo=UTC)
# The mailbox's current list, as a turn's end gives it to a copy, less the time it was read.
CURRENT = access_list.to_json(AccessList(emails=(ANA,), discoverability="named"))
# Half the source's bound before NOW: a list read before it is due.
DUE_MS = int((NOW - timedelta(minutes=30)).timestamp() * 1000)


def _copy(
    name: str,
    emails: tuple[str, ...],
    read: timedelta | None,
    *,
    mailbox: str = BOX,
    actor: str = SYNC_WORKER_ACTOR,
    superseded: bool = False,
) -> str:
    """One `loom.documents` row: a copy of SOURCE that an upload wrote for `mailbox` ('' for
    one the worker sent), its list naming `emails`, read `read` before NOW (None for a list
    with no time)."""
    at = "" if read is None else (NOW - read).isoformat()
    access = access_list.to_json(AccessList(emails=emails, checked_at=at, discoverability="named"))
    metadata = json.dumps({MAIL_UPLOAD_KEY: mailbox} if mailbox else {})
    gone = "now()" if superseded else "NULL"
    return (
        f"('acme', '{MIRROR}', '{assigned_prefix(SOURCE)}{name}', 'Thread {name}', 'text', "
        f"['mail'], '{metadata}', '{access}', 1, {gone}, '{actor}')"
    )


def _documents(*rows: str) -> Any:
    return LocalCH(
        ddl("documents"),
        "INSERT INTO loom.documents (org, namespace, source_uri, title, content, tags, "
        "metadata, access_json, version, superseded_at, actor) VALUES " + ", ".join(rows),
    )


async def _page(ch: Any, limit: int = 500, *, mailbox: str = BOX) -> list[tuple[str, bool]]:
    rows = await sources.uploaded_threads(
        "acme", MIRROR, SOURCE, mailbox, CURRENT, DUE_MS, limit, ch=ch
    )
    return [(r["source_uri"].removeprefix(assigned_prefix(SOURCE)), r["stale"]) for r in rows]


async def test_the_copies_off_the_list_come_first_then_the_oldest_due() -> None:
    """Fails when a copy whose list names other members waits behind one only past half
    the bound, when a copy past half the bound or with no time is not to be renewed, when
    one read since is, whatever its read time, or when a page does not start where the
    renewals of the one before leave the oldest."""
    ch = _documents(
        _copy("fresh", (ANA,), timedelta(minutes=10)),
        _copy("moved", (ANA, BEN), timedelta(minutes=5)),
        _copy("old", (ANA,), timedelta(hours=1)),
        _copy("older", (ANA,), timedelta(hours=2)),
        _copy("untimed", (ANA,), None),
        _copy("fresher", (ANA,), timedelta(minutes=1)),
    )
    assert await _page(ch) == [
        ("moved", True),
        ("untimed", True),
        ("older", True),
        ("old", True),
        ("fresh", False),
        ("fresher", False),
    ]
    assert await _page(ch, 2) == [("moved", True), ("untimed", True)]


async def test_only_the_live_copies_an_upload_wrote_for_the_mailbox_are_read() -> None:
    """Fails when a thread the worker sent, another mailbox's upload, a retired copy or
    another writer's document is read as an uploaded copy of the mailbox, or when a stale
    copy is answered without the title, tags and metadata its renewal writes again."""
    ch = _documents(
        _copy("mine", (ANA, BEN), timedelta(minutes=5)),
        _copy("worker", (ANA, BEN), timedelta(minutes=5), mailbox=""),
        _copy("other-box", (ANA, BEN), timedelta(minutes=5), mailbox=OTHER_BOX),
        _copy("retired", (ANA, BEN), timedelta(minutes=5), superseded=True),
        _copy("member", (ANA, BEN), timedelta(minutes=5), actor="user:wes"),
    )
    (row,) = await sources.uploaded_threads(
        "acme", MIRROR, SOURCE, BOX, CURRENT, DUE_MS, 500, ch=ch
    )
    assert row["source_uri"].endswith("mine") and row["stale"]
    assert (row["title"], row["tags"], row["metadata"]) == (
        "Thread mine",
        ["mail"],
        {MAIL_UPLOAD_KEY: BOX},
    )
    assert row["checked_at"] == (NOW - timedelta(minutes=5)).isoformat()
    assert await _page(_documents(_copy("worker", (ANA,), None, mailbox=""))) == []
