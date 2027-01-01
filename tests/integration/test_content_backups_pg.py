"""A content shard's backups on a Postgres database and content shards of the test's own
(LOOM_PG_DSN, LOOM_CH_*) (docs/architecture/content-shards.md#backups): a full backup and an
increment on it, each sent as a look sends it, to the test ClickHouse's backup disk
(dev/clickhouse-ci/backups.xml); the increment restores every table of the shard with the
rows written before it, those written before the full backup among them. A backup to an S3
target is named in `system.backups` by its directory under the target, which is how a look
finds the backups its shard's service is taking and the shard's newest one, with its status
and error."""

from __future__ import annotations

import asyncio
import hashlib
import re
import uuid
from collections.abc import AsyncIterator
from typing import Any

import pytest
from clickhouse_connect.driver.binding import quote_identifier

from scripts.gates.testsupport.fault_gate import directory_cases
from server.core import ch, content_directory, leases
from server.core import content_backups as backups
from server.knowledge.app import content_writer as cw
from server.knowledge.app import writer_client
from server.knowledge.domain.access_groups import namespace_group
from server.knowledge.domain.content_batch import Entry, Op
from server.knowledge.domain.content_seal import DIRECT
from server.knowledge.domain.segments import Segment
from server.knowledge.store import content_backups as store
from tests.integration._content_shards import Shards, writer_shards
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio

# The tables a restore needs beside the heads and their text: the code rows, centres and
# principal groups a vector search reads, the holds, and the lexical leg's rows.
_DERIVED = {
    "vector_codes",
    "vector_centres",
    "access_principal_groups",
    "held_keys",
    "hold_waits",
    "postings",
    "pair_postings",
    "term_df",
    "chunk_terms",
}
# The engines that fold rows when parts merge: a read without FINAL depends on which parts
# merged yet, and the shard and its restored copy merge theirs at their own times.
_FOLDING = re.compile(r"(Replacing|Summing|Aggregating|Collapsing|Coalescing)MergeTree$")


@pytest.fixture
async def shards(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Shards]:
    async with writer_shards(monkeypatch) as found:

        async def ask_hand_over(_address: str, lease: leases.RowLease, own: str) -> int | None:
            return await cw.hand_over(lease.name, lease.holder, lease.nonce, own)

        monkeypatch.setattr(writer_client, "ask_hand_over", ask_hand_over)
        yield found


def _write(entry: content_directory.Entry, uri: str, text: str) -> Entry:
    segment = Segment(chunk=0, chunk_count=1, window_start=0, window_end=len(text), text=text)
    return Entry(
        source_uri=uri,
        op=Op.WRITE,
        segments=(segment,),
        contexts=("",),
        group=namespace_group(entry.ns_id, DIRECT),
        revision=1,
        content_sha256=hashlib.sha256(text.encode()).hexdigest(),
        head={"user_id": "ann"},
    )


async def _ended(c: ch.ContentShardClient, backup_id: str) -> dict[str, Any]:
    """The `system.backups` row of `backup_id` once it is no longer being taken."""
    for _ in range(1200):
        row = await c.query_one(
            "SELECT status, error, name FROM system.backups WHERE id = {id:String}",
            {"id": backup_id},
        )
        if row is not None and row["status"] != "CREATING_BACKUP":
            return row
        await asyncio.sleep(0.1)
    raise AssertionError(f"backup {backup_id} still running after 120 s")


async def _contents(c: ch.ContentShardClient, database: str) -> dict[str, tuple[int, int]]:
    """Each table's row count and a hash of its rows: a count alone misses a lost row that
    folds onto another row's key, or a lost increment to a summed one. A row is hashed as a
    tuple, since `cityHash64(*)` is NULL for a row with a NULL column and sum skips it. A
    view is (0, 0): it reads its target table, which is compared under its own name."""
    rows = await c.query_all(
        "SELECT name, engine FROM system.tables WHERE database = {d:String} AND NOT is_temporary",
        {"d": database},
    )
    contents = {}
    for row in rows:
        engine = str(row["engine"])
        if engine.endswith("View"):
            contents[str(row["name"])] = (0, 0)
            continue
        table = f"{quote_identifier(database)}.{quote_identifier(row['name'])}"
        final = " FINAL" if _FOLDING.search(engine) else ""
        found = await c.query_one(
            f"SELECT count() AS n, sum(cityHash64(tuple(*))) AS h FROM {table}{final}"
        )
        assert found is not None
        contents[str(row["name"])] = (int(found["n"]), int(found["h"]))
    return contents


async def test_an_increment_restores_every_table_of_the_shard(shards: Shards) -> None:
    entry = await directory_cases.place(unique_org("cb-restore"), "docs", None)
    shard_id = entry.shard_of_bucket(0)
    c = await content_directory.writer_client(shard_id)
    database = (await content_directory.registry()).shards[shard_id].database
    run = uuid.uuid4().hex[:8]

    def disk(name: str) -> str:
        return f"Disk('backups', 'content-{run}/{backups.shard_path(0, shard_id)}/{name}/')"

    assert await cw.submit(entry, [_write(entry, "doc://ann/first", "first notes")]) == [None]
    # The document's postings as pairs too: the writers fill no pair row yet.
    pairs = "INSERT INTO pair_postings SELECT * FROM postings WHERE ns_id = {ns_id:UInt64}"
    await c.execute(pairs, {"ns_id": entry.ns_id})
    full = backups.backup_name(await store.now(c), full=True)
    await store.start(c, database, disk(full), None, f"it-{run}-full")
    assert (await _ended(c, f"it-{run}-full"))["status"] == "BACKUP_CREATED"

    assert await cw.submit(entry, [_write(entry, "doc://ann/second", "second notes")]) == [None]
    increment = backups.backup_name(await store.now(c), full=False)
    await store.start(c, database, disk(increment), disk(full), f"it-{run}-incr")
    taken = await _ended(c, f"it-{run}-incr")
    assert taken["status"] == "BACKUP_CREATED", taken["error"]

    restored = f"{database}_restored_{run}"
    await c.execute(f"RESTORE DATABASE {database} AS {restored} FROM {disk(increment)}")
    try:
        before, after = await _contents(c, database), await _contents(c, restored)
        assert _DERIVED <= set(before)
        assert after == before
        # Both documents' rows, the one only the full backup holds too.
        assert after["heads"][0] >= 2 and after["segments"][0] >= 2
        assert after["pair_postings"][0] > 0
    finally:
        await c.execute(f"DROP DATABASE IF EXISTS {restored} SYNC")


async def test_a_backup_to_an_s3_target_is_named_by_its_directory(shards: Shards) -> None:
    shard_id = shards.pooled[0]
    c = await content_directory.writer_client(shard_id)
    database = (await content_directory.registry()).shards[shard_id].database
    run = uuid.uuid4().hex[:8]
    # A port nothing listens on: the backup fails, its name stays in `system.backups`.
    dest = backups.destination(f"http://127.0.0.1:1/bkt/content-{run}")
    path = backups.shard_path(0, shard_id)
    name = backups.backup_name(await store.now(c), full=True)
    await store.start(c, database, dest.target(f"{path}/{name}"), None, f"it-{run}-s3")
    ended = await _ended(c, f"it-{run}-s3")
    assert ended["status"] == "BACKUP_FAILED"
    under = f"{dest.url}/{path}/"
    assert under in ended["name"]
    # It runs no more, so a look finds none running, and reads it as the shard's newest
    # backup, failed, with the service's error.
    assert await store.running(c, f"{dest.url}/") == set()
    newest = await store.newest(c, under)
    assert newest is not None
    assert (newest.path, newest.status) == (name, "BACKUP_FAILED")
    assert newest.error and newest.error == ended["error"]
