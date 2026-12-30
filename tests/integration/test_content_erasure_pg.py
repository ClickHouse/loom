"""The erasure steps on content namespaces on a Postgres database and content shards of the
test's own (LOOM_PG_DSN, LOOM_CH_*) (docs/architecture/content-shards.md#erasure): a
namespace step leaves the old id `dropping` on its shard, an `active` re-insert at its old
generation included, gives the name a fresh id that takes writes at once, and deletes its
source keys and its permission feed rows, no other namespace's; a hold placement's check
refuses while the namespace, its derived shadow or one of its mirrors is in its key step, in
its own org only; a user step ends the user's versions with an erased head that keeps no
key, group or person, scrubs the user's name, under any principal kind and case, from other
writers' versions, a withdrawn one included, and a second run finds nothing; the user's own
withdrawn version stays withdrawn under another writer's head, which reads still serve; a
write of an erased revision is refused, a new one that read no head lands; an active hold
keeps the namespace's id, deletes its permission feed rows and ends what it does not name,
its key step cleared; and a step that fails after its key step clears it."""

from __future__ import annotations

import hashlib
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any

import pytest

from scripts.gates.testsupport.fault_gate import directory_cases
from server.core import content_directory, content_placement, leases, pg
from server.core.content_directory import ShardRefused
from server.core.errors import BackendUnavailableError, ErasureRunningError
from server.core.naming import new_mirror_name, shadow_of
from server.erasure.domain.scopes import ERASED
from server.knowledge.app import content_erasure, legal_holds, shard_reads, writer_client
from server.knowledge.app import content_writer as cw
from server.knowledge.domain import content_batch as cb
from server.knowledge.domain.access_groups import namespace_group, principals
from server.knowledge.domain.content_batch import Entry, Op, Read, Refusal, StoredHead
from server.knowledge.domain.content_seal import DIRECT, doc_address
from server.knowledge.domain.segments import Segment
from server.knowledge.store import permission_feeds, shard_writes
from server.knowledge.store.permission_feeds import FeedKey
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


async def _in_key_step(org: str, namespace: str) -> content_directory.Entry:
    """`namespace` of `org` placed and marked in a namespace erasure's key step."""
    entry = await directory_cases.place(org, namespace, None)
    async with content_directory.writing() as w:
        await content_directory.begin_key_step(w, entry)
    return entry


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
    """An active hold of `docs` on a source none of its documents came from."""
    await pg.execute(
        "INSERT INTO loom.legal_holds (org, namespace, hold_no, state, placed_at, updated_at, "
        "version, targets) VALUES ($1, 'docs', 1, 'active', now(), now(), 1, $2)",
        org,
        '[["source", "crm", ""]]',
    )


async def test_a_namespace_step_drops_the_old_id_and_the_name_takes_writes_at_once(
    shards: Shards,
) -> None:
    old = await _namespace("ce-drop")
    org = old.org
    assert await cw.submit(old, [_write(old, MINE, "kept until the passes")]) == [None]
    assert await _keys(org) == 1
    at = datetime.now(UTC)
    for namespace in ("docs", "elsewhere"):
        await permission_feeds.listed(FeedKey(org, namespace, "s1"), started_at=at, cursor="c")
    marks: list[Any] = []

    async def mark(conn: Any) -> None:
        marks.append(conn)

    assert await content_erasure.drop_namespaces(org, ["docs", "never-placed"], mark=mark) == 1
    assert len(marks) == 1 and cw._writers.operations == {}
    row = await _row(org)
    assert (row["state"], row["key_step"]) == ("active", False) and row["ns_id"] != old.ns_id
    assert await _keys(org) == 0
    assert await permission_feeds.read(FeedKey(org, "docs", "s1")) is None
    assert await permission_feeds.read(FeedKey(org, "elsewhere", "s1")) is not None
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


async def test_a_placements_check_refuses_from_the_key_step_until_the_renumber(
    shards: Shards,
) -> None:
    entry = await _in_key_step(unique_org("ce-key-step"), "docs")
    org = entry.org
    # The check a placement runs under the namespace's directory row.
    with pytest.raises(ErasureRunningError):
        await legal_holds._refuse_key_step(org, "docs")
    await legal_holds._refuse_key_step(org, "other")
    async with content_directory.writing() as w:
        await content_directory.renumber(w, org, "docs")
    await legal_holds._refuse_key_step(org, "docs")
    # A step that read the row before the renumber marks nothing.
    with pytest.raises(ShardRefused):
        async with content_directory.writing() as w:
            await content_directory.begin_key_step(w, entry)


async def test_a_placements_check_refuses_while_a_shadow_or_mirror_is_in_its_key_step(
    shards: Shards,
) -> None:
    shadowed, mirrored, other = (unique_org(f"ce-{k}") for k in ("shadow", "mirror", "other"))
    mirror = new_mirror_name()
    await pg.execute(
        "INSERT INTO loom.knowledge_mirrors (org, namespace, mirror) VALUES ($1, 'docs', $2)",
        mirrored,
        mirror,
    )
    await _in_key_step(shadowed, shadow_of("docs"))
    await _in_key_step(mirrored, mirror)
    # A namespace of the mirror's name in another org, which has no mirror row of its own.
    await _in_key_step(other, mirror)
    for org in (shadowed, mirrored):
        with pytest.raises(ErasureRunningError):
            await legal_holds._refuse_key_step(org, "docs")
        await legal_holds._refuse_key_step(org, "other")
    await legal_holds._refuse_key_step(other, "docs")


async def test_a_user_step_ends_the_users_versions_and_scrubs_the_name_on_others(
    shards: Shards,
) -> None:
    entry = await _namespace("ce-user")
    org = entry.org
    mine = _write(entry, MINE, "ann's notes", user_id="ann", actor="user:ann", title="Notes")
    theirs = _write(entry, THEIRS, "bob's report", user_id="bob", published_by="human:Ann")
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

    # The document has no head: the erased revision is refused, a new one that read no
    # head lands.
    assert cb.current(await _heads(entry, MINE)) is None
    again = _write(entry, MINE, "ann's notes")
    assert await cw.submit(entry, [again]) == [Refusal.ERASED]
    new = _write(entry, MINE, "rewritten", revision=2)
    assert await cw.submit(entry, [new]) == [None]
    head = cb.current(await _heads(entry, MINE))
    assert head is not None and head.state == "live"


async def test_the_users_withdrawn_version_stays_withdrawn_under_another_writers_head(
    shards: Shards,
) -> None:
    entry = await _namespace("ce-withdrawn")
    org = entry.org
    assert await cw.submit(entry, [_write(entry, THEIRS, "bob's report", user_id="bob")]) == [None]
    # Ann's batch over bob's document did not land: its `withdrawn` head, a content version
    # above bob's.
    [live] = await _heads(entry, THEIRS)
    row = {**live.row, "org_id": entry.org_id, "ns_id": entry.ns_id}
    withdrawn = {
        **row,
        "content_version": live.content_version + 1,
        "state": "withdrawn",
        "user_id": "ann",
    }
    shard = await content_directory.writer_client(entry.shard_of_bucket(0))
    await shard_writes.insert(shard, "heads", [cb.head_row(withdrawn)])

    assert await content_erasure.erase_user(org, "ann", ["ann"]) == 1
    heads = await _heads(entry, THEIRS)
    assert [(h.content_version, h.state, h.row["user_id"]) for h in heads] == [
        (live.content_version, "live", "bob"),
        (live.content_version + 1, "withdrawn", "-"),
    ]
    assert cb.current(heads) == live
    got = await shard_reads.get(org, entry.namespace, THEIRS, principals())
    assert got.document is not None and got.document.text == "bob's report"
    assert await content_erasure.erase_user(org, "ann", ["ann"]) == 0


async def test_a_user_step_finds_the_name_under_any_principal_kind_and_case(
    shards: Shards,
) -> None:
    entry = await _namespace("ce-kinds")
    org = entry.org
    named = {
        "doc://a": {"published_by": "human:ÉMILE"},
        "doc://b": {"protected_by": "human:user:Émile"},
        "doc://c": {"hidden_visible_by": "process:émile"},
        "doc://d": {"published_by": "émile"},
    }
    other = {"doc://e": {"published_by": "human:émilie"}}
    writes = [
        _write(entry, uri, uri, user_id="bob", **cols) for uri, cols in {**named, **other}.items()
    ]
    assert await cw.submit(entry, writes) == [None] * len(writes)
    # Another writer's batch that did not land named her too: its `withdrawn` head, below
    # the head version of the writer's next batch, as a close writes it.
    [live] = await _heads(entry, "doc://e")
    row = {**live.row, "org_id": entry.org_id, "ns_id": entry.ns_id}
    withdrawn = {
        **row,
        "content_version": live.content_version + 1,
        "state": "withdrawn",
        "hidden_visible_by": "human:Émile",
    }
    shard = await content_directory.writer_client(entry.shard_of_bucket(0))
    await shard_writes.insert(shard, "heads", [cb.head_row(withdrawn)])

    assert await content_erasure.erase_user(org, "e-1", ["émile"]) == len(named) + 1
    for uri, cols in named.items():
        [head] = await _heads(entry, uri)
        assert {c: head.row[c] for c in cols} == dict.fromkeys(cols, ERASED)
        assert (head.state, head.row["user_id"]) == ("live", "bob")
    [kept, scrubbed] = await _heads(entry, "doc://e")
    assert (kept.state, kept.row["published_by"]) == ("live", "human:émilie")
    assert (scrubbed.state, scrubbed.row["hidden_visible_by"]) == ("withdrawn", ERASED)
    assert scrubbed.row["published_by"] == "human:émilie"
    assert await content_erasure.erase_user(org, "e-1", ["émile"]) == 0


async def test_an_active_hold_keeps_the_namespaces_id_and_ends_what_it_does_not_name(
    shards: Shards,
) -> None:
    entry = await _namespace("ce-held")
    org = entry.org
    assert await cw.submit(entry, [_write(entry, MINE, "not named", user_id="ann")]) == [None]
    await _hold(org)
    feed = FeedKey(org, "docs", "s1")
    await permission_feeds.listed(feed, started_at=datetime.now(UTC), cursor="c")
    marks: list[Any] = []

    async def mark(conn: Any) -> None:
        marks.append(conn)

    # A key step an earlier attempt left is marked again and cleared by the key transaction.
    async with content_directory.writing() as w:
        await content_directory.begin_key_step(w, entry)
    assert await content_erasure.drop_namespaces(org, ["docs"], mark=mark) == 1
    row = await _row(org)
    assert (row["ns_id"], row["state"], row["key_step"]) == (entry.ns_id, "active", False)
    assert await _placement(entry) == ("active", entry.generation)
    assert len(marks) == 1 and await _keys(org) == 0 and cw._writers.operations == {}
    # Deleted as by the unheld step: the saga retires the sources before it, so nothing
    # reads the feed again.
    assert await permission_feeds.read(feed) is None
    # The hold names no document: the version is erased under its old id
    # (test_content_holds_pg.py runs what a hold keeps).
    assert [h.state for h in await _heads(entry, MINE)] == ["erased"]


async def test_a_namespace_step_that_fails_after_its_key_step_clears_it(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    entry = await _namespace("ce-fails")
    org = entry.org

    async def lost(_client: Any, _rows: Any) -> None:
        return None

    async def mark(conn: Any) -> None:
        raise AssertionError("a failed step records nothing")

    # No shard takes the `dropping` row: the step fails after it marked the key step.
    monkeypatch.setattr(content_placement, "insert", lost)
    with pytest.raises(BackendUnavailableError):
        await content_erasure.drop_namespaces(org, ["docs"], mark=mark)
    row = await _row(org)
    assert (row["ns_id"], row["state"], row["key_step"]) == (entry.ns_id, "active", False)
    await legal_holds._refuse_key_step(org, "docs")
    assert cw._writers.operations == {}
