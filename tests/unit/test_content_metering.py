"""Content namespaces' `metering` rows and the writer's quotas
(docs/architecture/content-shards.md#metering, #quotas), with no server: the measures'
arithmetic (server/knowledge/domain/content_metering.py), the statements on clickhouse-local
(server/knowledge/store/content_metering.py), the metering worker over a fake shard
(server/knowledge/app/content_metering.py), the quota reads
(server/knowledge/app/content_quotas.py) and the namespaces a content statement's tag names
(`ch.namespaces_tag`)."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Iterator
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from types import MappingProxyType, SimpleNamespace
from typing import Any

import pytest
from annotated_types import Ge, Le

from scripts.codegen import content_schema
from server.core import ch, org_quota
from server.core.content_load import Load
from server.core.errors import QuotaExceededError
from server.knowledge.app import content_metering as app
from server.knowledge.app import content_quotas
from server.knowledge.domain import content_metering as cm
from server.knowledge.domain.access_groups import namespace_group
from server.knowledge.domain.content_batch import ERASURE_OPS, Entry, Op, Refusal, StoredHead
from server.knowledge.domain.content_seal import DIRECT, doc_address
from server.knowledge.domain.segments import Segment
from server.knowledge.store import content_metering as store
from server.knowledge.store import content_postings as postings_store
from server.knowledge.store.content_vectors import unembedded_metric
from server.settings import settings
from server.workers.registry import default_max_pass_seconds
from tests.unit import clickhouse_local
from tests.unit.clock_fake import ManualClock

KEY = doc_address("doc://a")
HOUR = datetime(2026, 3, 4, 10, tzinfo=UTC)


def _stored(version: int, state: str, key: bytes = KEY) -> StoredHead:
    return StoredHead(key, version, 1, state, 1, "", (), (), MappingProxyType({}))


def _row(version: int, state: str, key: bytes = KEY) -> dict[str, Any]:
    return {"doc_key": key, "content_version": version, "state": state}


def _entry(op: Op, version: int = 0, text: str = "") -> Entry:
    segments = (Segment(0, 1, 0, len(text), text),) if text else ()
    return Entry(
        source_uri="doc://a",
        op=op,
        content_version=version,
        segments=segments,
        contexts=("",) * len(segments),
        group=namespace_group(11, DIRECT) if op is Op.WRITE else None,
        head={"published_by": "-"} if op is Op.SCRUB else {},
        erasure=op in ERASURE_OPS,
    )


@pytest.mark.parametrize(
    ("op", "stored", "written", "delta"),
    [
        # A new document.
        (Op.WRITE, [], [_row(1, "live")], 1),
        # A new version: its head supersedes the live one.
        (Op.WRITE, [_stored(1, "live")], [_row(1, "superseded"), _row(2, "live")], 0),
        (Op.METADATA, [_stored(1, "live")], [_row(1, "live")], 0),
        (Op.DELETE, [_stored(1, "live")], [_row(1, "deleted")], -1),
        (Op.RESTORE, [_stored(1, "deleted")], [_row(1, "live")], 1),
        (Op.ERASE, [_stored(1, "live")], [_row(1, "erased")], -1),
        # An erasure of a version deleted before counts nothing.
        (Op.ERASE, [_stored(1, "deleted")], [_row(1, "erased")], 0),
        # A scrub keeps its version's state.
        (Op.SCRUB, [_stored(1, "live")], [_row(1, "live")], 0),
        # A take-back of the live version leaves the one it superseded superseded.
        (
            Op.TAKE_BACK,
            [_stored(1, "superseded"), _stored(2, "live")],
            [_row(2, "taken_back")],
            -1,
        ),
    ],
)
def test_a_batch_counts_the_live_documents_each_kind_adds(
    op: Op, stored: list[StoredHead], written: list[dict[str, Any]], delta: int
) -> None:
    """The batch's documents delta, from its head rows, and what the quota check counts of
    the entry before it builds them agree."""
    assert cm.live_delta(stored, written) == delta
    version = int(written[-1]["content_version"])
    entry = _entry(op, version, "text" if op is Op.WRITE else "")
    assert cm.entry_documents(entry, stored) == delta


def test_a_carry_adds_nothing_so_an_org_at_its_quotas_takes_it() -> None:
    """A legal hold's kept keys reach the shard as a carry of their version's rows: the
    quota check reads it as adding no document and no byte, so no quota refuses it."""
    carry = Entry("doc://a", Op.CARRY, content_version=1, rows={"held_keys": ({},)})
    assert cm.entry_documents(carry, [_stored(1, "live")]) == 0 and cm.entry_bytes(carry) == 0
    full = cm.Usage(documents=5, stored_bytes=10, written_bytes=10)
    limits = cm.Limits(documents=5, stored_bytes=10, written_bytes_per_hour=10)
    assert cm.past_quota(full, limits, [(0, 0)]) == {}


def test_a_batch_of_several_documents_sums_their_deltas() -> None:
    other = doc_address("doc://b")
    stored = [_stored(1, "live"), _stored(4, "live", other)]
    written = [_row(1, "deleted"), _row(4, "superseded", other), _row(5, "live", other)]
    written.append(_row(1, "live", doc_address("doc://c")))
    assert cm.live_delta(stored, written) == 0


def test_an_entry_stores_the_bytes_of_its_segments_text() -> None:
    assert cm.entry_bytes(_entry(Op.WRITE, text="naïve")) == 6
    assert cm.entry_bytes(_entry(Op.DELETE, 3)) == 0


def test_a_split_keeps_the_total_in_proportion_to_the_weights() -> None:
    assert cm.split(100, {1: 3, 2: 1}) == {1: 75, 2: 25}
    assert cm.split(10, {3: 1, 1: 1, 2: 1}) == {1: 4, 2: 3, 3: 3}
    # No chunk on the shard: evenly.
    assert cm.split(7, {1: 0, 2: 0}) == {1: 4, 2: 3}
    assert cm.split(5, {}) == {}
    parts = cm.split(1_000_003, {1: 7, 2: 13, 3: 1, 4: 0})
    assert sum(parts.values()) == 1_000_003 and parts[4] == 0


def test_a_statement_tag_lists_its_namespaces() -> None:
    assert cm.named_namespaces("3,1,3") == [1, 3]
    assert cm.named_namespaces("") == cm.named_namespaces("1,x") == []


def test_the_quota_check_refuses_what_adds_past_a_limit_deletions_first_then_in_order() -> None:
    """Each refusal names the unit it would pass, each entry checked against the usage plus
    what the admitted entries before it add, a deletion's given-back document first."""
    limits = cm.Limits(documents=10, stored_bytes=100, written_bytes_per_hour=50)
    usage = cm.Usage(documents=9, stored_bytes=90, written_bytes=30)
    adds = [
        (1, 5),  # the ninth document once the deletion below gave one back: admitted
        (1, 1),  # the tenth, admitted
        None,  # refused already
        (-1, 0),  # a deletion, admitted whatever the org holds, counted first
        (0, 6),  # a new version past the stored bytes: 90 + 5 + 1 + 6
        (0, 0),  # a metadata change
        (1, 5),  # the eleventh, refused
    ]
    refused = cm.past_quota(usage, limits, adds)
    assert refused == {4: Refusal.QUOTA_STORED_BYTES, 6: Refusal.QUOTA_DOCUMENTS}
    # Usage 10 of 11: two additions before the deletion that makes room for one fit.
    at_limit = cm.Usage(documents=10), cm.Limits(documents=11)
    assert cm.past_quota(*at_limit, [(1, 0), (1, 0), (-1, 0)]) == {}
    # The hour's written bytes: 30 + 15 fits, 5 more passes 50.
    rate = cm.past_quota(cm.Usage(written_bytes=30), limits, [(0, 15), (0, 6), (0, 5)])
    assert rate == {1: Refusal.QUOTA_WRITTEN_BYTES}
    assert cm.past_quota(usage, cm.Limits(), [(100, 10**9)]) == {}


def _ddl(table: str) -> str:
    """A content shard table as the shards create it, less the settings that hold the
    migration runner's placeholder."""
    return content_schema.tables()[table].render().split("\nSETTINGS ")[0]


def _metering(*rows: tuple[Any, ...]) -> str:
    """`metering` rows as (org_id, ns_id, hour, metric, value)."""
    values = ", ".join(
        f"({o}, {n}, '{h:%Y-%m-%d %H:%M:%S}', '{m}', {v}, 'acme', 'docs')" for o, n, h, m, v in rows
    )
    return (
        f"INSERT INTO metering (org_id, ns_id, hour, metric, value, org, namespace) VALUES {values}"
    )


def _usage_params(written_hour: datetime, ns_ids: list[int]) -> dict[str, Any]:
    return {
        "org_id": 5,
        "ns_ids": ns_ids,
        "count_hour": store.COUNT_HOUR,
        "documents": cm.DOCUMENTS,
        "stored": cm.STORED_BYTES,
        "stored_marker": cm.marker(cm.STORED_BYTES),
        "written": cm.WRITTEN_BYTES,
        "written_hour": written_hour.replace(tzinfo=None),
    }


@pytest.mark.skipif(clickhouse_local.CLICKHOUSE is None, reason="needs the clickhouse binary")
def test_the_quota_read_sums_the_running_count_and_reads_bytes_of_one_hour() -> None:
    """Documents are a running count, every delta under one hour, so a namespace that grows
    by 3 three times holds 9. Stored bytes are a level: the read takes each namespace's at
    the shard's newest metered hour of them. Written bytes are the given hour's. A
    namespace the org no longer holds there is not read."""
    h1, h2 = HOUR + timedelta(hours=1), HOUR + timedelta(hours=2)
    count = store.COUNT_HOUR
    rows = [
        *((5, 1, count, cm.DOCUMENTS, 3) for _ in range(3)),
        (5, 2, count, cm.DOCUMENTS, 4),
        (5, 2, count, cm.DOCUMENTS, -1),
        (5, 1, h1, cm.STORED_BYTES, 100),
        (5, 1, h2, cm.STORED_BYTES, 160),
        (5, 2, h1, cm.STORED_BYTES, 70),
        (5, 1, h1, cm.WRITTEN_BYTES, 40),
        (5, 1, h2, cm.WRITTEN_BYTES, 70),
        (5, 1, h1, cm.SEARCH_CPU, 999),
        (5, 3, count, cm.DOCUMENTS, 8),
        (0, 0, h1, cm.marker(cm.STORED_BYTES), 1),
        (0, 0, h2, cm.marker(cm.STORED_BYTES), 1),
        # Another org's rows on the shard.
        (6, 1, count, cm.DOCUMENTS, 50),
        (6, 1, h2, cm.STORED_BYTES, 5000),
    ]
    # Each row its own insert, as batches and passes write them.
    setup = [_ddl("metering"), *(_metering(r) for r in rows)]
    found = clickhouse_local.run(setup, store._USAGE, _usage_params(h1, [1, 2]))
    by_ns = {
        int(r["ns_id"]): (int(r["documents"]), int(r["stored_bytes"]), int(r["written_bytes"]))
        for r in found
    }
    assert by_ns == {1: (9, 160, 40), 2: (3, 0, 0)}
    # The documents quota trips once the count reaches it, though no delta comes near.
    usage = cm.Usage(documents=sum(d for d, _, _ in by_ns.values()))
    refused = cm.past_quota(usage, cm.Limits(documents=13), [(1, 0), (1, 0)])
    assert refused == {1: Refusal.QUOTA_DOCUMENTS}


def _heads(*rows: tuple[int, bytes, int, int, str]) -> str:
    """`heads` rows as (ns_id, doc_key, content_version, head_version, state) of org 5."""
    values = ", ".join(
        f"(5, {ns}, unhex('{key.hex()}'), {cv}, {hv}, '{state}')" for ns, key, cv, hv, state in rows
    )
    return (
        "INSERT INTO heads (org_id, ns_id, doc_key, content_version, head_version, state) "
        f"VALUES {values}"
    )


A, B, C = (doc_address(f"doc://{n}") for n in "abc")


@pytest.mark.skipif(clickhouse_local.CLICKHOUSE is None, reason="needs the clickhouse binary")
def test_the_documents_recount_counts_live_versions_beside_their_running_count() -> None:
    count = store.COUNT_HOUR
    setup = [
        _ddl("heads"),
        _ddl("metering"),
        # A: a version superseded by a live one; B: deleted; C: live, then erased.
        _heads((1, A, 1, 1, "live"), (1, B, 1, 1, "live"), (1, C, 1, 1, "live")),
        _heads((1, A, 1, 2, "superseded"), (1, A, 2, 2, "live"), (1, B, 1, 2, "deleted")),
        _heads((1, C, 1, 3, "erased"), (2, A, 1, 1, "live")),
        _metering((5, 1, count, cm.DOCUMENTS, 3), (5, 1, count, cm.DOCUMENTS, -1)),
        # A usage row of the measure is not the count.
        _metering((5, 1, HOUR, cm.DOCUMENTS, 7)),
    ]
    params = {"org_id": 5, "ns_id": 1, "count_hour": count, "metric": cm.DOCUMENTS}
    [row] = clickhouse_local.run(setup, postings_store._DOCUMENTS, params)
    assert (int(row["found"]), int(row["counted"])) == (1, 2)


def _chunks(table: str, *rows: tuple[bytes, int, int], model: str = "") -> str:
    """`segments`, `vectors` or `embed_queue` rows of namespace 1 of org 5, as (doc_key,
    content_version, chunk), under `model` for the last two."""
    named = ", model" if model else ""
    values = ", ".join(
        f"(5, 1, unhex('{key.hex()}'), {cv}, {chunk}{f", '{model}'" if model else ''})"
        for key, cv, chunk in rows
    )
    columns = f"org_id, ns_id, doc_key, content_version, chunk{named}"
    return f"INSERT INTO {table} ({columns}) VALUES {values}"


@pytest.mark.skipif(clickhouse_local.CLICKHOUSE is None, reason="needs the clickhouse binary")
def test_the_unembedded_recount_counts_live_chunks_without_a_vector_and_queued_ones() -> None:
    """A's live version has three chunks, one with a vector under `m1` and one under `m2`
    alone; B's version is deleted, so its chunk counts nothing; the queue holds a chunk. The
    state read, by key, reads the running count and whether a chunk is queued."""
    metric = unembedded_metric("m1")
    count = store.COUNT_HOUR
    setup = [
        _ddl("heads"),
        _ddl("metering"),
        _ddl("segments"),
        _ddl("vectors"),
        _ddl("embed_queue"),
        _heads((1, A, 2, 1, "live"), (1, B, 1, 1, "live")),
        _heads((1, B, 1, 2, "deleted")),
        _chunks("segments", (A, 2, 0), (A, 2, 1), (A, 2, 2), (B, 1, 0)),
        _chunks("vectors", (A, 2, 0), model="m1"),
        _chunks("vectors", (A, 2, 1), model="m2"),
        _chunks("embed_queue", (A, 2, 2), model="m1"),
        _metering((5, 1, count, metric, 4), (5, 1, count, metric, -1), (5, 2, count, metric, 9)),
    ]
    params = {"org_id": 5, "ns_id": 1, "model": "m1", "count_hour": count, "metric": metric}
    [row] = clickhouse_local.run(setup, postings_store._UNEMBEDDED, params)
    assert (int(row["found"]), int(row["counted"]), int(row["queued"])) == (2, 3, 1)
    assert int(row["at_ms"]) > 0
    [state] = clickhouse_local.run(setup, postings_store._UNEMBEDDED_STATE, params)
    assert (int(state["counted"]), int(state["queued"])) == (3, 1)
    [state] = clickhouse_local.run(
        setup, postings_store._UNEMBEDDED_STATE, {**params, "model": "m2"}
    )
    assert int(state["queued"]) == 0


@pytest.mark.skipif(clickhouse_local.CLICKHOUSE is None, reason="needs the clickhouse binary")
def test_each_namespace_gets_its_row_share_of_every_parts_bytes() -> None:
    """Two orgs' rows in three parts of `metering` (the worker's own table among those it
    meters): the namespaces' bytes sum to the parts', each part's split by rows."""
    setup = [
        _ddl("metering"),
        _ddl("heads"),
        _metering(*((5, 1, HOUR, f"m{i}", i + 1) for i in range(30))),
        _metering(*((5, 2, HOUR, f"m{i}", i + 1) for i in range(10)), (6, 1, HOUR, "m", 1)),
        _metering((6, 1, HOUR + timedelta(hours=1), "m", 1)),
    ]
    tables = clickhouse_local.run(setup, store._TABLES)
    # `heads` holds no row.
    assert [r["name"] for r in tables] == ["metering"]
    found = clickhouse_local.run(setup, store._table_bytes_sql("metering"), {"table": "metering"})
    shares = {(int(r["org_id"]), int(r["ns_id"])): (int(r["rows"]), int(r["bytes"])) for r in found}
    [parts] = clickhouse_local.run(
        setup,
        "SELECT sum(bytes_on_disk) AS b FROM system.parts "
        "WHERE database = currentDatabase() AND table = 'metering' AND active",
    )
    assert {k: rows for k, (rows, _) in shares.items()} == {(5, 1): 30, (5, 2): 10, (6, 1): 2}
    assert abs(sum(b for _, b in shares.values()) - int(parts["b"])) <= len(shares)
    assert shares[(5, 1)][1] > shares[(5, 2)][1] > 0


def _spaces(*placed: tuple[int, int, str, str]) -> Any:
    rows = [store.Placed(o, n, state, org, f"docs-{n}") for o, n, state, org in placed]
    return app._namespaces(rows, refused=["held"])


def test_search_hours_start_after_the_last_metered_one_and_wait_for_the_log(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "content_metering_log_lag_seconds", 300)
    monkeypatch.setattr(settings, "content_metering_backfill_hours", 3)
    now = HOUR + timedelta(minutes=4)
    # 10:04, with the log 5 minutes behind: 08:00 is the newest full hour it holds.
    assert app.search_hours(None, now) == [HOUR - timedelta(hours=h) for h in (4, 3, 2)]
    assert app.search_hours(HOUR - timedelta(hours=3), now) == [HOUR - timedelta(hours=2)]
    assert app.search_hours(HOUR - timedelta(hours=2), now) == []
    # A shard metered long ago catches up the backfill's hours at most.
    later = HOUR + timedelta(hours=9)
    assert len(app.search_hours(HOUR - timedelta(hours=2), later)) == 3
    # A naive hour, as the driver reads one, is UTC.
    naive = (HOUR - timedelta(hours=3)).replace(tzinfo=None)
    assert app.search_hours(naive, now) == [HOUR - timedelta(hours=2)]


def test_stored_rows_meter_each_namespace_of_an_org_that_takes_work() -> None:
    """One row a namespace and hour, its bytes in every table summed."""
    spaces = _spaces((5, 1, "active", "acme"), (5, 2, "dropping", "acme"), (6, 1, "active", "held"))
    shares = {
        "segments": [store.TableShare(5, 1, 10, 800), store.TableShare(5, 2, 1, 80)],
        "vectors": [store.TableShare(5, 1, 10, 300), store.TableShare(6, 1, 3, 30)],
    }
    rows = app.stored_rows(shares, spaces, HOUR)
    assert [(r["ns_id"], r["metric"], r["value"]) for r in rows] == [(1, cm.STORED_BYTES, 1100)]
    assert rows[0]["namespace"] == "docs-1" and rows[0]["hour"] == HOUR.replace(tzinfo=None)


def test_chunk_rows_count_each_metered_namespaces_segments_rows() -> None:
    spaces = _spaces((5, 1, "active", "acme"), (5, 2, "dropping", "acme"), (5, 3, "active", "acme"))
    segments = [
        store.TableShare(5, 2, 7, 70),
        store.TableShare(5, 1, 10, 800),
        store.TableShare(5, 3, 0, 0),
    ]
    rows = app.chunk_rows(segments, spaces, HOUR)
    assert [(r["ns_id"], r["metric"], r["value"]) for r in rows] == [(1, cm.CHUNKS, 10)]
    assert (rows[0]["org"], rows[0]["hour"]) == ("acme", HOUR.replace(tzinfo=None))


def test_the_shards_load_counts_every_tables_rows() -> None:
    """The stored total counts the namespaces not metered and the worker's own rows too."""
    shares = {
        "segments": [store.TableShare(5, 1, 10, 800), store.TableShare(6, 1, 3, 30)],
        "metering": [store.TableShare(0, 0, 4, 9)],
    }
    assert app.shard_load(shares, written=120, search_cpu=0, hour=HOUR) == Load(HOUR, 839, 120)


@pytest.mark.skipif(clickhouse_local.CLICKHOUSE is None, reason="needs the clickhouse binary")
def test_the_shards_usage_reads_the_hours_writes_and_the_newest_metered_cpu() -> None:
    """Written bytes of the given hour over every namespace; search CPU of the newest hour
    its marker names, an older hour's left out; the shard's own rows left out."""
    h1, h2 = HOUR + timedelta(hours=1), HOUR + timedelta(hours=2)
    rows = [
        (5, 1, h1, cm.WRITTEN_BYTES, 40),
        (6, 1, h1, cm.WRITTEN_BYTES, 2),
        (5, 1, h2, cm.WRITTEN_BYTES, 1000),
        (5, 1, HOUR, cm.SEARCH_CPU, 900),
        (5, 1, h1, cm.SEARCH_CPU, 30),
        (6, 1, h1, cm.SEARCH_CPU, 5),
        (0, 0, HOUR, cm.marker(cm.SEARCH_CPU), 1),
        (0, 0, h1, cm.marker(cm.SEARCH_CPU), 1),
        (0, 0, h1, cm.WRITTEN_BYTES, 77),
    ]
    setup = [_ddl("metering"), *(_metering(r) for r in rows)]
    params = {
        "cpu_marker": cm.marker(cm.SEARCH_CPU),
        "written": cm.WRITTEN_BYTES,
        "cpu": cm.SEARCH_CPU,
        "written_hour": h1.replace(tzinfo=None),
    }
    [found] = clickhouse_local.run(setup, store._SHARD_USAGE, params)
    assert (int(found["written_bytes"]), int(found["search_cpu_us"])) == (42, 35)
    # No hour metered and none written: nothing.
    [empty] = clickhouse_local.run([_ddl("metering")], store._SHARD_USAGE, params)
    assert (int(empty["written_bytes"]), int(empty["search_cpu_us"])) == (0, 0)


@pytest.mark.skipif(clickhouse_local.CLICKHOUSE is None, reason="needs the clickhouse binary")
def test_a_namespaces_chunks_are_summed_at_the_newest_hour_of_stored_bytes() -> None:
    h1, h2 = HOUR + timedelta(hours=1), HOUR + timedelta(hours=2)
    rows = [
        (5, 1, h1, cm.CHUNKS, 100),
        (5, 1, h2, cm.CHUNKS, 120),
        (5, 2, h2, cm.CHUNKS, 30),
        (5, 2, h2, cm.STORED_BYTES, 9000),
        (0, 0, h1, cm.marker(cm.STORED_BYTES), 1),
        (0, 0, h2, cm.marker(cm.STORED_BYTES), 1),
    ]
    setup = [_ddl("metering"), *(_metering(r) for r in rows)]
    params = {"stored_marker": cm.marker(cm.STORED_BYTES), "chunks": cm.CHUNKS}
    found = clickhouse_local.run(setup, store._NAMESPACE_CHUNKS, params)
    assert sorted((r["org"], r["namespace"], int(r["chunks"])) for r in found) == [
        ("acme", "docs", 30),
        ("acme", "docs", 120),
    ]


def test_search_rows_split_each_statements_cpu_over_the_namespaces_it_read() -> None:
    """To the org of its quota key: all of it to the one namespace its tag names, split by
    chunks over several, and over every one of the org's namespaces on the shard when its
    tag is empty, as under the private-work rule, or names none of them there. An org with
    no namespace on the shard, or one that takes no work, is metered nothing."""
    spaces = _spaces(
        (5, 1, "active", "acme"),
        (5, 2, "active", "acme"),
        (5, 3, "draining", "acme"),
        (6, 1, "active", "held"),
    )
    chunks = {(5, 1): 300, (5, 2): 100, (5, 3): 0}
    found = [
        store.SearchCpu("acme", "2", 1_000),
        store.SearchCpu("acme", "1,2", 4_000),
        store.SearchCpu("acme", "", 800),
        store.SearchCpu("acme", "9", 400),
        store.SearchCpu("held", "1", 7_000),
        store.SearchCpu("other", "1", 7_000),
    ]
    rows = app.search_rows(found, chunks, spaces, HOUR)
    cpu = {r["ns_id"]: r["value"] for r in rows}
    # 2: 1,000 + 1,000 of 4,000 + 200 of 800 + 100 of 400; 1: 3,000 + 600 + 300.
    assert cpu == {1: 3_900, 2: 2_300}
    assert sum(cpu.values()) == 1_000 + 4_000 + 800 + 400
    assert {r["metric"] for r in rows} == {cm.SEARCH_CPU}


class Shard:
    """A content shard as the metering worker reads and writes it."""

    def __init__(self) -> None:
        self.marked: dict[str, datetime] = {}
        self.placed = [store.Placed(5, 1, "active", "acme", "docs-1")]
        self.shares = {"segments": [store.TableShare(5, 1, 4, 400)]}
        self.cpu = [store.SearchCpu("acme", "", 50)]
        # The tables whose bytes cannot be read.
        self.failing: set[str] = set()
        self.reads: list[tuple[Any, ...]] = []
        self.inserts: list[tuple[list[dict[str, Any]], str]] = []
        # What the shard's namespaces wrote in an hour and its newest hour's search CPU, and
        # the hours their reads named.
        self.usage = (0, 0)
        self.usage_hours: list[datetime] = []
        # The totals recorded on the shard's row, and whether the record fails.
        self.loads: list[tuple[int, Load]] = []
        self.record_fails = False

    async def markers(self, c: Any) -> dict[str, datetime]:
        return dict(self.marked)

    async def placements(self, c: Any) -> list[store.Placed]:
        return self.placed

    async def tables(self, c: Any) -> list[str]:
        self.reads.append(("tables",))
        return sorted(self.shares)

    async def table_shares(self, c: Any, table: str) -> list[store.TableShare]:
        self.reads.append(("shares", table, ch.statement_timeout_var.get()))
        if table in self.failing:
            raise TimeoutError("read past its bound")
        return self.shares.get(table, [])

    async def search_cpu(self, c: Any, db: str, lo: datetime, hi: datetime) -> Any:
        assert (c, db, hi - lo) == ("search", "shard_3", timedelta(hours=1))
        self.reads.append(("cpu", lo))
        return self.cpu

    async def shard_usage(self, c: Any, written_hour: datetime) -> tuple[int, int]:
        assert c == "writer"
        self.usage_hours.append(written_hour)
        return self.usage

    async def record_load(self, shard: int, load: Load) -> None:
        if self.record_fails:
            raise RuntimeError("Postgres down")
        self.loads.append((shard, load))

    async def insert(self, c: Any, rows: list[dict[str, Any]], token: str) -> None:
        ch._check_attempt()
        assert c == "writer"
        self.inserts.append((rows, token))
        for r in rows:
            if r["org_id"] == 0:
                measure = r["metric"].removeprefix(cm.MARKER_PREFIX)
                self.marked[measure] = r["hour"]


@pytest.fixture
def shard(monkeypatch: pytest.MonkeyPatch) -> Iterator[Shard]:
    s = Shard()
    names = (
        "markers",
        "placements",
        "tables",
        "table_shares",
        "search_cpu",
        "shard_usage",
        "insert",
    )
    for name in names:
        monkeypatch.setattr(store, name, getattr(s, name))

    async def writer(shard: int) -> str:
        return "writer"

    async def search(shard: int) -> str:
        return "search"

    async def get_shard(shard: int) -> Any:
        return SimpleNamespace(database=f"shard_{shard}")

    async def refused() -> list[str]:
        return []

    monkeypatch.setattr(app.content_directory, "writer_client", writer)
    monkeypatch.setattr(app.content_directory, "search_client", search)
    monkeypatch.setattr(app.content_directory, "get_shard", get_shard)
    monkeypatch.setattr(app.content_directory, "record_load", s.record_load)
    monkeypatch.setattr(app.org_registry, "work_refused", refused)
    monkeypatch.setattr(settings, "content_metering_log_lag_seconds", 300)
    monkeypatch.setattr(settings, "content_metering_backfill_hours", 2)
    monkeypatch.setattr(settings, "content_metering_scan_seconds", 120)
    app._stored_failed.clear()
    app._stored_read.clear()
    yield s
    app._stored_failed.clear()
    app._stored_read.clear()


def _now(monkeypatch: pytest.MonkeyPatch, at: datetime) -> None:
    monkeypatch.setattr(app, "utc_now", lambda: at)


async def test_a_pass_meters_each_due_hour_once_with_its_marker(
    shard: Shard, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each due hour of search CPU, then the hour's stored bytes with the namespaces' chunks,
    each in one insert with its marker under its own token, the chunks the CPU split read
    reused for the stored bytes, then the shard's totals recorded; a later pass in the same
    hour meters nothing and is idle; the next hour's reads the chunks the CPU split needs
    and every table's bytes, each within the scan bound."""
    _now(monkeypatch, HOUR + timedelta(minutes=10))
    shard.usage = (70, 50)
    result = await app.meter([3])
    assert (result.shards, result.stored_hours, result.search_hours) == (1, 1, 2)
    metrics = [[r["metric"] for r in rows] for rows, _ in shard.inserts]
    assert metrics == [
        [cm.SEARCH_CPU, cm.marker(cm.SEARCH_CPU)],
        [cm.SEARCH_CPU, cm.marker(cm.SEARCH_CPU)],
        [cm.STORED_BYTES, cm.CHUNKS, cm.marker(cm.STORED_BYTES)],
    ]
    stored = {r["metric"]: r["value"] for r in shard.inserts[2][0]}
    assert (stored[cm.STORED_BYTES], stored[cm.CHUNKS]) == (400, 4)
    assert shard.loads == [(3, Load(HOUR, 400, 70, 50))]
    # The writes read are the hour's before the stored bytes'.
    assert shard.usage_hours == [HOUR - timedelta(hours=1)]
    tokens = [token for _, token in shard.inserts]
    assert len(set(tokens)) == 3 and all(t.startswith("metering:") for t in tokens)
    hours = [HOUR - timedelta(hours=2), HOUR - timedelta(hours=1)]
    assert shard.reads == [
        ("shares", "segments", 120),
        *(("cpu", h) for h in hours),
        ("tables",),
    ]
    shard.inserts.clear()
    shard.reads.clear()
    ctx = app.pass_context.begin("content_metering")
    try:
        result = await app.meter([3])
    finally:
        app.pass_context.clear()
    assert shard.inserts == [] and shard.reads == [] and ctx.idle
    # Past the next hour's log lag: the CPU of the hour before and its stored bytes.
    _now(monkeypatch, HOUR + timedelta(hours=1, minutes=6))
    await app.meter([3])
    assert [token for _, token in shard.inserts] == [
        app._token(3, cm.SEARCH_CPU, HOUR),
        app._token(3, cm.STORED_BYTES, HOUR + timedelta(hours=1)),
    ]
    shard.inserts.clear()
    shard.reads.clear()
    # Stored bytes metered, no CPU hour due: the stored bytes alone, each table's read
    # within the scan bound.
    shard.shares["heads"] = [store.TableShare(5, 1, 1, 10)]
    shard.marked[cm.SEARCH_CPU] = HOUR + timedelta(hours=1)
    _now(monkeypatch, HOUR + timedelta(hours=2, minutes=1))
    await app.meter([3])
    assert shard.reads == [("tables",), ("shares", "heads", 120), ("shares", "segments", 120)]
    [(rows, _)] = shard.inserts
    assert rows[0]["value"] == 410


async def test_a_pass_with_too_little_time_for_a_read_leaves_the_hour_due(
    shard: Shard, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A table's read starts only while the pass has the scan bound left, so a pass the
    shards before ate leaves the hour's stored bytes to the next pass and fails nothing."""
    shard.marked[cm.SEARCH_CPU] = HOUR - timedelta(hours=1)
    _now(monkeypatch, HOUR + timedelta(minutes=10))
    monkeypatch.setattr(app.pass_context, "time_left", lambda: 119.5)
    ctx = app.pass_context.begin("content_metering")
    try:
        result = await app.meter([3])
    finally:
        app.pass_context.clear()
    assert shard.reads == [("tables",)] and shard.inserts == []
    assert (result.shards, result.stored_hours, ctx.count) == (1, 0, 0)
    assert app._stored_failed == {} and json.loads(ctx.cursor) == {"cut": 3}
    _now(monkeypatch, HOUR + timedelta(minutes=15))
    monkeypatch.setattr(app.pass_context, "time_left", lambda: 900.0)
    result = await app.meter([3])
    assert result.stored_hours == 1 and shard.reads[-1] == ("shares", "segments", 120)


async def test_a_shard_whose_reads_take_longer_than_a_pass_is_metered_over_several(
    shard: Shard, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A pass that runs out of time keeps the tables it read for the next pass in the hour,
    which reads only the rest: each table is read once in the hour, and the hour's level
    sums them all. What a cut pass read is not kept into the next hour."""
    shard.marked[cm.SEARCH_CPU] = HOUR + timedelta(hours=5)
    for table, n in (("heads", 1), ("postings", 2), ("vectors", 3)):
        shard.shares[table] = [store.TableShare(5, 1, n, n * 100)]
    left = [0.0]
    table_shares = store.table_shares

    async def slow(c: Any, table: str) -> list[store.TableShare]:
        left[0] -= 100  # each read takes 100 of the pass's seconds
        return await table_shares(c, table)

    monkeypatch.setattr(store, "table_shares", slow)
    monkeypatch.setattr(app.pass_context, "time_left", lambda: left[0])

    async def run_pass(at: datetime) -> app.Result:
        _now(monkeypatch, at)
        left[0] = 250.0
        app.pass_context.begin("content_metering")
        try:
            return await app.meter([3])
        finally:
            app.pass_context.clear()

    assert (await run_pass(HOUR + timedelta(minutes=10))).stored_hours == 0
    assert shard.inserts == []
    assert (await run_pass(HOUR + timedelta(minutes=20))).stored_hours == 1
    tables = ["heads", "postings", "segments", "vectors"]
    assert [r[1] for r in shard.reads if r[0] == "shares"] == tables
    [(rows, _)] = shard.inserts
    assert rows[0]["value"] == 100 + 200 + 400 + 300
    shard.reads.clear()
    await run_pass(HOUR + timedelta(hours=1, minutes=55))
    await run_pass(HOUR + timedelta(hours=2, minutes=5))
    assert [r[1] for r in shard.reads if r[0] == "shares"] == tables[:2] * 2


async def test_a_pass_short_of_time_for_the_chunks_read_leaves_the_search_hours_due(
    shard: Shard, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The chunks read the search CPU split needs starts only with the scan bound left, so a
    pass short of it writes no hour split evenly for want of time: its hours wait for the
    next pass, which splits them by chunks."""
    shard.placed.append(store.Placed(5, 2, "active", "acme", "docs-2"))
    shard.shares["segments"] = [store.TableShare(5, 1, 90, 900), store.TableShare(5, 2, 10, 100)]
    shard.cpu = [store.SearchCpu("acme", "", 1_000)]
    shard.marked[cm.STORED_BYTES] = HOUR
    _now(monkeypatch, HOUR + timedelta(minutes=10))
    monkeypatch.setattr(app.pass_context, "time_left", lambda: 5.0)
    ctx = app.pass_context.begin("content_metering")
    try:
        result = await app.meter([3])
    finally:
        app.pass_context.clear()
    assert shard.reads == [] and shard.inserts == [] and result.search_hours == 0
    assert json.loads(ctx.cursor) == {"cut": 3}
    monkeypatch.setattr(app.pass_context, "time_left", lambda: 900.0)
    assert (await app.meter([3])).search_hours == 2
    cpu = [r for rows, _ in shard.inserts for r in rows if r["metric"] == cm.SEARCH_CPU]
    assert [(r["ns_id"], r["value"]) for r in cpu] == [(1, 900), (2, 100)] * 2


async def test_a_pass_starts_after_the_shard_the_last_one_ran_out_of_time_on(
    shard: Shard, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A shard whose stored bytes take longer than a pass is metered last in the next, so
    the shards after it are not left unmetered pass after pass."""
    seen: list[int] = []
    short = {2, 3}

    async def meter_shard(s: int, refused: Any, result: app.Result) -> bool:
        seen.append(s)
        return s not in short

    monkeypatch.setattr(app, "meter_shard", meter_shard)
    ctx = app.pass_context.begin("content_metering")
    try:
        await app.meter([1, 2, 3, 4])
    finally:
        app.pass_context.clear()
    # The first shard the pass ran out of time on.
    assert seen == [1, 2, 3, 4] and json.loads(ctx.cursor) == {"cut": 2}
    seen.clear()
    short = set()
    ctx = app.pass_context.begin("content_metering", resume_cursor=ctx.cursor)
    try:
        await app.meter([1, 2, 3, 4])
    finally:
        app.pass_context.clear()
    # A pass that ran out of time on none leaves the cursor as it found it.
    assert seen == [3, 4, 1, 2] and ctx.cursor == ""


async def test_a_pass_with_no_shards_named_walks_the_shards_no_restore_replaced(
    shard: Shard, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A shard a whole shard's restore replaced is never metered: its namespaces serve from
    the shard it was restored into, which meters them."""
    seen: list[int] = []

    async def serving_shards() -> list[int]:
        return [1, 4]

    async def meter_shard(s: int, refused: Any, result: app.Result) -> bool:
        seen.append(s)
        return True

    monkeypatch.setattr(app.content_directory, "serving_shards", serving_shards)
    monkeypatch.setattr(app, "meter_shard", meter_shard)
    assert (await app.meter()).shards == 2
    assert seen == [1, 4]


def test_a_pass_has_time_for_the_longest_table_read() -> None:
    """The largest scan bound is below the deadline of a pass at the shortest interval, so a
    pass that meters stored bytes first always starts its reads."""
    fields = type(settings).model_fields
    [scan] = [m.le for m in fields["content_metering_scan_seconds"].metadata if isinstance(m, Le)]
    interval = fields["content_metering_interval_seconds"].metadata
    [shortest] = [m.ge for m in interval if isinstance(m, Ge)]
    assert scan < default_max_pass_seconds(shortest)


async def test_search_cpu_is_metered_whatever_the_stored_bytes_read_does(
    shard: Shard, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A table too large for its read fails the hour's stored bytes, which this process
    tries again the next hour, not every pass; the search CPU is metered all the same, split
    evenly while the chunks cannot be read."""
    shard.placed.append(store.Placed(5, 2, "active", "acme", "docs-2"))
    shard.shares["postings"] = [store.TableShare(5, 1, 9, 900)]
    shard.failing = {"postings", "segments"}
    _now(monkeypatch, HOUR + timedelta(minutes=10))
    ctx = app.pass_context.begin("content_metering")
    try:
        result = await app.meter([3])
    finally:
        app.pass_context.clear()
    assert (result.search_hours, result.stored_hours, ctx.count) == (2, 0, 1)
    cpu = [r for rows, _ in shard.inserts for r in rows if r["metric"] == cm.SEARCH_CPU]
    assert [(r["ns_id"], r["value"]) for r in cpu] == [(1, 25), (2, 25)] * 2
    assert cm.STORED_BYTES not in shard.marked
    # A later pass in the hour tries nothing; the next hour's tries again.
    shard.reads.clear()
    _now(monkeypatch, HOUR + timedelta(minutes=20))
    await app.meter([3])
    assert shard.reads == []
    shard.failing = set()
    _now(monkeypatch, HOUR + timedelta(hours=1, minutes=1))
    result = await app.meter([3])
    assert result.stored_hours == 1 and cm.STORED_BYTES in shard.marked


async def test_stored_bytes_are_metered_whatever_the_search_cpu_read_does(
    shard: Shard, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A query log that cannot be read leaves its hours due for the next pass, and the
    hour's stored bytes are metered all the same."""

    async def unread(c: Any, db: str, lo: datetime, hi: datetime) -> Any:
        raise RuntimeError("query log unread")

    monkeypatch.setattr(store, "search_cpu", unread)
    _now(monkeypatch, HOUR + timedelta(minutes=10))
    ctx = app.pass_context.begin("content_metering")
    try:
        result = await app.meter([3])
    finally:
        app.pass_context.clear()
    assert (result.shards, result.search_hours, result.stored_hours, ctx.count) == (0, 0, 1, 1)
    assert cm.SEARCH_CPU not in shard.marked and cm.STORED_BYTES in shard.marked


async def test_a_record_that_fails_keeps_the_hours_rows_and_waits_for_the_next_hour(
    shard: Shard, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The quota's rows go in first; a record that fails is noted, and placement reads the
    last hour's totals until the next hour's are recorded."""
    _now(monkeypatch, HOUR + timedelta(minutes=10))
    shard.record_fails = True
    ctx = app.pass_context.begin("content_metering")
    try:
        result = await app.meter([3])
    finally:
        app.pass_context.clear()
    assert (result.shards, result.stored_hours, ctx.count) == (0, 1, 1)
    assert cm.STORED_BYTES in shard.marked and shard.loads == []
    shard.record_fails = False
    await app.meter([3])
    assert shard.loads == []
    _now(monkeypatch, HOUR + timedelta(hours=1, minutes=10))
    await app.meter([3])
    assert shard.loads == [(3, Load(HOUR + timedelta(hours=1), 400))]


async def test_one_shard_failing_leaves_the_others_metered(
    shard: Shard, monkeypatch: pytest.MonkeyPatch
) -> None:
    _now(monkeypatch, HOUR + timedelta(minutes=10))
    writer = app.content_directory.writer_client

    async def down_or_up(s: int) -> Any:
        if s == 1:
            raise RuntimeError("shard down")
        return await writer(s)

    monkeypatch.setattr(app.content_directory, "writer_client", down_or_up)
    ctx = app.pass_context.begin("content_metering")
    try:
        result = await app.meter([1, 3])
    finally:
        app.pass_context.clear()
    assert (result.shards, result.stored_hours, result.search_hours) == (1, 1, 2)
    assert ctx.count == 1 and not ctx.idle


@dataclass
class Quotas:
    """The quota reads: each org read, the usage each returns, and the module's clock."""

    reads: list[str]
    clock: ManualClock
    usage: cm.Usage = cm.Usage(documents=10, stored_bytes=100)
    failing: bool = False


@pytest.fixture
def quotas(monkeypatch: pytest.MonkeyPatch) -> Iterator[Quotas]:
    content_quotas._orgs.clear()
    org_quota.reset()
    q = Quotas([], ManualClock(t=1000.0))

    async def read(org: str, hour: datetime) -> cm.Usage:
        q.reads.append(org)
        if q.failing:
            raise RuntimeError("shard down")
        return q.usage

    monkeypatch.setattr(content_quotas, "read", read)
    monkeypatch.setattr(content_quotas, "time", SimpleNamespace(monotonic=q.clock))
    monkeypatch.setattr(settings, "content_quota_read_seconds", 3600.0)
    monkeypatch.setattr(settings, "content_quota_retry_seconds", 60.0)
    yield q
    content_quotas._orgs.clear()
    org_quota.reset()


def _committed(documents: int, wrote: int) -> None:
    """A batch of acme's that committed with no read landing while it did."""
    content_quotas.committed("acme", documents, wrote, read_before=content_quotas.last_read("acme"))


async def test_an_orgs_usage_is_read_once_an_hour_and_a_batch_never_waits_for_it(
    quotas: Quotas,
) -> None:
    """A bucket's start waits for the read; the batches check what it read, with no read of
    their own until it is an hour old, when one starts the next read and checks the last."""
    org_quota.set_limit("acme", org_quota.DOCUMENTS, 12)
    write, delete = _entry(Op.WRITE, text="text"), _entry(Op.DELETE, 1)
    entries = [write, write, delete]
    await content_quotas.prime("acme")
    await content_quotas.prime("acme")
    assert quotas.reads == ["acme"]
    # An entry already refused is not counted: the eleventh document is admitted.
    assert content_quotas.refused("acme", entries, [Refusal.MOVED, None, None], {}) == {}
    _committed(1, 4)
    # Its batch counts: the twelfth fits, the thirteenth does not.
    assert content_quotas.refused("acme", entries, [None] * 3, {}) == {1: Refusal.QUOTA_DOCUMENTS}
    _committed(1, 4)
    assert quotas.reads == ["acme"]
    quotas.clock.advance(3600)
    quotas.usage = cm.Usage(documents=11)
    assert content_quotas.refused("acme", entries, [None] * 3, {}) == {
        0: Refusal.QUOTA_DOCUMENTS,
        1: Refusal.QUOTA_DOCUMENTS,
    }
    await asyncio.sleep(0)
    assert quotas.reads == ["acme", "acme"]
    assert content_quotas.refused("acme", entries, [None] * 3, {}) == {1: Refusal.QUOTA_DOCUMENTS}


async def test_what_the_batches_commit_counts_until_the_next_read(
    quotas: Quotas, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A batch checks the read plus what the batches before it committed, so one-document
    batches stop at the limit, and stored bytes stop at theirs, within the hour between
    reads. A check alone counts nothing, so a batch that fails leaves its retry checked as
    it was. A deletion gives its document back."""
    monkeypatch.setattr(settings, "content_org_max_bytes", 1_000)
    org_quota.set_limit("acme", org_quota.DOCUMENTS, 10)
    content_quotas.seed("acme", cm.Usage(documents=9, stored_bytes=900))
    write = [_entry(Op.WRITE, text="x" * 50)]
    # Checked twice, as a batch that fails and its retry are, and admitted both times.
    assert content_quotas.refused("acme", write, [None], {}) == {}
    assert content_quotas.refused("acme", write, [None], {}) == {}
    answers = []
    for _ in range(50):
        answers.append(content_quotas.refused("acme", write, [None], {}))
        if not answers[-1]:
            _committed(1, 50)
    assert answers[0] == {} and all(a == {0: Refusal.QUOTA_DOCUMENTS} for a in answers[1:])
    live = {KEY: [_stored(1, "live")]}
    assert content_quotas.refused("acme", [_entry(Op.DELETE, 1)], [None], live) == {}
    _committed(-1, 0)
    assert content_quotas.refused("acme", write, [None], {}) == {}
    _committed(1, 50)
    # 900 bytes read and two writes of 50 committed: the next write passes the 1,000.
    org_quota.set_limit("acme", org_quota.DOCUMENTS, 100)
    assert content_quotas.refused("acme", write, [None], {}) == {0: Refusal.QUOTA_STORED_BYTES}
    assert quotas.reads == []


async def test_a_shard_writes_call_is_refused_whole_by_what_it_adds_in_all(
    quotas: Quotas, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A call that takes the org past its documents limit is refused whole, adding what the
    whole call adds, as main's commit counts it; a deletion in it gives its document back,
    and the writer's batch, checking the same entries with the deletion last, admits them
    all. One past the stored bytes answers for its first entry that passes them. The check
    waits for a read that is due, but for a call that adds nothing, and refuses nothing
    while none landed."""
    monkeypatch.setattr(settings, "content_org_max_bytes", 1_000)
    org_quota.set_limit("acme", org_quota.DOCUMENTS, 11)
    write = _entry(Op.WRITE, text="x" * 50)
    with pytest.raises(QuotaExceededError) as refused:
        await content_quotas.refuse_call("acme", [write, write], {})
    assert quotas.reads == ["acme"]
    found = refused.value.extra
    assert (found["unit"], found["limit"], found["usage"], found["adding"]) == (
        "documents",
        11,
        10,
        2,
    )
    live = {KEY: [_stored(1, "live")]}
    new = [replace(write, source_uri=u) for u in ("doc://b", "doc://c")]
    delete = _entry(Op.DELETE, 1)
    await content_quotas.refuse_call("acme", [delete, *new], live)
    assert content_quotas.refused("acme", [*new, delete], [None] * 3, live) == {}
    await content_quotas.refuse_call("acme", [write], {})
    org_quota.set_limit("acme", org_quota.DOCUMENTS, 100)
    big = _entry(Op.WRITE, text="x" * 500)
    with pytest.raises(QuotaExceededError) as stored:
        await content_quotas.refuse_call("acme", [big, big], {})
    assert (stored.value.extra["unit"], stored.value.extra["adding"]) == ("stored_bytes", 500)
    assert quotas.reads == ["acme"]
    content_quotas._orgs.clear()
    # A bulk delete cannot be refused, so it waits for no read.
    await content_quotas.refuse_call("acme", [delete], live)
    assert quotas.reads == ["acme"]
    quotas.failing = True
    await content_quotas.refuse_call("acme", [big] * 3, {})


async def test_a_read_that_landed_while_a_batch_committed_gets_only_its_fall_in_documents(
    quotas: Quotas,
) -> None:
    """A read that lands after the batch took `last_read`, before its first insert, may
    count the batch already, so the batch adds no document or byte to it, and a deletion
    still takes its document off: either errs toward admitting. The next batch adds to it.
    A read's number names it also after its org left the cache and came back."""
    content_quotas.seed("acme", cm.Usage(documents=9))
    before = content_quotas.last_read("acme")
    quotas.usage = cm.Usage(documents=10, written_bytes=25)
    quotas.clock.advance(3600)
    await content_quotas.prime("acme")
    content_quotas.committed("acme", 1, 25, read_before=before)
    assert content_quotas._of("acme").usage == cm.Usage(documents=10, written_bytes=25)
    content_quotas.committed("acme", -1, 0, read_before=before)
    assert content_quotas._of("acme").usage == cm.Usage(documents=9, written_bytes=25)
    _committed(1, 25)
    assert content_quotas._of("acme").usage == cm.Usage(10, 25, 50)
    before = content_quotas.last_read("acme")
    content_quotas._orgs.clear()
    content_quotas.seed("acme", cm.Usage(documents=1))
    content_quotas.committed("acme", 1, 0, read_before=before)
    assert content_quotas._of("acme").usage == cm.Usage(documents=1)


async def test_the_written_bytes_count_the_current_hour(
    quotas: Quotas, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The rate quota counts what the org wrote in the current UTC hour, as read plus what
    the batches committed since; a new hour starts from what it commits."""
    monkeypatch.setattr(settings, "content_org_max_written_bytes_per_hour", 100)
    hour = [HOUR]
    monkeypatch.setattr(store, "this_hour", lambda: hour[0].replace(tzinfo=None))
    content_quotas.seed("acme", cm.Usage(written_bytes=40))
    write = [_entry(Op.WRITE, text="y" * 40)]
    assert content_quotas.refused("acme", write, [None], {}) == {}
    _committed(1, 40)
    assert content_quotas.refused("acme", write, [None], {}) == {0: Refusal.QUOTA_WRITTEN_BYTES}
    hour[0] = HOUR + timedelta(hours=1)
    assert content_quotas.refused("acme", write, [None], {}) == {}
    _committed(1, 40)
    _committed(1, 40)
    assert content_quotas.refused("acme", write, [None], {}) == {0: Refusal.QUOTA_WRITTEN_BYTES}
    assert content_quotas._of("acme").usage == cm.Usage(3, 120, 80)


async def test_an_org_never_read_is_checked_against_nothing_until_its_read_lands(
    quotas: Quotas,
) -> None:
    org_quota.set_limit("acme", org_quota.DOCUMENTS, 1)
    write = _entry(Op.WRITE, text="text")
    assert content_quotas.refused("acme", [write, write], [None, None], {}) == {}
    await asyncio.sleep(0)
    assert quotas.reads == ["acme"]
    refused = content_quotas.refused("acme", [write, write], [None, None], {})
    assert refused == {0: Refusal.QUOTA_DOCUMENTS, 1: Refusal.QUOTA_DOCUMENTS}


async def test_an_orgs_usage_is_read_as_the_orgs_own_and_not_the_batchs(
    quotas: Quotas, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every batch of the org shares the read of its usage, so its statements carry their
    own tag and the org's tenant key, and the batch keeps its own. They send no quota key:
    a content shard meters a select with one as that org's search CPU. Fails when the
    read counts under the `-` tenant key: the reads of every org's usage would then share
    the slots the tenant reserve leaves one key."""
    from server.core import tenant_pool

    seen: list[tuple[str, str, str]] = []
    read = content_quotas.read

    async def noted(org: str, hour: datetime) -> cm.Usage:
        seen.append((ch.current_query_tag(), ch.quota_key_var.get(), tenant_pool.current_key()))
        return await read(org, hour)

    monkeypatch.setattr(content_quotas, "read", noted)

    async def batch() -> tuple[str, str, str]:
        ch.set_query_tag("knowledge.write req-1")
        ch.set_quota_key("acme:alice")
        await content_quotas.prime("acme")
        return ch.current_query_tag(), ch.quota_key_var.get(), tenant_pool.current_key()

    assert await asyncio.create_task(batch()) == ("knowledge.write req-1", "acme:alice", "-")
    assert seen == [("content_quotas", "", "acme")]


async def test_the_byte_quotas_refuse_writes_and_never_an_erasure(
    quotas: Quotas, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "content_org_max_bytes", 100)
    content_quotas.seed("acme", cm.Usage(documents=1, stored_bytes=100))
    erase = _entry(Op.ERASE, 1)
    entries = [_entry(Op.WRITE, text="x"), _entry(Op.DELETE, 1), erase]
    live = {KEY: [_stored(1, "live")]}
    assert content_quotas.refused("acme", entries, [None] * 3, live) == {
        0: Refusal.QUOTA_STORED_BYTES
    }
    monkeypatch.setattr(settings, "content_org_max_bytes", 0)
    monkeypatch.setattr(settings, "content_org_max_written_bytes_per_hour", 3)
    content_quotas.seed("acme", cm.Usage(written_bytes=2))
    entries = [_entry(Op.WRITE, text="y"), _entry(Op.WRITE, text="z")]
    assert content_quotas.refused("acme", entries, [None] * 2, {}) == {
        1: Refusal.QUOTA_WRITTEN_BYTES
    }
    # An erasure step gives no room: a new document at the limit stays refused behind a
    # scrub of the live version, which keeps it live, or behind its erasure.
    monkeypatch.setattr(settings, "content_org_max_written_bytes_per_hour", 0)
    content_quotas.seed("acme", cm.Usage(documents=1))
    org_quota.set_limit("acme", org_quota.DOCUMENTS, 1)
    new = replace(_entry(Op.WRITE, text="x"), source_uri="doc://new")
    for step in (_entry(Op.SCRUB, 1), erase):
        assert content_quotas.refused("acme", [step, new], [None] * 2, live) == {
            1: Refusal.QUOTA_DOCUMENTS
        }
    # A speaker erasure's rewrite is refused by no quota, past every one of them.
    monkeypatch.setattr(settings, "content_org_max_bytes", 1)
    content_quotas.seed("acme", cm.Usage(documents=1, stored_bytes=1, written_bytes=1))
    rewrite = replace(_entry(Op.WRITE, text="rewritten"), quota_exempt=True)
    assert content_quotas.refused("acme", [rewrite, new], [None] * 2, live) == {
        1: Refusal.QUOTA_DOCUMENTS
    }
    assert quotas.reads == []


async def test_a_failed_read_leaves_the_last_one_and_waits_before_the_next(
    quotas: Quotas, caplog: pytest.LogCaptureFixture
) -> None:
    """The batches check the last read; the next read waits a minute, then two, up to the
    read interval, so a shard that does not answer costs no read a batch."""
    content_quotas.seed("acme", cm.Usage(documents=5))
    org_quota.set_limit("acme", org_quota.DOCUMENTS, 5)
    write = [_entry(Op.WRITE, text="t")]
    quotas.failing = True
    quotas.clock.advance(3600)
    await content_quotas.prime("acme")
    assert "usage of an org unread" in caplog.text and quotas.reads == ["acme"]
    assert content_quotas.refused("acme", write, [None], {}) == {0: Refusal.QUOTA_DOCUMENTS}
    for wait in (60, 120, 240):
        quotas.clock.advance(wait - 1)
        await content_quotas.prime("acme")
        content_quotas.refused("acme", write, [None], {})
        await asyncio.sleep(0)
        assert len(quotas.reads) == 1 + (60, 120, 240).index(wait)
        quotas.clock.advance(1)
        await content_quotas.prime("acme")
        assert len(quotas.reads) == 2 + (60, 120, 240).index(wait)
    assert content_quotas._of("acme").backoff == 480
    quotas.failing = False
    quotas.usage = cm.Usage(documents=1)
    quotas.clock.advance(480)
    await content_quotas.prime("acme")
    assert content_quotas.refused("acme", write, [None], {}) == {}
    assert content_quotas._of("acme").backoff == 0


async def test_the_quota_read_sums_the_orgs_shards_and_its_other_documents(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent: list[tuple[Any, ...]] = []

    async def org_places(org: str) -> tuple[int, dict[int, list[int]]]:
        return 5, {1: [1, 2], 2: [4]}

    async def writer(shard: int) -> str:
        return f"writer-{shard}"

    async def usage(
        c: str, org_id: int, ns_ids: list[int], hour: datetime
    ) -> dict[int, tuple[int, int, int]]:
        sent.append((c, org_id, ns_ids, hour))
        return {1: (3, 100, 10), 2: (1, 50, 0)} if c == "writer-1" else {4: (2, 7, 1)}

    async def counted(org: str, unit: str) -> int | None:
        return 20

    monkeypatch.setattr(content_quotas.content_directory, "org_places", org_places)
    monkeypatch.setattr(content_quotas.content_directory, "writer_client", writer)
    monkeypatch.setattr(store, "usage", usage)
    monkeypatch.setattr(content_quotas.org_quota, "counted_usage", counted)
    found = await content_quotas.read("acme", HOUR)
    assert found == cm.Usage(documents=26, stored_bytes=157, written_bytes=11)
    assert sorted(sent) == [("writer-1", 5, [1, 2], HOUR), ("writer-2", 5, [4], HOUR)]


def test_a_content_statements_tag_names_its_namespaces_after_the_request() -> None:
    with ch.query_tag("knowledge.search req_1"), ch.namespaces_tag([3, 1, 3]):
        assert ch.current_query_tag() == "knowledge.search req_1 ns=1,3"
    # A list that does not fit beside the whole tag names none, and keeps the tag whole.
    with ch.query_tag("op " + "r" * 150), ch.namespaces_tag(range(1_000, 1_050)):
        assert ch.current_query_tag() == "op " + "r" * 150
