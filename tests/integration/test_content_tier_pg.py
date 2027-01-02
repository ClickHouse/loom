"""The content tier of the servers under test, under the Postgres authority
(docs/development/testing.md#the-content-tier)."""

from __future__ import annotations

import hashlib
import os
from collections.abc import AsyncIterator

import httpx
import pytest

from scripts.gates.testsupport.fault_gate import directory_cases
from server.core import ch, content_directory, pg
from server.core.schema import content_migrate
from server.knowledge.app import content_writer, shard_reads, writer_listener
from server.knowledge.app.writer_client import NOT_HOLDER, WRITE_PATH
from server.knowledge.domain.access_groups import namespace_group, principals
from server.knowledge.domain.content_batch import Entry, Op
from server.knowledge.domain.content_seal import DIRECT
from server.knowledge.domain.segments import Segment
from server.knowledge.store import batch_logs
from server.settings import settings
from tests.integration._content_shards import end_org_checks
from tests.integration._eventually import eventually
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio

URI = "doc://content-tier"
TEXT = "The content tier answers.\n"
# A forward to a bucket of no namespace: a listener holds no lease on it.
PROBE = {"org": "-", "namespace": "-", "bucket": 0, "entries": [], "sync": True}


@pytest.fixture
async def cell() -> AsyncIterator[ch.CHClient]:
    os.environ.get("LOOM_CH_HOST") or pytest.skip("LOOM_CH_HOST not set")
    os.environ.get("LOOM_PG_DSN") or pytest.skip("LOOM_PG_DSN not set")
    pg.enabled() or pytest.skip("the content tier runs under the Postgres authority alone")
    client = ch.get_client()
    await client.connect()
    try:
        yield client
    finally:
        await client.disconnect()
        await ch.disconnect_content_shard_clients()
        content_directory.clear()


async def _pooled() -> content_directory.Shard:
    registry = await content_directory.registry()
    pooled = [s for s in registry.shards.values() if s.kind == "pooled" and s.state == "active"]
    assert pooled, "no pooled content shard is registered: run `loom content shard add`"
    return min(pooled, key=lambda s: s.shard)


def _document(entry: content_directory.Entry, text: str) -> Entry:
    """A write of `text` at URI, one segment, in the namespace of `entry`."""
    segment = Segment(chunk=0, chunk_count=1, window_start=0, window_end=len(text), text=text)
    return Entry(
        source_uri=URI,
        op=Op.WRITE,
        over=None,
        segments=(segment,),
        contexts=("",),
        group=namespace_group(entry.ns_id, DIRECT),
        revision=1,
        content_sha256=hashlib.sha256(text.encode()).hexdigest(),
    )


async def _listening(http: httpx.AsyncClient) -> list[int]:
    """The ports of the writer port range whose listener refuses a probe without the secret
    and answers one with it."""
    first, count = settings.content_writer_port, settings.content_writer_ports
    secret = {"authorization": f"Bearer {settings.content_writer_secret}"}
    answered = []
    for port in range(first, first + count):
        url = f"http://127.0.0.1:{port}{WRITE_PATH}"
        try:
            refused = await http.post(url, json=PROBE)
        except httpx.ConnectError:
            continue  # no process bound this port
        held = await http.post(url, json=PROBE, headers=secret)
        assert refused.status_code == 401, (port, refused.text)
        assert (held.status_code, held.json()["detail"]["code"]) == (409, NOT_HOLDER), port
        answered.append(port)
    return answered


async def test_the_batch_log_is_replicated(cell: ch.CHClient) -> None:
    await batch_logs.check_replicated(cell)


async def test_the_directory_lists_a_pooled_shard_with_every_content_migration(
    cell: ch.CHClient,
) -> None:
    shard = await _pooled()
    client = await content_directory.writer_client(shard.shard)
    rows = await client.query_all("SELECT filename FROM _migrations FINAL")
    applied = {str(r["filename"]) for r in rows}
    assert applied == {f.name for f in content_migrate.migration_files()}


async def test_every_server_process_answers_the_writer_listener_probe(cell: ch.CHClient) -> None:
    assert settings.content_writer_port, "LOOM_CONTENT_WRITER_PORT is unset"
    expected = int(os.environ.get("LOOM_TEST_WRITER_LISTENERS") or 1)
    async with httpx.AsyncClient(timeout=5, trust_env=False) as http:

        async def all_up() -> list[int]:
            # A server answers its health check once one web process has booted; each of
            # the others starts its listener when its own boot ends.
            answered = await _listening(http)
            return answered if len(answered) >= expected else []

        answered = await eventually(all_up, max_wait=120, description="every writer listener")
    assert len(answered) == expected, f"listeners on {answered}, {expected} expected"


async def test_a_document_written_through_the_content_writer_reads_back(
    cell: ch.CHClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    shard = await _pooled()
    entry = await directory_cases.place(unique_org("content-tier"), "docs", shard.shard)
    # Placement inserts each bucket's lease released. A take skips its wait for one only
    # under synchronous durability, and the wait outlasts a write's start bound, so on a
    # Postgres without a synchronous standby the write would refuse.
    monkeypatch.setattr(settings, "pg_durability", "synchronous")
    monkeypatch.setattr(content_writer, "_writers", content_writer._Writers())
    listener = writer_listener.Listener(writer_listener.bind(0, 1))
    content_writer.set_pod_address(f"127.0.0.1:{listener.port}")
    try:
        written = await content_writer.write(
            entry.org, entry.namespace, 0, [_document(entry, TEXT)]
        )
        assert written == [None]
        got = await shard_reads.get(entry.org, entry.namespace, URI, principals())
        assert got.document is not None and got.coverage == []
        assert (got.document.text, got.document.revision) == (TEXT, 1)
    finally:
        await listener.stop()
        await end_org_checks()
