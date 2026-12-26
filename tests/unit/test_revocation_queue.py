"""The statements of the revocation purge on clickhouse-local against the production
tables: the queue's entry written and read back whole, its pending page and count, its
overdue count and its receipt lookup, the walk over a source's copies, the read receipts'
deletes, the holds that keep a source's deferrals and the deferrals at a hold's document
targets."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from server.core.datetimes import UNIX_EPOCH
from server.knowledge.app.removal_audit import address_sha256
from server.knowledge.domain.removals import COPIES_PURGED
from server.knowledge.domain.sources import SYNC_WORKER_ACTOR
from server.knowledge.store import document_removals as removals_store
from server.knowledge.store import legal_holds as holds_store
from server.knowledge.store import revocation_queue as queue
from server.knowledge.store import sources as sources_store
from server.knowledge.store.revocation_queue import PendingPage, Revocation
from server.memory.store import read_receipts
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

ORG, NS, MIRROR = "acme", "eng", "eng-mirror"
LEARNED = datetime(2026, 4, 1, 9, 0, tzinfo=UTC)
_DROP = object()  # a field left out of a stored entry


def _entry(source_id: str = "s-1", **changed: Any) -> Revocation:
    fields: dict[str, Any] = {
        "org": ORG,
        "namespace": NS,
        "name": "notes",
        "source_id": source_id,
        "kind": "gdrive",
        "homes": (NS,),
        "tag": f"source-id:{source_id}",
        "prefix": "",
        "cause": "credential_revoked",
        "learned_at": LEARNED,
        "due_by": LEARNED + timedelta(hours=1),
        "removal_cause": "credential_revoked",
    }
    return Revocation(**(fields | changed))


async def test_an_entry_reads_back_with_every_field(tmp_path: Path) -> None:
    """Fails when a field of the entry is lost or changed on its way through the row, or
    when a later write of the entry does not win."""
    ch = KeptCH(tmp_path, ddl("code_index_state"))
    done = _entry(
        homes=(NS, MIRROR),
        tag="",
        prefix="copies:s-1:",
        cause="source_removed",
        removal_cause="credential_revoked",
        mode_read=False,
        row_version=7,
        state="done",
        walked=2,
        after_uri="copies:s-1:b",
        receipts_walked=1,
        receipts_after="c" * 64,
        removed=5,
        purged=3,
        deferred=2,
        hold_ids=(3, 7),
        done_at=LEARNED + timedelta(minutes=20),
        released_since=LEARNED + timedelta(minutes=19, microseconds=5),
        deferred_since=LEARNED - timedelta(days=2),
    )
    await queue.write(_entry(), ch=ch)
    await queue.write(done, ch=ch)
    pending = _entry("s-2", after_uri="drive/a", cause="access_revoked")
    await queue.write(pending, ch=ch)
    assert await queue.of_sources(ORG, NS, ["s-1", "s-2", "s-3"], ch=ch) == {
        "s-1": done,
        "s-2": pending,
    }
    last = (ORG, NS, pending.key)
    assert await queue.pending_page(("", "", ""), ch=ch) == PendingPage([pending], 1, last)
    assert await queue.pending_page(last, ch=ch) == PendingPage([], 0, last)
    assert await queue.pending_count(("", "", ""), ch=ch) == 1
    assert await queue.pending_count(last, ch=ch) == 0


@pytest.mark.parametrize(
    ("detail", "key"),
    [
        ({"cause": "rotated"}, "s-1"),
        ({"removal_cause": "access_revoked"}, "s-1"),
        ({"homes": []}, "s-1"),
        ({"tag": ""}, "s-1"),
        ({"walked": 2}, "s-1"),
        ({"walked": _DROP}, "s-1"),
        ({"receipts_walked": 2}, "s-1"),
        ({"receipts_after": _DROP}, "s-1"),
        ({"hold_ids": None}, "s-1"),
        ({"done_at": "yesterday"}, "s-1"),
        ({"released_since": "yesterday"}, "s-1"),
        ({"released_since": _DROP}, "s-1"),
        ({"deferred_since": "yesterday"}, "s-1"),
        ({"deferred_since": _DROP}, "s-1"),
        ({}, "s-2"),
    ],
)
async def test_an_entry_this_build_cannot_read_is_left_out(
    tmp_path: Path, detail: dict[str, Any], key: str
) -> None:
    """Fails when an entry of an unknown cause, with no home, no tag or prefix (which
    would walk every copy of its home), a walk or a receipts delete past its homes,
    missing or holding an
    unreadable field this build writes, or under another source's key is read as an
    entry, or when its row is not counted on the page with its key, which the next page
    starts after."""
    ch = KeptCH(tmp_path, ddl("code_index_state"))
    merged = json.loads(queue._detail(_entry())) | detail
    body = {k: v for k, v in merged.items() if v is not _DROP}
    row = {"org": ORG, "namespace": NS, "state_key": queue.state_key(key), "state_value": "pending"}
    await ch.insert(queue.TABLE, [row | {"detail": json.dumps(body)}])
    last = (ORG, NS, queue.state_key(key))
    assert await queue.pending_page(("", "", ""), ch=ch) == PendingPage([], 1, last)


@pytest.mark.parametrize("cause", ["credential_revoked", "access_revoked"])
async def test_an_earlier_build_s_entry_reads_its_cause_s_removal_cause(
    tmp_path: Path, cause: str
) -> None:
    """Fails when an entry an earlier build wrote, which names no removal cause, is left
    out, or reads a removal cause other than the one its records name."""
    ch = KeptCH(tmp_path, ddl("code_index_state"))
    body = json.loads(queue._detail(_entry(cause=cause)))
    del body["removal_cause"]
    row = {"org": ORG, "namespace": NS, "state_key": queue.state_key("s-1")}
    await ch.insert(queue.TABLE, [row | {"state_value": "pending", "detail": json.dumps(body)}])
    found = await queue.of_sources(ORG, NS, ["s-1"], ch=ch)
    assert found == {"s-1": _entry(cause=cause)}
    assert found["s-1"].removal_cause == "credential_revoked"


async def test_a_write_naming_no_copies_is_refused() -> None:
    with pytest.raises(ValueError):
        await queue.write(_entry(tag="", prefix=""))
    with pytest.raises(ValueError):
        await queue.write(_entry(homes=()))


async def test_a_namespace_reads_its_unlisted_pending_entries_by_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a source list reads an entry that is no longer pending, another
    namespace's, a row of another prefix of the state table or a listed source's, when
    the entries are not by name, or when a listed source's entry takes the room of an
    unlisted one under the bound."""
    ch = KeptCH(tmp_path, ddl("code_index_state"))
    zed, ada = _entry("s-1", name="zed"), _entry("s-5", name="ada")
    for item in (zed, ada, _entry("s-4", name="aaron")):
        await queue.write(item, ch=ch)
    await queue.write(_entry("s-2", state="done"), ch=ch)
    await queue.write(_entry("s-3", namespace=MIRROR), ch=ch)
    row = {"org": ORG, "namespace": NS, "state_key": "knowledge_source_retire:s-6"}
    await ch.insert(queue.TABLE, [row | {"state_value": "pending", "detail": "{}"}])
    assert await queue.pending_in(ORG, NS, listed=["s-4"], ch=ch) == [ada, zed]
    monkeypatch.setattr(queue, "LISTED", 1)
    assert await queue.pending_in(ORG, NS, listed=["s-4"], ch=ch) == [ada]


async def test_the_held_page_reads_the_done_entries_a_hold_defers_copies_of(
    tmp_path: Path,
) -> None:
    """Fails when the page of done entries whose released copies' receipts a pass deletes
    misses one a hold still defers copies of, or reads a pending one or one with nothing
    deferred, which every pass would then visit for good."""
    ch = KeptCH(tmp_path, ddl("code_index_state"))
    held = _entry("s-1", state="done", deferred=2, done_at=LEARNED, released_since=LEARNED)
    await queue.write(held, ch=ch)
    await queue.write(_entry("s-2", state="done", deferred=0, done_at=LEARNED), ch=ch)
    await queue.write(_entry("s-3", deferred=4), ch=ch)
    last = (ORG, NS, held.key)
    assert await queue.held_page(("", "", ""), ch=ch) == PendingPage([held], 1, last)
    assert await queue.held_page(last, ch=ch) == PendingPage([], 0, last)


async def test_overdue_counts_the_pending_entries_past_their_due_time(tmp_path: Path) -> None:
    ch = KeptCH(tmp_path, ddl("code_index_state"))
    now = datetime.now(UTC).replace(microsecond=0)
    await queue.write(_entry("s-1", due_by=now - timedelta(hours=1)), ch=ch)
    await queue.write(_entry("s-2", due_by=now + timedelta(hours=1)), ch=ch)
    await queue.write(_entry("s-3", due_by=now - timedelta(hours=1), state="done"), ch=ch)
    assert await queue.overdue(ch=ch) == 1


async def test_a_filed_receipt_is_found_by_its_entry(tmp_path: Path) -> None:
    """Fails when a receipt of the entry is missed, so a retry files a second one, or when
    a receipt of the same source's earlier revocation is taken for it."""
    ch = KeptCH(tmp_path, ddl("audit_log"))
    entry = _entry()
    assert not await queue.receipt_filed(entry, ch=ch)
    subject = {"source_id": "s-1", "learned_at": LEARNED.isoformat()}
    await ch.insert(
        "loom.audit_log",
        [
            {
                "ts": (LEARNED + timedelta(minutes=20)).strftime("%Y-%m-%d %H:%M:%S"),
                "event_type": COPIES_PURGED,
                "org": ORG,
                "namespace": NS,
                "actor": "worker:test",
                "subject": json.dumps(subject),
                "request_id": "",
            }
        ],
    )
    assert await queue.receipt_filed(entry, ch=ch)
    later = LEARNED + timedelta(days=1)
    assert not await queue.receipt_filed(_entry(learned_at=later, due_by=later), ch=ch)


async def _walked(since: datetime = UNIX_EPOCH, **walk: Any) -> list[str]:
    """The addresses a revocation purge's walk reads: live copies and those deleted since
    `since`."""
    return [
        uri for uri, _ in await sources_store.sync_copies(ORG, NS, since=since, live=True, **walk)
    ]


def _doc(uri: str, version: int, **changed: Any) -> dict[str, Any]:
    row = {
        "org": ORG,
        "namespace": NS,
        "source_uri": uri,
        "content": "text",
        "tags": ["source-id:s-1"],
        "version": version,
        "actor": SYNC_WORKER_ACTOR,
    }
    return row | changed


async def test_the_copy_walk_finds_a_sources_copies_and_no_others(tmp_path: Path) -> None:
    """Fails when a copy walk misses a retired copy, reaches a copy of another source, of
    another namespace or a document another writer put at a copy's address or under the
    tag, or does not page past `after`."""
    ch = KeptCH(tmp_path, ddl("documents"))
    await ch.insert(
        "loom.documents",
        [
            _doc("copies:s-1:a", 1),
            _doc("copies:s-1:a", 2, superseded_at="2026-04-01 09:30:00"),
            _doc("copies:s-1:b", 1),
            _doc("copies:s-1:m", 1, actor="user:ada"),
            _doc("copies:s-10:a", 1),
            _doc("copies:s-1:c", 1, namespace=MIRROR),
            _doc("drive/x", 1),
            _doc("drive/y", 1, actor="user:ada"),
            _doc("drive/z", 1, tags=["source-id:s-2"]),
        ],
    )
    by_prefix = {"prefix": "copies:s-1:", "after": "", "limit": 10, "ch": ch}
    assert await _walked(**by_prefix) == ["copies:s-1:a", "copies:s-1:b"]
    assert await _walked(**by_prefix | {"after": "copies:s-1:a"}) == ["copies:s-1:b"]
    # Every row but those of another writer and drive/z (another tag) carries the tag.
    by_tag = {"tag": "source-id:s-1", "after": "", "limit": 2, "ch": ch}
    assert await _walked(**by_tag) == ["copies:s-10:a", "copies:s-1:a"]
    assert await _walked(**by_tag | {"after": "copies:s-1:a"}) == ["copies:s-1:b", "drive/x"]
    with pytest.raises(ValueError):
        await _walked(after="", limit=1, ch=ch)


async def test_a_name_tag_walk_leaves_what_an_earlier_registration_retired(
    tmp_path: Path,
) -> None:
    """Fails when a walk bounded by the registration reaches a copy the name's tag marks
    that was deleted before it, an earlier registration's, or leaves a live copy or one
    deleted since."""
    ch = KeptCH(tmp_path, ddl("documents"))
    tag = "source:notes"
    await ch.insert(
        "loom.documents",
        [
            _doc("drive/live", 1, tags=[tag]),
            _doc("drive/old", 1, tags=[tag]),
            _doc("drive/old", 2, tags=[tag], superseded_at="2026-03-01 09:00:00"),
            _doc("drive/retired", 1, tags=[tag]),
            _doc("drive/retired", 2, tags=[tag], superseded_at="2026-04-01 09:30:00"),
        ],
    )
    walk = {"tag": tag, "after": "", "limit": 10, "ch": ch}
    registered = datetime(2026, 3, 15, tzinfo=UTC)
    assert await _walked(since=registered, **walk) == ["drive/live", "drive/retired"]
    assert await _walked(**walk) == ["drive/live", "drive/old", "drive/retired"]
    # Without its live copies, the page a restorable retirement reads.
    restorable = await sources_store.sync_copies(ORG, NS, since=registered, **walk)
    assert [uri for uri, _ in restorable] == ["drive/retired"]


def _marking(marked: list[str]) -> Any:
    """A marker writer that notes each table it is run for; the audit chain's markers are
    `test_audit_chain_markers.py`'s."""

    async def mark(table: str, where: str, params: dict[str, Any], ch: Any) -> None:
        marked.append(table)

    return mark


async def test_the_receipts_delete_takes_one_sources_rows_from_both_tables(
    tmp_path: Path,
) -> None:
    ch = KeptCH(tmp_path, ddl("read_receipts"), ddl("read_receipts_private"))
    for table in (read_receipts.TABLE, read_receipts.PRIVATE_TABLE):
        await ch.insert(
            table,
            [
                {
                    "org": ORG,
                    "namespace": ns,
                    "kind": "document",
                    "item_key": key,
                    "operation": "knowledge.get",
                    "source_id": sid,
                }
                for ns, key, sid in ((NS, "a", "s-1"), (NS, "b", "s-2"), (MIRROR, "c", "s-1"))
            ],
        )
    marked: list[str] = []
    await read_receipts.delete_for_source(ORG, NS, "s-1", mark=_marking(marked), ch=ch)
    assert marked == [read_receipts.TABLE, read_receipts.PRIVATE_TABLE]
    for table in (read_receipts.TABLE, read_receipts.PRIVATE_TABLE):
        rows = await ch.query_all(f"SELECT namespace, item_key FROM {table} ORDER BY item_key")
        assert [(r["namespace"], r["item_key"]) for r in rows] == [(NS, "b"), (MIRROR, "c")]


@pytest.mark.parametrize("recalled_only", [False, True])
async def test_the_receipts_delete_by_address_takes_a_copys_receipts_whatever_their_source(
    tmp_path: Path, recalled_only: bool
) -> None:
    """Fails when a recalled document's receipt of a copy, which names no source, is kept,
    or a fetched or listed copy's, or when a receipt of another address, of a memory row
    or a `memory.list` entry under the same key, or of another namespace goes; with
    `recalled_only`, when any receipt but a recalled document's goes."""
    ch = KeptCH(tmp_path, ddl("read_receipts"), ddl("read_receipts_private"))
    reads = [
        (NS, "document", "drive/a", "knowledge.search", ""),
        (NS, "source_copy", "drive/a", "knowledge.get", "s-1"),
        (NS, "list_entry", "drive/a", "knowledge.list", "s-1"),
        (NS, "list_entry", "drive/a", "memory.list", ""),
        (NS, "memory", "drive/a", "memory.get", ""),
        (NS, "document", "drive/b", "knowledge.search", ""),
        (MIRROR, "document", "drive/a", "knowledge.search", ""),
    ]
    columns = ("namespace", "kind", "item_key", "operation", "source_id")
    for table in (read_receipts.TABLE, read_receipts.PRIVATE_TABLE):
        await ch.insert(table, [{"org": ORG, **dict(zip(columns, r, strict=True))} for r in reads])
    marked: list[str] = []
    await read_receipts.delete_for_addresses(
        ORG, NS, ["drive/a"], mark=_marking(marked), recalled_only=recalled_only, ch=ch
    )
    assert marked == [read_receipts.TABLE, read_receipts.PRIVATE_TABLE]
    gone = reads[:1] if recalled_only else reads[:3]
    for table in (read_receipts.TABLE, read_receipts.PRIVATE_TABLE):
        rows = await ch.query_all(f"SELECT {', '.join(columns)} FROM {table}")
        left = sorted(tuple(r[c] for c in columns) for r in rows)
        assert left == sorted(r for r in reads if r not in gone)


async def test_the_deferred_records_at_document_targets_need_no_active_hold(
    tmp_path: Path,
) -> None:
    """Fails when a draft hold's document target misses a deferred record at its address,
    as no active hold names it, or when another address's, another namespace's, another
    cause's or a record no longer deferred is answered."""
    ch = KeptCH(tmp_path, ddl("document_removals"))
    rows = [
        (NS, "drive/a", "deferred", "credential_revoked"),
        (NS, "drive/b", "deferred", "credential_revoked"),
        (MIRROR, "drive/a", "deferred", "credential_revoked"),
        (NS, "drive/c", "deferred", "retention"),
        (NS, "drive/d", "purged", "credential_revoked"),
    ]
    await ch.insert(
        removals_store.TABLE,
        [
            {
                "org": ORG,
                "namespace": ns,
                "address_sha256": address_sha256(uri),
                "removal_id": f"r-{ns}-{uri}",
                "source_uri": uri,
                "doc_id": "00000000-0000-0000-0000-000000000000",
                "kind": "privacy",
                "cause": cause,
                "state": state,
                "source_name": "notes",
                "item_type": "other_document",
                "version": 1,
            }
            for ns, uri, state, cause in rows
        ],
    )
    targets = {(NS, "drive/a"), (NS, "drive/c"), (NS, "drive/d"), ("other", "drive/b")}
    found = await holds_store.deferred_at(ORG, targets, cause="credential_revoked", ch=ch)
    assert found == [(NS, "drive/a", "notes")]
    assert await holds_store.deferred_at(ORG, set(), cause="credential_revoked", ch=ch) == []


async def test_the_deferring_holds_are_those_of_the_records_counted(tmp_path: Path) -> None:
    """Fails when a hold that keeps only an earlier deferral of the source, or another
    cause's or source's, is named."""
    ch = KeptCH(tmp_path, ddl("document_removals"))
    since = LEARNED
    rows = [
        ("a", "deferred", "credential_revoked", "notes", [3, 7], since + timedelta(minutes=1)),
        ("b", "deferred", "credential_revoked", "notes", [7], since + timedelta(minutes=2)),
        ("c", "deferred", "credential_revoked", "notes", [9], since - timedelta(days=3)),
        ("d", "deferred", "source_removed", "notes", [11], since + timedelta(minutes=1)),
        ("e", "deferred", "credential_revoked", "other", [12], since + timedelta(minutes=1)),
        ("f", "purged", "credential_revoked", "notes", [13], since + timedelta(minutes=1)),
    ]
    await ch.insert(
        removals_store.TABLE,
        [
            {
                "org": ORG,
                "namespace": NS,
                "address_sha256": h * 64,
                "removal_id": f"r-{h}",
                "source_uri": f"drive/{h}",
                "doc_id": "00000000-0000-0000-0000-000000000000",
                "kind": "privacy",
                "cause": cause,
                "state": state,
                "source_name": name,
                "item_type": "other_document",
                "hold_ids": holds,
                "changed_at": at.strftime("%Y-%m-%d %H:%M:%S"),
                "version": 1,
            }
            for h, state, cause, name, holds, at in rows
        ],
    )
    found = await removals_store.deferring_holds(
        ORG, NS, cause="credential_revoked", source_name="notes", since=since, ch=ch
    )
    assert found == (3, 7)
    none = await removals_store.deferring_holds(
        ORG, NS, cause="credential_revoked", source_name="gone", since=since, ch=ch
    )
    assert none == ()


async def test_a_record_moved_since_is_found_by_one_probe_of_the_homes(tmp_path: Path) -> None:
    """Fails when the probe of a done entry misses a record of the source at any of its
    homes that changed state since, or answers one that changed before, another cause's,
    another source's or another namespace's, which would send the counts every pass."""
    ch = KeptCH(tmp_path, ddl("document_removals"))
    since = LEARNED
    rows = [
        (MIRROR, "a", "credential_revoked", "notes", since - timedelta(days=1)),
        (NS, "b", "source_removed", "notes", since + timedelta(minutes=1)),
        (NS, "c", "credential_revoked", "other", since + timedelta(minutes=1)),
        ("wiki", "d", "credential_revoked", "notes", since + timedelta(minutes=1)),
    ]

    async def insert(ns: str, h: str, cause: str, name: str, at: datetime) -> None:
        await ch.insert(
            removals_store.TABLE,
            [
                {
                    "org": ORG,
                    "namespace": ns,
                    "address_sha256": h * 64,
                    "removal_id": f"r-{h}",
                    "source_uri": f"drive/{h}",
                    "doc_id": "00000000-0000-0000-0000-000000000000",
                    "kind": "privacy",
                    "cause": cause,
                    "state": "purged",
                    "source_name": name,
                    "item_type": "other_document",
                    "changed_at": at.strftime("%Y-%m-%d %H:%M:%S"),
                    "version": 1,
                }
            ],
        )

    async def moved() -> bool:
        return await removals_store.changed_since(
            ORG, [NS, MIRROR], cause="credential_revoked", source_name="notes", since=since, ch=ch
        )

    for row in rows:
        await insert(*row)
    assert not await moved()
    await insert(MIRROR, "e", "credential_revoked", "notes", since)
    assert await moved()


async def test_the_source_addresses_are_those_its_records_name_since(tmp_path: Path) -> None:
    """Fails when an address the source's records of the cause name since the revocation
    is missed, when one only an earlier revocation's, another cause's or another
    source's record names is answered, or when a page repeats or skips an address."""
    ch = KeptCH(tmp_path, ddl("document_removals"))
    since = LEARNED
    rows = [
        ("drive/a", "r-a1", "purged", "credential_revoked", "notes", since + timedelta(minutes=1)),
        ("drive/a", "r-a2", "removed", "credential_revoked", "notes", since + timedelta(minutes=2)),
        ("drive/b#s-1", "r-b", "deferred", "credential_revoked", "notes", since),
        ("drive/c", "r-c", "purged", "credential_revoked", "notes", since - timedelta(days=3)),
        ("drive/d", "r-d", "purged", "source_removed", "notes", since + timedelta(minutes=1)),
        ("drive/e", "r-e", "purged", "credential_revoked", "other", since + timedelta(minutes=1)),
    ]
    await ch.insert(
        removals_store.TABLE,
        [
            {
                "org": ORG,
                "namespace": NS,
                "address_sha256": address_sha256(uri),
                "removal_id": rid,
                "source_uri": uri,
                "doc_id": "00000000-0000-0000-0000-000000000000",
                "kind": "privacy",
                "cause": cause,
                "state": state,
                "source_name": name,
                "item_type": "other_document",
                "changed_at": at.strftime("%Y-%m-%d %H:%M:%S"),
                "version": 1,
            }
            for uri, rid, state, cause, name, at in rows
        ],
    )

    async def page(after: str, limit: int) -> list[tuple[str, str]]:
        return await removals_store.source_addresses(
            ORG,
            NS,
            cause="credential_revoked",
            source_name="notes",
            since=since,
            after=after,
            limit=limit,
            ch=ch,
        )

    found = await page("", 10)
    assert found == sorted((address_sha256(u), u) for u in ("drive/a", "drive/b#s-1"))
    first = await page("", 1)
    assert first + await page(first[-1][0], 10) == found
    # A release's: the copies whose records left `deferred` for good since.
    released = await removals_store.source_addresses(
        ORG,
        NS,
        cause="credential_revoked",
        source_name="notes",
        since=since,
        after="",
        limit=10,
        states=("removed", "purged"),
        ch=ch,
    )
    assert released == [(address_sha256("drive/a"), "drive/a")]
