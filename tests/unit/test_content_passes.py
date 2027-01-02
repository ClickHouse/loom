"""The masking and compaction passes on content shards (server/erasure/app/content_masking.py,
server/erasure/app/content_compaction.py, server/erasure/store/content_passes.py) without
stores: the tables each delete names and how its statement reads the run's keys, a version
restored or being restored left, and the markers a run stages once their restores can no
longer land; a run's order, from its one staging insert to its watermarks, which advance
only after every delete; deleted versions in each table's one delete, with no writer
stopped; a live training's hold on the watermark and the first run after it; held and
dropped namespaces; the daily step a page of keys at a time, going on at a page that
failed, a late one's restage, going on from the namespaces it has not staged, the `late`
shards and the doctor line that fails them; the compaction's centre slices, then its erased
heads below what both passes and the daily step read, group deletion under the writer leases
and part batches, and its rewrite's wait for a writer replica, to one interval past the
shard's bound; the worker's interval, its failed and waiting shards, a look's bounds from
the shards it runs alone, passes cut short that still reach every shard in turn, and the
doctor line that names a shard waiting past its bound or says the pass is off; and the
receipts a content scope leaves unstamped. With reclaim off the masking pass deletes the
finished hold waits just before its daily step.
tests/integration/test_content_passes_pg.py runs both passes on ClickHouse and Postgres."""

from __future__ import annotations

import contextlib
import itertools
import json
import random
import re
import uuid
from collections.abc import AsyncIterator, Iterable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from annotated_types import Le

from server.core import (
    ch,
    ch_params,
    content_directory,
    content_placement,
    governance_journal,
    org_registry,
    pg,
)
from server.core.content_directory import Entry, Shard, ShardRange, Warehouse
from server.core.content_placement import Placed
from server.erasure.app import content_compaction as cc
from server.erasure.app import content_masking as cm
from server.erasure.app import hold_waits, storage_clear
from server.erasure.store import census, org_deletions
from server.erasure.store import content_passes as store
from server.erasure.store import ledger as erasure_ledger
from server.erasure.workers import content_compaction as compaction_worker
from server.knowledge.app import (
    content_holds,
    content_originals,
    content_writer,
    org_lists,
    vector_codes_merge,
    vector_training,
)
from server.knowledge.domain import content_batch
from server.knowledge.domain.content_postings import POSTING_TABLES
from server.knowledge.domain.org_lists import SummedVersion
from server.knowledge.store import access_groups, pg_legal_holds, shard_holds, vector_codes
from server.knowledge.store import org_lists as org_lists_store
from server.settings import settings
from server.settings.catalog import KnowledgeSettings
from server.workers import pass_context
from server.workers.registry import pass_deadline_seconds, worker_spec
from tests.unit import clickhouse_local

ROOT = Path(__file__).resolve().parents[2]
needs_ch = pytest.mark.skipif(clickhouse_local.CLICKHOUSE is None, reason="needs clickhouse")
NOW = datetime(2026, 6, 1, 12, tzinfo=UTC)
NONCE = uuid.UUID("44444444-4444-4444-8444-444444444444")
TEAM = Entry(
    org="acme",
    namespace="team",
    org_id=7,
    ns_id=11,
    shards=(ShardRange(0, 1, 5), ShardRange(2, 3, 6)),
    state="active",
    generation=1,
    writer_buckets=4,
    models=("m",),
)
OPS = replace(TEAM, namespace="ops", ns_id=12)
OLD = Placed(7, 10, 2, "dropping", 0, "acme", "team")


# -- the tables and statements -------------------------------------------------------------


def _schema_columns() -> dict[str, set[str]]:
    text = (ROOT / "schemas" / "content_schema.sql").read_text()
    return {
        m[1]: set(re.findall(r"`(\w+)`", m[2]))
        for m in re.finditer(r"CREATE TABLE (\w+)\n\((.*?)\)\nENGINE", text, re.S)
    }


def test_every_masked_table_is_a_content_table_keyed_by_version() -> None:
    columns = _schema_columns()
    shard_tables = {s.table for s in census.CONTENT_SHARD_SUBSTRATES}
    assert {*census.CONTENT_MASKS, *census.CONTENT_DAILY_MASKS} <= shard_tables
    for table in {**store.MASKED, **store.DAILY_MASKED}:
        doc = "doc_key8" if table in POSTING_TABLES else "doc_key"
        assert {doc, "content_version"} <= columns[table], table
    # Plaintext derived from a version's text, held keys and the moved per-document tables.
    derived = {"vector_codes", "chunk_terms", "vectors"}
    assert derived | {"held_keys"} <= set(store.MASKED)
    assert {f"content.{t}" for t in census.CONTENT_MOVED} <= set(census.CONTENT_MASKS)
    # Postings and pairs go with the daily step alone, every ended version's, and a chunk's
    # pairs with the versions its postings go with.
    assert set(store.DAILY_MASKED) == set(POSTING_TABLES)
    assert not set(store.MASKED) & set(store.DAILY_MASKED)
    ended = ("superseded", "deleted", "erased", "withdrawn")
    assert store.DAILY_MASKED == dict.fromkeys(POSTING_TABLES, ended)
    assert store.DAILY_STATES == set(ended)
    # The census rows' user step: the daily step for both tables and for the finished hold
    # waits, which go as often whether or not reclaim is on, the user step for the user's
    # upload originals, which it deletes itself, the hourly run for the others.
    rows = {s.table: s for s in census.CONTENT_SHARD_SUBSTRATES}
    daily = {f"content.{t}" for t in POSTING_TABLES} | {"content.hold_waits"}
    for table, row in rows.items():
        if table == "content.document_blobs":
            assert row.user_step == census.CONTENT_USER == "content_shards.erase_by_user"
        elif row.user_pred is not None:
            step = census.CONTENT_DAILY_MASK if table in daily else census.CONTENT_MASK
            assert row.user_step == step, table
    assert census.CONTENT_DAILY_MASK == "content.daily_mask"
    # A dropped namespace leaves every table but its `placement` row and the pass's own.
    assert set(store.DROPPED) == set(columns) - {"placement", "pass_sets"}
    assert store.PATCHED <= set(store.DROPPED) and store.SEALED <= set(store.DROPPED)


def test_the_masking_path_names_every_content_table_a_dropped_namespace_leaves() -> None:
    # The journal's rule lists its tables by hand (`server/core` imports no census): a new
    # shard table that holds content joins it.
    left = {f"content.{t}" for t in store.DROPPED} & census.content_tables()
    assert governance_journal.REMOVAL_PATHS["content.masking"].tables == left


def test_each_delete_reads_its_runs_keys_by_kind_with_its_tables_key_first() -> None:
    vectors = store.mask_sql("vectors", ("erased",), dropping=False)
    assert vectors.startswith("/* content:masking */ DELETE FROM vectors WHERE ")
    assert vectors.endswith(
        "(content_version, org_id, ns_id, doc_key) IN (SELECT content_version, org_id, ns_id, "
        "doc_key FROM pass_sets WHERE run = {run:UInt64} AND kind IN {states:Array(String)})"
    )
    patched = {"allow_nondeterministic_mutations": 1, **ch.SHARD_PATCH_DELETE}
    assert store.mask_settings("vectors") == patched
    heads = store.mask_sql("heads", ("head",), dropping=False)
    assert "(org_id, ns_id, doc_key, content_version, head_version) IN (SELECT" in heads
    assert store.mask_settings("heads") == patched
    for table in ("postings", "pair_postings"):
        postings = store.mask_sql(table, ("deleted",), dropping=False)
        assert postings.startswith(f"/* content:masking */ DELETE FROM {table} WHERE ")
        assert "(org_id, ns_id, doc_key8, content_version) IN (SELECT org_id, ns_id, " in postings
        assert "reinterpretAsUInt64(reverse(substring(doc_key, 1, 8)))" in postings
        assert store.mask_settings(table) == {"allow_nondeterministic_mutations": 1}
    codes = store.mask_sql("vector_codes", ("erased",), dropping=True)
    assert "(org_id, ns_id, doc_key, content_version) IN (SELECT" in codes
    assert " OR (org_id, ns_id) IN (SELECT org_id, ns_id FROM pass_sets WHERE run = " in codes
    centres = store.mask_sql("vector_centres", (), dropping=True)
    assert "kind IN" not in centres and "kind = 'dropping'" in centres
    with pytest.raises(ValueError):
        store.mask_sql("segments", (), dropping=False)


def test_a_delete_that_takes_deleted_versions_leaves_those_restored_or_being_restored() -> None:
    # A restore makes a deleted version live again and writes its rows again, after its
    # marker and before its head: each delete that takes `deleted` reads both when it
    # applies and leaves those versions, by a marker only while its head can still land.
    restored = "NOT IN (\n    SELECT org_id, ns_id, doc_key, content_version FROM heads"
    for table, states in store.MASKED.items():
        sql = store.mask_sql(table, states, dropping=False)
        assert (restored in sql) == (store.DELETED in states), table
        if store.DELETED in states:
            assert "kind = 'deleted')" in sql
            assert "HAVING toString(argMax(state, head_version)) = 'live'" in sql
            assert (
                "OR (org_id, ns_id, doc_key, content_version, max(head_version)) IN (\n"
                "            SELECT org_id, ns_id, doc_key, content_version, head_version "
                "FROM pass_sets\n            WHERE run = 0 AND kind = 'restoring'\n"
                "              AND (org_id, ns_id) IN (\n"
                "                  SELECT org_id, ns_id FROM pass_sets\n"
                "                  WHERE run = {run:UInt64} AND kind = 'deleted')\n"
                "              AND ins_time > {marker_cutoff:DateTime64(3)}))"
            ) in sql
    # A deleted version keeps its org list rows: the org lists' sums lose a version's
    # members before the delete that takes its rows, and a restore can land between them.
    assert {t for t, s in store.MASKED.items() if store.DELETED in s} == {
        "vector_codes",
        "chunk_terms",
        "embed_queue",
    }


async def test_the_daily_delete_reads_a_page_of_the_handed_keys_of_every_ended_state() -> None:
    """Fails when the daily step's delete reads the handed runs' keys past its page, leaves
    out an ended state or the restore check, reads a posting by its full key, or bounds its
    page by a tuple comparison, which the primary key's index does not read, so each page's
    statement would read its whole run."""
    sent: list[tuple[str, dict[str, Any], Any]] = []

    class _Client:
        async def execute(self, sql: str, params: dict[str, Any], **kw: Any) -> None:
            sent.append((sql, params, kw.get("settings")))

    client: Any = _Client()
    after = (7, 11, b"\x01" * 16, 5)
    page = store.HandedPage((3, 5), after=after)
    for table in POSTING_TABLES:
        sent.clear()
        await store.mask_handed(client, table, page, cutoff=NOW)
        [(sql, params, settings_)] = sent
        assert sql.startswith(f"/* content:postings_mask */ DELETE FROM {table} WHERE ")
        assert "(org_id, ns_id, doc_key8, content_version) IN (SELECT org_id, ns_id, " in sql
        # The keys, the restore check's versions and its markers' namespaces: all of the
        # page's.
        assert sql.count(store.PAGE) == 3
        assert "run = {run:UInt64}" not in sql and "dropping" not in sql
        # The page's bounds compare a column at a time, down to the version (the integration
        # test reads the granules they select).
        assert "(org_id, ns_id, doc_key, content_version) >" not in sql
        assert "(org_id > {after_org:UInt64} OR (org_id = {after_org:UInt64} AND" in sql
        assert "content_version <= {upto_version:UInt64}" in sql
        assert "HAVING toString(argMax(state, head_version)) = 'live'" in sql
        assert params == {
            "runs": [3, 5],
            "after_org": 7,
            "after_ns": 11,
            "after_doc": "01" * 16,
            "after_version": 5,
            "upto_org": 2**64 - 1,
            "upto_ns": 2**64 - 1,
            "upto_doc": "ff" * 16,
            "upto_version": 2**64 - 1,
            "states": ["deleted", "erased", "superseded", "withdrawn"],
            "marker_cutoff": NOW,
        }
        assert settings_ == {"allow_nondeterministic_mutations": 1}
    # An hourly run's delete reads its own run alone, as before.
    hourly = store.mask_sql("vector_codes", ("deleted",), dropping=False)
    assert hourly.count("run = {run:UInt64}") == 3 and "runs" not in hourly
    params = store.mask_params(("deleted",), NOW, run=7)
    assert params == {"run": 7, "states": ["deleted"], "marker_cutoff": NOW}


def test_the_handed_runs_go_in_pages_under_the_page_bound_and_one_form_field(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a page of whole runs holds more keys than a page's set, binds more run
    numbers than one form field carries, takes runs out of order, or puts a run of more keys
    than a page beside another."""
    monkeypatch.setattr(store, "HANDED_PAGE_ROWS", 10)
    handed = {1: 4, 2: 6, 3: 1, 4: 25, 5: 0, 6: 10, 7: 3}
    # Only the run of more keys than a page goes a key range at a time.
    assert store.handed_pages(handed) == [
        ([1, 2], False),
        ([3], False),
        ([4], True),
        ([5, 6], False),
        ([7], False),
    ]
    # Runs with no key each, of the widest numbers: only the form field cuts them.
    runs = {2**63 - i: 0 for i in range(5000)}
    pages = [p for p, ranged in store.handed_pages(runs) if not ranged]
    assert [r for p in pages for r in p] == list(runs) and len(pages) > 1
    assert all(ch_params.fits(p) for p in pages)
    assert not ch_params.fits(pages[0] + pages[1][:1])


async def test_a_page_of_a_run_ends_a_page_of_keys_on_past_the_last_one_deleted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a run's next page starts anywhere but past the last key a step recorded
    for it, ends past a page of keys, ends short of the run's last key with none past it,
    counts a key of another run or of a state the step leaves, or takes the rest of the run
    when a page of keys lies past its start and the read of its end finds none."""
    monkeypatch.setattr(store, "HANDED_PAGE_ROWS", 3)
    read: list[tuple[str, dict[str, Any]]] = []
    inserted: list[dict[str, Any]] = []
    key = (7, 11, bytes(range(16)), 9)
    row = {"org_id": 7, "ns_id": 11, "doc_key_hex": bytes(range(16)).hex(), "content_version": 9}
    # The recorded end; a page's namespace and its last key; no namespace past the key; and
    # a page's namespace whose end read finds no key.
    namespace = {"org_id": 7, "ns_id": 11}
    answers: list[Any] = [None, [namespace], [row], [], [namespace], []]

    class _Client:
        async def query_one(self, sql: str, params: dict[str, Any]) -> dict[str, Any] | None:
            read.append((sql, params))
            return answers.pop(0)

        async def query_all(
            self, sql: str, params: dict[str, Any], settings: dict[str, Any]
        ) -> list[dict[str, Any]]:
            read.append((sql, params))
            # A granule a block, no read-ahead: a read in key order stops near its limit.
            assert settings == {"max_block_size": 8192, "read_in_order_use_buffering": 0}
            return answers.pop(0)

        async def insert(self, table: str, rows: list[dict[str, Any]]) -> None:
            assert table == "pass_sets"
            inserted.extend(rows)

    client: Any = _Client()
    assert await store.paged_to(client, 42) == store.FIRST_KEY
    assert await store.page_end(client, 42, store.FIRST_KEY) == key
    # No namespace holds a key a page past the page's last key: the page takes the rest.
    assert await store.page_end(client, 42, key) is None
    fault = f"^handed run 42: no page end in namespace 7/11 past key 7/11/{key[2].hex()}/9$"
    with pytest.raises(RuntimeError, match=fault):
        await store.page_end(client, 42, key)
    paged, found, end, last = read[:4]
    assert "kind = 'paged'" in paged[0] and paged[1] == {"run": 42}
    assert "ORDER BY org_id DESC, ns_id DESC, doc_key DESC, content_version DESC" in paged[0]
    assert "ORDER BY org_id, ns_id LIMIT 1 OFFSET {page:UInt64}" in found[0]
    assert "run = {run:UInt64} AND kind IN {states:Array(String)}" in found[0]
    after = {"after_org": 0, "after_ns": 0, "after_doc": "00" * 16, "after_version": 0}
    states = ["deleted", "erased", "superseded", "withdrawn"]
    bound = {f"state_{i}": state for i, state in enumerate(states)}
    assert found[1] == {"run": 42, "states": states, **bound, "page": 3, "skip": 2, **after}
    assert "LIMIT 1 OFFSET {skip:UInt64}" in end[0]
    assert end[0].count("ORDER BY doc_key, content_version LIMIT {page:UInt64}") == len(states)
    assert end[1] == {**found[1], "org": 7, "ns": 11}
    assert (last[1]["after_doc"], last[1]["after_version"]) == (bytes(range(16)).hex(), 9)
    await store.mark_paged(client, 42, key)
    [mark] = inserted
    assert (mark["run"], mark["kind"], mark["org_id"], mark["ns_id"]) == (42, "paged", 7, 11)
    assert (mark["doc_key"], mark["content_version"]) == (bytes(range(16)), 9)


class _LocalPassSets:
    """A content shard's `pass_sets` on clickhouse-local kept under `path`, as the shard's
    client: a read runs under the settings it is sent with, and is kept."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.sent: list[tuple[str, dict[str, Any]]] = []
        schema = (ROOT / "schemas" / "content_schema.sql").read_text()
        table = schema.split("\nCREATE TABLE pass_sets\n", 1)[1].split(";", 1)[0]
        ddl = "CREATE TABLE pass_sets\n" + table.replace("{free_entries_to_lower_merges}", "0")
        clickhouse_local.run(["USE loom", ddl], "SELECT 1", path=path)

    def stage(self, run: int, rows: Iterable[tuple[str, store.Key]]) -> None:
        """Run `run`'s rows of each (kind, key) of `rows`, in one part."""
        values = ", ".join(
            f"({o}, {n}, {run}, '{kind}', unhex('{d.hex()}'), {v}, '', '')"
            for kind, (o, n, d, v) in rows
        )
        insert = (
            "INSERT INTO pass_sets (org_id, ns_id, run, kind, doc_key, content_version, org, "
            f"namespace) VALUES {values}"
        )
        clickhouse_local.run(["USE loom", insert], "SELECT 1", path=self.path)

    async def query_all(
        self, sql: str, params: dict[str, Any], settings: dict[str, Any] | None = None
    ) -> list[dict[str, Any]]:
        self.sent.append((sql, params))
        return clickhouse_local.run(["USE loom"], sql, params, path=self.path, settings=settings)


@needs_ch
async def test_a_run_of_a_page_of_keys_or_fewer_has_no_page_end_and_each_state_is_bound(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a run with no key of the states the step takes, with fewer keys than a
    page or with a page of them has a page end, when a run of one key more ends its page
    anywhere but at the page's last key, the last of its namespace when the next key starts
    another, when a namespace whose keys are all of one state ends its page short of a page
    of them, or when a statement splices a state into its text rather than binding it."""
    monkeypatch.setattr(store, "HANDED_PAGE_ROWS", 3)
    shard = _LocalPassSets(tmp_path)
    # Another run's keys, and keys of the kinds the step leaves in the run's partition.
    shard.stage(41, [("erased", _key(n)) for n in range(1, 9)])
    shard.stage(42, [(store.HEAD, _key(1)), (store.PAGED, _key(2)), (store.DROPPING, _key(3))])
    assert await store.page_end(shard, 42, store.FIRST_KEY) is None
    shard.stage(42, [("erased", _key(1)), ("deleted", _key(2))])
    assert await store.page_end(shard, 42, store.FIRST_KEY) is None
    shard.stage(42, [("withdrawn", _key(3))])
    assert await store.page_end(shard, 42, store.FIRST_KEY) is None
    shard.stage(42, [("superseded", _key(4))])
    assert await store.page_end(shard, 42, store.FIRST_KEY) == _key(3)
    assert await store.page_end(shard, 42, _key(3)) is None
    # The key after the page starts the next namespace.
    shard.stage(43, [("erased", _key(n)) for n in (1, 2, 3)] + [("erased", (7, 12, bytes(16), 1))])
    assert await store.page_end(shard, 43, store.FIRST_KEY) == _key(3)
    # A namespace of more than a page of keys, all of one state: the state's read takes a
    # whole page.
    shard.stage(44, [("erased", _key(n)) for n in range(1, 5)])
    assert await store.page_end(shard, 44, store.FIRST_KEY) == _key(3)
    assert await store.page_end(shard, 44, _key(3)) is None
    states = sorted(store.DAILY_STATES)
    assert [p["run"] for _, p in shard.sent] == [42] * 6 + [43] * 2 + [44] * 3
    for sql, params in shard.sent:
        assert not [s for s in states if s in sql], sql
        assert params["states"] == states and (params["page"], params["skip"]) == (3, 2)
        assert [params[f"state_{i}"] for i in range(len(states))] == states


# The reference each page end is checked against: one read of every state's keys sorted by
# key, which reads a namespace of more keys than a page to its end.
_ONE_READ = f"""SELECT org_id, ns_id, hex(doc_key) AS doc_key_hex, content_version FROM pass_sets
WHERE run = {{run:UInt64}} AND kind IN {{states:Array(String)}} AND {store._key_bound("after", ">")}
ORDER BY org_id, ns_id, doc_key, content_version LIMIT 2 OFFSET {{skip:UInt64}}"""


@needs_ch
async def test_each_page_of_a_run_ends_where_one_read_of_every_state_ended_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a page of a run ends anywhere but where one read of every state's keys
    past the last page's end ended it: over random keys of several namespaces in several
    parts, with a key staged under two states, one staged twice in its state, as a retried
    restage stages it, and a page's last key staged again under another state, so the key
    after the page's end is the same key; or when the pages' deletes would leave a staged
    key out or name one twice."""
    page = 7
    monkeypatch.setattr(store, "HANDED_PAGE_ROWS", page)
    states = sorted(store.DAILY_STATES)
    rng = random.Random(10770)
    rows = [
        (rng.choice(states), (rng.choice((3, 7)), rng.choice((5, 11)), rng.randbytes(16), v))
        for v in rng.sample(range(1, 2**63), 80)
    ]
    rows += [(next(s for s in states if s != rows[0][0]), rows[0][1]), rows[1]]
    # The first page's last key, under another state too: the tie at its end.
    last = sorted(k for _, k in rows)[page - 1]
    staged = {kind for kind, k in rows if k == last}
    rows.append((next(s for s in states if s not in staged), last))
    keys = sorted(k for _, k in rows)
    shard = _LocalPassSets(tmp_path)
    for part in (rows[0::3], rows[1::3], rows[2::3]):
        shard.stage(42, part)
    shard.stage(43, rows[:10])
    shard.stage(42, [(store.HEAD, k) for _, k in rows[:10]])

    async def one_read(after: store.Key) -> store.Key | None:
        params = {
            "run": 42,
            "states": states,
            "skip": page - 1,
            **store._key_params("after", after),
        }
        found = await shard.query_all(_ONE_READ, params)
        return store._key(found[0]) if len(found) == 2 else None

    ends: list[store.Key] = []
    after = store.FIRST_KEY
    while (end := await store.page_end(shard, 42, after)) is not None:
        assert end == await one_read(after)
        ends.append(end)
        after = end
    assert await one_read(after) is None
    assert ends[0] == last and len(ends) > 5
    # What each page's deletes name of the run's keys: every staged one, once.
    bounds = [store.FIRST_KEY, *ends, store.LAST_KEY]
    pages = list(itertools.pairwise(bounds))
    named = []
    for lo, hi in pages:
        params = {**store.page_params(store.HandedPage((42,), lo, hi)), "states": states}
        sql = (
            "SELECT count() AS n FROM pass_sets WHERE "
            f"{store.PAGE} AND kind IN {{states:Array(String)}}"
        )
        [counted] = await shard.query_all(sql, params)
        named.append(int(counted["n"]))
    assert named == [sum(lo < k <= hi for k in keys) for lo, hi in pages]
    assert sum(named) == len(rows) and named[0] > page, named


async def test_a_restage_records_its_start_and_each_namespace_it_staged_in_its_run() -> None:
    """Fails when a restage's rows land outside its run's partition, when the restage a step
    goes on with may be one already handed over, or not the newest, or when the namespaces
    it has staged count its begin row as one."""
    inserted: list[dict[str, Any]] = []
    read: list[tuple[str, Any]] = []

    class _Client:
        async def insert(self, table: str, rows: list[dict[str, Any]]) -> None:
            assert table == "pass_sets"
            inserted.extend(rows)

        async def query_one(self, sql: str, params: Any = None) -> dict[str, Any] | None:
            read.append((sql, params))
            return {"run": 42, "began": NOW.replace(tzinfo=None)}

        async def query_all(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
            read.append((sql, params))
            return [{"org_id": 7, "ns_id": 11}]

    client: Any = _Client()
    await store.begin_restage(client, 42, at=NOW)
    await store.mark_restaged(client, 42, 7, 11)
    assert [(r["run"], r["kind"], r["org_id"], r["ns_id"]) for r in inserted] == [
        (42, "restaging", 0, 0),
        (42, "restaging", 7, 11),
    ]
    # When it began by the clock the step read, as `began` reads it back.
    assert inserted[0]["ins_time"] == NOW
    assert await store.restaging(client) == (42, NOW)
    assert await store.restaged_in(client, 42) == {(7, 11)}
    (begun, _), (staged, params) = read
    assert "WHERE org_id = 0 AND ns_id = 0 AND kind IN ('restaging', 'handed')" in begun
    assert "HAVING countIf(kind = 'handed') = 0" in begun and "ORDER BY began DESC" in begun
    assert "run = {run:UInt64} AND kind = 'restaging'" in staged and params == {"run": 42}
    assert "AND (org_id, ns_id) != (0, 0)" in staged


async def test_a_handed_row_goes_in_its_runs_partition() -> None:
    """Fails when a run's `handed` row lands outside the run's partition, which the step's
    drop then leaves, when the step reads its runs by another key than org and namespace 0,
    or counts a run's keys of a state it leaves."""
    inserted: list[tuple[str, list[dict[str, Any]]]] = []
    read: list[tuple[str, Any]] = []

    class _Client:
        async def insert(self, table: str, rows: list[dict[str, Any]]) -> None:
            inserted.append((table, rows))

        async def query_all(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
            read.append((sql, params))
            return [{"run": 17, "n": 3}, {"run": 42, "n": 0}]

    client: Any = _Client()
    await store.hand_over(client, 42)
    [(table, [handed])] = inserted
    assert table == "pass_sets"
    assert (handed["run"], handed["kind"]) == (42, "handed")
    assert (handed["org_id"], handed["ns_id"], handed["content_version"]) == (0, 0, 0)
    assert await store.handed_runs(client) == {17: 3, 42: 0}
    [(sql, params)] = read
    assert "countIf(kind IN {states:Array(String)}) AS n" in sql
    assert "WHERE org_id = 0 AND ns_id = 0 AND kind = 'handed'" in sql
    assert params == {"states": ["deleted", "erased", "superseded", "withdrawn"]}


async def test_a_run_stages_the_markers_whose_restores_can_no_longer_land() -> None:
    # A marker counts until the orphan lag past it: a run stages those its namespace's
    # window less the lag holds, which its deletes no longer count.
    sent: list[tuple[str, dict[str, Any]]] = []

    class _Client:
        async def execute(self, sql: str, params: dict[str, Any], **_kw: Any) -> None:
            sent.append((sql, params))

    lag = timedelta(minutes=25)
    windows = [
        store.Window(7, 11, NOW - timedelta(hours=1), 0),
        store.Window(7, 12, cm.EPOCH, 0),
    ]
    client: Any = _Client()
    cutoff = store.marker_cutoff(NOW, lag.total_seconds())
    await store.stage(
        client,
        42,
        windows,
        upto=NOW,
        orphans_to=0,
        orphan_lag_s=lag.total_seconds(),
        cutoff=cutoff,
        dropping=[],
    )
    [(sql, params)] = sent
    assert params["markers_after"] == [NOW - timedelta(hours=1) - lag, cm.EPOCH]
    assert params["marker_cutoff"] == cutoff == NOW - lag
    assert (
        "SELECT org_id, ns_id, {run:UInt64}, 'deleted', doc_key, content_version, 0,\n"
        "       any(org), any(namespace)\nFROM heads\n"
    ) in sql
    assert "WHERE run = 0 AND kind = 'restoring' AND (org_id, ns_id) IN {keys:" in sql
    assert "AND ins_time <= {marker_cutoff:DateTime64(3)})\n" in sql
    assert "HAVING toString(argMax(state, head_version)) = 'deleted'\nUNION ALL" in sql


def test_a_rewrite_names_a_content_table_and_batches_parts() -> None:
    with pytest.raises(ValueError):
        store._table("placement", store.DROPPED)
    with pytest.raises(ValueError):
        store._table("segments", store.PATCHED)
    assert store._table("heads", store.PATCHED) == "heads"


def test_run_numbers_differ_fit_a_partition_id_and_never_take_the_restore_markers() -> None:
    runs = {store.new_run() for _ in range(64)}
    assert len(runs) == 64 and all(0 < r < 2**63 for r in runs)
    assert content_batch.RESTORES_RUN == 0


# -- the masking pass ----------------------------------------------------------------------


class _Shard:
    """What a pass did on a shard, in order."""

    def __init__(self) -> None:
        self.calls: list[Any] = []
        self.placed = [
            Placed(7, 11, 1, "active", 0, "acme", "team"),
            Placed(7, 12, 1, "active", 0, "acme", "ops"),
            OLD,
            Placed(7, 9, 4, "dropped", 0, "", ""),
        ]
        self.marks: dict[tuple[int, int, str], store.Mark] = {}
        self.kinds = {"erased": 2, "head": 1, "dropping": 1}
        self.live: set[int] = set()
        self.fail_on: str | None = None
        self.below: list[tuple[int, int]] = []
        self.kind = "pooled"
        # Orgs being deleted, whose `dropping` rows a pooled shard's run drops.
        self.retiring: list[str] = []
        # The runs that handed their keys to the daily step, with a partition left, each
        # run's keys (one by default), and when the oldest of them did.
        self.handed: list[int] = []
        self.keys: dict[int, int] = {}
        self.oldest: datetime | None = None
        # Each late step's restage run with when it began and the namespaces it recorded.
        self.restages: dict[int, tuple[datetime, set[tuple[int, int]]]] = {}
        # The shard's hold waits, each with when its done row was written, None while it
        # waits.
        self.waits: dict[str, datetime | None] = {}
        # The originals step 6's deletes name.
        self.originals = 0


def mark(entry: Entry, pass_: str, at: datetime, **kw: Any) -> store.Mark:
    fields = {"cleared": False, "nonce": cm.NO_NONCE, "ins_time": at, **kw}
    return store.Mark(entry.org_id, entry.ns_id, pass_, at, **fields)


@pytest.fixture
def shard(monkeypatch: pytest.MonkeyPatch) -> _Shard:
    s = _Shard()
    calls = s.calls

    async def writer_client(shard_id: int) -> str:
        return f"shard-{shard_id}"

    async def org_entries(_org: str, names: Any = None) -> list[Entry]:
        return [TEAM, OPS]

    async def every(_c: Any) -> list[Placed]:
        return s.placed

    async def active_rows_in(*_a: Any) -> Any:
        raise AssertionError("a pass reads no legal holds")

    async def marks(_c: Any, passes: Any) -> dict[tuple[int, int, str], store.Mark]:
        return {k: m for k, m in s.marks.items() if k[2] in passes}

    async def live_training(_c: Any, entry: Entry, _shard: int) -> Any:
        key = (entry.org_id, entry.ns_id, store.TRAINING)
        return s.marks.get(key) if entry.ns_id in s.live else None

    async def now(_c: Any) -> datetime:
        return NOW

    def recorder(name: str, result: Any = None) -> Any:
        async def call(_c: Any, *args: Any, **kw: Any) -> Any:
            if s.fail_on == name:
                raise RuntimeError(f"{name} failed")
            calls.append((name, args, kw))
            return result() if callable(result) else result

        return call

    async def dropped_below(_c: Any) -> list[tuple[int, int]]:
        return s.below

    @contextlib.asynccontextmanager
    async def writing() -> AsyncIterator[str]:
        yield "w"

    async def forget_leases(_w: Any, org_id: int, ns_id: int) -> None:
        calls.append(("forget_leases", (org_id, ns_id), {}))

    async def forget_cell_rows(orgs: Any, pairs: Any) -> None:
        calls.append(("forget_cell_rows", (sorted(orgs), sorted(pairs)), {}))

    async def forget_org_lists(orgs: Any, shard: int, pairs: Any) -> None:
        calls.append(("forget_org_lists", (sorted(orgs), shard, sorted(pairs)), {}))

    async def summed_versions(_c: Any, *args: Any, **kw: Any) -> list[Any]:
        return []

    async def take(*_a: Any, **_kw: Any) -> None:
        raise AssertionError("a masking run stops no writer")

    async def holders(org_ids: Any) -> set[int]:
        return set()

    async def get_shard(shard_id: int) -> Shard:
        return Shard(shard_id, s.kind, "" if s.kind == "pooled" else "acme", "w", "db", "", 0)

    async def retired_orgs(orgs: list[str]) -> list[str]:
        return [o for o in orgs if o in s.retiring]

    monkeypatch.setattr(content_directory, "writer_client", writer_client)
    monkeypatch.setattr(content_directory, "get_shard", get_shard)
    monkeypatch.setattr(org_deletions, "retired_orgs", retired_orgs)
    monkeypatch.setattr(content_directory, "org_entries", org_entries)
    monkeypatch.setattr(content_directory, "writing", writing)
    monkeypatch.setattr(content_directory, "forget_leases", forget_leases)
    monkeypatch.setattr(content_placement, "every", every)
    monkeypatch.setattr(content_placement, "insert", recorder("placement"))
    monkeypatch.setattr(pg_legal_holds, "active_rows_in", active_rows_in)
    monkeypatch.setattr(vector_training, "live_training", live_training)
    monkeypatch.setattr(store, "marks", marks)
    monkeypatch.setattr(store, "now", now)
    monkeypatch.setattr(store, "dropped_below", dropped_below)
    monkeypatch.setattr(store, "forget_cell_rows", forget_cell_rows)
    monkeypatch.setattr(store, "forget_org_lists", forget_org_lists)
    monkeypatch.setattr(store, "summed_versions", summed_versions)
    monkeypatch.setattr(org_lists_store, "holders", holders)
    for name in (
        "stage",
        "mask",
        "drop_run",
        "write_marks",
        "forget_placements",
        "hand_over",
        "mask_handed",
    ):
        monkeypatch.setattr(store, name, recorder(name))
    handed = recorder("handed_runs", lambda: {r: s.keys.get(r, 1) for r in s.handed})
    monkeypatch.setattr(store, "handed_runs", handed)

    async def oldest_handed(_c: Any) -> datetime | None:
        return s.oldest

    monkeypatch.setattr(store, "oldest_handed", oldest_handed)

    async def forget_done(_c: Any, before: datetime, _page: int) -> int:
        if s.fail_on == "forget_done":
            raise RuntimeError("forget_done failed")
        done = [w for w, at in s.waits.items() if at is not None and at < before]
        for w in done:
            del s.waits[w]
        return len(done)

    monkeypatch.setattr(shard_holds, "forget_done", forget_done)
    monkeypatch.setattr(store, "forget_restores", recorder("forget_restores"))
    monkeypatch.setattr(store, "staged", recorder("staged", lambda: dict(s.kinds)))
    monkeypatch.setattr(store, "new_run", lambda: 42)
    monkeypatch.setattr(content_writer, "take_for_operation", take)
    monkeypatch.setattr(content_originals, "sweep", recorder("originals", lambda: s.originals))
    return s


def _named(calls: list[Any], name: str) -> list[Any]:
    return [c for c in calls if c[0] == name]


@pytest.mark.parametrize("fenced", [False, True])
async def test_the_passes_leave_out_an_org_a_move_between_cells_fences(
    shard: _Shard, monkeypatch: pytest.MonkeyPatch, fenced: bool
) -> None:
    # Both cells of the move reach the shard: only the cell that serves the org masks and
    # compacts it.
    monkeypatch.setattr(org_registry, "fenced", lambda org: fenced and org == "acme")
    found = await cm.placements("shard-5", 5)
    assert [e.namespace for e in found.active] == ([] if fenced else ["team", "ops"])


async def test_the_passes_take_nothing_while_the_cell_gate_is_shut(
    shard: _Shard, monkeypatch: pytest.MonkeyPatch
) -> None:
    # This process's listing may be older than a move's fence: no org is masked, compacted
    # or purged, and no namespace dropped, until the gate opens.
    docs = replace(TEAM, namespace="docs", ns_id=13, shards=(ShardRange(0, 3, 8),))

    async def org_entries(_org: str, names: Any = None) -> list[Entry]:
        return [TEAM, OPS, docs]

    monkeypatch.setattr(content_directory, "org_entries", org_entries)
    # The source copy of a whole move, which now serves from shard 8.
    shard.placed.append(Placed(7, 13, 1, "dropping", 0, "acme", "docs"))
    shut = False
    monkeypatch.setattr(org_registry, "gate_shut", lambda: shut)
    found = await cm.placements("shard-5", 5)
    assert (len(found.active), found.dropped, len(found.moved)) == (2, [OLD], 1)
    shut = True
    assert await cm.placements("shard-5", 5) == cm.Placements([], [], [])


async def test_a_run_stages_once_deletes_per_table_then_hands_its_keys_over_and_advances(
    shard: _Shard,
) -> None:
    shard.marks[(7, 11, store.MASKING)] = mark(TEAM, store.MASKING, NOW - timedelta(hours=1))
    result = cm.Result()
    await cm.mask_shard(5, result)
    names = [c[0] for c in shard.calls]
    assert names[:2] == ["stage", "staged"]
    [stage] = _named(shard.calls, "stage")
    run, windows = stage[1]
    upto = NOW - timedelta(seconds=settings.knowledge_content_recount_settle_s)
    assert run == 42 and stage[2]["upto"] == upto and stage[2]["dropping"] == [(7, 10)]
    assert [(w.ns_id, w.since) for w in windows] == [
        (11, NOW - timedelta(hours=1)),
        (12, cm.EPOCH),
    ]
    # One delete a table: every table for the dropped namespace, the staged states each,
    # each counting the restore markers a later run's insert stages.
    masks = {c[1][0]: (c[1][2], c[1][3]) for c in _named(shard.calls, "mask")}
    assert list(masks) == list(store.DROPPED)
    # The run's one cutoff bounds the markers its insert stages and those its deletes count.
    cutoff = upto - timedelta(seconds=cm.orphan_lag_s())
    assert stage[2]["cutoff"] == cutoff
    assert {c[2]["cutoff"] for c in _named(shard.calls, "mask")} == {cutoff}
    assert masks["heads"] == (["head"], True)
    assert masks["segments"] == (["erased"], True)
    assert masks["term_df"] == ([], True)
    # The dropped namespace's postings and pairs go in this run; the erased versions' with
    # the daily step.
    assert masks["postings"] == masks["pair_postings"] == ([], True)
    # The dropped namespace's restore markers, logs, org lists' records on the shard, leases
    # and `dropped` row, the run's keys handed to the daily step, then the watermarks, last.
    after = names[names.index("mask") + len(masks) :]
    assert after == [
        "forget_restores",
        "forget_cell_rows",
        "forget_org_lists",
        "forget_leases",
        "placement",
        "forget_placements",
        "hand_over",
        "write_marks",
        "originals",
    ]
    assert _named(shard.calls, "hand_over") == [("hand_over", (42,), {})]
    [forgotten] = _named(shard.calls, "forget_restores")
    assert forgotten[1] == ({(7, 10)},)
    [records] = _named(shard.calls, "forget_org_lists")
    assert records[1] == (["acme"], 5, [(7, 10)])
    [placed] = _named(shard.calls, "placement")
    assert placed[1][0] == [Placed(7, 10, 3, "dropped", 0, "", "")]
    [written] = _named(shard.calls, "write_marks")
    assert [(r["ns_id"], r["pass"], r["watermark"]) for r in written[1][0]] == [
        (11, store.MASKING, upto),
        (12, store.MASKING, upto),
    ]
    assert result.as_dict() == {
        "shards": 0,
        "namespaces": 2,
        "staged": 4,
        "deletes": len(store.DROPPED),
        "dropped": 1,
        "training": 0,
        "subtracted": 0,
        "retired": 0,
        "summed": 0,
        "daily_runs": 0,
        "waits": 0,
        "originals": 0,
        "late": [],
    }


async def test_deleted_versions_go_in_each_tables_one_delete_and_stop_no_writer(
    shard: _Shard,
) -> None:
    shard.placed = shard.placed[:2]
    shard.kinds = {"deleted": 3, "erased": 1}
    # A live training holds `ops`'s watermark, and its deleted versions go all the same.
    shard.marks[(7, 12, store.TRAINING)] = mark(OPS, store.TRAINING, NOW, nonce=NONCE)
    shard.live = {12}
    result = cm.Result()
    await cm.mask_shard(5, result)
    masks = {c[1][0]: c[1][2] for c in _named(shard.calls, "mask")}
    taken = {"deleted", "erased"}
    assert list(masks) == [t for t in store.DROPPED if taken & set(store.MASKED.get(t, ()))]
    assert masks["vector_codes"] == ["deleted", "erased"] and masks["vectors"] == ["erased"]
    assert not set(masks) & set(POSTING_TABLES)
    assert result.deletes == len(masks)
    [written] = _named(shard.calls, "write_marks")
    assert [r["ns_id"] for r in written[1][0]] == [11] and result.training == 1


async def test_an_orgs_lists_lose_erased_members_before_the_deletes_and_gain_relisted_after(
    shard: _Shard, monkeypatch: pytest.MonkeyPatch
) -> None:
    full = [SummedVersion(7, "m", 11, b"a", 1, 2), SummedVersion(7, "m", 11, b"b", 1, 1)]
    last = [SummedVersion(7, "m", 12, b"c", 1, 3)]
    pages = [full, last]

    async def summed_versions(_c: Any, *args: Any, **kw: Any) -> list[Any]:
        shard.calls.append(("summed_versions", args, kw))
        return pages.pop(0)

    async def subtract(_c: Any, *args: Any, **kw: Any) -> int:
        shard.calls.append(("subtract", args, kw))
        return len(args[2])

    async def retire(_c: Any, *args: Any) -> int:
        shard.calls.append(("retire", args, {}))
        return 1

    async def sum_relisted(_c: Any, *args: Any) -> int:
        shard.calls.append(("sum_relisted", args, {}))
        return 4

    monkeypatch.setattr(store, "summed_versions", summed_versions)
    monkeypatch.setattr(org_lists, "subtract", subtract)
    monkeypatch.setattr(org_lists, "retire", retire)
    monkeypatch.setattr(org_lists, "sum_relisted", sum_relisted)
    monkeypatch.setattr(settings, "content_relist_page_rows", 2)
    result = cm.Result()
    await cm.mask_shard(5, result)
    names = [c[0] for c in shard.calls]
    # The erased members leave the sums a page at a time while their rows can be read, then
    # the deletes; a model a namespace no longer serves leaves them, and the re-listed
    # members join them, once the deletes are in.
    assert names[:6] == [
        *("stage", "staged"),
        *("summed_versions", "subtract"),
        *("summed_versions", "subtract"),
    ]
    last_mask = max(i for i, n in enumerate(names) if n == "mask")
    assert last_mask < names.index("retire") < names.index("sum_relisted")
    assert names.index("sum_relisted") < names.index("hand_over")
    states = [s for s in store.MASKED["vector_codes_org"] if s in shard.kinds]
    reads = _named(shard.calls, "summed_versions")
    assert [c[1] for c in reads] == [(42, states, True)] * 2
    assert [c[2] for c in reads] == [
        {"limit": 2, "after": None},
        {"limit": 2, "after": full[-1]},
    ]
    assert [(c[1], c[2]) for c in _named(shard.calls, "subtract")] == [
        ((5, {7: "acme"}, full), {"run": 42, "step": "ended", "batch": 0}),
        ((5, {7: "acme"}, last), {"run": 42, "step": "ended", "batch": 1}),
    ]
    [retired] = _named(shard.calls, "retire")
    assert retired[1] == (5, [TEAM, OPS])
    [summed] = _named(shard.calls, "sum_relisted")
    assert summed[1] == (5, {7: "acme"})
    assert (result.subtracted, result.retired, result.summed) == (3, 1, 4)


async def test_a_failed_delete_drops_nothing_and_advances_no_watermark(shard: _Shard) -> None:
    shard.fail_on = "mask"
    with pytest.raises(RuntimeError):
        await cm.mask_shard(5, cm.Result())
    names = [c[0] for c in shard.calls]
    assert "drop_run" not in names and "write_marks" not in names
    assert "placement" not in names and "forget_cell_rows" not in names
    # Nor does it hand its keys over: the daily step never reads a run still deleting.
    assert "hand_over" not in names


@pytest.mark.parametrize(
    "kinds",
    [
        {"superseded": 2},
        {"deleted": 1, "head": 1},
        {"erased": 1, "head": 2},
        {"withdrawn": 3},
        {"superseded": 1, "deleted": 1, "erased": 1, "withdrawn": 1, "head": 1},
    ],
)
async def test_a_run_hands_the_postings_of_its_ended_versions_to_the_daily_step(
    shard: _Shard, kinds: dict[str, int]
) -> None:
    """Fails when an hourly run sends a posting table a delete for an ended version, drops
    the partition the daily step reads its keys from, or hands its keys over before one of
    its deletes returned."""
    shard.placed = shard.placed[:2]
    shard.kinds = kinds
    await cm.mask_shard(5, cm.Result())
    names = [c[0] for c in shard.calls]
    assert not {c[1][0] for c in _named(shard.calls, "mask")} & set(POSTING_TABLES)
    assert "drop_run" not in names
    assert _named(shard.calls, "hand_over") == [("hand_over", (42,), {})]
    last_mask = max(i for i, n in enumerate(names) if n == "mask")
    assert last_mask < names.index("hand_over") < names.index("write_marks")


@pytest.mark.parametrize("kinds", [{"head": 2}, {"dropping": 1}, {"head": 1, "dropping": 1}])
async def test_a_run_that_staged_no_ended_version_drops_its_partition(
    shard: _Shard, kinds: dict[str, int]
) -> None:
    shard.kinds = kinds
    await cm.mask_shard(5, cm.Result())
    names = [c[0] for c in shard.calls]
    assert "hand_over" not in names
    assert names.index("drop_run") < names.index("write_marks")


async def test_a_run_with_no_ended_version_sends_no_delete(shard: _Shard) -> None:
    shard.placed = shard.placed[:2]
    shard.kinds = {}
    await cm.mask_shard(5, cm.Result())
    names = [c[0] for c in shard.calls]
    assert names == ["stage", "staged", "drop_run", "write_marks", "originals"]


async def test_a_run_ends_with_the_originals_of_its_namespaces_past_the_sweep_grace(
    shard: _Shard,
) -> None:
    # Once the marks are written, on every namespace the run masked, with main's sweep's
    # grace by the shard's clock; the dropped namespace's originals go with its drop.
    shard.originals = 3
    result = cm.Result()
    await cm.mask_shard(5, result)
    assert [c[0] for c in shard.calls][-2:] == ["write_marks", "originals"]
    [(_, (entries, before), _)] = _named(shard.calls, "originals")
    assert [e.ns_id for e in entries] == [11, 12]
    assert before == NOW - timedelta(seconds=settings.document_blob_min_age_seconds)
    assert result.originals == 3


async def test_a_live_training_holds_the_watermark_and_the_run_after_starts_where_it_began(
    shard: _Shard,
) -> None:
    shard.placed = shard.placed[:1]
    own = NOW - timedelta(minutes=10)
    began = NOW - timedelta(hours=3)
    shard.marks[(7, 11, store.MASKING)] = mark(TEAM, store.MASKING, own)
    shard.marks[(7, 11, store.TRAINING)] = mark(TEAM, store.TRAINING, began, nonce=NONCE)
    shard.live = {11}
    result = cm.Result()
    await cm.mask_shard(5, result)
    [stage] = _named(shard.calls, "stage")
    assert [w.since for w in stage[1][1]] == [own] and result.training == 1
    assert _named(shard.calls, "write_marks")[0][1][0] == []

    # The mark cleared: the window starts where the training began, and the run keeps its
    # nonce, so the run after it starts from its own watermark.
    shard.calls.clear()
    shard.live = set()
    await cm.mask_shard(5, cm.Result())
    [stage] = _named(shard.calls, "stage")
    assert [w.since for w in stage[1][1]] == [began]
    [row] = _named(shard.calls, "write_marks")[0][1][0]
    assert row["nonce"] == NONCE
    shard.marks[(7, 11, store.MASKING)] = mark(TEAM, store.MASKING, own, nonce=NONCE)
    shard.calls.clear()
    await cm.mask_shard(5, cm.Result())
    assert [w.since for w in _named(shard.calls, "stage")[0][1][1]] == [own]


async def test_a_run_reads_no_holds_and_masks_every_active_namespace(shard: _Shard) -> None:
    """A hold never keeps an erased or withdrawn version, and of a superseded or deleted
    one a run deletes only its index rows: a held namespace, or one whose holds cannot be
    read, is staged as the rest (the fixture fails a hold read through `content_holds`)."""
    result = cm.Result()
    await cm.mask_shard(5, result)
    [stage] = _named(shard.calls, "stage")
    assert [w.ns_id for w in stage[1][1]] == [11, 12] and "held" not in stage[2]
    assert result.namespaces == 2


async def test_a_dropping_id_a_directory_row_still_names_is_not_dropped(
    shard: _Shard,
) -> None:
    shard.placed = [*shard.placed[:2], Placed(7, 11, 2, "dropping", 0, "acme", "team")]
    await cm.mask_shard(5, cm.Result())
    [stage] = _named(shard.calls, "stage")
    assert stage[2]["dropping"] == []


@pytest.mark.parametrize("kind", ["pooled", "dedicated"])
async def test_a_pooled_shard_drops_the_dropping_namespaces_of_an_org_being_deleted(
    shard: _Shard, kind: str
) -> None:
    """Fails when a deleting org's `dropping` namespace stays on a pooled shard while its
    directory row still names it, or when a dedicated shard, whose database the deletion
    drops whole, drops it namespace by namespace."""
    shard.kind = kind
    shard.retiring = ["acme"]
    shard.placed = [shard.placed[1], Placed(7, 11, 2, "dropping", 0, "acme", "team")]
    await cm.mask_shard(5, cm.Result())
    [stage] = _named(shard.calls, "stage")
    assert stage[2]["dropping"] == ([(7, 11)] if kind == "pooled" else [])


async def test_rows_a_cut_run_left_below_a_dropped_row_go_first(shard: _Shard) -> None:
    shard.below = [(7, 9), (8, 3)]
    shard.placed = []
    await cm.mask_shard(5, cm.Result())
    assert shard.calls == [
        ("forget_placements", (7, [9]), {}),
        ("forget_placements", (8, [3]), {}),
    ]


async def test_one_shard_that_fails_leaves_the_others_masked(
    shard: _Shard, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[int] = []

    async def mask_shard(shard_id: int, result: cm.Result) -> None:
        seen.append(shard_id)
        if shard_id == 5:
            raise RuntimeError("unreachable")
        result.staged += 1

    monkeypatch.setattr(cm, "mask_shard", mask_shard)
    result = await cm.run([5, 6])
    assert seen == [5, 6] and result.shards == 1 and result.staged == 1


def test_the_orphan_lag_covers_a_lease_past_its_renewal_and_the_send_bound() -> None:
    assert cm.orphan_lag_s() >= 2 * settings.content_writer_lease_ttl_seconds


# -- the daily step ------------------------------------------------------------------------


async def test_the_daily_step_deletes_the_handed_runs_keys_then_drops_their_partitions(
    shard: _Shard,
) -> None:
    """Fails when the step sends more than one delete a posting table for runs whose keys
    fit a page, counts the restore markers from another cutoff than a run's, or drops a
    partition or writes its mark before both deletes returned."""
    shard.handed = [17, 42]
    assert await cm.mask_postings("shard-5", 5, NOW) == 2
    names = [c[0] for c in shard.calls]
    assert names == [
        "handed_runs",
        *["mask_handed"] * len(POSTING_TABLES),
        "drop_run",
        "drop_run",
        "write_marks",
    ]
    deletes = _named(shard.calls, "mask_handed")
    assert [c[1] for c in deletes] == [(t, store.HandedPage((17, 42))) for t in POSTING_TABLES]
    upto = NOW - timedelta(seconds=settings.knowledge_content_recount_settle_s)
    cutoff = upto - timedelta(seconds=cm.orphan_lag_s())
    assert {c[2]["cutoff"] for c in deletes} == {cutoff}
    assert [c[1] for c in _named(shard.calls, "drop_run")] == [(17,), (42,)]
    [written] = _named(shard.calls, "write_marks")
    assert [(r["org_id"], r["ns_id"], r["pass"], r["watermark"]) for r in written[1][0]] == [
        (0, 0, store.POSTINGS, NOW)
    ]


def _key(n: int) -> store.Key:
    """The `n`th staged key of a run, in key order."""
    return (7, 11, n.to_bytes(16, "big"), n)


def _paging(
    shard: _Shard, monkeypatch: pytest.MonkeyPatch, keys: dict[int, list[store.Key]]
) -> None:
    """Each handed run of `keys` holds those keys, which its pages end on, and a run a step
    drops leaves the handed runs."""

    async def handed_runs(_c: Any) -> dict[int, int]:
        shard.calls.append(("handed_runs", (), {}))
        return {r: len(keys[r]) for r in shard.handed}

    async def page_end(_c: Any, run: int, after: store.Key) -> store.Key | None:
        past = [k for k in sorted(keys[run]) if k > after]
        page = store.HANDED_PAGE_ROWS
        return past[page - 1] if len(past) > page else None

    async def paged_to(_c: Any, run: int) -> store.Key:
        marked = [c[1][1] for c in shard.calls if c[0] == "mark_paged" and c[1][0] == run]
        return max(marked, default=store.FIRST_KEY)

    async def drop_run(_c: Any, run: int) -> None:
        shard.calls.append(("drop_run", (run,), {}))
        if run in shard.handed:
            shard.handed.remove(run)

    monkeypatch.setattr(store, "handed_runs", handed_runs)
    monkeypatch.setattr(store, "page_end", page_end)
    monkeypatch.setattr(store, "paged_to", paged_to)
    monkeypatch.setattr(store, "mark_paged", _recorded(shard, "mark_paged"))
    monkeypatch.setattr(store, "drop_run", drop_run)


def _page_keys(keys: dict[int, list[store.Key]], page: store.HandedPage) -> int:
    """The keys a page's delete names."""
    return sum(page.after < k <= page.upto for r in page.runs for k in keys[r])


async def test_the_daily_step_deletes_a_page_of_keys_a_statement(
    shard: _Shard, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a delete names more keys than a page's set holds, as one over every handed
    run did however many keys the runs held; when a page's runs are dropped before both its
    deletes returned; when a run of more keys than a page goes whole, or its pages leave a
    key out or record no progress; or when the step writes its mark before every page went
    through."""
    monkeypatch.setattr(store, "HANDED_PAGE_ROWS", 3)
    keys = {17: [_key(1), _key(2)], 42: [_key(5)], 43: [_key(n) for n in range(1, 8)]}
    keys[44] = keys[43][:3]
    _paging(shard, monkeypatch, keys)
    shard.handed = [17, 42, 43, 44]
    assert await cm.mask_postings("shard-5", 5, NOW) == 4
    pages = [
        store.HandedPage((17, 42)),
        store.HandedPage((43,), store.FIRST_KEY, _key(3)),
        store.HandedPage((43,), _key(3), _key(6)),
        store.HandedPage((43,), _key(6), store.LAST_KEY),
        store.HandedPage((44,)),
    ]
    sent = [c[1] for c in _named(shard.calls, "mask_handed")]
    assert sent == [(t, p) for p in pages for t in POSTING_TABLES]
    assert [_page_keys(keys, p) for p in pages] == [3, 3, 3, 1, 3]
    names = [c[0] for c in shard.calls if c[0] != "mask_handed"]
    assert names == [
        "handed_runs",
        *["drop_run"] * 2,
        *["mark_paged"] * 2,
        "drop_run",
        "drop_run",
        "write_marks",
    ]
    assert [c[1] for c in _named(shard.calls, "mark_paged")] == [(43, _key(3)), (43, _key(6))]
    assert shard.handed == []


@pytest.mark.parametrize("whole", [True, False], ids=["whole-runs", "one-run"])
async def test_a_daily_step_that_fails_on_a_page_goes_on_from_that_page(
    shard: _Shard, monkeypatch: pytest.MonkeyPatch, whole: bool
) -> None:
    """Fails when a step whose second page fails sends the first page again at the next
    step, drops the failed page's run or records it deleted, skips it at the next step, or
    writes its mark; for pages of whole runs and the key ranges of one run alike."""
    monkeypatch.setattr(store, "HANDED_PAGE_ROWS", 3)
    if whole:
        keys = {17: [_key(1)] * 3, 42: [_key(2)] * 3, 43: [_key(3)] * 3}
        pages = [store.HandedPage((r,)) for r in keys]
    else:
        keys = {43: [_key(n) for n in range(1, 8)]}
        ends = [store.FIRST_KEY, _key(3), _key(6), store.LAST_KEY]
        pages = [store.HandedPage((43,), a, b) for a, b in itertools.pairwise(ends)]
    _paging(shard, monkeypatch, keys)
    shard.handed = list(keys)
    sent: list[tuple[str, store.HandedPage]] = []
    fails = True

    async def mask_handed(_c: Any, table: str, page: store.HandedPage, **_kw: Any) -> None:
        # The second page's delete on the second table.
        if fails and len(sent) == 3:
            raise RuntimeError("memory limit exceeded")
        sent.append((table, page))

    monkeypatch.setattr(store, "mask_handed", mask_handed)
    with pytest.raises(RuntimeError, match="memory limit exceeded"):
        await cm.mask_postings("shard-5", 5, NOW)
    assert [p for _, p in sent] == [pages[0]] * 2 + [pages[1]]
    assert not _named(shard.calls, "write_marks")
    assert shard.handed == (list(keys)[1:] if whole else [43])
    fails = False
    sent.clear()
    left = len(shard.handed)
    assert await cm.mask_postings("shard-5", 5, NOW) == left
    assert [p for _, p in sent] == [p for p in pages[1:] for _ in POSTING_TABLES]
    assert shard.handed == []


async def test_a_daily_step_with_no_handed_run_sends_no_delete(shard: _Shard) -> None:
    assert await cm.mask_postings("shard-5", 5, NOW) == 0
    assert [c[0] for c in shard.calls] == ["handed_runs", "write_marks"]


def test_a_missed_daily_step_leaves_the_next_two_days_before_the_keys_ttl() -> None:
    """Fails when two of the longest `content_compaction_interval_hours` may come within two
    days of the TTL of `pass_sets`: on a shard whose step one pass missed, such as one the
    compaction worker's cursor had no room to retry, the runs handed just after its last
    step would lose their keys before the next pass's step reads them."""
    text = (ROOT / "schemas" / "content_schema.sql").read_text()
    table = text[text.index("CREATE TABLE pass_sets") :]
    ttl = re.search(r"TTL toDateTime\(ins_time\) \+ toIntervalDay\((\d+)\)", table)
    assert ttl is not None and store.SETS_KEPT == timedelta(days=int(ttl[1]))
    field = KnowledgeSettings.model_fields["content_compaction_interval_hours"]
    longest = next(m.le for m in field.metadata if isinstance(m, Le))
    assert 2 * longest + 48 <= int(ttl[1]) * 24


@pytest.mark.parametrize("reclaim", [False, True])
async def test_with_reclaim_off_the_masking_pass_runs_the_daily_step_once_an_interval(
    shard: _Shard, monkeypatch: pytest.MonkeyPatch, reclaim: bool
) -> None:
    """Fails when the masking pass leaves the handed keys for good while no compaction pass
    runs, runs the step more often than the compaction pass would, or runs it at all beside
    the compaction pass."""
    monkeypatch.setattr(settings, "erasure_reclaim_enabled", reclaim)
    shard.placed = shard.placed[:2]
    shard.kinds = {"deleted": 1}
    shard.handed = [42]
    result = await cm.run([5])
    daily = _named(shard.calls, "handed_runs")
    assert (len(daily), result.daily_runs) == ((0, 0) if reclaim else (1, 1))
    if not reclaim:
        # After the shard's own run, whose keys it takes.
        names = [c[0] for c in shard.calls]
        assert names.index("hand_over") < names.index("handed_runs")
    interval = settings.content_compaction_interval_hours
    for since, due in ((timedelta(hours=1), False), (timedelta(hours=interval), True)):
        _shard_marks(shard, postings=NOW - since)
        shard.calls.clear()
        result = await cm.run([5])
        ran = bool(_named(shard.calls, "handed_runs"))
        assert ran == (due and not reclaim) and result.daily_runs == int(ran)


async def test_a_shard_run_and_its_daily_step_fail_apart(
    shard: _Shard, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a shard's failed run skips its daily step, or a failed daily step fails
    the shard's run."""
    monkeypatch.setattr(settings, "erasure_reclaim_enabled", False)
    shard.placed = shard.placed[:2]
    shard.kinds = {"deleted": 1}
    shard.handed = [17]
    shard.fail_on = "mask"
    result = await cm.run([5])
    assert result.shards == 0 and result.daily_runs == 1
    shard.fail_on = "mask_handed"
    shard.calls.clear()
    result = await cm.run([5])
    assert result.shards == 1 and result.daily_runs == 0
    # Its runs wait for the next step: no partition dropped, no `postings` mark.
    written = [r["pass"] for c in _named(shard.calls, "write_marks") for r in c[1][0]]
    assert "drop_run" not in [c[0] for c in shard.calls] and store.POSTINGS not in written


@pytest.mark.parametrize("reclaim", [False, True])
async def test_with_reclaim_off_the_masking_pass_forgets_finished_hold_waits_with_its_daily_step(
    shard: _Shard, monkeypatch: pytest.MonkeyPatch, reclaim: bool
) -> None:
    """Fails when, with reclaim off, a shard's hold wait finished more than `DONE_KEPT_DAYS`
    ago by its clock stays, a younger or an unfinished one goes, or one goes at a run that
    runs no daily step; or when, with reclaim on, the masking pass deletes any beside the
    compaction pass, which deletes them then
    (`test_finished_hold_waits_leave_past_the_cells_window_before_the_rewrite`)."""
    monkeypatch.setattr(settings, "erasure_reclaim_enabled", reclaim)
    shard.placed = shard.placed[:2]
    shard.kinds = {"deleted": 1}
    kept = timedelta(days=hold_waits.DONE_KEPT_DAYS)
    shard.waits = {
        "old": NOW - kept - timedelta(seconds=1),
        "young": NOW - kept + timedelta(seconds=1),
        "open": None,
    }
    result = await cm.run([5])
    assert sorted(shard.waits) == (["old", "open", "young"] if reclaim else ["open", "young"])
    assert result.waits == int(not reclaim)
    # An hour after the last daily step no run deletes one.
    shard.waits["old"] = NOW - kept - timedelta(seconds=1)
    _shard_marks(shard, postings=NOW - timedelta(hours=1))
    assert (await cm.run([5])).waits == 0 and "old" in shard.waits


async def test_a_forget_of_finished_hold_waits_and_the_daily_step_fail_apart(
    shard: _Shard, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when, with reclaim off, a failed delete of a shard's finished hold waits skips
    its daily step or goes unnoted on the pass's status, or a failed daily step skips the
    delete."""
    monkeypatch.setattr(settings, "erasure_reclaim_enabled", False)
    shard.placed = shard.placed[:2]
    shard.kinds = {"deleted": 1}
    shard.handed = [17]
    shard.waits = {"old": NOW - timedelta(days=hold_waits.DONE_KEPT_DAYS + 1)}
    shard.fail_on = "forget_done"
    notes: list[tuple[str, str]] = []
    monkeypatch.setattr(
        pass_context, "note_failure", lambda e, what="": notes.append((what, str(e)))
    )
    result = await cm.run([5])
    assert (result.shards, result.daily_runs, result.waits) == (1, 1, 0)
    assert notes == [("content shard 5 hold waits", "forget_done failed")]
    shard.fail_on = "mask_handed"
    notes.clear()
    result = await cm.run([5])
    assert (result.shards, result.daily_runs, result.waits) == (1, 0, 1)
    assert shard.waits == {}
    assert notes == [("content shard 5 daily step", "mask_handed failed")]


def _restage_due() -> timedelta:
    """How long handed keys wait before a step stages every ended version again, at the
    default interval: the 30-day TTL less the interval and two days."""
    return timedelta(days=30 - 2) - timedelta(hours=settings.content_compaction_interval_hours)


def _handing_over(shard: _Shard, monkeypatch: pytest.MonkeyPatch) -> None:
    """A run handed over joins the handed runs the step reads, and a restage's rows stay in
    its run (`shard.restages`), with when it began."""

    async def hand_over(_c: Any, run: int) -> None:
        shard.calls.append(("hand_over", (run,), {}))
        shard.handed.append(run)

    async def restaging(_c: Any) -> tuple[int, datetime] | None:
        begun = [(b, r) for r, (b, _) in shard.restages.items() if r not in shard.handed]
        return None if not begun else (max(begun)[1], max(begun)[0])

    async def restaged_in(_c: Any, run: int) -> set[tuple[int, int]]:
        return set(shard.restages[run][1])

    async def begin_restage(_c: Any, run: int, *, at: datetime) -> None:
        shard.calls.append(("begin_restage", (run,), {"at": at}))
        shard.restages[run] = (at, set())

    async def mark_restaged(_c: Any, run: int, org_id: int, ns_id: int) -> None:
        shard.calls.append(("mark_restaged", (run, org_id, ns_id), {}))
        shard.restages[run][1].add((org_id, ns_id))

    monkeypatch.setattr(store, "hand_over", hand_over)
    monkeypatch.setattr(store, "restaging", restaging)
    monkeypatch.setattr(store, "restaged_in", restaged_in)
    monkeypatch.setattr(store, "begin_restage", begin_restage)
    monkeypatch.setattr(store, "mark_restaged", mark_restaged)
    monkeypatch.setattr(store, "restage", _recorded(shard, "restage"))


def _recorded(shard: _Shard, name: str) -> Any:
    """A store call recorded on `shard`, which fails when `shard.fail_on` names it."""

    async def call(_c: Any, *args: Any, **kw: Any) -> None:
        if shard.fail_on == name:
            raise RuntimeError(f"{name} failed")
        shard.calls.append((name, args, kw))

    return call


@pytest.mark.parametrize("draining", [False, True])
async def test_a_step_whose_keys_waited_past_the_restage_margin_stages_them_again(
    shard: _Shard, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, draining: bool
) -> None:
    """Fails when a step whose keys the TTL of `pass_sets` could take before the next try an
    interval away stages no ended version again, leaves out an active or a move's draining
    namespace, stages a dropping one, stages the namespaces in one statement rather than one
    each, records a namespace before it is staged, or deletes before the run it staged is
    handed over, so the step does not take it; or when its warning does not name the
    shard."""
    _handing_over(shard, monkeypatch)
    if draining:
        shard.placed = [*shard.placed, Placed(7, 13, 1, "draining", 0, "acme", "moved")]
    shard.handed = [17]
    waited = _restage_due() + timedelta(seconds=1)
    _shard_marks(shard, postings=NOW - waited)
    with caplog.at_level("WARNING", logger=cm.log.name):
        assert await cm.mask_postings("shard-5", 5, NOW) == 2
    assert [r.getMessage() for r in caplog.records] == [
        f"content masking: shard 5's handed keys have waited {waited} for the daily step: "
        "every ended version on it is staged again"
    ]
    names = [c[0] for c in shard.calls]
    staged = [c[1] for c in _named(shard.calls, "restage")]
    assert staged == [(42, 7, n) for n in ((11, 12, 13) if draining else (11, 12))]
    assert _named(shard.calls, "begin_restage") == [("begin_restage", (42,), {"at": NOW})]
    assert [c[1] for c in _named(shard.calls, "mark_restaged")] == staged
    begun = 1 + 2 * len(staged)
    assert names[:begun] == ["begin_restage", *["restage", "mark_restaged"] * len(staged)]
    assert names[begun:][:3] == ["hand_over", "write_marks", "handed_runs"]
    assert [c[1] for c in _named(shard.calls, "mask_handed")] == [
        (t, store.HandedPage((17, 42))) for t in POSTING_TABLES
    ]
    restaged, done = (c[1][0] for c in _named(shard.calls, "write_marks"))
    assert [(r["pass"], r["watermark"]) for r in restaged] == [(store.RESTAGED, NOW)]
    assert [(r["pass"], r["watermark"]) for r in done] == [(store.POSTINGS, NOW)]


async def test_a_restage_cut_short_goes_on_from_the_namespaces_it_has_not_staged(
    shard: _Shard, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a restage cut short after two of five namespaces stages the first two again
    at the next step, or drops what it staged so every try starts from scratch; hands its
    run over or writes its mark before every namespace is staged; dates its mark from the
    step that finished it rather than the one that began it, so the TTL could take its
    first keys before the next restage; or when a delete after it names more than a page of
    the keys it staged."""
    _handing_over(shard, monkeypatch)
    monkeypatch.setattr(store, "HANDED_PAGE_ROWS", 3)
    shard.placed = [Placed(7, n, 1, "active", 0, "acme", f"ns{n}") for n in range(11, 16)]
    keys = {17: [_key(9)], 42: [_key(n) for n in range(1, 8)]}
    _paging(shard, monkeypatch, keys)
    shard.handed = [17]
    _shard_marks(shard, postings=NOW - _restage_due() - timedelta(seconds=1))
    cut = True

    async def restage(_c: Any, run: int, org_id: int, ns_id: int) -> None:
        if cut and len(_named(shard.calls, "restage")) == 2:
            raise pass_context.PassStopped
        shard.calls.append(("restage", (run, org_id, ns_id), {}))

    monkeypatch.setattr(store, "restage", restage)
    with pytest.raises(pass_context.PassStopped):
        await cm.mask_postings("shard-5", 5, NOW)
    assert [c[1] for c in _named(shard.calls, "begin_restage")] == [(42,)]
    assert [c[1] for c in _named(shard.calls, "mark_restaged")] == [(42, 7, 11), (42, 7, 12)]
    assert not _named(shard.calls, "hand_over") and not _named(shard.calls, "write_marks")
    cut = False
    shard.calls.clear()
    later = NOW + timedelta(minutes=10)
    assert await cm.mask_postings("shard-5", 5, later) == 2
    assert [c[1] for c in _named(shard.calls, "restage")] == [(42, 7, n) for n in (13, 14, 15)]
    assert not _named(shard.calls, "begin_restage")
    restaged, done = (c[1][0] for c in _named(shard.calls, "write_marks"))
    assert [(r["pass"], r["watermark"]) for r in restaged] == [(store.RESTAGED, NOW)]
    assert [(r["pass"], r["watermark"]) for r in done] == [(store.POSTINGS, later)]
    pages = [p for _, p in (c[1] for c in _named(shard.calls, "mask_handed"))]
    assert {p.runs for p in pages} == {(17,), (42,)} and len(pages) == 4 * len(POSTING_TABLES)
    assert all(_page_keys(keys, p) <= 3 for p in pages)


@pytest.mark.parametrize("past", [False, True], ids=["within", "past"])
async def test_a_restage_begun_past_the_restage_margin_begins_again(
    shard: _Shard, monkeypatch: pytest.MonkeyPatch, past: bool
) -> None:
    """Fails when a step goes on with a restage begun longer ago than the restage margin,
    whose first keys the TTL could take before the next restage, or leaves that restage's
    run, which no step reads, for the TTL; or when it begins again one begun within it."""
    _handing_over(shard, monkeypatch)
    began = NOW - cm.restage_after() - timedelta(seconds=int(past))
    shard.restages[41] = (began, {(7, 11)})
    shard.handed = [17]
    _shard_marks(shard, postings=NOW - _restage_due() - timedelta(seconds=1))
    await cm.mask_postings("shard-5", 5, NOW)
    staged = [c[1] for c in _named(shard.calls, "restage")]
    assert staged == ([(42, 7, 11), (42, 7, 12)] if past else [(41, 7, 12)])
    assert [c[1] for c in _named(shard.calls, "hand_over")] == [(42,) if past else (41,)]
    # The old run goes before the new one begins; the handed runs once deleted.
    dropped = [c[1][0] for c in _named(shard.calls, "drop_run")]
    assert dropped == ([41, 17, 42] if past else [17, 41])
    if past:
        names = [c[0] for c in shard.calls]
        assert names.index("drop_run") < names.index("begin_restage")
    [restaged, _] = (c[1][0] for c in _named(shard.calls, "write_marks"))
    assert [r["watermark"] for r in restaged] == [NOW if past else began]


@pytest.mark.parametrize(
    ("postings", "oldest", "restaged", "stages"),
    [
        # Within the margin of the last step.
        (timedelta(0), None, None, False),
        # Past it, and of the last restage too.
        (timedelta(seconds=1), None, None, True),
        (timedelta(seconds=1), None, timedelta(seconds=1), True),
        # Past it, but a restage within it: its run keeps the keys.
        (timedelta(seconds=1), None, -timedelta(hours=1), False),
        # No step yet: the oldest handed run counts from when it was handed.
        (None, timedelta(seconds=1), None, True),
        (None, timedelta(0), None, False),
        # No step and no handed run: no key waits.
        (None, None, None, False),
    ],
    ids=["within", "past", "past-restage", "restaged", "first-step", "first-within", "none"],
)
async def test_a_step_stages_again_once_that_long_since_the_last_step_or_restage(
    shard: _Shard,
    monkeypatch: pytest.MonkeyPatch,
    postings: timedelta | None,
    oldest: timedelta | None,
    restaged: timedelta | None,
    stages: bool,
) -> None:
    """Fails when a step that keeps failing stages every ended version again before its keys
    have waited the margin, or at each try rather than once that long since the last
    restage, whose run's keys the TTL has not taken; or when a shard before its first step
    is judged by anything but its oldest handed run. Each offset is past the margin before
    `NOW`."""
    _handing_over(shard, monkeypatch)
    due = NOW - _restage_due()
    if postings is not None:
        _shard_marks(shard, postings=due - postings)
    if restaged is not None:
        _shard_marks(shard, restaged=due - restaged)
    shard.oldest = None if oldest is None else due - oldest
    await cm.mask_postings("shard-5", 5, NOW)
    assert bool(_named(shard.calls, "restage")) == stages


@pytest.mark.parametrize(
    ("hours", "waited", "stages"),
    [
        # A day past the late margin: the TTL takes no key for weeks yet.
        (24, timedelta(days=3, seconds=1), False),
        (24, timedelta(days=27), False),
        (24, timedelta(days=27, seconds=1), True),
        # The longest interval: a step minutes past an interval does not restage, nor does
        # one exactly a day late, and one more than a day late does. A step that does not
        # restage waited at most 15 days, so its next try, an interval away, still comes
        # before the TTL.
        (336, timedelta(days=14, minutes=10), False),
        (336, timedelta(days=15), False),
        (336, timedelta(days=15, seconds=1), True),
    ],
)
async def test_a_late_step_restages_once_its_next_try_could_come_within_two_days_of_the_ttl(
    shard: _Shard, monkeypatch: pytest.MonkeyPatch, hours: int, waited: timedelta, stages: bool
) -> None:
    """Fails when a step restages while its next try, an interval away, would still come at
    least two days before the TTL of `pass_sets` takes a key, as a lowered interval or a
    worker down a few days would otherwise make every shard do; when a step more than a day
    late does not restage once its next try could come within two days of the TTL; or when a
    step at most a day late restages, as every step an interval apart would at the longest
    interval."""
    monkeypatch.setattr(settings, "content_compaction_interval_hours", hours)
    _handing_over(shard, monkeypatch)
    shard.handed = [17]
    _shard_marks(shard, postings=NOW - waited)
    await cm.mask_postings("shard-5", 5, NOW)
    assert bool(_named(shard.calls, "restage")) == stages


@pytest.mark.parametrize(
    ("waited", "fails", "late"),
    [
        (timedelta(hours=1), True, False),
        (timedelta(days=1, seconds=1), True, True),
        (timedelta(days=1, seconds=1), False, False),
    ],
    ids=["within", "late", "went-through"],
)
async def test_a_step_that_fails_once_its_keys_waited_a_day_past_the_interval_names_the_shard(
    shard: _Shard, monkeypatch: pytest.MonkeyPatch, waited: timedelta, fails: bool, late: bool
) -> None:
    """Fails when the masking pass's status leaves out a shard whose daily step failed once
    its keys had waited for it a day past the compaction interval, when its bound no longer
    holds, or names one within it, or one whose step went through; or when the late step's
    failure loses the error's text. Each wait is past the interval."""
    monkeypatch.setattr(settings, "erasure_reclaim_enabled", False)
    shard.placed = shard.placed[:2]
    shard.kinds = {"deleted": 1}
    interval = timedelta(hours=settings.content_compaction_interval_hours)
    _shard_marks(shard, postings=NOW - interval - waited)
    shard.handed = [17]
    shard.fail_on = "mask_handed" if fails else None
    notes: list[tuple[str, BaseException]] = []
    monkeypatch.setattr(pass_context, "note_failure", lambda e, what="": notes.append((what, e)))
    result = await cm.run([5])
    assert result.late == ([5] if late else []) and result.as_dict()["late"] == result.late
    if fails:
        [(what, e)] = notes
        assert what == "content shard 5 daily step" and str(e) == "mask_handed failed"
        assert isinstance(e, cm.LateStep) == late


def test_the_doctor_fails_each_shard_whose_keys_waited_a_day_past_the_interval(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a shard whose handed keys have waited for the daily step a day past the
    compaction interval passes, one whose step went through an interval ago fails, one
    before its first step is judged by anything but its oldest handed run, a shard that does
    not answer stops the line or goes unnamed, or the line shows under ClickHouse-only."""
    from server.cli import doctor

    interval = timedelta(hours=settings.content_compaction_interval_hours)
    late = NOW - interval - timedelta(days=1, minutes=6)
    # Shard 5's step went through an interval ago and 6's a day and 6 minutes before that; 7
    # has had no step and its oldest handed run is as old; 8 has neither, and 9 does not
    # answer.
    postings = {5: NOW - interval, 6: late}
    oldest = {7: late}
    serving = [5, 6, 7, 8, 9]

    async def serving_shards() -> list[int]:
        return serving

    async def writer_client(shard_id: int) -> int:
        if shard_id == 9:
            raise ConnectionError("shard 9 does not answer")
        return shard_id

    async def marks(c: int, passes: Any) -> dict[tuple[int, int, str], store.Mark]:
        if c not in postings or store.POSTINGS not in passes:
            return {}
        shard_key = replace(TEAM, org_id=0, ns_id=0)
        return {(0, 0, store.POSTINGS): mark(shard_key, store.POSTINGS, postings[c])}

    async def oldest_handed(c: int) -> datetime | None:
        return oldest.get(c)

    async def now(_c: int) -> datetime:
        return NOW

    monkeypatch.setattr(content_directory, "serving_shards", serving_shards)
    monkeypatch.setattr(content_directory, "writer_client", writer_client)
    monkeypatch.setattr(store, "marks", marks)
    monkeypatch.setattr(store, "oldest_handed", oldest_handed)
    monkeypatch.setattr(store, "now", now)
    assert doctor._content_daily_step_checks() == []
    monkeypatch.setattr(settings, "storage_authority", "postgres")
    found = doctor._content_daily_step_checks()
    assert [(n, g) for n, g, _ in found] == [("content_daily_step", "FAIL")] * 2 + [
        ("content_daily_step", "WARN")
    ]
    six, seven, unread = (d for _, _, d in found)
    hours = f"{(NOW - late) / timedelta(hours=1):.1f} h"
    assert six.startswith(f"content shard 6's handed keys have waited {hours} for the daily")
    assert seven.startswith(f"content shard 7's handed keys have waited {hours}")
    assert unread == "content shards 9 did not answer: their daily step is unread"
    serving[:] = [5, 8]
    assert doctor._content_daily_step_checks() == [
        (
            "content_daily_step",
            "PASS",
            "no content shard's handed keys have waited for the daily step past the "
            "compaction interval plus a day",
        )
    ]


# -- the compaction pass -------------------------------------------------------------------


class _Compaction:
    def __init__(self) -> None:
        self.calls: list[Any] = []
        self.left: dict[tuple[int, int], datetime] = {}
        self.staged = {"head": 3}
        self.erased: set[tuple[int, int]] = {(7, 11)}
        self.recomputed = True
        self.records: dict[tuple[int, int], int] = {}
        self.unreferenced: list[list[bytes]] = []
        self.tables = [
            store.Masked("heads", masked=False, patched=True),
            store.Masked("segments", masked=True, patched=False),
            store.Masked("postings", masked=True, patched=False),
            store.Masked("placement", masked=True, patched=False),
            # A patch part where the pass rewrites none, and no mask: no statement.
            store.Masked("vector_codes", masked=False, patched=True),
        ]
        self.parts = [f"p{i}" for i in range(5)]
        # `segments` partitions with masked parts, and each org's stored bytes on the shard.
        self.shares: list[store.Share] = []
        self.stored: dict[int, int] = {7: 0}
        # The writer replicas the shard's warehouse records, and those that answer: each
        # read takes the next of `answering`, then `replicas`.
        self.writer_replicas = 1
        self.answering: list[int | Exception] = []
        self.replicas = 2
        # The daily steps the runs sent, which a case that reads their statements sends.
        self.daily = 0


@pytest.fixture
def compaction(shard: _Shard, monkeypatch: pytest.MonkeyPatch) -> _Compaction:
    k = _Compaction()
    calls = k.calls
    shard.placed = shard.placed[:2]

    def recorder(name: str, result: Any = None) -> Any:
        async def call(*args: Any, **kw: Any) -> Any:
            calls.append((name, args[1:], kw))
            return result() if callable(result) else result

        return call

    async def recompute_slice(_c: Any, entry: Entry, _shard: int) -> bool:
        calls.append(("recompute", entry.ns_id))
        return k.recomputed

    async def forced_merge(shard_id: int, entries: Any) -> int:
        calls.append(("forced_merge", shard_id, [e.ns_id for e in entries]))
        return 0

    async def unreferenced(_c: Any, *_key: Any, **_kw: Any) -> list[bytes]:
        return k.unreferenced.pop(0) if k.unreferenced else []

    async def take(
        _org: str, _ns: str, bucket: int, *, entry: object = None, waited: bool = False
    ) -> None:
        calls.append(("take", bucket))

    async def forget_done_waits(_c: Any, before: datetime) -> int:
        calls.append(("forget_done_waits", before))
        return 1

    async def hand_back(_org: str, _ns: str, buckets: Any) -> None:
        calls.extend(("hand_back", b) for b in buckets)

    async def replicas_answering(_c: Any) -> int:
        calls.append(("replicas",))
        found = k.answering.pop(0) if k.answering else k.replicas
        if isinstance(found, Exception):
            raise found
        return found

    monkeypatch.setattr(store, "stage_erased_heads", recorder("stage_erased_heads", lambda: k.left))
    monkeypatch.setattr(store, "staged", recorder("staged", lambda: k.staged))
    monkeypatch.setattr(store, "erased_in", recorder("erased_in", lambda: k.erased))
    monkeypatch.setattr(store, "masked_tables", recorder("masked_tables", lambda: k.tables))
    monkeypatch.setattr(store, "patched_parts", recorder("patched_parts", lambda: k.parts))
    monkeypatch.setattr(store, "space_shares", recorder("space_shares", lambda: k.shares))
    monkeypatch.setattr(store, "org_stored", recorder("org_stored", lambda: k.stored))

    async def get_warehouse(name: str) -> Warehouse:
        return Warehouse(name, "w:9440", "s:9440", writer_replicas=k.writer_replicas)

    monkeypatch.setattr(store, "replicas_answering", replicas_answering)
    monkeypatch.setattr(content_directory, "get_warehouse", get_warehouse)
    monkeypatch.setattr(access_groups, "records", recorder("group_records", lambda: k.records))
    monkeypatch.setattr(access_groups, "indexes_of", recorder("group_indexes", lambda: {4}))
    monkeypatch.setattr(access_groups, "insert_record", recorder("record_groups"))
    monkeypatch.setattr(access_groups, "delete", recorder("delete_groups"))
    for name in (
        "delete_heads",
        "drop_run",
        "write_marks",
        "apply_mask",
        "apply_partition_mask",
        "rewrite_patched",
    ):
        monkeypatch.setattr(store, name, recorder(name))
    monkeypatch.setattr(vector_training, "recompute_slice", recompute_slice)
    monkeypatch.setattr(vector_codes_merge, "forced_merge", forced_merge)
    monkeypatch.setattr(access_groups, "unreferenced", unreferenced)
    monkeypatch.setattr(access_groups, "unreferenced_now", recorder("unreferenced_now", list))
    monkeypatch.setattr(vector_codes, "rebuild_bitmaps", recorder("rebuild_bitmaps", 1))
    monkeypatch.setattr(content_writer, "take_for_operation", take)
    monkeypatch.setattr(content_writer, "hand_back", hand_back)
    monkeypatch.setattr(content_holds, "forget_done_waits", forget_done_waits)
    monkeypatch.setattr(settings, "content_compaction_part_batch", 2)

    async def mask_postings(_c: Any, _shard_id: int, _now: datetime) -> int:
        k.daily += 1
        return 0

    monkeypatch.setattr(cc, "mask_postings", mask_postings)
    return k


def _of(calls: list[Any], name: str) -> list[Any]:
    return [c for c in calls if c[0] == name]


def _marks(shard: _Shard, entry: Entry, **at: datetime) -> None:
    for pass_, when in at.items():
        shard.marks[(entry.org_id, entry.ns_id, pass_)] = mark(entry, pass_, when)


async def test_centres_are_recomputed_then_erased_heads_leave_below_what_both_passes_read(
    shard: _Shard, compaction: _Compaction
) -> None:
    masked = NOW - timedelta(hours=1)
    # `team` had a version erased since its last run; `ops`'s masking runs stopped two days
    # ago, and the compaction caught up with them.
    _marks(shard, TEAM, masking=masked, compaction=NOW - timedelta(hours=30))
    _marks(shard, TEAM, evidence=NOW - timedelta(days=3))
    stalled = NOW - timedelta(days=2)
    _marks(shard, OPS, masking=stalled, compaction=stalled)
    left = NOW - timedelta(days=3)
    compaction.left = {(7, 12): left}
    result = cc.Result()
    await cc.compact_shard(5, result, 24)
    names = [c[0] for c in compaction.calls]
    # The centres first: step 2 deletes erased heads, through which alone step 1 finds them.
    assert names[:8] == [
        "erased_in",
        "recompute",
        "write_marks",
        "stage_erased_heads",
        "staged",
        "delete_heads",
        "drop_run",
        "write_marks",
    ]
    centres, evidence, *_shard_marks = (c[1][0] for c in _of(compaction.calls, "write_marks"))
    assert [(r["ns_id"], r["pass"], r["watermark"]) for r in centres] == [
        (11, store.COMPACTION, masked)
    ]
    # `team`'s span ends at its evidence window; `ops`'s at the watermark its masking runs
    # stopped at, below which they have read every erased head.
    before = NOW - timedelta(hours=settings.pg_erasure_evidence_hours)
    [stage] = _of(compaction.calls, "stage_erased_heads")
    assert [(s.ns_id, s.since, s.upto) for s in stage[1][1]] == [
        (11, NOW - timedelta(days=3), before),
        (12, cm.EPOCH, stalled),
    ]
    assert [(r["ns_id"], r["pass"], r["watermark"]) for r in evidence] == [
        (11, store.EVIDENCE, before),
        (12, store.EVIDENCE, left - timedelta(milliseconds=1)),
    ]
    assert result.heads == 3 and result.centres == 1


async def test_a_training_no_masking_run_used_bounds_the_centres_and_the_erased_heads(
    shard: _Shard, compaction: _Compaction
) -> None:
    masked = NOW - timedelta(hours=1)
    # A masking run read `ops`'s marks before its training wrote one, then advanced past the
    # watermark the training recorded; the training cleared, and no run has started from
    # that watermark, above which its re-list may have written code rows again.
    began = NOW - timedelta(hours=50)
    _marks(shard, OPS, masking=masked, compaction=NOW - timedelta(hours=60))
    shard.marks[(7, 12, store.TRAINING)] = mark(
        OPS, store.TRAINING, began, nonce=NONCE, cleared=True
    )
    compaction.erased = {(7, 12)}
    result = cc.Result()
    await cc.compact_shard(5, result, 24)
    [erased] = _of(compaction.calls, "erased_in")
    assert [(s.ns_id, s.upto) for s in erased[1][0]] == [(12, began)]
    centres = _of(compaction.calls, "write_marks")[0][1][0]
    assert [(r["ns_id"], r["pass"], r["watermark"]) for r in centres] == [
        (12, store.COMPACTION, began)
    ]
    [stage] = _of(compaction.calls, "stage_erased_heads")
    assert [(s.ns_id, s.upto) for s in stage[1][1]] == [(12, began)] and result.centres == 1

    # A live training holds `team`'s slice: its erased heads stay above its watermark.
    held = NOW - timedelta(hours=30)
    shard.marks.clear()
    _marks(shard, TEAM, masking=masked, compaction=held)
    compaction.calls.clear()
    compaction.erased = {(7, 11)}
    compaction.recomputed = False
    result = cc.Result()
    await cc.compact_shard(5, result, 24)
    assert _of(compaction.calls, "write_marks")[0][1][0] == [] and result.training == 1
    [stage] = _of(compaction.calls, "stage_erased_heads")
    assert [(s.ns_id, s.upto) for s in stage[1][1]] == [(11, held)]

    # No masking run has passed either namespace: no erased head leaves.
    shard.marks.clear()
    compaction.calls.clear()
    await cc.compact_shard(5, cc.Result(), 24)
    assert not _of(compaction.calls, "stage_erased_heads")


async def test_erased_heads_leave_only_below_the_masking_marks_a_daily_step_went_through_for(
    shard: _Shard, compaction: _Compaction, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an erased head leaves in a run whose daily step failed or did not run, so
    a late step can no longer find its version, whose postings and pairs no step has
    deleted, or above the masking watermark read as the step began, which a run that handed
    its keys over after the step read them advanced; or when a run whose step fails once the
    shard's keys have waited a day past the interval leaves the shard out of its `late`
    shards."""
    monkeypatch.setattr(settings, "pg_erasure_evidence_hours", 1)
    _marks(shard, TEAM, masking=NOW - timedelta(hours=2), compaction=NOW - timedelta(hours=30))
    _marks(shard, TEAM, evidence=NOW - timedelta(days=3))
    interval = timedelta(hours=settings.content_compaction_interval_hours)
    _shard_marks(shard, postings=NOW - interval - timedelta(days=1, seconds=1))

    # The step fails: every erased head stays, and the evidence watermark with them.
    monkeypatch.setattr(cc, "mask_postings", cm.mask_postings)
    shard.handed = [17]
    shard.fail_on = "mask_handed"
    result = cc.Result()
    with pytest.raises(RuntimeError, match="daily step failed"):
        await cc.compact_shard(5, result, 24)
    assert "erased_in" in [c[0] for c in compaction.calls]
    assert not _of(compaction.calls, "stage_erased_heads") and result.late == [5]
    written = [r["pass"] for c in _of(compaction.calls, "write_marks") for r in c[1][0]]
    assert store.EVIDENCE not in written

    # A masking run hands its keys over while the step runs: its heads wait for the next.
    async def mask_postings(_c: Any, _shard_id: int, _now: datetime) -> int:
        _marks(shard, TEAM, masking=NOW - timedelta(minutes=10))
        return 1

    monkeypatch.setattr(cc, "mask_postings", mask_postings)
    compaction.calls.clear()
    await cc.compact_shard(5, cc.Result(), 24)
    [stage] = _of(compaction.calls, "stage_erased_heads")
    assert [(s.ns_id, s.upto) for s in stage[1][1]] == [(11, NOW - timedelta(hours=2))]

    # A look whose step went through since the pass started runs no step and no step 2.
    _shard_marks(shard, postings=NOW - timedelta(minutes=5))
    compaction.calls.clear()
    await cc.compact_shard(5, cc.Result(), 24, since=NOW - timedelta(minutes=30))
    assert "erased_in" in [c[0] for c in compaction.calls]
    assert not _of(compaction.calls, "stage_erased_heads")


async def test_centres_are_recomputed_for_slices_with_an_erased_version_below_the_masking_mark(
    shard: _Shard, compaction: _Compaction
) -> None:
    masked = NOW - timedelta(hours=1)
    shard.marks[(7, 11, store.MASKING)] = mark(TEAM, store.MASKING, masked)
    shard.marks[(7, 12, store.MASKING)] = mark(OPS, store.MASKING, masked)
    shard.marks[(7, 12, store.COMPACTION)] = mark(OPS, store.COMPACTION, masked)
    result = cc.Result()
    await cc.compact_shard(5, result, 24)
    # Only `team` has a span to read: `ops` compacted up to its masking watermark.
    [erased] = _of(compaction.calls, "erased_in")
    assert [(s.ns_id, s.since, s.upto) for s in erased[1][0]] == [(11, cm.EPOCH, masked)]
    assert _of(compaction.calls, "recompute") == [("recompute", 11)]
    marks = _of(compaction.calls, "write_marks")[0][1][0]
    assert [(r["ns_id"], r["pass"], r["watermark"]) for r in marks] == [
        (11, store.COMPACTION, masked)
    ]
    assert result.centres == 1

    # A live training leaves the slice and its watermark for the run after its mark clears.
    compaction.calls.clear()
    compaction.recomputed = False
    result = cc.Result()
    await cc.compact_shard(5, result, 24)
    assert _of(compaction.calls, "write_marks")[0][1][0] == [] and result.training == 1


async def test_a_group_unreferenced_at_two_runs_goes_under_the_shards_writer_leases(
    shard: _Shard, compaction: _Compaction
) -> None:
    shard.placed = shard.placed[:1]
    compaction.records = {(7, 11): 99}
    group = b"\x01" * 16
    compaction.unreferenced = [[group], [group]]
    result = cc.Result()
    await cc.compact_shard(5, result, 24)
    names = [c[0] for c in compaction.calls]
    start = names.index("take")
    # Buckets 0 and 1 are on shard 5; the rebuild comes before the leases go back.
    assert names[start : start + 6] == [
        "take",
        "take",
        "group_indexes",
        "delete_groups",
        "rebuild_bitmaps",
        "hand_back",
    ]
    assert {c[1] for c in _of(compaction.calls, "take")} == {0, 1}
    assert _of(compaction.calls, "rebuild_bitmaps")[0][1] == (7, 11, {4})
    assert names.index("record_groups") < names.index("masked_tables")
    # The record the run read leaves with its partition, after the new one is in.
    assert names.index("record_groups") < names.index("drop_run")
    assert ("drop_run", (99,), {}) in compaction.calls and result.groups == 1


async def test_a_run_records_at_most_a_page_of_unreferenced_groups_a_namespace(
    shard: _Shard, compaction: _Compaction, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "content_compaction_group_page", 3)
    await cc.compact_shard(5, cc.Result(), 24)
    reads = _of(compaction.calls, "unreferenced_now")
    assert reads and all(kw == {"limit": 3} for _, _, kw in reads)


async def test_a_group_a_batch_referenced_before_the_take_stays(
    shard: _Shard, compaction: _Compaction
) -> None:
    shard.placed = shard.placed[:1]
    compaction.records = {(7, 11): 99}
    compaction.unreferenced = [[b"\x01" * 16], []]
    result = cc.Result()
    await cc.compact_shard(5, result, 24)
    names = [c[0] for c in compaction.calls]
    assert "delete_groups" not in names and names.count("hand_back") == 2
    assert result.groups == 0


async def test_the_rewrite_takes_the_masked_parts_of_pair_postings(
    shard: _Shard, compaction: _Compaction
) -> None:
    compaction.tables = [store.Masked("pair_postings", masked=True, patched=False)]
    result = cc.Result()
    await cc.compact_shard(5, result, 24)
    assert [c[1] for c in _of(compaction.calls, "apply_mask")] == [("pair_postings",)]
    assert (result.tables, result.statements) == (1, 1)


async def test_patch_parts_are_rewritten_a_batch_at_a_time_and_sealed_masks_left(
    shard: _Shard, compaction: _Compaction
) -> None:
    result = cc.Result()
    await cc.compact_shard(5, result, 24)
    rewrites = [c[1] for c in _of(compaction.calls, "rewrite_patched")]
    assert rewrites == [("heads", ("p0", "p1")), ("heads", ("p2", "p3")), ("heads", ("p4",))]
    assert [c[1] for c in _of(compaction.calls, "apply_mask")] == [("postings",)]
    assert result.tables == 2 and result.statements == 4
    assert compaction.calls[-1] == ("forced_merge", 5, [11, 12])


async def test_a_run_sends_the_daily_deletes_first_whatever_the_writer_replicas(
    shard: _Shard, compaction: _Compaction, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the daily step runs after a rewrite statement, so the rewrite leaves its
    masks for the next bound, when it waits for a writer replica, or when a look that
    retries a waiting rewrite runs it."""
    monkeypatch.setattr(cc, "mask_postings", cm.mask_postings)
    calls = compaction.calls

    async def handed_runs(_c: Any) -> dict[int, int]:
        return {17: 1}

    async def mask_handed(_c: Any, table: str, page: Any, **_kw: Any) -> None:
        calls.append(("mask_handed", (table, page), {}))

    monkeypatch.setattr(store, "handed_runs", handed_runs)
    monkeypatch.setattr(store, "mask_handed", mask_handed)
    _shard_marks(shard, rewrite=_DUE, space=NOW)
    result = await _compacted(5, 24)
    names = [c[0] for c in calls]
    assert names[: len(POSTING_TABLES) + 1] == [*["mask_handed"] * len(POSTING_TABLES), "drop_run"]
    assert names.index("drop_run") < names.index("rewrite_patched")
    assert result.daily_runs == 1 and _rewrite_marked(compaction)

    # A writer replica down: the deletes go all the same, and the rewrite waits.
    compaction.writer_replicas, compaction.replicas = 2, 1
    calls.clear()
    result = await _compacted(5, 24)
    assert [c[0] for c in calls][:2] == ["mask_handed", "mask_handed"]
    assert result.daily_runs == 1 and result.deferred == {5: _BOUND_ENDED}
    # The look that retries the rewrite runs no daily step.
    calls.clear()
    compaction.replicas = 2
    await cc.rewrite_shard(5, cc.Result(), datetime.fromtimestamp(_BOUND_ENDED, UTC))
    assert "mask_handed" not in [c[0] for c in calls] and _rewrite_marked(compaction)


async def test_a_daily_step_that_fails_fails_the_shard_once_the_rest_of_its_run_went_on(
    shard: _Shard,
    compaction: _Compaction,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Fails when the daily step's failure skips a later step of the shard's run, whose
    bounds do not wait on posting deletes, or leaves the shard out of the failed ones, so
    no look runs the step again and its runs wait a whole interval more for the next
    pass, by when the TTL can have taken their keys; when the shard's failure does not name
    the step and its error, or the step's cause goes unlogged once a later step fails too;
    or when a look while the step keeps failing rewrites the shard the pass rewrote."""
    started = NOW - timedelta(minutes=30)
    last_step = started - timedelta(hours=24)
    _shard_marks(shard, rewrite=_DUE, space=NOW - timedelta(days=30), postings=last_step)
    fails = True
    notes: list[tuple[str, str]] = []

    async def mask_postings(_c: Any, _shard_id: int, now: datetime) -> int:
        compaction.calls.append(("mask_postings",))
        if fails:
            raise RuntimeError("memory limit exceeded")
        _shard_marks(shard, postings=now)
        return 1

    async def serving_shards() -> list[int]:
        return [5]

    async def bounds(shards: Any) -> dict[int, int]:
        return dict.fromkeys(shards, 24)

    def note_failure(e: BaseException, what: str = "") -> None:
        notes.append((what, str(e)))

    monkeypatch.setattr(cc, "mask_postings", mask_postings)
    monkeypatch.setattr(content_directory, "serving_shards", serving_shards)
    monkeypatch.setattr(cc, "_bounds", bounds)
    monkeypatch.setattr(pass_context, "note_failure", note_failure)
    with caplog.at_level("WARNING", logger=cc.log.name):
        result = await cc.run()
    names = [c[0] for c in compaction.calls]
    for step in ("erased_in", "unreferenced_now", "forget_done_waits", "rewrite_patched"):
        assert step in names, step
    assert names[-1] == "forced_merge" and _rewrite_marked(compaction)
    assert (result.daily_runs, result.shards, result.failed) == (0, 0, {5: 24})
    # The worker's status names the step's error, as the doctor line says it does.
    assert notes == [("content shard 5", "daily step failed: memory limit exceeded")]
    assert [r.getMessage() for r in caplog.records] == [
        "content compaction: shard 5's daily step failed: memory limit exceeded",
        "content compaction: shard 5 left for the next look: daily step failed: memory limit "
        "exceeded",
    ]

    async def forget_done_waits(_c: Any, _before: datetime) -> int:
        raise ConnectionError("shard went away")

    # A later step that fails leaves the run first: the step's cause is still logged.
    notes.clear()
    caplog.clear()
    with monkeypatch.context() as m, caplog.at_level("WARNING", logger=cc.log.name):
        m.setattr(content_holds, "forget_done_waits", forget_done_waits)
        result = await cc.retry(result.failed, result.deferred, started)
    assert result.failed == {5: 24} and notes == [("content shard 5", "shard went away")]
    assert [r.getMessage() for r in caplog.records] == [
        "content compaction: shard 5's daily step failed: memory limit exceeded",
        "content compaction: shard 5 left for the next look: shard went away",
    ]
    # The pass rewrote the shard: each look runs the step again, and no rewrite.
    _shard_marks(shard, rewrite=NOW)
    for _ in range(2):
        compaction.calls.clear()
        result = await cc.retry(result.failed, result.deferred, started)
        assert ("mask_postings",) in compaction.calls and not _rewrites(compaction)
        assert (result.daily_runs, result.shards, result.failed) == (0, 0, {5: 24})
    # The look whose step goes through leaves what it deleted to the shard's next rewrite.
    fails = False
    compaction.calls.clear()
    result = await cc.retry(result.failed, result.deferred, started)
    assert ("mask_postings",) in compaction.calls and not _rewrites(compaction)
    assert (result.daily_runs, result.shards, result.failed) == (1, 1, {})


async def test_a_look_runs_the_daily_step_of_a_failed_shard_whose_pass_did_not(
    shard: _Shard, compaction: _Compaction, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a look at a shard the pass failed before its daily step rewrites the
    shard without it, leaving the pass's handed runs to the next pass, or when each look at
    a shard whose step and rewrite went through sends the daily deletes or the rewrite
    again."""
    started = NOW - timedelta(minutes=30)
    _shard_marks(shard, rewrite=_DUE, space=NOW, postings=started - timedelta(hours=24))
    reachable = content_directory.writer_client
    calls = 0

    async def writer_client(shard_id: int) -> Any:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise ConnectionError("shard unreachable")
        return await reachable(shard_id)

    async def mask_postings(c: Any, _shard_id: int, now: datetime) -> int:
        compaction.calls.append(("mask_postings",))
        _shard_marks(shard, postings=now)
        return 1

    async def serving_shards() -> list[int]:
        return [5]

    async def bounds(shards: Any) -> dict[int, int]:
        return dict.fromkeys(shards, 24)

    monkeypatch.setattr(content_directory, "writer_client", writer_client)
    monkeypatch.setattr(cc, "mask_postings", mask_postings)
    monkeypatch.setattr(content_directory, "serving_shards", serving_shards)
    monkeypatch.setattr(cc, "_bounds", bounds)
    assert (await cc.run()).failed == {5: 24} and not compaction.calls
    result = await cc.retry({5: 24}, {}, started)
    names = [c[0] for c in compaction.calls]
    assert result.daily_runs == 1 and names.index("mask_postings") < names.index("rewrite_patched")
    # The step and the rewrite went through since the pass started: a later look runs the
    # rest alone.
    _shard_marks(shard, rewrite=NOW)
    compaction.calls.clear()
    result = await cc.retry({5: 24}, {}, started)
    names = [c[0] for c in compaction.calls]
    assert result.daily_runs == 0 and "mask_postings" not in names and "forced_merge" in names
    assert not _rewrites(compaction)


def _shard_marks(shard: _Shard, **at: datetime) -> None:
    for pass_, when in at.items():
        shard.marks[(0, 0, pass_)] = mark(replace(TEAM, org_id=0, ns_id=0), pass_, when)


@pytest.mark.parametrize(
    ("bound", "since_h", "rewrites"),
    [(24, 1, True), (48, 23, False), (48, 24, True), (720, 695, False), (720, 696, True)],
)
async def test_the_rewrite_waits_for_the_shards_bound_less_one_interval(
    shard: _Shard, compaction: _Compaction, bound: int, since_h: int, rewrites: bool
) -> None:
    """Fails when a shard rewrites before its bound is due, when a masked row could wait
    past the bound (a pass starts every interval), or when the rewrite leaves no mark."""
    _shard_marks(shard, rewrite=NOW - timedelta(hours=since_h), space=NOW)
    result = cc.Result()
    await cc.compact_shard(5, result, bound)
    names = [c[0] for c in compaction.calls]
    assert ("masked_tables" in names) is rewrites and result.waiting == (not rewrites)
    written = [r for c in _of(compaction.calls, "write_marks") for r in c[1][0]]
    assert [r["pass"] for r in written if r["ns_id"] == 0] == (["rewrite"] if rewrites else [])
    # Every other step runs at each pass whatever the bound.
    assert "forget_done_waits" in names and names[-1] == "forced_merge"


# A rewrite last run 30 hours ago on a shard of a 24-hour bound: due, and 6 hours past it.
_DUE = NOW - timedelta(hours=30)
_BOUND_ENDED = int((NOW - timedelta(hours=6)).timestamp())


def _rewrites(compaction: _Compaction) -> list[str]:
    """The replica reads and the rewrite statements of a run, in order."""
    kept = ("replicas", "rewrite_patched", "apply_mask")
    return [c[0] for c in compaction.calls if c[0] in kept]


def _rewrite_marked(compaction: _Compaction) -> bool:
    written = [r for c in _of(compaction.calls, "write_marks") for r in c[1][0]]
    return "rewrite" in [r["pass"] for r in written if r["ns_id"] == 0]


async def test_a_due_shard_sends_no_rewrite_while_a_writer_replica_is_down(
    shard: _Shard, compaction: _Compaction
) -> None:
    """Fails when the rewrite runs beside the one writer replica left, moves the shard's
    `rewrite` mark, or goes uncounted, or when the steps before it wait with it."""
    compaction.writer_replicas = 2
    _shard_marks(shard, rewrite=_DUE, space=NOW)
    compaction.replicas = 1
    result = cc.Result()
    await cc.compact_shard(5, result, 24)
    assert _rewrites(compaction) == ["replicas"] and not _rewrite_marked(compaction)
    assert result.waiting == 1 and result.deferred == {5: _BOUND_ENDED}
    assert (result.tables, result.statements) == (0, 0)
    names = [c[0] for c in compaction.calls]
    assert {"erased_in", "forget_done_waits"} <= set(names) and names[-1] == "forced_merge"


async def test_a_writer_replica_lost_between_two_tables_lets_the_first_finish_and_starts_none(
    shard: _Shard, compaction: _Compaction
) -> None:
    compaction.writer_replicas = 2
    _shard_marks(shard, rewrite=_DUE, space=NOW)
    # Both answer for each of `heads`' three batches, one before `postings`' statement.
    compaction.answering = [2, 2, 2, 1]
    result = await _compacted(5, 24)
    assert _rewrites(compaction) == ["replicas", "rewrite_patched"] * 3 + ["replicas"]
    assert result.deferred == {5: _BOUND_ENDED} and not _rewrite_marked(compaction)
    assert (result.tables, result.statements) == (1, 3)


async def test_a_writer_replica_lost_while_a_statement_runs_lets_it_finish_and_starts_none(
    shard: _Shard, compaction: _Compaction, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the statement running as the replica goes is cut off or left uncounted,
    or another starts after it."""
    compaction.writer_replicas = 2
    _shard_marks(shard, rewrite=_DUE, space=NOW)

    async def rewrite_patched(_c: Any, table: str, batch: Any) -> None:
        compaction.replicas = 1  # lost while the statement runs
        compaction.calls.append(("rewrite_patched", (table, batch), {}))

    monkeypatch.setattr(store, "rewrite_patched", rewrite_patched)
    result = await _compacted(5, 24)
    assert _rewrites(compaction) == ["replicas", "rewrite_patched", "replicas"]
    assert result.deferred == {5: _BOUND_ENDED} and (result.tables, result.statements) == (1, 1)


async def test_the_rewrite_runs_at_the_first_look_both_writer_replicas_answer(
    shard: _Shard, compaction: _Compaction
) -> None:
    compaction.writer_replicas = 2
    _shard_marks(shard, rewrite=_DUE, space=NOW)
    compaction.answering = [1]
    assert (await _compacted(5, 24)).deferred == {5: _BOUND_ENDED}
    compaction.calls.clear()
    result = cc.Result()
    await cc.rewrite_shard(5, result, datetime.fromtimestamp(_BOUND_ENDED, UTC))
    assert _rewrites(compaction) == ["replicas", "rewrite_patched"] * 3 + ["replicas", "apply_mask"]
    assert result.deferred == {} and result.waiting == 0 and _rewrite_marked(compaction)


async def test_a_look_that_retries_a_waiting_rewrite_runs_the_rewrite_alone(
    shard: _Shard, compaction: _Compaction, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a look between passes runs a waiting shard's steps 1 to 5, 7 or 8 again,
    or reads every shard's stored bytes for the bounds, on the one writer replica left."""
    compaction.writer_replicas = 2
    compaction.replicas = 1
    _shard_marks(shard, rewrite=_DUE, space=NOW - timedelta(days=60))

    async def serving_shards() -> list[int]:
        return [5, 6]

    monkeypatch.setattr(content_directory, "serving_shards", serving_shards)
    waiting = {5: _BOUND_ENDED}
    for _ in range(3):
        result = await cc.retry({}, waiting, NOW)
        assert result.deferred == waiting and result.shards == 1
    assert {c[0] for c in compaction.calls} == {"masked_tables", "patched_parts", "replicas"}
    assert _rewrites(compaction) == ["replicas"] * 3
    # Both answer: the rewrite runs, and the look runs nothing else.
    compaction.replicas = 2
    result = await cc.retry({}, waiting, NOW)
    assert result.deferred == {} and result.statements == 4 and _rewrite_marked(compaction)
    assert {c[0] for c in compaction.calls} == {
        "replicas",
        "masked_tables",
        "patched_parts",
        "rewrite_patched",
        "apply_mask",
        "write_marks",
    }


async def test_a_look_runs_a_failed_shard_whole_and_a_waiting_one_rewrite_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a look runs a failed shard with another bound than the pass took for it,
    runs a waiting shard's whole run or the rewrite of one that failed, runs a shard no
    longer served, or lets a waiting shard whose rewrite failed leave the cursor."""
    ran: list[tuple[int, int, datetime | None]] = []
    rewrote: list[tuple[int, datetime]] = []

    async def compact_shard(
        shard_id: int, _result: cc.Result, bound_hours: int, *, since: datetime | None = None
    ) -> None:
        ran.append((shard_id, bound_hours, since))
        if shard_id == 6:
            raise RuntimeError("daily step failed")

    async def rewrite_shard(shard_id: int, result: cc.Result, ends: datetime) -> None:
        rewrote.append((shard_id, ends))
        if shard_id == 5:
            raise ConnectionError("shard went away")

    async def serving_shards() -> list[int]:
        return [5, 6, 8, 10]

    monkeypatch.setattr(cc, "compact_shard", compact_shard)
    monkeypatch.setattr(cc, "rewrite_shard", rewrite_shard)
    monkeypatch.setattr(content_directory, "serving_shards", serving_shards)
    # 6 failed after its rewrite waited: its run again covers it, its daily step only if
    # none went through since the pass started. 9 is no longer served.
    started = NOW - timedelta(hours=1)
    failed = {6: 100, 9: 24, 10: 48}
    waiting = {5: _BOUND_ENDED, 6: _BOUND_ENDED, 8: _BOUND_ENDED, 9: _BOUND_ENDED}
    result = await cc.retry(failed, waiting, started)
    ends = datetime.fromtimestamp(_BOUND_ENDED, UTC)
    assert ran == [(6, 100, started), (10, 48, started)]
    assert rewrote == [(5, ends), (8, ends)]
    # The failed shard keeps its bound, and the waiting one whose rewrite failed still waits.
    assert result.failed == {6: 100} and result.deferred == {5: _BOUND_ENDED}
    assert result.shards == 2


async def test_a_replica_read_that_fails_counts_as_a_replica_down(
    shard: _Shard, compaction: _Compaction
) -> None:
    compaction.writer_replicas = 2
    _shard_marks(shard, rewrite=_DUE, space=NOW)
    compaction.answering = [RuntimeError("cluster default does not exist")]
    result = await _compacted(5, 24)
    assert _rewrites(compaction) == ["replicas"] and result.deferred == {5: _BOUND_ENDED}


@pytest.mark.parametrize(
    ("bound", "since_h", "waits"),
    [
        (24, 30, True),
        (24, 47, True),
        (24, 48, False),
        (48, 24, True),
        (48, 71, True),
        (48, 72, False),
    ],
)
async def test_one_interval_past_the_bound_the_rewrite_runs_with_a_writer_replica_down(
    shard: _Shard, compaction: _Compaction, bound: int, since_h: int, waits: bool
) -> None:
    """Fails when a replica down holds a rewrite more than one interval past its shard's
    bound, or releases it sooner, at a pass or at a look that retries it."""
    compaction.writer_replicas = 2
    _shard_marks(shard, rewrite=NOW - timedelta(hours=since_h), space=NOW)
    compaction.replicas = 1
    result = await _compacted(5, bound)
    assert bool(result.deferred) is waits and _rewrite_marked(compaction) is not waits
    if not waits:
        assert "replicas" not in _rewrites(compaction) and result.statements == 4
    compaction.calls.clear()
    ends = NOW - timedelta(hours=since_h) + timedelta(hours=bound)
    retried = cc.Result()
    await cc.rewrite_shard(5, retried, ends)
    assert retried.deferred == ({5: int(ends.timestamp())} if waits else {})
    assert _rewrite_marked(compaction) is not waits


async def test_a_warehouse_of_one_writer_replica_reads_no_replica(
    shard: _Shard, compaction: _Compaction
) -> None:
    """Fails when a warehouse the directory records with one writer replica, a
    single-service one or one registered without a count, waits for a replica read."""
    assert compaction.writer_replicas == 1
    _shard_marks(shard, rewrite=_DUE, space=NOW - timedelta(days=60))
    compaction.replicas = 0
    compaction.shares = [store.Share("3", masked=50, total=100)]
    result = await _compacted(5, 24)
    assert "replicas" not in _rewrites(compaction) and result.statements == 4
    assert result.deferred == {} and _rewrite_marked(compaction) and result.partitions == 1


async def test_each_shard_waits_for_the_writer_replicas_its_own_warehouse_records(
    shard: _Shard, compaction: _Compaction, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a shard's wait reads another warehouse's count, or a count of the cell."""
    seen: list[str] = []

    async def get_shard(shard_id: int) -> Shard:
        return Shard(shard_id, "pooled", "", f"w{shard_id}", "db", "", 0)

    async def get_warehouse(name: str) -> Warehouse:
        seen.append(name)
        return Warehouse(name, "w:9440", "s:9440", writer_replicas=2 if name == "w5" else 1)

    monkeypatch.setattr(content_directory, "get_shard", get_shard)
    monkeypatch.setattr(content_directory, "get_warehouse", get_warehouse)
    _shard_marks(shard, rewrite=_DUE, space=NOW)
    compaction.replicas = 1
    assert (await _compacted(5, 24)).deferred == {5: _BOUND_ENDED}
    assert (await _compacted(6, 24)).deferred == {} and seen == ["w5", "w6"]


@pytest.mark.parametrize("answering", [1, RuntimeError("no answer")])
async def test_the_space_pass_waits_for_a_writer_replica_and_keeps_its_mark(
    shard: _Shard, compaction: _Compaction, answering: int | Exception
) -> None:
    """Fails when the space pass rewrites `segments` on the one writer replica left, or
    moves its mark so the next pass skips it: it has no deadline to keep."""
    compaction.writer_replicas = 2
    # The rewrite is not due: the space pass's own read finds the replica down.
    _shard_marks(shard, rewrite=NOW, space=NOW - timedelta(days=60))
    compaction.shares = [store.Share("3", masked=50, total=100)]
    compaction.answering = [answering]
    result = await _compacted(5, 48)
    written = [r["pass"] for c in _of(compaction.calls, "write_marks") for r in c[1][0]]
    assert not _of(compaction.calls, "apply_partition_mask") and "space" not in written
    assert result.partitions == 0 and result.deferred == {}
    # Back: the next pass's space pass runs.
    compaction.calls.clear()
    result = await _compacted(5, 48)
    assert [c[1] for c in _of(compaction.calls, "apply_partition_mask")] == [("3",)]
    assert "space" in [r["pass"] for c in _of(compaction.calls, "write_marks") for r in c[1][0]]


async def _compacted(shard_id: int, bound: int) -> cc.Result:
    result = cc.Result()
    await cc.compact_shard(shard_id, result, bound)
    return result


async def test_the_replica_read_counts_the_answering_replicas_of_the_cell_cluster() -> None:
    """Fails when the read fails on a replica that does not answer rather than count it
    out, or asks another cluster than `ch_cluster`."""
    sent: list[Any] = []

    class Client:
        async def query_one(self, sql: str, params: Any) -> dict[str, int]:
            sent.append((sql, params))
            return {"n": 1}

    assert await store.replicas_answering(Client()) == 1  # type: ignore[arg-type]
    [(sql, params)] = sent
    assert sql.endswith(
        "FROM clusterAllReplicas({cluster:String}, system.one) SETTINGS skip_unavailable_shards = 1"
    )
    assert params == {"cluster": settings.ch_cluster}


@pytest.mark.parametrize(
    ("since_days", "share", "past"),
    [(29, 0.2, []), (30, 0.2, ["3", "5", "6"]), (30, 0.5, ["5"])],
)
async def test_the_space_pass_rewrites_only_the_partitions_past_the_masked_share(
    shard: _Shard,
    compaction: _Compaction,
    monkeypatch: pytest.MonkeyPatch,
    since_days: int,
    share: float,
    past: list[str],
) -> None:
    """Fails when the space pass runs within `content_space_pass_days` of its last run,
    rewrites a partition whose masked share is at or below
    `content_space_pass_masked_share`, leaves one past it, at either value of the setting,
    or leaves no mark."""
    monkeypatch.setattr(settings, "content_space_pass_masked_share", share)
    _shard_marks(shard, space=NOW - timedelta(days=since_days))
    compaction.shares = [
        store.Share("3", masked=21, total=100),
        store.Share("4", masked=20, total=100),
        store.Share("5", masked=51, total=100),
        store.Share("6", masked=50, total=100),
        store.Share("9", masked=0, total=0),
    ]
    result = cc.Result()
    await cc.compact_shard(5, result, 24)
    applied = [c[1] for c in _of(compaction.calls, "apply_partition_mask")]
    written = [r for c in _of(compaction.calls, "write_marks") for r in c[1][0]]
    if since_days < settings.content_space_pass_days:
        assert not _of(compaction.calls, "space_shares") and not applied
        assert "space" not in [r["pass"] for r in written]
    else:
        assert applied == [(p,) for p in past] and result.partitions == len(past)
        [space] = [r for r in written if r["pass"] == "space"]
        assert (space["org_id"], space["ns_id"], space["watermark"]) == (0, 0, NOW)


async def test_each_shard_takes_the_shortest_bound_of_its_orgs_from_their_bytes_on_every_shard(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when an org's size is read from one shard rather than all of them, a shard takes
    a longer bound than one of its orgs, or a shard whose read fails takes more than the
    interval."""
    pb = settings.content_source_pb_bytes
    stored = {
        5: {7: 39 * pb},  # a dedicated shard of org 7, 50 PB over its three shards
        6: {7: 10 * pb},
        8: {7: 1 * pb, 9: 0},  # a pooled shard it shares with a small org
        10: {9: 0},
    }

    async def writer_client(shard_id: int) -> int:
        return shard_id

    async def org_stored(c: int) -> dict[int, int]:
        if c == 10:
            raise RuntimeError("unreachable")
        return stored[c]

    monkeypatch.setattr(content_directory, "writer_client", writer_client)
    monkeypatch.setattr(store, "org_stored", org_stored)
    bounds = await cc._bounds([5, 6, 8, 10])
    assert bounds == {5: 100, 6: 100, 8: 24, 10: 24}


async def test_finished_hold_waits_leave_past_the_cells_window_before_the_rewrite(
    shard: _Shard, compaction: _Compaction
) -> None:
    result = cc.Result()
    await cc.compact_shard(5, result, 24)
    names = [c[0] for c in compaction.calls]
    # Before the rewrite, so the masks the delete leaves are rewritten in the same run.
    assert names.index("forget_done_waits") < names.index("rewrite_patched")
    [(_, before)] = _of(compaction.calls, "forget_done_waits")
    assert before == NOW - timedelta(days=hold_waits.DONE_KEPT_DAYS) and result.waits == 1


async def test_a_shard_whose_run_fails_is_named_and_the_others_compacted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[int] = []

    async def serving_shards() -> list[int]:
        return [5, 6, 8]

    async def compact_shard(shard_id: int, result: cc.Result, bound_hours: int, **_kw: Any) -> None:
        seen.append(shard_id)
        if shard_id == 6:
            raise RuntimeError("unreachable")

    async def bounds(shards: Any) -> dict[int, int]:
        return {s: 100 if s == 6 else 24 for s in shards}

    monkeypatch.setattr(content_directory, "serving_shards", serving_shards)
    monkeypatch.setattr(cc, "compact_shard", compact_shard)
    monkeypatch.setattr(cc, "_bounds", bounds)
    result = await cc.run()
    # The failed shard keeps the bound it ran with, for the worker's next look.
    assert seen == [5, 6, 8] and result.shards == 2 and result.failed == {6: 100}


async def test_a_look_runs_a_failed_shard_with_the_pass_bound_and_reads_no_stored_bytes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a look that runs a failed shard again reads stored bytes, a read at every
    10-minute look while a daily step keeps failing, or takes another bound than the pass
    took for the shard: one from the failed shard's bytes alone counts an org spread over
    several shards as smaller, so the shard would rewrite before its bound; or when a pass
    reads the stored bytes of fewer than every serving shard."""
    pb = settings.content_source_pb_bytes
    # Org 7's 50 PB over three shards, 10 PB of them on shard 6.
    stored = {5: {7: 39 * pb}, 6: {7: 10 * pb}, 8: {7: 1 * pb}}
    read: list[int] = []
    bounds: dict[int, int] = {}

    async def serving_shards() -> list[int]:
        return [5, 6, 8]

    async def writer_client(shard_id: int) -> int:
        return shard_id

    async def org_stored(c: int) -> dict[int, int]:
        read.append(c)
        return stored[c]

    async def compact_shard(shard_id: int, _result: Any, bound_hours: int, **_kw: Any) -> None:
        bounds[shard_id] = bound_hours
        if shard_id == 6:
            raise RuntimeError("daily step failed")

    monkeypatch.setattr(content_directory, "serving_shards", serving_shards)
    monkeypatch.setattr(content_directory, "writer_client", writer_client)
    monkeypatch.setattr(store, "org_stored", org_stored)
    monkeypatch.setattr(cc, "compact_shard", compact_shard)
    result = await cc.run()
    assert read == [5, 6, 8] and result.failed == {6: 100}
    read.clear()
    bounds.clear()
    result = await cc.retry(result.failed, {}, NOW)
    assert read == [] and bounds == {6: 100} and result.failed == {6: 100}


async def test_passes_cut_short_reach_every_shard_in_turn_round_the_shards(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a pass cut short starts the next from the lowest shard id again, so the
    highest never reach their daily step while passes keep being cut; when the next does
    not go on round to the shards below where it started; or when a pass cut short moves
    the last pass's start, whose interval decides when the next pass is due, or its failed
    shards."""
    cursor = {"value": json.dumps({"started": 0, "failed": {8: 24}, "deferred": {}, "left": 0})}
    reached: list[list[int]] = []
    cut = True

    async def serving_shards() -> list[int]:
        return [5, 6, 8, 9, 11]

    async def bounds(shards: Any) -> dict[int, int]:
        return dict.fromkeys(shards, 24)

    async def compact_shard(shard_id: int, result: cc.Result, _bound: int, **_kw: Any) -> None:
        if cut and len(reached[-1]) == 2:
            raise pass_context.PassStopped
        reached[-1].append(shard_id)
        if shard_id == 9:
            raise RuntimeError("daily step failed")

    monkeypatch.setattr(content_directory, "serving_shards", serving_shards)
    monkeypatch.setattr(cc, "_bounds", bounds)
    monkeypatch.setattr(cc, "compact_shard", compact_shard)
    monkeypatch.setattr(pass_context, "resume_cursor", lambda: cursor["value"])
    monkeypatch.setattr(pass_context, "set_cursor", lambda v: cursor.update(value=v))
    for _ in range(3):
        reached.append([])
        with pytest.raises(pass_context.PassStopped):
            await compaction_worker.run_pass()
        left = json.loads(cursor["value"])
        assert (left["started"], left["failed"]) == (0, {"8": 24})
    # Five shards, two a pass: each reached within three passes, a failed one counted as
    # reached.
    assert reached == [[5, 6], [8, 9], [11, 5]] and left["after"] == 5
    # A pass that goes through starts past where the last one left, and keeps that place.
    cut = False
    reached.append([])
    await compaction_worker.run_pass()
    assert reached[-1] == [6, 8, 9, 11, 5]
    left = json.loads(cursor["value"])
    assert left["after"] == 5 and left["failed"] == {"9": 24} and left["started"] > 0


async def test_the_compaction_worker_runs_once_an_interval_and_a_failed_shard_at_each_look(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cursor = {"value": ""}
    ran: list[Any] = []
    since: list[datetime] = []
    failing = {6: 100}

    async def run(**_kw: Any) -> cc.Result:
        ran.append(None)
        return cc.Result(failed=dict(failing))

    async def retry(failed: Any, _deferred: Any, started: datetime) -> cc.Result:
        ran.append(dict(failed))
        since.append(started)
        return cc.Result(failed={s: b for s, b in failed.items() if s in failing})

    monkeypatch.setattr(cc, "run", run)
    monkeypatch.setattr(cc, "retry", retry)
    monkeypatch.setattr(pass_context, "resume_cursor", lambda: cursor["value"])
    monkeypatch.setattr(pass_context, "set_cursor", lambda v: cursor.update(value=v))
    await compaction_worker.run_pass()
    assert ran == [None]
    # The next look runs the shard that failed, and only it, with the bound the pass took,
    # until its run goes through; its daily step only if none went through since the pass
    # started.
    await compaction_worker.run_pass()
    assert ran == [None, {6: 100}]
    started = json.loads(cursor["value"])["started"]
    assert since == [datetime.fromtimestamp(started, UTC)]
    failing.clear()
    await compaction_worker.run_pass()
    await compaction_worker.run_pass()
    assert ran == [None, {6: 100}, {6: 100}]
    # The interval since the last pass's start has passed: every shard again.
    left = json.loads(cursor["value"])
    left["started"] -= settings.content_compaction_interval_hours * 3600
    cursor["value"] = json.dumps(left)
    await compaction_worker.run_pass()
    assert ran == [None, {6: 100}, {6: 100}, None]


async def test_a_look_runs_the_failed_shards_an_earlier_builds_cursor_lists(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a look drops the failed shards of a cursor an earlier build wrote, a list
    of shard ids with no bounds, so they wait for the next pass, or runs them with any bound
    but the shortest."""
    monkeypatch.setattr(settings, "content_compaction_interval_hours", 24)
    started = int(datetime.now(UTC).timestamp()) - 3600
    earlier = {"started": started, "failed": [6, 9], "deferred": {}, "left": 0}
    cursor = {"value": json.dumps(earlier)}
    ran: list[dict[int, int]] = []

    async def retry(failed: Any, _deferred: Any, _started: datetime) -> cc.Result:
        ran.append(dict(failed))
        return cc.Result()

    monkeypatch.setattr(cc, "retry", retry)
    monkeypatch.setattr(pass_context, "resume_cursor", lambda: cursor["value"])
    monkeypatch.setattr(pass_context, "set_cursor", lambda v: cursor.update(value=v))
    await compaction_worker.run_pass()
    assert ran == [{6: 24, 9: 24}]
    assert json.loads(cursor["value"])["started"] == started


async def test_a_shard_whose_rewrite_waits_for_a_writer_replica_is_tried_at_each_look(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a shard whose rewrite waits leaves the cursor before its rewrite runs,
    waits for the next pass over every shard, or has its whole run repeated at each look."""
    cursor = {"value": ""}
    ran: list[Any] = []
    rewrote: list[int] = []
    failing, waiting = [6], {8: 1_780_000_000}

    async def run(**_kw: Any) -> cc.Result:
        ran.append(None)
        return cc.Result(failed=dict.fromkeys(failing, 24), deferred=dict(waiting))

    async def compact_shard(shard_id: int, _result: cc.Result, _bound: int, **_kw: Any) -> None:
        ran.append(shard_id)
        if shard_id in failing:
            raise RuntimeError("daily step failed")

    async def rewrite_shard(shard_id: int, result: cc.Result, ends: datetime) -> None:
        rewrote.append(shard_id)
        assert int(ends.timestamp()) == 1_780_000_000
        if shard_id in waiting:
            result.deferred[shard_id] = waiting[shard_id]

    async def serving_shards() -> list[int]:
        return [5, 6, 8]

    monkeypatch.setattr(cc, "run", run)
    monkeypatch.setattr(cc, "compact_shard", compact_shard)
    monkeypatch.setattr(cc, "rewrite_shard", rewrite_shard)
    monkeypatch.setattr(content_directory, "serving_shards", serving_shards)
    monkeypatch.setattr(pass_context, "resume_cursor", lambda: cursor["value"])
    monkeypatch.setattr(pass_context, "set_cursor", lambda v: cursor.update(value=v))
    assert (await compaction_worker.run_pass())["deferred"] == {8: 1_780_000_000}
    assert json.loads(cursor["value"])["deferred"] == {"8": 1_780_000_000}
    await compaction_worker.run_pass()
    failing.clear()
    await compaction_worker.run_pass()
    # The failed shard runs whole, the waiting one its rewrite alone.
    assert ran == [None, 6, 6] and rewrote == [8, 8]
    # Both replicas answer: the rewrite runs, and the looks after it run nothing.
    waiting.clear()
    await compaction_worker.run_pass()
    await compaction_worker.run_pass()
    assert ran == [None, 6, 6] and rewrote == [8, 8, 8]
    assert json.loads(cursor["value"])["deferred"] == {}


def test_the_cursor_names_at_most_what_the_status_row_keeps() -> None:
    """Fails when a cell of many failed or waiting shards writes a cursor longer than the
    status row keeps, with the last shard a pass finished, which it would cut to text no
    look reads."""
    base = 32767 << 48  # the longest shard ids, of the highest cell number
    deferred = {base + i: 1_780_000_000 + 210 - i for i in range(210)}
    failed = {base + 1000 + i: 720 for i in range(3)}  # the longest bound
    text = compaction_worker.cursor_text(1_780_000_000, failed, deferred, after=base)
    assert len(text) <= pass_context.MAX_CURSOR
    cursor = json.loads(text)
    assert cursor["failed"] == {str(s): 720 for s in failed} and len(cursor["deferred"]) == 97
    # The nearest their bound's end first; the others are counted.
    assert min(map(int, cursor["deferred"])) == base + 113 and cursor["left"] == 113
    assert cursor["after"] == base
    # As many failed shards: the lowest ids named, each with its bound.
    failed = {base + i: 720 for i in range(210)}
    text = compaction_worker.cursor_text(1_780_000_000, failed, {}, after=base)
    assert len(text) <= pass_context.MAX_CURSOR
    cursor = json.loads(text)
    assert min(map(int, cursor["failed"])) == base and len(cursor["failed"]) == 100
    assert cursor["left"] == 110


async def test_a_full_cursor_keeps_each_look_off_a_pass_over_every_shard(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a cursor past the status row's width, or one key the look cannot read,
    resets the pass's start, so every look runs a pass over every shard."""
    cursor = {"value": ""}
    ran: list[Any] = []
    waiting = {s: 1_780_000_000 for s in range(1, 300)}

    async def run(**_kw: Any) -> cc.Result:
        ran.append(None)
        return cc.Result(deferred=dict(waiting))

    async def retry(failed: Any, deferred: Any, _started: datetime) -> cc.Result:
        ran.append(sorted(deferred))
        return cc.Result(deferred=dict(deferred))

    def set_cursor(value: str) -> None:
        cursor["value"] = value[: pass_context.MAX_CURSOR]

    monkeypatch.setattr(cc, "run", run)
    monkeypatch.setattr(cc, "retry", retry)
    monkeypatch.setattr(pass_context, "resume_cursor", lambda: cursor["value"])
    monkeypatch.setattr(pass_context, "set_cursor", set_cursor)
    for _ in range(3):
        await compaction_worker.run_pass()
    assert ran[0] is None and ran[1] == ran[2] == list(range(1, 101))
    # The shards left out stay counted until the next pass over every shard runs them.
    left = json.loads(cursor["value"])
    assert left["left"] == 199
    waiting.clear()
    cursor["value"] = json.dumps({**left, "started": left["started"] - 30 * 3600})
    await compaction_worker.run_pass()
    assert json.loads(cursor["value"])["left"] == 0
    # A key a look cannot read leaves the pass's start.
    left = json.loads(cursor["value"])
    cursor["value"] = json.dumps({**left, "deferred": ["not", "a", "map"]})
    ran.clear()
    await compaction_worker.run_pass()
    assert ran == []


# The doctor's read of the compaction worker's cursor through its client, as the fake
# records it.
_CURSOR = "content_compaction cursor on cell"


def _fake_doctor_reads(
    monkeypatch: pytest.MonkeyPatch,
    cursor: dict[str, Any] | Exception,
    *,
    replaced: tuple[int, ...] = (),
    registry_error: Exception | None = None,
) -> list[str]:
    """Fakes what the doctor's compaction line reads: the client, a cursor read that answers
    `cursor` (or raises it), and a registry that serves shards 5 and 6, holds each shard in
    `replaced` as REPLACED, and raises `registry_error` when given one. Returns the reads,
    in order."""
    from server.cli import doctor
    from server.workers import status_store

    seen: list[str] = []

    async def client_read(_purpose: str, read: Any, *, timeout_s: float) -> Any:
        return await read("cell")

    async def read_resume_cursor(worker: str, *, ch: Any = None, **_kw: Any) -> str:
        seen.append(f"{worker} cursor on {ch}")
        if isinstance(cursor, Exception):
            raise cursor
        return json.dumps(cursor)

    async def registry() -> Any:
        seen.append("registry")
        if registry_error is not None:
            raise registry_error
        shards = {s: Shard(s, "pooled", "", f"pool-{s}", "db", "", 0) for s in (5, 6)}
        for s in replaced:
            shards[s] = Shard(s, "pooled", "", f"pool-{s}", "db", content_directory.REPLACED, 0)
        return content_directory._Registry(0, 0.0, shards, {})

    monkeypatch.setattr(doctor, "_doctor_client_read", client_read)
    monkeypatch.setattr(status_store, "read_resume_cursor", read_resume_cursor)
    monkeypatch.setattr(content_directory, "registry", registry)
    return seen


def test_the_doctor_warns_of_each_shard_whose_rewrite_waits_past_its_bound(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a shard waiting within its bound is reported, one past it is not or
    without the command that records its warehouse's writer replicas, a shard the registry
    no longer serves is reported or stops the line, the shards the cursor had no room for go
    unreported, the line shows under ClickHouse-only, or an unread cursor passes."""
    from server.cli import doctor

    now = datetime.now(UTC).timestamp()
    # Shard 7 is a deleted org's and shard 8 one a restore replaced: neither is served.
    past = int(now - 2 * 3600)
    deferred = {"5": past, "6": int(now + 3600), "7": past, "8": past}
    seen = _fake_doctor_reads(monkeypatch, {"deferred": deferred, "failed": {}}, replaced=(8,))
    assert doctor._content_compaction_checks() == [] and seen == []
    monkeypatch.setattr(settings, "storage_authority", "postgres")
    [(name, grade, detail)] = doctor._content_compaction_checks()
    assert (name, grade) == ("content_compaction", "WARN")
    assert detail.startswith("content shard 5's rewrite has waited for a writer replica 2.0 h")
    assert "bring warehouse pool-5's writer replicas back" in detail
    command = "`loom content warehouse set --warehouse pool-5 --writer-replicas <n> --apply`"
    assert detail.endswith(command + ")")
    assert seen == [_CURSOR, "registry"]
    _fake_doctor_reads(monkeypatch, {"deferred": {"6": int(now + 3600), "7": past}, "left": 0})
    assert doctor._content_compaction_checks() == [
        (
            "content_compaction",
            "PASS",
            "no content shard's rewrite waits for a writer replica past its bound",
        )
    ]
    _fake_doctor_reads(monkeypatch, {"deferred": {"6": int(now + 3600)}, "left": 12})
    [(name, grade, detail)] = doctor._content_compaction_checks()
    assert grade == "WARN" and "no room to name 12 more content shards" in detail
    _fake_doctor_reads(monkeypatch, RuntimeError("no answer"))
    [(name, grade, detail)] = doctor._content_compaction_checks()
    assert (name, grade, detail.startswith("not checked:")) == ("content_compaction", "WARN", True)


def test_the_doctor_says_the_compaction_is_off_and_reads_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when, with erasure_reclaim_enabled false, the line reads the cursor the
    switched-off worker left or the registry, warns of a shard's writer replicas instead of
    saying the pass is off, says finished hold waits are kept, which the masking pass
    deletes then, or shows under ClickHouse-only."""
    from server.cli import doctor

    past = int(datetime.now(UTC).timestamp() - 2 * 3600)
    seen = _fake_doctor_reads(monkeypatch, {"deferred": {"5": past}})
    monkeypatch.setattr(settings, "erasure_reclaim_enabled", False)
    assert doctor._content_compaction_checks() == [] and seen == []
    monkeypatch.setattr(settings, "storage_authority", "postgres")
    [(name, grade, detail)] = doctor._content_compaction_checks()
    assert (name, grade) == ("content_compaction", "WARN")
    assert "LOOM_ERASURE_RECLAIM_ENABLED" in detail and "writer replica" not in detail
    assert "no content shard runs the compaction pass" in detail
    assert "hold waits" not in detail and seen == []


@pytest.mark.parametrize(
    ("deferred", "left", "grade", "text", "reads"),
    [
        ({"6": 3600}, 0, "PASS", "no content shard's rewrite waits", [_CURSOR]),
        (
            {"6": 3600},
            12,
            "WARN",
            "the compaction's cursor had no room to name 12 more content shards",
            [_CURSOR],
        ),
        ({"5": -2 * 3600}, 0, "WARN", "not checked: ", [_CURSOR, "registry"]),
    ],
    ids=["none-late", "left", "late"],
)
def test_the_doctor_reads_the_registry_only_for_a_shard_past_its_bound(
    monkeypatch: pytest.MonkeyPatch,
    deferred: dict[str, int],
    left: int,
    grade: str,
    text: str,
    reads: list[str],
) -> None:
    """Fails when the line reads the registry with no shard past its bound, so a Postgres
    that does not answer turns its PASS, or its warning of the shards the cursor had no room
    for, into 'not checked', or when a shard past its bound stops reading it. Each shard
    maps to seconds from now to its bound's end."""
    from server.cli import doctor

    now = datetime.now(UTC).timestamp()
    cursor = {"deferred": {s: int(now + ends) for s, ends in deferred.items()}, "left": left}
    error = RuntimeError("Postgres does not answer")
    seen = _fake_doctor_reads(monkeypatch, cursor, registry_error=error)
    monkeypatch.setattr(settings, "storage_authority", "postgres")
    [(name, found, detail)] = doctor._content_compaction_checks()
    assert (name, found) == ("content_compaction", grade)
    assert detail.startswith(text)
    assert seen == reads


def test_each_pass_gets_its_settings_cadence_and_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "content_masking_interval_seconds", 120)
    monkeypatch.setattr(settings, "content_masking_pass_seconds", 5000)
    monkeypatch.setattr(settings, "content_compaction_pass_seconds", 6000)
    assert worker_spec("content_masking").interval_seconds == 120
    assert pass_deadline_seconds("content_masking") == 5000
    assert pass_deadline_seconds("content_compaction") == 6000


# -- receipts ------------------------------------------------------------------------------


async def test_a_receipt_of_a_scope_on_content_shards_is_not_stamped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def receipt(erasure_id: str, org: str, scope_type: str) -> dict[str, Any]:
        census_row = '{"loom.memory": 0}'
        fields = {"purge": True, "census": census_row, "written": 0}
        return {"id": erasure_id, "org": org, "scope_type": scope_type, **fields}

    receipts = [
        receipt("e1", "acme", "user_id"),
        receipt("e2", "acme", "namespace"),
        receipt("e3", "acme", "session"),
        receipt("e4", "other", "user_id"),
    ]
    asked: list[set[str]] = []
    stamped: list[list[str]] = []

    async def placed_orgs(orgs: Any) -> set[str]:
        asked.append(set(orgs))
        return {"acme"} & set(orgs)

    async def work_refused() -> list[str]:
        return []

    async def unstamped(**kw: Any) -> list[dict[str, Any]]:
        return receipts if kw["after"] is None else []

    async def stamp_storage_clear(ids: list[str], _at: Any, **_kw: Any) -> None:
        stamped.append(ids)

    monkeypatch.setattr(content_directory, "placed_orgs", placed_orgs)
    monkeypatch.setattr(org_registry, "work_refused", work_refused)
    monkeypatch.setattr(erasure_ledger, "unstamped_completed", unstamped)
    monkeypatch.setattr(erasure_ledger, "stamp_storage_clear", stamp_storage_clear)
    monkeypatch.setattr(pg, "enabled", lambda: True)
    # A user's and a namespace's saga of an org with a content namespace reach its shards; a
    # session's does not, nor does any saga of an org with none.
    assert await storage_clear.stamp(NOW, NOW, {}, ch=None) == 2
    assert stamped == [["e3", "e4"]] and asked == [{"acme", "other"}]
    # ClickHouse alone places no content namespace and reads no directory.
    monkeypatch.setattr(pg, "enabled", lambda: False)
    stamped.clear()
    assert await storage_clear.stamp(NOW, NOW, {}, ch=None) == 4
    assert stamped == [["e1", "e2", "e3", "e4"]] and asked == [{"acme", "other"}]
