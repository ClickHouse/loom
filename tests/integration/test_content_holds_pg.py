"""Legal holds on content namespaces on a Postgres database and content shards of the test's
own (LOOM_PG_DSN, LOOM_CH_*) (docs/architecture/legal-holds.md#holds-on-content-shards): a
namespace erasure under a `source` and a `repository` hold keeps the namespace's id, keeps
the held documents readable through their source key re-wrapped under each hold's key, one
row per hold and source key, and erases every other version, a version of the kept key
included; a direct write after it takes the next key number and reads under its own key; a
release erases what the hold alone kept and deletes its keys, and a retirement of the org's
wrap leaves a held version readable; a hold placed after the erasure keeps the deleted key
through its own row once the first is released. A `document` hold keeps its version through
a `held_keys` row the erasure writes and reads back, and the writer opens it through that
row for a sealed head change; a version whose source key nothing keeps gets no row and is
erased. The embedding drain embeds a held version's queued chunks after the erasure, through
either hold's key, and ends the unheld version's. A held step cut after its key transaction
runs again to the same end. A user erasure skips a held document with a `hold_waits` row and
the release leg runs it once the hold is released, and runs more waits of a namespace than
its page in one pass. A restore from a backup taken before those erasures brings the wait
and the `held_keys` row back from the batch logs and ends the unheld versions again. The
masking pass reads no holds and masks a held namespace as any other, which leaves what a
reader opens. Holds that name more targets than one form field carries keep and erase as a
few do, and tens of thousands of targets run each statement under a memory cap. Holds that
cannot be read stop every step, which leaves the namespace as it was. The release leg reads
the holds let go in key order from the one its start picks, wrapping round to the first.
With reclaim off the masking pass deletes a finished wait once it is past its window."""

from __future__ import annotations

import hashlib
import time
import uuid
from collections import Counter
from collections.abc import AsyncIterator
from datetime import datetime, timedelta
from typing import Any

import pytest

from scripts.gates.testsupport.fault_gate import directory_cases
from server.code.domain.index.repo_documents import address_prefix
from server.core import ch, content_directory, leases, pg
from server.core.datetimes import naive_utc_now_ms
from server.core.errors import BackendUnavailableError, HoldsUnreadableError
from server.erasure.app import content_masking, hold_waits
from server.erasure.store import content_passes, key_retirement
from server.erasure.workers import content_key_retire
from server.knowledge.app import (
    content_erasure,
    content_holds,
    content_restore,
    embed_drain,
    shard_reads,
    writer_client,
)
from server.knowledge.app import content_writer as cw
from server.knowledge.app.legal_holds import hold_row
from server.knowledge.domain import content_batch as cb
from server.knowledge.domain.access_groups import namespace_group, principals
from server.knowledge.domain.content_batch import Entry, Op, Read, StoredHead
from server.knowledge.domain.content_holds import ShardHolds, bucket_params, rule_statement
from server.knowledge.domain.content_postings import doc_key8
from server.knowledge.domain.content_seal import DIRECT, doc_address
from server.knowledge.domain.legal_holds import Hold, Target
from server.knowledge.domain.segments import Segment
from server.knowledge.domain.sources import source_tag
from server.knowledge.store import hold_keys, pg_legal_holds, shard_writes
from server.knowledge.store import shard_holds as shard_store
from server.settings import settings
from tests.integration._content_shards import Shards, writer_shards
from tests.integration._resources import unique_org
from tests.integration.test_content_restore_pg import _backed_up

pytestmark = pytest.mark.asyncio

HELD = "doc://drive/plan"
FREE = "doc://notes/free"
REPO_ID = "0123456789"
REPO_DOC = address_prefix(REPO_ID) + "src/app.py"
LATER = "doc://notes/later"
FOREVER = float("inf")


@pytest.fixture
async def shards(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Shards]:
    async with writer_shards(monkeypatch) as found:

        async def ask_hand_over(
            _address: str, lease: leases.RowLease, own: str
        ) -> tuple[int, float] | None:
            return await cw.hand_over(lease.name, lease.holder, lease.nonce, own)

        monkeypatch.setattr(writer_client, "ask_hand_over", ask_hand_over)
        # A masking run masks the heads inserted up to now.
        monkeypatch.setattr(settings, "knowledge_content_recount_settle_s", 0.001)
        yield found


async def _namespace(label: str) -> content_directory.Entry:
    return await directory_cases.place(unique_org(label), "docs", None)


def _write(
    entry: content_directory.Entry, uri: str, text: str, over: Read | None = None, **head: Any
) -> Entry:
    segment = Segment(chunk=0, chunk_count=1, window_start=0, window_end=len(text), text=text)
    return Entry(
        source_uri=uri,
        op=Op.WRITE,
        over=over,
        segments=(segment,),
        contexts=("",),
        group=namespace_group(entry.ns_id, DIRECT),
        revision=1,
        content_sha256=hashlib.sha256(text.encode()).hexdigest(),
        head=head,
    )


async def _place(org: str, hold_no: int, *targets: Target) -> None:
    """A hold of `docs` in the Postgres record, which the content hold reads read."""
    now = naive_utc_now_ms()
    hold = Hold(
        org=org,
        namespace="docs",
        hold_no=hold_no,
        state="active",
        reason="matter",
        targets=targets,
        placed_by="human:ann",
        placed_at=now,
        updated_by="human:ann",
        updated_at=now,
        released_by="",
        released_at=None,
        erased_at=None,
        version=time.time_ns(),
    )
    await pg_legal_holds.record([hold_row(hold)])


async def _release(org: str, hold_no: int) -> None:
    await pg.execute(
        "UPDATE loom.legal_holds SET state = 'released' WHERE org = $1 AND namespace = 'docs' "
        "AND hold_no = $2",
        org,
        hold_no,
    )


async def _drop(org: str) -> int:
    async def mark(conn: Any) -> None:
        return None

    return await content_erasure.drop_namespaces(org, ["docs"], mark=mark, saga="")


async def _text(org: str, uri: str) -> str | None:
    got = await shard_reads.get(org, "docs", uri, principals())
    return None if got.document is None else got.document.text


async def _heads(entry: content_directory.Entry, uri: str) -> list[StoredHead]:
    shard = await content_directory.writer_client(entry.shard_of(doc_address(uri)))
    found = await shard_writes.heads_of(shard, entry.org_id, entry.ns_id, [doc_address(uri)])
    return sorted(found, key=lambda h: (h.content_version, h.head_version))


async def _newest(entry: content_directory.Entry, uri: str) -> list[tuple[int, str]]:
    """Each version of the document and the state of its newest head row."""
    newest: dict[int, StoredHead] = {}
    for h in await _heads(entry, uri):
        newest[h.content_version] = h
    return [(v, h.state) for v, h in sorted(newest.items())]


async def _row(org: str) -> Any:
    return await pg.fetchrow(
        "SELECT ns_id, state, key_step FROM loom.content_namespaces WHERE org = $1", org
    )


async def _kept(org: str) -> list[tuple[int, uuid.UUID, int]]:
    rows = await pg.fetch(
        "SELECT hold_no, source_id, key_no FROM loom.content_hold_source_keys WHERE org = $1 "
        "ORDER BY hold_no, source_id, key_no",
        org,
    )
    return [(int(r["hold_no"]), r["source_id"], int(r["key_no"])) for r in rows]


async def _hold_keys(org: str) -> list[int]:
    rows = await pg.fetch(
        "SELECT hold_no FROM loom.content_hold_keys WHERE org = $1 ORDER BY hold_no", org
    )
    return [int(r["hold_no"]) for r in rows]


async def _live_keys(org: str) -> list[int]:
    rows = await pg.fetch(
        "SELECT key_no FROM loom.content_source_keys WHERE org = $1 AND wrapped IS NOT NULL "
        "ORDER BY key_no",
        org,
    )
    return [int(r["key_no"]) for r in rows]


async def test_a_source_and_a_repository_hold_keep_their_documents_through_an_erasure(
    shards: Shards,
) -> None:
    entry = await _namespace("ch-source")
    org = entry.org
    held = _write(entry, HELD, "the plan, first draft", tags=[source_tag("drive")])
    writes = [held, _write(entry, FREE, "free notes"), _write(entry, REPO_DOC, "print(1)")]
    assert await cw.submit(entry, writes) == [None] * 3
    [first] = await _heads(entry, HELD)
    over = Read(first.content_version, first.head_version)
    again = _write(entry, HELD, "the plan, second draft", over, tags=[source_tag("drive")])
    assert await cw.submit(entry, [again]) == [None]
    await _place(org, 1, Target("source", "drive"))
    await _place(org, 2, Target("repository", REPO_ID))

    assert await _drop(org) == 1
    # The namespace keeps its id and is readable again at the acknowledgement.
    row = await _row(org)
    assert (row["ns_id"], row["state"], row["key_step"]) == (entry.ns_id, "active", False)
    # Every source key is gone; the one that sealed the held versions is re-wrapped under
    # each hold's key: one row per hold and source key, none per document.
    assert await _live_keys(org) == []
    assert await _kept(org) == [(1, DIRECT, 1), (2, DIRECT, 1)]
    assert await _hold_keys(org) == [1, 2]
    # The held documents read, every version of them; the unheld one, sealed by the kept key
    # too, is erased.
    assert await _text(org, HELD) == "the plan, second draft"
    assert await _text(org, REPO_DOC) == "print(1)"
    assert await _text(org, FREE) is None
    assert [s for _, s in await _newest(entry, HELD)] == ["superseded", "live"]
    assert [s for _, s in await _newest(entry, FREE)] == ["erased"]
    [erased] = [h for h in await _heads(entry, FREE) if h.state == "erased"]
    assert {c: erased.row[c] for c in cb.ERASED_COLUMNS} == cb.ERASED_COLUMNS

    # A direct write after the erasure takes the next key number and reads under it.
    assert await cw.submit(entry, [_write(entry, LATER, "written after")]) == [None]
    assert await _live_keys(org) == [2]
    assert await _text(org, LATER) == "written after"
    assert await _text(org, HELD) == "the plan, second draft"

    # The release of the source hold erases what it alone kept, then deletes its keys; the
    # repository hold keeps its document through its own row.
    await _release(org, 1)
    released = content_holds.Released()
    await content_holds.release_holds(released, FOREVER)
    assert (released.holds, released.failed) == (1, [])
    assert await _hold_keys(org) == [2] and await _kept(org) == [(2, DIRECT, 1)]
    assert await _text(org, HELD) is None
    assert {s for _, s in await _newest(entry, HELD)} == {"erased"}
    assert await _text(org, REPO_DOC) == "print(1)"
    assert await _text(org, LATER) == "written after"
    # A second pass finds nothing to let go.
    again_released = content_holds.Released()
    await content_holds.release_holds(again_released, FOREVER)
    assert again_released.holds == 0


async def test_a_held_version_reads_after_the_retirement_its_erasure_owed(
    shards: Shards,
) -> None:
    entry = await _namespace("ch-retire")
    org = entry.org
    held = _write(entry, HELD, "kept past the wrap", tags=[source_tag("drive")])
    assert await cw.submit(entry, [held]) == [None]
    await _place(org, 1, Target("source", "drive"))
    assert await _drop(org) == 1
    generations = "SELECT generation FROM loom.content_hold_keys WHERE org = $1"
    assert await pg.fetchval(generations, org) == 1

    # The key deletion owed the org a retirement: it re-wraps the hold's key under the next
    # wrap and deletes the first; the source key under the hold's key needs none.
    outcome: Counter[str] = Counter()
    heap, _ = await key_retirement.heap_order(org)
    assert await key_retirement.claim(org, heap)
    while (r := await key_retirement.next_in_progress([])) is not None:
        await content_key_retire._step(r, outcome, set())
    assert outcome["retired"] == 1
    assert await pg.fetchval(generations, org) == 2
    wraps = "SELECT array_agg(generation) FROM loom.content_key_wraps WHERE org = $1"
    assert list(await pg.fetchval(wraps, org)) == [2]
    assert await _text(org, HELD) == "kept past the wrap"


async def test_a_hold_placed_after_an_erasure_keeps_the_deleted_key_through_its_own_row(
    shards: Shards,
) -> None:
    entry = await _namespace("ch-second")
    org = entry.org
    held = _write(entry, HELD, "kept twice", tags=[source_tag("drive")])
    assert await cw.submit(entry, [held]) == [None]
    await _place(org, 1, Target("source", "drive"))
    assert await _drop(org) == 1
    # A second hold, and a second erasure: the deleted key is re-wrapped from the first
    # hold's row under the second hold's key.
    await _place(org, 2, Target("source", "drive"))
    assert await _drop(org) == 1
    assert await _kept(org) == [(1, DIRECT, 1), (2, DIRECT, 1)]
    await _release(org, 1)
    released = content_holds.Released()
    await content_holds.release_holds(released, FOREVER)
    assert released.holds == 1 and await _kept(org) == [(2, DIRECT, 1)]
    assert await _text(org, HELD) == "kept twice"


async def test_a_document_hold_keeps_its_version_through_a_held_keys_row(
    shards: Shards,
) -> None:
    entry = await _namespace("ch-document")
    org = entry.org
    writes = [_write(entry, HELD, "the named one"), _write(entry, FREE, "free notes")]
    assert await cw.submit(entry, writes) == [None, None]
    await _place(org, 1, Target("document", HELD))

    assert await _drop(org) == 1
    # No source key is kept: the document key of the named version is, on its shard.
    assert await _kept(org) == [] and await _hold_keys(org) == [1]
    shard = await content_directory.writer_client(entry.shard_of(doc_address(HELD)))
    rows = await shard.query_all(
        "SELECT hold_no FROM held_keys FINAL WHERE org_id = {o:UInt64} AND ns_id = {n:UInt64} "
        "AND doc_key = {k:FixedString(16)}",
        {"o": entry.org_id, "n": entry.ns_id, "k": doc_address(HELD)},
    )
    assert [int(r["hold_no"]) for r in rows] == [1]
    assert await _text(org, HELD) == "the named one"
    assert await _text(org, FREE) is None

    await _release(org, 1)
    released = content_holds.Released()
    await content_holds.release_holds(released, FOREVER)
    assert released.holds == 1 and await _hold_keys(org) == []
    assert await _text(org, HELD) is None


async def test_the_read_of_the_holds_let_go_starts_where_its_number_picks_and_wraps_round(
    shards: Shards,
) -> None:
    first, second = sorted([unique_org("ch-ring-a"), unique_org("ch-ring-b")])
    mine = [(first, "docs", 1), (first, "docs", 2), (second, "docs", 1), (second, "lab", 3)]
    # A hold with an active record is no part of the read, wherever its key sorts.
    await _place(first, 9)
    keys = [*mine, (first, "docs", 9)]
    try:
        await pg.execute(
            "INSERT INTO loom.content_hold_keys (org, namespace, hold_no) "
            "SELECT * FROM unnest($1::text[], $2::text[], $3::integer[])",
            [k[0] for k in keys],
            [k[1] for k in keys],
            [k[2] for k in keys],
        )
        async with pg.connection() as conn:
            ring = await hold_keys.let_go(conn, 10_000, 0)
            assert ring == sorted(ring)
            assert [k for k in ring if k[0] in (first, second)] == mine
            at = ring.index(mine[2])
            turned = ring[at:] + ring[:at]
            assert await hold_keys.let_go(conn, 10_000, at) == turned
            # A start past the number of holds wraps round it, and the limit bounds the read.
            assert await hold_keys.let_go(conn, 2, len(ring) + at) == turned[:2]
            assert await hold_keys.let_go(conn, 2, len(ring) - 1) == [ring[-1], ring[0]]
            # The largest start a pass sends: the ring turned at its remainder.
            top = 2**63 - 1
            at = top % len(ring)
            assert await hold_keys.let_go(conn, 2, top) == (ring[at:] + ring[:at])[:2]
    finally:
        await pg.execute(
            "DELETE FROM loom.content_hold_keys WHERE org = ANY($1::text[])", [first, second]
        )


async def _drain_rows(entry: content_directory.Entry, table: str, uri: str) -> int:
    """The document's rows in `table`, `embed_queue` or `vectors`, on its shard."""
    shard = await content_directory.writer_client(entry.shard_of(doc_address(uri)))
    row = await shard.query_one(
        f"SELECT count() AS n FROM {table} WHERE org_id = {{o:UInt64}} AND ns_id = {{n:UInt64}} "
        "AND doc_key = {k:FixedString(16)}",
        {"o": entry.org_id, "n": entry.ns_id, "k": doc_address(uri)},
    )
    return int((row or {})["n"])


@pytest.mark.parametrize(
    "target",
    [Target("source", "drive"), Target("document", HELD)],
    ids=["source", "document"],
)
async def test_the_drain_embeds_a_held_versions_queued_chunks_after_the_erasure(
    shards: Shards, target: Target
) -> None:
    """The erasure keeps the held version `live` and deletes its source key: the drain opens
    its chunk through the hold's row of the key, or the `held_keys` row a document hold
    keeps, and embeds it, and ends the unheld version's chunk."""
    entry = await _namespace(f"ch-drain-{target.kind}")
    org = entry.org
    held = _write(entry, HELD, "the plan", tags=[source_tag("drive")])
    assert await cw.submit(entry, [held, _write(entry, FREE, "free notes")]) == [None, None]
    assert [await _drain_rows(entry, "embed_queue", u) for u in (HELD, FREE)] == [1, 1]
    await _place(org, 1, target)
    assert await _drop(org) == 1
    assert await _live_keys(org) == []

    embed_drain._fair.clear()
    await embed_drain.drain(sorted({entry.shard_of(doc_address(u)) for u in (HELD, FREE)}))
    assert [await _drain_rows(entry, "embed_queue", u) for u in (HELD, FREE)] == [0, 0]
    assert [await _drain_rows(entry, "vectors", u) for u in (HELD, FREE)] == [1, 0]
    assert await _text(org, HELD) == "the plan"


async def test_a_user_erasure_skips_a_held_document_until_the_release_runs_it(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    entry = await _namespace("ch-user")
    org = entry.org
    writes = [
        _write(entry, HELD, "ann's plan", user_id="ann", tags=[source_tag("drive")]),
        _write(entry, FREE, "ann's notes", user_id="ann"),
    ]
    assert await cw.submit(entry, writes) == [None, None]
    await _place(org, 1, Target("source", "drive"))
    saga = str(uuid.uuid4())

    assert await content_erasure.erase_user(org, "ann", ["ann"], saga=saga) == 1
    assert [s for _, s in await _newest(entry, FREE)] == ["erased"]
    assert [s for _, s in await _newest(entry, HELD)] == ["live"]
    shard = await content_directory.writer_client(entry.shard_of(doc_address(HELD)))
    waits = "hold_waits FINAL WHERE org_id = {o:UInt64} AND ns_id = {n:UInt64}"
    ids = {"o": entry.org_id, "n": entry.ns_id}
    rows = await shard.query_all(
        f"SELECT hold, toString(erasure) AS erasure, done FROM {waits}", ids
    )
    assert [(int(r["hold"]), r["erasure"], int(r["done"])) for r in rows] == [(1, saga, 0)]
    assert [r["user_id"] for r in await shard.query_all(f"SELECT user_id FROM {waits}", ids)] == [
        "ann"
    ]
    # While the hold is active the leg runs nothing.
    assert await _finish() == 0

    await _release(org, 1)
    assert await _finish() == 1
    assert [s for _, s in await _newest(entry, HELD)] == ["erased"]
    rows = await shard.query_all(f"SELECT done FROM {waits}", ids)
    assert [int(r["done"]) for r in rows] == [1]
    assert await _finish() == 0

    # A finished wait's rows, the user's id with them, go once its done row is past the
    # window: by the compaction pass with reclaim on, and with it off by the masking pass's
    # daily step, by the shard's clock. A step before then keeps them.
    monkeypatch.setattr(settings, "erasure_reclaim_enabled", False)
    real_now = content_passes.now
    kept = timedelta(days=hold_waits.DONE_KEPT_DAYS)
    for ahead, left in ((kept - timedelta(days=1), [1]), (kept + timedelta(days=1), [])):

        async def later(c: ch.ContentShardClient, by: timedelta = ahead) -> datetime:
            return await real_now(c) + by

        monkeypatch.setattr(content_passes, "now", later)
        result = await content_masking.run([entry.shard_of(doc_address(HELD))])
        rows = await shard.query_all(f"SELECT done FROM {waits}", ids)
        assert [int(r["done"]) for r in rows] == left and result.waits == 1 - len(left)


async def test_a_release_runs_more_waits_of_a_namespace_than_a_page_in_one_pass(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    """More waiting rows of a namespace on one shard than `content_hold_release_page`, which
    the leg reads a page at a time, round from one it draws: a pass with time runs the user
    step on each and writes each wait's done row, and the pass after it finds none."""
    page = 2
    monkeypatch.setattr(settings, "content_hold_release_page", page)
    entry = await _namespace("ch-waits")
    org = entry.org
    held = [f"doc://drive/plan-{n}" for n in range(5)]
    writes = [
        _write(entry, uri, f"ann's plan {n}", user_id="ann", tags=[source_tag("drive")])
        for n, uri in enumerate(held)
    ]
    writes.append(_write(entry, FREE, "ann's notes", user_id="ann"))
    assert await cw.submit(entry, writes) == [None] * len(writes)
    # The namespace has one writer bucket, so one shard holds its five waits, over a page.
    shard = await content_directory.writer_client(entry.shard_of_bucket(0))
    await _place(org, 1, Target("source", "drive"))
    saga = str(uuid.uuid4())
    assert await content_erasure.erase_user(org, "ann", ["ann"], saga=saga) == 1

    async def done_rows() -> list[int]:
        """The namespace's waits: the `done` of each one's newest row."""
        rows = await shard.query_all(
            "SELECT done FROM hold_waits FINAL WHERE org_id = {o:UInt64} AND ns_id = {n:UInt64}",
            {"o": entry.org_id, "n": entry.ns_id},
        )
        return [int(r["done"]) for r in rows]

    assert await done_rows() == [0] * len(held)
    # While the hold is active the leg runs nothing.
    assert await _finish() == 0

    await _release(org, 1)
    result = content_holds.Released()
    await content_erasure.finish_waits(result, FOREVER)
    assert (result.waits, result.left, result.failed, result.unreadable) == (5, False, [], 0)
    assert await done_rows() == [1] * len(held)
    for uri in held:
        assert [s for _, s in await _newest(entry, uri)] == ["erased"]
    assert await _finish() == 0


async def test_holds_that_name_more_targets_than_one_field_carries_keep_and_erase_as_few_do(
    shards: Shards,
) -> None:
    """Four document holds of 500 targets each and a source hold of 500 long source names:
    each list is longer than one parameter takes (`ch_params.FIELD_BYTES`), and the 2,000
    document targets are past the server's default field limit too. A user erasure skips
    the held document and erases the other; a namespace erasure keeps the held one through
    its `held_keys` row and erases the rest."""
    entry = await _namespace("ch-many")
    org = entry.org
    writes = [
        _write(entry, HELD, "ann's plan", user_id="ann"),
        _write(entry, FREE, "ann's notes", user_id="ann"),
        _write(entry, LATER, "bob's notes", user_id="bob"),
    ]
    assert await cw.submit(entry, writes) == [None] * 3
    named = [HELD, *(f"doc://matter/{n:04d}" for n in range(1, 2_000))]
    for hold_no in range(1, 5):
        part = named[(hold_no - 1) * 500 : hold_no * 500]
        await _place(org, hold_no, *(Target("document", uri) for uri in part))
    await _place(org, 5, *(Target("source", f"drive-{n:03d}-" + "s" * 120) for n in range(500)))

    assert await content_erasure.erase_user(org, "ann", ["ann"], saga=str(uuid.uuid4())) == 1
    assert [s for _, s in await _newest(entry, FREE)] == ["erased"]
    assert [s for _, s in await _newest(entry, HELD)] == ["live"]

    assert await _drop(org) == 1
    assert await _hold_keys(org) == [1, 2, 3, 4, 5] and await _kept(org) == []
    assert await _text(org, HELD) == "ann's plan"
    assert await _text(org, LATER) is None
    assert [s for _, s in await _newest(entry, LATER)] == ["erased"]


# The cap each statement below runs under, on four threads: about twice what the rule
# takes. Bound as a SELECT for each field, the targets take more than this in the source
# key read alone.
_CAP = {"max_memory_usage": 768 << 20, "max_threads": 4}
# A bucket's documents, its holds' source targets and their document targets.
_BUCKET_DOCS, _DRIVES, _HELD_DOCS = 163_840, 40_000, 20_000
# The source that seals every document, outside the other keys' ids.
_KEY = uuid.UUID(int=1 << 64)


class _Capped:
    """A shard client whose every statement runs under `_CAP`."""

    def __init__(self, c: ch.ContentShardClient) -> None:
        self.c = c

    async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        return await self.c.query_all(sql, params, settings=_CAP)

    async def execute(self, sql: str, params: dict[str, Any], **options: Any) -> int:
        return await self.c.execute(sql, params, settings=_CAP, **options)


def _drive(n: int) -> str:
    """A source name of 105 bytes, 112 as its tag."""
    return f"shared-drive-of-the-matter-{n:05d}-" + "x" * 72


async def test_tens_of_thousands_of_targets_run_each_statement_under_a_memory_cap(
    shards: Shards,
) -> None:
    """40,000 source targets of 112 bytes, 20,000 document targets in four holds and a
    repository target over one bucket of 163,840 documents, with 20,000 live and 20,000
    kept source keys: each list takes tens of fields. Every statement runs under a 768 MiB
    cap and finds what the targets name. The odd documents are sealed by the source's
    deleted key 1, the even ones by its live key 2: the rule ends each odd document no hold
    keeps, a document target's version without its `held_keys` row included."""
    entry = await _namespace("ch-scale")
    raw = await content_directory.writer_client(entry.shard_of(bytes(16)))
    c: Any = _Capped(raw)
    ids = {"o": entry.org_id, "n": entry.ns_id}
    # Every 8th document from 1 carries a held source's tag, every 8th from 3 is in the held
    # repository, every 8th from 5 is a document target, and the even document targets have
    # their `held_keys` row.
    await raw.execute(
        "INSERT INTO heads (org_id, ns_id, doc_key, content_version, head_version, state, "
        "source_uri, source_id, tags, wrapped_key, key_no) "
        "SELECT {o:UInt64}, {n:UInt64}, unhex(leftPad(hex(number), 32, '0')), 1, 1, 'live', "
        "if(number % 8 = 3, concat({repo:String}, toString(number)), "
        "concat('doc://d/', toString(number))), {key:UUID}, "
        "if(number % 8 = 1, [concat('source:shared-drive-of-the-matter-', "
        "leftPad(toString(intDiv(number, 8)), 5, '0'), '-', repeat('x', 72))], []), 'w', "
        "if(number % 2 = 0, 2, 1) FROM numbers({docs:UInt64})",
        {**ids, "repo": address_prefix(REPO_ID), "key": _KEY, "docs": _BUCKET_DOCS},
    )
    await raw.execute(
        "INSERT INTO held_keys (org_id, ns_id, doc_key, content_version, hold_no, wrapped_key) "
        "SELECT {o:UInt64}, {n:UInt64}, unhex(leftPad(hex(5 + 16 * number), 32, '0')), 1, "
        "1 + (2 * number) % 4, 'h' FROM numbers({rows:UInt64})",
        {**ids, "rows": _HELD_DOCS // 2},
    )
    docs = tuple(((5 + 8 * i).to_bytes(16, "big"), 1 + i % 4) for i in range(_HELD_DOCS))
    holds = ShardHolds(
        tags=tuple((source_tag(_drive(n)), 5) for n in range(_DRIVES)),
        docs=docs,
        repos=((address_prefix(REPO_ID), 6),),
    )

    def named_by(n: int) -> tuple[int, ...]:
        """The holds that name document `n`: the source hold, the repository hold, or the
        hold of document target `i`."""
        if n % 8 == 1:
            return (5,)
        if n % 8 == 3:
            return (6,)
        i, rest = divmod(n - 5, 8)
        return (1 + i % 4,) if rest == 0 and i < _HELD_DOCS else ()

    org_id, ns_id = entry.org_id, entry.ns_id
    found = await shard_store.source_keys(c, org_id, ns_id, holds, 0, 1)
    assert sorted(found) == [(_KEY, 1, 5), (_KEY, 1, 6)]
    keys = [n.to_bytes(16, "big") for n in range(8_000)]
    named = await shard_store.named(c, org_id, ns_id, holds, keys)
    assert named == {k: named_by(n) for n, k in enumerate(keys) if named_by(n)}
    lacking = await shard_store.lacking(c, org_id, ns_id, holds)
    assert sorted((x.doc_key, x.hold_no) for x in lacking) == sorted(docs[1::2])

    live = [(_KEY, 2), *((uuid.UUID(int=n), 1) for n in range(1, 20_000))]
    kept = [(_KEY, 1, 5), (_KEY, 1, 6), *((uuid.UUID(int=n), 1, 5) for n in range(1, 19_999))]
    sql, params = rule_statement("1", org_id, ns_id, holds, live, kept)
    await shard_store.apply_rule(c, sql, {**params, **bucket_params(0, 1)})
    erased = await raw.query_all(
        "SELECT hex(doc_key) AS k FROM heads "
        "WHERE org_id = {o:UInt64} AND ns_id = {n:UInt64} AND state = 'erased'",
        ids,
    )
    rowless = {int.from_bytes(k, "big") for k, _ in docs[1::2]}
    unheld = {n for n in range(1, _BUCKET_DOCS, 2) if not named_by(n) or n in rowless}
    assert {int(r["k"], 16) for r in erased} == unheld


async def test_a_restore_from_before_a_held_erasure_ends_the_unheld_again_and_keeps_the_held(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One org's namespace restored in place from a backup taken before a user erasure that
    skipped a held document and a namespace erasure under a `document` hold: the batch logs
    bring back the wait and the `held_keys` row, which the writer wrote, the hold rule ends
    the unheld version again, which no batch log carries, and the held version still reads.
    The release leg then finds the wait and runs it."""
    # A per-org run waits out the directory caches and the longest read.
    monkeypatch.setattr(settings, "acl_watermark_max_stale_seconds", 0.5)
    monkeypatch.setattr(settings, "ch_timeout_read_s", 5.0)
    monkeypatch.setattr(content_restore, "POLL_S", 0.2)
    entry = await _namespace("ch-restore")
    org = entry.org
    writes = [
        _write(entry, HELD, "ann's plan", user_id="ann"),
        _write(entry, FREE, "bob's notes", user_id="bob"),
    ]
    assert await cw.submit(entry, writes) == [None, None]
    await _place(org, 1, Target("document", HELD))
    shard_id = entry.shard_of_bucket(0)
    await _backed_up(monkeypatch, shard_id)
    saga = str(uuid.uuid4())
    assert await content_erasure.erase_user(org, "ann", ["ann"], saga=saga) == 0
    assert await _drop(org) == 1
    assert await _text(org, HELD) == "ann's plan" and await _text(org, FREE) is None

    report = await content_restore.restore_org(shard_id, org)

    assert report.namespaces == 1
    content_directory.clear()
    assert await _text(org, HELD) == "ann's plan"
    assert await _text(org, FREE) is None
    assert [s for _, s in await _newest(entry, FREE)] == ["erased"]
    shard = await content_directory.writer_client(shard_id)
    waits = await shard.query_all(
        "SELECT hold, toString(erasure) AS erasure, done FROM hold_waits FINAL "
        "WHERE org_id = {o:UInt64} AND ns_id = {n:UInt64}",
        {"o": entry.org_id, "n": entry.ns_id},
    )
    assert [(int(r["hold"]), r["erasure"], int(r["done"])) for r in waits] == [(1, saga, 0)]

    await _release(org, 1)
    released = content_holds.Released()
    await content_holds.release_holds(released, FOREVER)
    assert released.holds == 1 and await _finish() == 1
    assert [s for _, s in await _newest(entry, HELD)] == ["erased"]


async def _finish() -> int:
    result = content_holds.Released()
    await content_erasure.finish_waits(result, FOREVER)
    assert result.failed == [] and result.unreadable == 0
    return result.waits


async def _version_rows(c: ch.ContentShardClient, entry: Any, uri: str, version: int) -> int:
    """The document version's chunk terms and postings, which the masking pass and its daily
    step delete once a version is superseded."""
    key = {"o": entry.org_id, "n": entry.ns_id, "v": version}
    by_key = "org_id = {o:UInt64} AND ns_id = {n:UInt64} AND content_version = {v:UInt64}"
    terms = await c.query_one(
        f"SELECT count() AS n FROM chunk_terms WHERE {by_key} AND doc_key = {{k:FixedString(16)}}",
        {**key, "k": doc_address(uri)},
    )
    postings = await c.query_one(
        f"SELECT count() AS n FROM postings WHERE {by_key} AND doc_key8 = {{k8:UInt64}}",
        {**key, "k8": doc_key8(doc_address(uri))},
    )
    return int((terms or {})["n"]) + int((postings or {})["n"])


async def _segments(c: ch.ContentShardClient, entry: Any, uri: str, version: int) -> int:
    row = await c.query_one(
        "SELECT count() AS n FROM segments WHERE org_id = {o:UInt64} AND ns_id = {n:UInt64} "
        "AND doc_key = {k:FixedString(16)} AND content_version = {v:UInt64}",
        {"o": entry.org_id, "n": entry.ns_id, "k": doc_address(uri), "v": version},
    )
    return int((row or {})["n"])


async def test_the_masking_pass_masks_a_held_namespace_as_any_other(shards: Shards) -> None:
    """A superseded version loses its index rows, held or not, and keeps its heads and
    segments for history reads: the hold keeps everything a reader opens."""
    entry = await _namespace("ch-masking")
    org = entry.org
    tags = [source_tag("drive")]
    assert await cw.submit(entry, [_write(entry, HELD, "first", tags=tags)]) == [None]
    [old] = await _heads(entry, HELD)
    again = _write(entry, HELD, "second", Read(old.content_version, old.head_version), tags=tags)
    assert await cw.submit(entry, [again]) == [None]
    await _place(org, 1, Target("source", "drive"))
    shard_id = entry.shard_of(doc_address(HELD))
    c = await content_directory.writer_client(shard_id)
    assert await _version_rows(c, entry, HELD, old.content_version)

    result = content_masking.Result()
    await content_masking.mask_shard(shard_id, result)
    assert await content_masking.mask_postings(c, shard_id, await content_passes.now(c)) == 1
    assert result.namespaces >= 1
    assert not await _version_rows(c, entry, HELD, old.content_version)
    assert await _segments(c, entry, HELD, old.content_version) == 1
    assert [s for _, s in await _newest(entry, HELD)] == ["superseded", "live"]
    assert await _text(org, HELD) == "second"


async def test_a_held_erasure_cut_after_its_key_transaction_runs_again_to_the_same_end(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    entry = await _namespace("ch-cut")
    org = entry.org
    writes = [_write(entry, HELD, "kept", tags=[source_tag("drive")]), _write(entry, FREE, "free")]
    assert await cw.submit(entry, writes) == [None, None]
    await _place(org, 1, Target("source", "drive"))
    apply_rule = content_holds.apply_rule

    async def cut(*_a: Any) -> int:
        raise BackendUnavailableError("a shard timed out", retry_after_s=1)

    monkeypatch.setattr(content_holds, "apply_rule", cut)
    with pytest.raises(BackendUnavailableError):
        await _drop(org)
    # The keys are gone and the row is left `dropping`, out of reads.
    row = await _row(org)
    assert (row["state"], row["key_step"]) == ("dropping", False)
    assert await _live_keys(org) == [] and await _kept(org) == [(1, DIRECT, 1)]

    monkeypatch.setattr(content_holds, "apply_rule", apply_rule)
    assert await _drop(org) == 1
    row = await _row(org)
    assert (row["ns_id"], row["state"], row["key_step"]) == (entry.ns_id, "active", False)
    assert await _text(org, HELD) == "kept" and await _text(org, FREE) is None
    assert await _kept(org) == [(1, DIRECT, 1)]


async def test_a_document_hold_whose_version_no_key_keeps_lets_the_erasure_finish(
    shards: Shards,
) -> None:
    """A source hold released before the release leg ran keeps no key; a document hold
    placed after it names a version whose source key nothing keeps: the step writes no
    `held_keys` row for it, finishes, and the rule erases the version."""
    entry = await _namespace("ch-unkept")
    org = entry.org
    assert await cw.submit(entry, [_write(entry, HELD, "once", tags=[source_tag("drive")])]) == [
        None
    ]
    await _place(org, 1, Target("source", "drive"))
    assert await _drop(org) == 1
    await _release(org, 1)
    await _place(org, 2, Target("document", HELD))
    assert await _drop(org) == 1
    row = await _row(org)
    assert (row["state"], row["key_step"]) == ("active", False)
    assert await _text(org, HELD) is None
    assert {s for _, s in await _newest(entry, HELD)} == {"erased"}


async def test_a_document_held_version_takes_a_sealed_head_change_after_the_erasure(
    shards: Shards,
) -> None:
    entry = await _namespace("ch-edit")
    org = entry.org
    assert await cw.submit(entry, [_write(entry, HELD, "the named one")]) == [None]
    await _place(org, 1, Target("document", HELD))
    assert await _drop(org) == 1
    assert await _live_keys(org) == []
    [head] = await _heads(entry, HELD)
    over = Read(head.content_version, head.head_version)
    edit = Entry(
        HELD,
        Op.METADATA,
        over=over,
        content_version=head.content_version,
        sealed={"description": "edited"},
    )
    # The writer opens the version through its `held_keys` row, as a reader does.
    assert await cw.submit(entry, [edit]) == [None]
    assert await _text(org, HELD) == "the named one"


async def test_unreadable_holds_leave_the_namespace_and_its_documents_as_they_were(
    shards: Shards,
) -> None:
    entry = await _namespace("ch-unread")
    org = entry.org
    assert await cw.submit(entry, [_write(entry, FREE, "notes", user_id="ann")]) == [None]
    await pg.execute(
        "INSERT INTO loom.legal_holds (org, namespace, hold_no, state, targets, placed_at, "
        "updated_at, version) VALUES ($1, 'docs', 1, 'active', $2, now(), now(), 1)",
        org,
        '[["namespace", "docs", ""]]',
    )
    with pytest.raises(HoldsUnreadableError):
        await _drop(org)
    row = await _row(org)
    assert (row["ns_id"], row["state"], row["key_step"]) == (entry.ns_id, "active", False)
    assert await _live_keys(org) == [1]
    with pytest.raises(HoldsUnreadableError):
        await content_erasure.erase_user(org, "ann", ["ann"])
    assert await _text(org, FREE) == "notes"
    # The masking pass reads no holds, and masks the namespace without deleting what a
    # reader opens.
    result = content_masking.Result()
    await content_masking.mask_shard(entry.shard_of(doc_address(FREE)), result)
    assert result.namespaces >= 1
    assert await _text(org, FREE) == "notes"
