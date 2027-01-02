"""The content tier of the servers under test, under the Postgres authority, as
`dev/ci_content_tier.py` and CI's integration-postgres job start it
(docs/development/testing.md#the-content-tier): the cell's batch log answers replicated,
the content directory lists a pooled shard whose tables answer, every server process's
writer listener takes a probe carrying the listener's secret and refuses one without it,
and a document written through this process's content writer reads back from the shard.

On the stores the servers use (LOOM_CH_*, LOOM_PG_DSN), with the servers' writer
listener settings (LOOM_CONTENT_WRITER_PORT, LOOM_CONTENT_WRITER_PORTS,
LOOM_CONTENT_WRITER_SECRET) and, in LOOM_TEST_WRITER_LISTENERS, how many server processes
listen. Nothing here serves a Loom op from the tier."""

from __future__ import annotations

import os
from collections.abc import AsyncIterator

import httpx
import pytest

from scripts.gates.testsupport.fault_gate import directory_cases
from server.core import ch, content_directory, pg
from server.core.schema import content_migrate
from server.knowledge.app import content_writer, shard_reads, writer_listener
from server.knowledge.app.writer_client import NOT_HOLDER, WRITE_PATH
from server.knowledge.domain.access_groups import principals
from server.knowledge.store import batch_logs
from server.settings import settings
from tests.integration._content_shards import _end_org_checks
from tests.integration._resources import unique_org
from tests.integration.test_content_writers_pg import URI, _write

pytestmark = pytest.mark.asyncio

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
    assert pooled, "no pooled content shard is registered: run dev/ci_content_tier.py"
    return min(pooled, key=lambda s: s.shard)


async def test_the_batch_log_is_replicated(cell: ch.CHClient) -> None:
    engine = await batch_logs.check_replicated(cell)
    assert engine.startswith(("Replicated", "Shared"))


async def test_the_directory_lists_a_pooled_shard_with_every_content_migration(
    cell: ch.CHClient,
) -> None:
    shard = await _pooled()
    client = await content_directory.writer_client(shard.shard)
    rows = await client.query_all("SELECT filename FROM _migrations FINAL")
    applied = {str(r["filename"]) for r in rows}
    assert applied == {f.name for f in content_migrate.migration_files()}


async def test_every_server_process_answers_the_writer_listener_probe(cell: ch.CHClient) -> None:
    first, count = settings.content_writer_port, settings.content_writer_ports
    assert first, "LOOM_CONTENT_WRITER_PORT is unset: the servers start no writer listener"
    secret = {"authorization": f"Bearer {settings.content_writer_secret}"}
    answered = []
    async with httpx.AsyncClient(timeout=5, trust_env=False) as http:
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
    expected = int(os.environ.get("LOOM_TEST_WRITER_LISTENERS") or 1)
    assert len(answered) == expected, f"listeners on {answered}, {expected} expected"


async def test_a_document_written_through_the_content_writer_reads_back(
    cell: ch.CHClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    shard = await _pooled()
    entry = await directory_cases.place(unique_org("content-tier"), "docs", shard.shard)
    monkeypatch.setattr(content_writer, "_writers", content_writer._Writers())
    listener = writer_listener.Listener(writer_listener.bind(0, 1))
    content_writer.set_pod_address(f"127.0.0.1:{listener.port}")
    try:
        written = await content_writer.write(entry.org, entry.namespace, 0, [_write(entry, TEXT)])
        assert written == [None]
        got = await shard_reads.get(entry.org, entry.namespace, URI, principals())
        assert got.document is not None and got.coverage == []
        assert (got.document.text, got.document.revision) == (TEXT, 1)
    finally:
        await listener.stop()
        await _end_org_checks()
