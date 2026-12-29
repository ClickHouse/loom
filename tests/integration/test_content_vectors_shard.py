"""Content namespaces' vectors of record and their change of model on a Postgres database
and ClickHouse shard databases of the test's own (LOOM_PG_DSN, LOOM_CH_*)
(docs/architecture/content-shards.md#vectors-of-record,
docs/architecture/content-shards.md#a-change-of-model): a placement names the content model;
a writer's reuse reads one version's vectors through the key prefix and writes them back
under the new version's digest; a switch queues the live chunks the new model lacks that
the serving one has or waits for, never one outside its org's embedding cap, flips once the
new space holds every chunk the serving one does, a chunk written meanwhile and queued under
both included, and deletes the old model's vectors (by a patch part, with no
mutation), codes, centres and queued chunks of that namespace alone, under its journal path;
a chunk the new model refused, its row parked, neither holds the flip back nor is queued
again, and the flip deletes its row; and a boot that changes the model again retires a
switch's space, which a step deletes before the next switch starts."""

from __future__ import annotations

import json
import os
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any

import numpy as np
import pytest

from server.core import ch, content_directory, content_placement, governance_journal, pg
from server.erasure.store import census
from server.knowledge.app import model_switch
from server.knowledge.app.content_vectors import NewChunk, Version, reuse
from server.knowledge.domain import content_vectors as cv
from server.knowledge.domain.content_seal import DocumentKey, input_digest
from server.knowledge.store import content_metering
from server.knowledge.store import content_vectors as store
from server.knowledge.store import embed_queue as queue_store
from server.settings import settings
from tests.integration._content_shards import Shards, own_shards
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio

MODEL = "fake-ngram-3072"
OLD = f"prefix:512:{MODEL}"
MID = f"prefix:768:{MODEL}"
NEW = f"prefix:1024:{MODEL}"
RNG = np.random.default_rng(11)
# A content version is the writer's clock in nanoseconds.
VERSION = 1_700_000_000_000_000_000
# When the writer queued a chunk: one time for each model's row of it.
WRITTEN_AT = datetime(2026, 1, 2, 3, 4, 5, 678000)


@pytest.fixture
async def shards(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Shards]:
    os.environ.get("LOOM_PG_DSN") or pytest.skip("LOOM_PG_DSN not set")
    monkeypatch.setattr(settings, "embedding_model", MODEL)
    monkeypatch.setattr(settings, "embedding_dim", 3072)
    monkeypatch.setattr(settings, "content_embedding_model", OLD)
    monkeypatch.setattr(settings, "content_model_switches", 1)
    # A delete on a shard outside its journal path raises.
    monkeypatch.setattr(governance_journal, "STRICT", True)
    monkeypatch.setattr(governance_journal, "_census", census.content_tables())
    async with own_shards(monkeypatch) as found:
        # A retired model's space drops the org's lists under it, on the cell.
        cell = ch.get_client()
        await cell.connect()
        try:
            yield found
        finally:
            await cell.disconnect()


async def _place(org: str, namespace: str, shard: int) -> content_directory.Entry:
    async with pg.transaction() as conn:
        made = await content_directory.place(conn, org, [namespace], shard=shard)
    await content_placement.insert_placement(made)
    return made[0]


def _doc(n: int) -> bytes:
    return n.to_bytes(16, "big")


def _vector(dims: int) -> cv.Int8Vector:
    x = RNG.standard_normal(dims).astype(np.float32)
    return cv.int8_of(x / np.linalg.norm(x))


async def _head(
    client: Any, entry: content_directory.Entry, doc: int, version: int, state: str, at: int
) -> None:
    row = {
        "org_id": entry.org_id,
        "ns_id": entry.ns_id,
        "doc_key": _doc(doc),
        "content_version": version,
        "head_version": at,
        "state": state,
        "org": entry.org,
        "namespace": entry.namespace,
        "agent": "writer",
        "writer_bucket": 0,
        "source_uri": f"doc-{doc}",
        "access_group": bytes(16),
    }
    await client.insert("heads", [row])


async def _version(
    client: Any,
    entry: content_directory.Entry,
    doc: int,
    version: int,
    chunks: int,
    models: tuple[str, ...],
) -> None:
    """A version's segments, and its vectors, codes and centres under each of `models`."""
    names = {"org": entry.org, "namespace": entry.namespace, "agent": "writer"}
    ids = {"org_id": entry.org_id, "ns_id": entry.ns_id, "doc_key": _doc(doc)}
    segments = [
        {**ids, **names, "content_version": version, "chunk": c, "enc": "sealed"}
        for c in range(chunks)
    ]
    await client.insert("segments", segments)
    for model in models:
        dims = int(model.split(":")[1])
        vectors, codes = [], []
        for c in range(chunks):
            vector = _vector(dims)
            vectors.append(
                store.vector_row(
                    entry.org_id,
                    entry.ns_id,
                    _doc(doc),
                    version,
                    c,
                    model,
                    vector.values.tolist(),
                    vector.scale,
                    bytes(32),
                    hidden=False,
                    hidden_passage=0,
                )
            )
            code = cv.sign_code(vector.values)
            codes.append(
                {**ids, "model": model, "content_version": version, "chunk": c, "code": code}
            )
        await client.insert("vectors", vectors)
        await client.insert("vector_codes", codes)
        centre = {"org_id": entry.org_id, "ns_id": entry.ns_id, "model": model, "generation": 1}
        await client.insert("vector_centres", [{**centre, "centre": [1] * dims, "scale": 0.1}])


async def _count(client: Any, table: str, entry: content_directory.Entry, model: str) -> int:
    rows = await client.query_all(
        f"SELECT count() AS n FROM {table} WHERE org_id = {{org_id:UInt64}} "
        "AND ns_id = {ns_id:UInt64} AND model = {model:String}",
        {"org_id": entry.org_id, "ns_id": entry.ns_id, "model": model},
    )
    return int(rows[0]["n"])


async def _models(shards: Shards, org: str, namespace: str) -> list[str]:
    return (await _switch(shards, org, namespace))[0]


async def _switch(shards: Shards, org: str, namespace: str) -> tuple[list[str], list[str]]:
    """The row's models and retired models, as Postgres holds them."""
    rows = await shards.fetch(
        "SELECT models, retired FROM loom.content_namespaces WHERE org = $1 AND namespace = $2",
        org,
        namespace,
    )
    return list(rows[0]["models"]), list(rows[0]["retired"])


async def test_a_placement_names_the_content_model(shards: Shards) -> None:
    org = unique_org("cv-place")
    entry = await _place(org, "team", shards.pooled[0])
    assert entry.models == (OLD,)
    assert await _models(shards, org, "team") == [OLD]
    resolved = await content_directory.resolve(org, ["team"])
    assert resolved.placed["team"].models == (OLD,)


async def test_reuse_reads_one_versions_vectors_and_writes_them_under_the_new_digest(
    shards: Shards, ch_client: Any
) -> None:
    org = unique_org("cv-reuse")
    entry = await _place(org, "team", shards.pooled[0])
    client = await content_directory.writer_client(shards.pooled[0])
    live = Version(VERSION + 5, DocumentKey(os.urandom(32)))
    texts = ["the first window", "the second window", "the third window"]
    stored = []
    # The live version among others, each inserted on its own, so each is a part of its own.
    ch_client.command(f"SYSTEM STOP MERGES {shards.databases[0]}.vectors")
    for version in range(VERSION, VERSION + 10):
        rows = []
        for c, text in enumerate(texts):
            vector = _vector(1024)
            if version == live.content_version:
                stored.append(vector)
            key = live.key if version == live.content_version else DocumentKey(os.urandom(32))
            rows.append(
                store.vector_row(
                    entry.org_id,
                    entry.ns_id,
                    _doc(1),
                    version,
                    c,
                    OLD,
                    vector.values.tolist(),
                    vector.scale,
                    input_digest(key, text),
                    hidden=False,
                    hidden_passage=0,
                )
            )
        await client.insert("vectors", rows)

    params = {
        "org_id": entry.org_id,
        "ns_id": entry.ns_id,
        "doc_key": _doc(1),
        "content_version": live.content_version,
        "model": OLD,
    }
    plan = await client.query_all(
        "EXPLAIN json = 1, indexes = 1 " + store._OF_VERSION,
        params,
    )
    indexes = {
        i.get("Name") or i["Type"]: i
        for i in _walk(json.loads(str(next(iter(plan[0].values()))), strict=False))
    }
    # Ten parts, one per version, of which the key prefix selects the live version's.
    assert indexes["Min-Max"]["Initial Parts"] == 10, indexes
    assert indexes["PrimaryKey"]["Selected Parts"] == 1, indexes

    new = Version(VERSION + 20, DocumentKey(os.urandom(32)))
    chunks = [
        NewChunk(0, texts[0]),
        NewChunk(1, "an edited window"),
        NewChunk(2, texts[2], hidden=True, hidden_passage=42),
    ]
    reused = await reuse(
        client, entry.org_id, entry.ns_id, _doc(1), OLD, live=live, new=new, chunks=chunks
    )
    assert reused[1] is None
    kept = [r for r in reused if r is not None]
    await client.insert("vectors", kept)
    back = await client.query_all(
        "SELECT chunk, vector, scale, hex(input_hmac) AS input_hmac, hidden, hidden_passage "
        "FROM vectors WHERE content_version = {content_version:UInt64} "
        "AND org_id = {org_id:UInt64} AND ns_id = {ns_id:UInt64} "
        "AND doc_key = {doc_key:FixedString(16)} AND model = {model:String} ORDER BY chunk",
        {**params, "content_version": new.content_version},
    )
    assert [
        (
            r["chunk"],
            list(r["vector"]),
            np.float32(r["scale"]),
            r["input_hmac"],
            r["hidden"],
            r["hidden_passage"],
        )
        for r in back
    ] == [
        (
            c.chunk,
            stored[c.chunk].values.tolist(),
            np.float32(stored[c.chunk].scale),
            input_digest(new.key, c.embed_input).hex().upper(),
            int(c.hidden),
            c.hidden_passage,
        )
        for c in (chunks[0], chunks[2])
    ]


def _walk(node: Any) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = []
    if isinstance(node, dict):
        found += node.get("Indexes", [])
        for value in node.values():
            found += _walk(value)
    elif isinstance(node, list):
        for value in node:
            found += _walk(value)
    return found


async def test_a_switch_flips_once_the_new_space_holds_the_serving_ones_chunks_and_deletes_it(
    shards: Shards, monkeypatch: pytest.MonkeyPatch, ch_client: Any
) -> None:
    org = unique_org("cv-switch")
    shard = shards.pooled[0]
    database = shards.databases[0]
    team = await _place(org, "team", shard)
    wiki = await _place(org, "wiki", shard)
    client = await content_directory.writer_client(shard)
    # No merge folds the parts the delete must leave in place beside its patch part.
    ch_client.command(f"SYSTEM STOP MERGES {database}.vectors")
    # team: document 1's live version (3 chunks), and document 2's superseded version 1
    # (2 chunks) beside its live version 2 (1 chunk). wiki: one live version.
    await _head(client, team, 1, VERSION, "live", 1)
    await _head(client, team, 2, VERSION + 1, "live", 1)
    await _head(client, team, 2, VERSION + 1, "superseded", 2)
    await _head(client, team, 2, VERSION + 2, "live", 2)
    await _head(client, wiki, 1, VERSION, "live", 1)
    await _version(client, team, 1, VERSION, 3, (OLD,))
    await _version(client, team, 2, VERSION + 1, 2, (OLD,))
    await _version(client, team, 2, VERSION + 2, 1, (OLD,))
    await _version(client, wiki, 1, VERSION, 2, (OLD,))
    # team: document 4's live chunk, outside its org's embedding cap: no vector and never
    # queued, so the backfill queues it under neither model and the flip does not wait.
    await _head(client, team, 4, VERSION, "live", 1)
    await _version(client, team, 4, VERSION, 1, ())

    monkeypatch.setattr(settings, "content_embedding_model", "")
    started = await model_switch.start_at_boot()
    assert [(e.org, e.namespace, e.models) for e in started if e.org == org] == [
        (org, "team", (OLD, NEW))
    ]
    assert await _models(shards, org, "wiki") == [OLD]
    team = started[0]

    assert await model_switch.advance(team) == team
    queued = await client.query_all(
        "SELECT doc_key, content_version, chunk, org, namespace, agent, user_id, session_id, "
        "toUnixTimestamp64Nano(ins_time) AS at FROM embed_queue "
        "WHERE org_id = {org_id:UInt64} AND ns_id = {ns_id:UInt64} AND model = {model:String} "
        "ORDER BY doc_key, content_version, chunk",
        {"org_id": team.org_id, "ns_id": team.ns_id, "model": NEW},
    )
    live = [(1, VERSION, c) for c in range(3)] + [(2, VERSION + 2, 0)]
    assert [
        (
            int.from_bytes(r["doc_key"], "big"),
            r["content_version"],
            r["chunk"],
            r["org"],
            r["namespace"],
            r["agent"],
            r["user_id"],
            r["session_id"],
            r["at"],
        )
        for r in queued
    ] == [
        (d, v, c, org, "team", "writer", "-", "-", v // 1_000_000 * 1_000_000) for d, v, c in live
    ]
    # Both counts hold document 4's chunk, which neither space has.
    assert await store.unembedded(client, team.org_id, team.ns_id, NEW) == len(live) + 1
    assert await store.unembedded(client, team.org_id, team.ns_id, OLD) == 1
    # Queued under NEW alone, so a second step reads the queue and queues nothing again.
    assert await store.queued_alone(client, team.org_id, team.ns_id, OLD, NEW)
    assert await model_switch.advance(team) == team
    assert await _count(client, "embed_queue", team, NEW) == len(live)

    # The drain takes them off the queue, and the writer's batch lands the new model's
    # vectors and counts them off.
    ch_client.command(
        f"DELETE FROM {database}.embed_queue WHERE ns_id = {{ns_id:UInt64}} "
        "AND model = {model:String}",
        parameters={"ns_id": team.ns_id, "model": NEW},
    )
    for doc, version, chunk in live:
        vector = _vector(1024)
        row = store.vector_row(
            team.org_id,
            team.ns_id,
            _doc(doc),
            version,
            chunk,
            NEW,
            vector.values.tolist(),
            vector.scale,
            bytes(32),
            hidden=False,
            hidden_passage=0,
        )
        await client.insert("vectors", [row])

    def count(model: str, delta: int) -> dict[str, Any]:
        metric = store.unembedded_metric(model)
        return content_metering.count_row(team.org_id, team.ns_id, org, "team", metric, delta)

    await client.insert("metering", [count(NEW, -len(live))])
    # A document written meanwhile: its chunk is queued and counted under both models, at
    # one time as the writer queues it, with no vector yet, so neither space has it and the
    # flip does not wait for it.
    await _head(client, team, 3, VERSION + 3, "live", 1)
    await _version(client, team, 3, VERSION + 3, 1, ())
    for model in (OLD, NEW):
        written = {
            "org_id": team.org_id,
            "ns_id": team.ns_id,
            "doc_key": _doc(3),
            "content_version": VERSION + 3,
            "chunk": 0,
            "model": model,
            "org": org,
            "namespace": "team",
            "agent": "writer",
            "ins_time": WRITTEN_AT,
        }
        await client.insert("embed_queue", [written])
        await client.insert("metering", [count(model, 1)])
    assert not await store.queued_alone(client, team.org_id, team.ns_id, OLD, NEW)
    # The queue read groups in key order, so it stops at the first chunk queued under NEW
    # alone.
    plan = await client.query_all(
        "EXPLAIN PIPELINE " + store._QUEUED_ALONE,
        {"org_id": team.org_id, "ns_id": team.ns_id, "serving": OLD, "model": NEW},
        settings=store._IN_ORDER,
    )
    assert any("AggregatingInOrderTransform" in str(r["explain"]) for r in plan)

    parts = {
        str(name)
        for (name,) in ch_client.query(
            "SELECT name FROM system.parts WHERE database = {db:String} AND table = 'vectors' "
            "AND active",
            parameters={"db": database},
        ).result_rows
    }
    done = await model_switch.advance(team)
    assert done.models == (NEW,)
    assert await _models(shards, org, "team") == [NEW]
    # The flip made room: the next namespace starts.
    assert await _models(shards, org, "wiki") == [OLD, NEW]
    for table in ("vectors", "vector_codes", "vector_centres", "embed_queue"):
        assert await _count(client, table, team, OLD) == 0, table
    assert await _count(client, "vectors", team, NEW) == len(live)
    # Documents 3's and 4's chunks still count under NEW; OLD's count went with its space.
    assert await store.unembedded(client, team.org_id, team.ns_id, NEW) == 2
    assert await store.unembedded(client, team.org_id, team.ns_id, OLD) == 0
    assert await _count(client, "vectors", wiki, OLD) == 2
    assert await _count(client, "vector_codes", wiki, OLD) == 2
    assert await _count(client, "vector_centres", wiki, OLD) == 1
    after = ch_client.query(
        "SELECT name FROM system.parts WHERE database = {db:String} AND table = 'vectors' "
        "AND active",
        parameters={"db": database},
    ).result_rows
    # The vectors delete wrote a patch part beside the parts it deletes from.
    assert parts <= {str(n) for (n,) in after}
    assert [n for (n,) in after if str(n).startswith("patch-")]
    mutations = ch_client.query(
        "SELECT count() FROM system.mutations WHERE database = {db:String} AND table = 'vectors'",
        parameters={"db": database},
    ).result_rows[0][0]
    assert mutations == 0


async def test_a_chunk_queued_under_the_serving_model_is_queued_beside_it_under_the_new_one(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A backfill queues a chunk whose serving vector has not landed at its queue row's
    time, so the drain reads its rows under both models together; a chunk with a serving
    vector at its version's own time."""
    org = unique_org("cv-beside")
    shard = shards.pooled[0]
    team = await _place(org, "team", shard)
    client = await content_directory.writer_client(shard)
    await _head(client, team, 1, VERSION, "live", 1)
    await _version(client, team, 1, VERSION, 1, (OLD,))
    await _head(client, team, 2, VERSION + 1, "live", 1)
    await _version(client, team, 2, VERSION + 1, 1, ())
    serving = {
        "org_id": team.org_id,
        "ns_id": team.ns_id,
        "doc_key": _doc(2),
        "content_version": VERSION + 1,
        "chunk": 0,
        "model": OLD,
        "org": org,
        "namespace": "team",
        "agent": "writer",
        "ins_time": WRITTEN_AT,
    }
    await client.insert("embed_queue", [serving])
    monkeypatch.setattr(settings, "content_embedding_model", "")
    [team] = [e for e in await model_switch.start_at_boot() if e.org == org]
    assert await model_switch.advance(team) == team
    rows = await client.query_all(
        "SELECT doc_key, model, toUnixTimestamp64Milli(ins_time) AS at FROM embed_queue "
        "WHERE org_id = {org_id:UInt64} AND ns_id = {ns_id:UInt64} "
        "ORDER BY doc_key, model",
        {"org_id": team.org_id, "ns_id": team.ns_id},
    )
    written = int(WRITTEN_AT.replace(tzinfo=UTC).timestamp() * 1000)
    assert [(int.from_bytes(r["doc_key"], "big"), r["model"], r["at"]) for r in rows] == [
        (1, NEW, VERSION // 1_000_000),
        (2, NEW, written),
        (2, OLD, written),
    ]


async def test_a_chunk_the_new_model_refused_lets_the_switch_flip_and_its_parked_row_go(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The drain parked chunk 1's row under the new model, which refused it as too long
    (`embed_queue.park`): the switch neither queues it again nor waits for it, flips once
    chunk 0's new vector landed, counts chunk 1 without a new vector, and its delete of the
    old space takes the parked row."""
    org = unique_org("cv-refused")
    shard = shards.pooled[0]
    team = await _place(org, "team", shard)
    client = await content_directory.writer_client(shard)
    await _head(client, team, 1, VERSION, "live", 1)
    await _version(client, team, 1, VERSION, 2, (OLD,))
    monkeypatch.setattr(settings, "content_embedding_model", "")
    [team] = [e for e in await model_switch.start_at_boot() if e.org == org]
    assert await model_switch.advance(team) == team
    rows = await client.query_all(
        "SELECT chunk, toUnixTimestamp64Milli(ins_time) AS at FROM embed_queue "
        "WHERE org_id = {org_id:UInt64} AND ns_id = {ns_id:UInt64} AND model = {model:String}",
        {"org_id": team.org_id, "ns_id": team.ns_id, "model": NEW},
    )
    at = {int(r["chunk"]): int(r["at"]) for r in rows}
    assert sorted(at) == [0, 1]
    # The drain lands chunk 0's new vector, and parks chunk 1's row.
    await queue_store.settle(client, team.org_id, team.ns_id, [(at[0], _doc(1), VERSION, 0, NEW)])
    vector = _vector(1024)
    row = store.vector_row(
        team.org_id,
        team.ns_id,
        _doc(1),
        VERSION,
        0,
        NEW,
        vector.values.tolist(),
        vector.scale,
        bytes(32),
        hidden=False,
        hidden_passage=0,
    )
    await client.insert("vectors", [row])
    await queue_store.park(client, team.org_id, team.ns_id, [(at[1], _doc(1), VERSION, 1, NEW)])
    parked = await client.query_all(
        "SELECT chunk, model, org, namespace, agent, toUnixTimestamp64Milli(ins_time) AS at "
        "FROM embed_queue WHERE org_id = {org_id:UInt64} AND ns_id = {ns_id:UInt64}",
        {"org_id": team.org_id, "ns_id": team.ns_id},
    )
    assert [tuple(r.values()) for r in parked] == [(1, NEW, org, "team", "writer", 0)]

    assert not await store.queued_alone(client, team.org_id, team.ns_id, OLD, NEW)
    found = await store.backfill(client, team.org_id, team.ns_id, OLD, NEW)
    assert (found.behind, found.unqueued, found.unembedded) == (0, 0, 1)
    assert await store.requeue(client, team.org_id, team.ns_id, OLD, NEW, beside=True) == 0
    await model_switch.advance(team)
    assert await _switch(shards, org, "team") == ([NEW], [])
    assert await _count(client, "embed_queue", team, NEW) == 0
    assert await store.unembedded(client, team.org_id, team.ns_id, NEW) == 1


async def test_a_boot_retires_a_switchs_space_and_the_step_that_deletes_it_starts_the_next(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    """team (placed under OLD) switches to NEW, then a boot sets OLD back: team serves OLD
    alone and retires NEW, and still counts as switching, so wiki (placed under NEW) waits.
    A step deletes team's NEW space and its count, clears it and starts wiki's switch to
    OLD. A boot that names MID then points wiki at it and retires OLD."""
    org = unique_org("cv-retire")
    shard = shards.pooled[0]
    team = await _place(org, "team", shard)
    monkeypatch.setattr(settings, "content_embedding_model", NEW)
    wiki = await _place(org, "wiki", shard)
    client = await content_directory.writer_client(shard)
    await _head(client, team, 1, VERSION, "live", 1)
    await _version(client, team, 1, VERSION, 2, (OLD,))
    await _head(client, wiki, 1, VERSION, "live", 1)
    await _version(client, wiki, 1, VERSION, 1, (NEW,))

    (team,) = [e for e in await model_switch.start_at_boot() if e.org == org]
    assert team.models == (OLD, NEW)
    await model_switch.advance(team)
    assert await _count(client, "embed_queue", team, NEW) == 2
    assert await store.unembedded(client, team.org_id, team.ns_id, NEW) == 2

    monkeypatch.setattr(settings, "content_embedding_model", OLD)
    (team,) = [e for e in await model_switch.start_at_boot() if e.org == org]
    assert (team.models, team.retired) == ((OLD,), (NEW,))
    assert await _switch(shards, org, "team") == ([OLD], [NEW])
    assert await _switch(shards, org, "wiki") == ([NEW], [])

    done = await model_switch.advance(team)
    assert (done.models, done.retired) == ((OLD,), ())
    assert await _switch(shards, org, "team") == ([OLD], [])
    assert await _count(client, "embed_queue", team, NEW) == 0
    assert await store.unembedded(client, team.org_id, team.ns_id, NEW) == 0
    assert await _count(client, "vectors", wiki, NEW) == 1
    assert await _switch(shards, org, "wiki") == ([NEW, OLD], [])

    monkeypatch.setattr(settings, "content_embedding_model", MID)
    written = [e for e in await model_switch.start_at_boot() if e.org == org]
    assert [(e.namespace, e.models, e.retired) for e in written] == [("wiki", (NEW, MID), (OLD,))]
    assert await _switch(shards, org, "team") == ([OLD], [])
    resolved = await content_directory.resolve(org, ["wiki"])
    assert resolved.placed["wiki"].retired == (OLD,)
