"""The erasure steps on content namespaces on a Postgres database and content shards of the
test's own (LOOM_PG_DSN, LOOM_CH_*) (docs/architecture/content-shards.md#erasure): a
namespace step leaves the old id `dropping` on its shard, an `active` re-insert at its old
generation included, gives the name a fresh id that takes writes at once, and deletes its
source keys; a hold placement meanwhile is refused by the key step; a user step ends the
user's versions with an erased head that keeps no key, group or person, scrubs the user's
name from another writer's version, and a second run finds nothing; a write of an erased
revision is refused, a new one over the erased head lands; and an active hold leaves the
namespace and its documents as they were."""

from __future__ import annotations

import hashlib
from collections.abc import AsyncIterator
from typing import Any

import pytest

from scripts.gates.testsupport.fault_gate import directory_cases
from server.core import content_directory, content_placement, leases, pg
from server.core.content_directory import ShardRefused
from server.erasure.domain.scopes import ERASED
from server.knowledge.app import content_erasure, writer_client
from server.knowledge.app import content_writer as cw
from server.knowledge.domain import content_batch as cb
from server.knowledge.domain.access_groups import namespace_group
from server.knowledge.domain.content_batch import Entry, Op, Read, Refusal, StoredHead
from server.knowledge.domain.content_seal import DIRECT, doc_address
from server.knowledge.domain.legal_holds import HoldsUnreadable
from server.knowledge.domain.segments import Segment
from server.knowledge.store import shard_writes
from tests.integration._content_shards import Shards, writer_shards
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio

MINE = "doc://ann/notes"
THEIRS = "doc://bob/report"


@pytest.fixture
async def shards(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Shards]:
    async with writer_shards(monkeypatch) as found:
        # A handover's holder is this process: its listener's handler, called in place.
        async def ask_hand_over(_address: str, lease: leases.RowLease, own: str) -> int | None:
            return await cw.hand_over(lease.name, lease.holder, lease.nonce, own)

        monkeypatch.setattr(writer_client, "ask_hand_over", ask_hand_over)
        yield found


async def _namespace(label: str) -> content_directory.Entry:
    return await directory_cases.place(unique_org(label), "docs", None)


def _write(
    entry: content_directory.Entry,
    uri: str,
    text: str,
    over: Read | None = None,
    *,
    revision: int = 1,
    **head: Any,
) -> Entry:
    segment = Segment(chunk=0, chunk_count=1, window_start=0, window_end=len(text), text=text)
    return Entry(
        source_uri=uri,
        op=Op.WRITE,
        over=over,
        segments=(segment,),
        contexts=("",),
        group=namespace_group(entry.ns_id, DIRECT),
        revision=revision,
        content_sha256=hashlib.sha256(text.encode()).hexdigest(),
        head=head,
    )


async def _heads(entry: content_directory.Entry, uri: str) -> list[StoredHead]:
    shard = await content_directory.writer_client(entry.shard_of_bucket(0))
    found = await shard_writes.heads_of(shard, entry.org_id, entry.ns_id, [doc_address(uri)])
    return sorted(found, key=lambda h: (h.content_version, h.head_version))


async def _placement(entry: content_directory.Entry) -> tuple[str, int]:
    """The state and generation of `entry`'s newest `placement` row on its shard."""
    shard = await content_directory.writer_client(entry.shard_of_bucket(0))
    found = await content_placement.rows(shard, entry.org_id, [entry.ns_id])
    placed = found[entry.ns_id]
    return placed.state, placed.generation


async def _keys(org: str) -> int:
    return int(
        await pg.fetchval(
            "SELECT count(*) FROM loom.content_source_keys WHERE org = $1 AND wrapped IS NOT NULL",
            org,
        )
    )


async def _row(org: str) -> Any:
    return await pg.fetchrow(
        "SELECT ns_id, state, key_step FROM loom.content_namespaces WHERE org = $1", org
    )


async def _hold(org: str) -> None:
    await pg.execute(
        "INSERT INTO loom.legal_holds (org, namespace, hold_no, state, placed_at, updated_at, "
        "version) VALUES ($1, 'docs', 1, 'active', now(), now(), 1)",
        org,
    )


async def test_a_namespace_step_drops_the_old_id_and_the_name_takes_writes_at_once(
    shards: Shards,
) -> None:
    old = await _namespace("ce-drop")
    org = old.org
    assert await cw.submit(old, [_write(old, MINE, "kept until the passes")]) == [None]
    assert await _keys(org) == 1
    marks: list[Any] = []

    async def mark(conn: Any) -> None:
        marks.append(conn)

    assert await content_erasure.drop_namespaces(org, ["docs", "never-placed"], mark=mark) == 1
    assert len(marks) == 1 and cw._writers.operations == {}
    row = await _row(org)
    assert (row["state"], row["key_step"]) == ("active", False) and row["ns_id"] != old.ns_id
    assert await _keys(org) == 0
    # The old id is dropping one generation up: an `active` re-insert at its generation, a
    # writer's idempotent one, stays below it, and no head of it is admitted.
    assert await _placement(old) == ("dropping", old.generation + 1)
    shard = await content_directory.writer_client(old.shard_of_bucket(0))
    await content_placement.insert(shard, [content_placement.placed_row(old)])
    assert await _placement(old) == ("dropping", old.generation + 1)
    assert not await content_placement.admits(shard, old)
    # The fresh id is active and empty, and takes a write of the same address at once.
    content_directory.clear()
    [fresh] = await content_directory.org_entries(org, ["docs"])
    assert await _placement(fresh) == ("active", 1)
    assert await _heads(fresh, MINE) == []
    assert await cw.submit(fresh, [_write(fresh, MINE, "written after")]) == [None]
    [head] = await _heads(fresh, MINE)
    assert head.state == "live" and await _keys(org) == 1


async def test_a_hold_placement_is_refused_while_the_namespace_is_in_its_key_step(
    shards: Shards,
) -> None:
    entry = await _namespace("ce-key-step")
    org = entry.org
    async with content_directory.writing() as w:
        await content_directory.begin_key_step(w, entry)
    async with pg.connection() as conn:
        assert await content_directory.in_key_step(conn, org, "docs")
        assert not await content_directory.in_key_step(conn, org, "other")
    async with content_directory.writing() as w:
        await content_directory.renumber(w, org, "docs")
    async with pg.connection() as conn:
        assert not await content_directory.in_key_step(conn, org, "docs")
    # A step that read the row before the renumber marks nothing.
    with pytest.raises(ShardRefused):
        async with content_directory.writing() as w:
            await content_directory.begin_key_step(w, entry)


async def test_a_user_step_ends_the_users_versions_and_scrubs_the_name_on_others(
    shards: Shards,
) -> None:
    entry = await _namespace("ce-user")
    org = entry.org
    mine = _write(entry, MINE, "ann's notes", user_id="ann", actor="user:ann", title="Notes")
    theirs = _write(entry, THEIRS, "bob's report", user_id="bob", published_by="Ann")
    assert await cw.submit(entry, [mine, theirs]) == [None, None]
    [before] = await _heads(entry, THEIRS)

    assert await content_erasure.erase_user(org, "ann", ["ann"]) == 2
    [erased] = await _heads(entry, MINE)
    assert erased.state == "erased"
    # `enc` is a binary column, read back as bytes.
    expected = {**cb.ERASED_COLUMNS, "enc": b""}
    assert {c: erased.row[c] for c in cb.ERASED_COLUMNS} == expected
    assert (erased.revision, erased.content_sha256) == (mine.revision, mine.content_sha256)
    [scrubbed] = await _heads(entry, THEIRS)
    assert (scrubbed.state, scrubbed.content_version) == ("live", before.content_version)
    assert scrubbed.row["published_by"] == ERASED and scrubbed.row["user_id"] == "bob"
    assert scrubbed.head_version > before.head_version
    # Nothing names the user any more.
    assert await content_erasure.erase_user(org, "ann", ["ann"]) == 0

    # The erased revision is refused; a new one, written over the erased head, lands.
    over = Read(erased.content_version, erased.head_version)
    again = _write(entry, MINE, "ann's notes", over)
    assert await cw.submit(entry, [again]) == [Refusal.ERASED]
    new = _write(entry, MINE, "rewritten", over, revision=2)
    assert await cw.submit(entry, [new]) == [None]
    head = cb.current(await _heads(entry, MINE))
    assert head is not None and head.state == "live"


async def test_an_active_hold_leaves_the_namespace_and_its_documents_as_they_were(
    shards: Shards,
) -> None:
    entry = await _namespace("ce-held")
    org = entry.org
    assert await cw.submit(entry, [_write(entry, MINE, "held", user_id="ann")]) == [None]
    await _hold(org)

    async def mark(conn: Any) -> None:
        raise AssertionError("a held namespace's step records nothing")

    with pytest.raises(HoldsUnreadable):
        await content_erasure.drop_namespaces(org, ["docs"], mark=mark)
    row = await _row(org)
    assert (row["ns_id"], row["state"], row["key_step"]) == (entry.ns_id, "active", False)
    assert await _placement(entry) == ("active", entry.generation)
    assert await _keys(org) == 1 and cw._writers.operations == {}
    with pytest.raises(HoldsUnreadable):
        await content_erasure.erase_user(org, "ann", ["ann"])
    [head] = await _heads(entry, MINE)
    assert head.state == "live"
