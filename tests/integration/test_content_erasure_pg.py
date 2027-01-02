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
its key step cleared; a step that fails after its key step clears it; and a label reach ends
every version of a document whose latest version it takes and the taken ones alone of
another, whose rows the masking pass then deletes, ends what the cell ends of a document
whose copy a move took back, strips a withdrawn version it reaches, leaves a held document a
wait of its scope whose release ends those versions, and counts the versions its plan leaves
and those stored after its read."""

from __future__ import annotations

import hashlib
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any

import pytest

from scripts.gates.testsupport.fault_gate import directory_cases
from server.core import (
    ch,
    content_directory,
    content_placement,
    governance_journal,
    leases,
    pg,
)
from server.core.content_directory import ShardRefused
from server.core.errors import BackendUnavailableError, ErasureRunningError
from server.core.naming import new_mirror_name, shadow_of
from server.erasure.app import content_masking, label_reach
from server.erasure.domain.scopes import ERASED
from server.erasure.store import content_passes, steps_labels
from server.knowledge.app import (
    content_erasure,
    content_holds,
    legal_holds,
    shard_reads,
    writer_client,
)
from server.knowledge.app import content_writer as cw
from server.knowledge.domain import content_batch as cb
from server.knowledge.domain.access_groups import namespace_group, principals
from server.knowledge.domain.content_batch import Entry, Op, Read, Refusal, StoredHead
from server.knowledge.domain.content_postings import POSTING_TABLES, doc_key8
from server.knowledge.domain.content_seal import DIRECT, doc_address
from server.knowledge.domain.segments import Segment
from server.knowledge.domain.sources import source_tag
from server.knowledge.store import permission_feeds, restore, shard_writes
from server.knowledge.store.permission_feeds import FeedKey
from server.settings import settings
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
    assert {c: erased.row[c] for c in cb.ERASED_COLUMNS} == cb.ERASED_COLUMNS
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


# -- a label reach -------------------------------------------------------------------------

# The label set of the versions the erased name reaches, and one it does not.
REACHED = 7
OTHER = 8
SAGA = "0f1e2d3c-4b5a-6978-8796-a5b4c3d2e1f0"
FOREVER = float("inf")
# The tables the masking pass deletes an erased version's rows from, keyed by its document
# key or its first 8 bytes. Its original stays in `document_blobs`
# (docs/architecture/content-shards.md#erasure).
_BY_KEY = ("segments", "chunk_terms", "vectors", "vector_codes", "embed_queue")


async def _text(org: str, uri: str) -> str | None:
    got = await shard_reads.get(org, "docs", uri, principals())
    return None if got.document is None else got.document.text


async def _versions(entry: content_directory.Entry, uri: str) -> list[tuple[int, str]]:
    """Each version of the document and the state of its newest head row."""
    newest: dict[int, StoredHead] = {}
    for h in await _heads(entry, uri):
        newest[h.content_version] = h
    return [(v, h.state) for v, h in sorted(newest.items())]


async def _write_twice(
    entry: content_directory.Entry, uri: str, first: int, second: int, **head: Any
) -> None:
    """Two versions of `uri`, labelled `first` then `second` (0: no label)."""
    one = _write(entry, uri, "v1 " + uri, label_set_id=first, **head)
    assert await cw.submit(entry, [one]) == [None]
    [old] = await _heads(entry, uri)
    over = Read(old.content_version, old.head_version)
    two = _write(entry, uri, "v2 " + uri, over, revision=2, label_set_id=second, **head)
    assert await cw.submit(entry, [two]) == [None]


async def _content_rows(entry: content_directory.Entry, uri: str, version: int) -> int:
    """The rows of one version of the document in the tables the masking pass masks."""
    c = await content_directory.writer_client(entry.shard_of(doc_address(uri)))
    key = doc_address(uri)
    params = {"o": entry.org_id, "n": entry.ns_id, "v": version, "k": key, "k8": doc_key8(key)}
    at = "org_id = {o:UInt64} AND ns_id = {n:UInt64} AND content_version = {v:UInt64}"
    wheres = [f"{t} WHERE {at} AND doc_key = {{k:FixedString(16)}}" for t in _BY_KEY]
    wheres += [f"{t} WHERE {at} AND doc_key8 = {{k8:UInt64}}" for t in POSTING_TABLES]
    n = 0
    for where in wheres:
        row = await c.query_one(f"SELECT count() AS n FROM {where}", params)
        n += int((row or {})["n"])
    return n


async def test_a_label_reach_ends_a_documents_versions_by_its_latest_and_the_masking_takes_them(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every version of a document whose latest version carries the label ends, and only the
    labelled version of one whose latest version does not; a document of another label
    stays, and a second run ends nothing. After the masking pass and its daily step none of
    the tables it masks holds the ended versions' rows, and their erased heads keep no key,
    title or person."""
    # A masking run masks the heads inserted up to now.
    monkeypatch.setattr(settings, "knowledge_content_recount_settle_s", 0.001)
    entry = await _namespace("ce-label")
    org = entry.org
    await _write_twice(entry, MINE, 0, REACHED, title="Labelled")
    await _write_twice(entry, THEIRS, REACHED, 0, title="Public")
    other = _write(entry, "doc://other", "kept", label_set_id=OTHER)
    assert await cw.submit(entry, [other]) == [None]
    whole = [v for v, _ in await _versions(entry, MINE)]
    [(taken, _), (kept, _)] = await _versions(entry, THEIRS)
    ended = [*((MINE, v) for v in whole), (THEIRS, taken)]
    assert all([await _content_rows(entry, uri, v) for uri, v in ended])

    assert await content_erasure.end_label_reached_on_shards(
        entry, [REACHED], [], None, saga=SAGA
    ) == (
        3,
        {},
    )
    assert [s for _, s in await _versions(entry, MINE)] == ["erased", "erased"]
    assert await _versions(entry, THEIRS) == [(taken, "erased"), (kept, "live")]
    assert [s for _, s in await _versions(entry, "doc://other")] == ["live"]
    assert await _text(org, MINE) is None and await _text(org, THEIRS) == "v2 " + THEIRS
    assert await content_erasure.left_on_shards(entry, [REACHED], [], None) == 0
    assert await content_erasure.end_label_reached_on_shards(entry, [REACHED], [], None) == (0, {})

    shard_id = entry.shard_of(doc_address(MINE))
    c = await content_directory.writer_client(shard_id)
    await content_masking.mask_shard(shard_id, content_masking.Result())
    await content_masking.mask_postings(c, shard_id, await content_passes.now(c))
    for uri, version in ended:
        assert await _content_rows(entry, uri, version) == 0, (uri, version)
        [head] = [h for h in await _heads(entry, uri) if h.content_version == version]
        assert head.state == "erased"
        assert {k: head.row[k] for k in cb.ERASED_COLUMNS} == cb.ERASED_COLUMNS
    assert await _content_rows(entry, THEIRS, kept)
    assert await _text(org, THEIRS) == "v2 " + THEIRS


async def _cell_ends_after_take_back(
    org: str, labels: dict[str, tuple[int, int]]
) -> dict[str, list[int]]:
    """Stores each document of `labels` in `loom.documents` as versions 1 and 2, labelled
    as `labels` says, and takes back version 2, the copy, as a move does, then answers the
    versions the cell's label reach ends of each: every stored version of a document that
    goes whole, else its hits."""
    rows = [
        {
            "org": org,
            "namespace": "docs",
            "source_uri": uri,
            "content": f"v{v} {uri}",
            "version": v,
            "label_set_id": label,
            "ingested_at": datetime(2001, 1, 1),
        }
        for uri, pair in labels.items()
        for v, label in enumerate(pair, 1)
    ]
    # One part, in a partition no other test writes: no merge folds version 1 into 2.
    await ch.get_client().insert("loom.documents", rows, {"optimize_on_insert": 0})
    # What `move._remove_copy` runs on the copy's row.
    with governance_journal.not_journalled("knowledge.reingest"):
        for uri in labels:
            await restore.delete_row(org, "docs", uri, 2)
    found = await steps_labels.reached_documents(org, "docs", [REACHED], [], None)
    return {d.uri: list(d.versions) for d in found}


async def test_a_label_reach_ends_what_the_cell_ends_of_a_document_whose_copy_was_taken_back(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A copy a move took back does not decide its document, as the cell's take-back
    deletes the copy's row: of the versions both stores keep, the shard ends those the cell
    ends, and a reached copy ends either way, as its rows stay on the shard. Fails when the
    copy decides: an unlabelled version under a labelled copy would end, and a labelled
    version under an unlabelled copy would leave the copy's rows."""
    monkeypatch.setattr(settings, "knowledge_content_recount_settle_s", 0.001)
    entry = await _namespace("ce-label-taken-back")
    labels = {MINE: (0, REACHED), THEIRS: (REACHED, 0)}
    order: dict[str, list[int]] = {}
    for uri, (first, second) in labels.items():
        await _write_twice(entry, uri, first, second)
        copy = (await _heads(entry, uri))[-1]
        over = Read(copy.content_version, copy.head_version)
        back = Entry(uri, Op.TAKE_BACK, over=over, content_version=copy.content_version)
        assert await cw.submit(entry, [back]) == [None]
        versions = await _versions(entry, uri)
        assert [s for _, s in versions] == ["superseded", "taken_back"]
        order[uri] = [v for v, _ in versions]
        assert all([await _content_rows(entry, uri, v) for v in order[uri]])

    assert await _cell_ends_after_take_back(entry.org, labels) == {THEIRS: [1]}
    assert await content_erasure.end_label_reached_on_shards(
        entry, [REACHED], [], None, saga=SAGA
    ) == (3, {})
    # By write order: the first version as the cell ends it, the copy ended either way.
    assert await _versions(entry, MINE) == [
        (order[MINE][0], "superseded"),
        (order[MINE][1], "erased"),
    ]
    assert [s for _, s in await _versions(entry, THEIRS)] == ["erased", "erased"]
    assert await content_erasure.left_on_shards(entry, [REACHED], [], None) == 0
    assert await content_erasure.end_label_reached_on_shards(entry, [REACHED], [], None) == (0, {})

    shard_id = entry.shard_of(doc_address(MINE))
    c = await content_directory.writer_client(shard_id)
    await content_masking.mask_shard(shard_id, content_masking.Result())
    await content_masking.mask_postings(c, shard_id, await content_passes.now(c))
    for uri, version in [(MINE, order[MINE][1]), *((THEIRS, v) for v in order[THEIRS])]:
        assert await _content_rows(entry, uri, version) == 0, (uri, version)
    assert await _content_rows(entry, MINE, order[MINE][0])


async def test_a_label_reach_strips_a_withdrawn_version_so_the_census_finds_it_ended(
    shards: Shards,
) -> None:
    """A labelled withdrawn version above a live one the reach does not take is ended by its
    writer as a `withdrawn` head that keeps no key, which the census and a second run no
    longer read as reached; the live version stays."""
    entry = await _namespace("ce-label-withdrawn")
    assert await cw.submit(entry, [_write(entry, THEIRS, "bob's report")]) == [None]
    # A batch over the document that did not land: its labelled `withdrawn` head, a content
    # version above the live one.
    [live] = await _heads(entry, THEIRS)
    withdrawn = {
        **live.row,
        "org_id": entry.org_id,
        "ns_id": entry.ns_id,
        "content_version": live.content_version + 1,
        "state": "withdrawn",
        "label_set_id": REACHED,
    }
    shard = await content_directory.writer_client(entry.shard_of_bucket(0))
    await shard_writes.insert(shard, "heads", [cb.head_row(withdrawn)])

    assert await content_erasure.end_label_reached_on_shards(entry, [REACHED], [], None) == (1, {})
    newest = (await _heads(entry, THEIRS))[-1]
    assert (newest.content_version, newest.state) == (live.content_version + 1, "withdrawn")
    assert {k: newest.row[k] for k in cb.ERASED_COLUMNS} == cb.ERASED_COLUMNS
    assert await _versions(entry, THEIRS) == [
        (live.content_version, "live"),
        (live.content_version + 1, "withdrawn"),
    ]
    assert await content_erasure.left_on_shards(entry, [REACHED], [], None) == 0
    assert await content_erasure.end_label_reached_on_shards(entry, [REACHED], [], None) == (0, {})


async def test_a_label_reach_waits_on_a_held_document_until_the_release_ends_its_versions(
    shards: Shards,
) -> None:
    """A held document's versions stay, with a wait of the label reach's scope per hold
    naming them, which the census leaves to the release; once the hold is released the
    release leg ends those versions."""
    entry = await _namespace("ce-label-held")
    org = entry.org
    await _write_twice(entry, MINE, REACHED, REACHED, tags=[source_tag("drive")])
    await pg.execute(
        "INSERT INTO loom.legal_holds (org, namespace, hold_no, state, placed_at, updated_at, "
        "version, targets) VALUES ($1, 'docs', 1, 'active', now(), now(), 1, $2)",
        org,
        '[["source", "drive", ""]]',
    )
    versions = tuple(v for v, _ in await _versions(entry, MINE))
    held = {doc_address(MINE): versions}
    reached = await content_erasure.end_label_reached_on_shards(
        entry, [REACHED], [], None, saga=SAGA
    )
    assert reached == (0, held)
    assert [s for _, s in await _versions(entry, MINE)] == ["superseded", "live"]
    c = await content_directory.writer_client(entry.shard_of(doc_address(MINE)))

    async def waits() -> list[tuple[Any, ...]]:
        rows = await c.query_all(
            "SELECT hold, toString(erasure) AS erasure, done, scope_type, user_id, versions "
            "FROM hold_waits FINAL WHERE org_id = {o:UInt64} AND ns_id = {n:UInt64}",
            {"o": entry.org_id, "n": entry.ns_id},
        )
        return [
            (int(r["hold"]), r["erasure"], int(r["done"]), r["scope_type"], r["user_id"])
            + (tuple(r["versions"]),)
            for r in rows
        ]

    assert await waits() == [(1, SAGA, 0, label_reach.WAIT_SCOPE, "-", versions)]
    assert await content_erasure.left_on_shards(entry, [REACHED], [], None) == 0
    assert await _text(org, MINE) == "v2 " + MINE

    # While the hold is active the leg runs nothing.
    result = content_holds.Released()
    await content_erasure.finish_waits(result, FOREVER)
    assert (result.waits, result.failed) == (0, [])
    await pg.execute("UPDATE loom.legal_holds SET state = 'released' WHERE org = $1", org)
    result = content_holds.Released()
    await content_erasure.finish_waits(result, FOREVER)
    assert (result.waits, result.failed) == (1, [])
    assert await waits() == [(1, SAGA, 1, label_reach.WAIT_SCOPE, "-", versions)]
    assert [s for _, s in await _versions(entry, MINE)] == ["erased", "erased"]
    assert await _text(org, MINE) is None


async def test_the_census_and_the_outside_count_read_the_versions_on_the_shard(
    shards: Shards,
) -> None:
    """The census counts a labelled version stored after the step's read until the step
    runs again; a reached version the plan does not admit stays, counted outside the plan
    less the versions a held document's waits name, and none is outside a plan that admits
    every set."""
    entry = await _namespace("ce-label-census")
    assert await cw.submit(entry, [_write(entry, MINE, "in the plan", label_set_id=REACHED)])
    assert await cw.submit(entry, [_write(entry, THEIRS, "outside it", label_set_id=OTHER)])
    sets, plan = [REACHED, OTHER], [REACHED]
    assert await content_erasure.end_label_reached_on_shards(entry, sets, [], plan) == (1, {})
    assert await content_erasure.outside_on_shards(entry, sets, [], plan, held={}) == 1
    held = {doc_address(THEIRS): [v for v, _ in await _versions(entry, THEIRS)]}
    assert await content_erasure.outside_on_shards(entry, sets, [], plan, held=held) == 0
    assert await content_erasure.outside_on_shards(entry, sets, [], None, held={}) == 0

    late = _write(entry, "doc://late", "stored after", label_set_id=REACHED)
    assert await cw.submit(entry, [late]) == [None]
    assert await content_erasure.left_on_shards(entry, sets, [], plan) == 1
    assert await content_erasure.end_label_reached_on_shards(entry, sets, [], plan) == (1, {})
    assert await content_erasure.left_on_shards(entry, sets, [], plan) == 0
    assert [s for _, s in await _versions(entry, THEIRS)] == ["live"]
