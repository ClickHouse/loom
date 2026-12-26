"""Streamed source media never reaches Loom's stores: after a recording source's job and a
Drive source's job both end with their copies written, no row of any ClickHouse table of
the org holds the media's digest, the stored blobs and uploads hold nothing of its size,
and each job row names no original.

A defect these fail on: media bytes buffered into the document store, an upload or a
blob, or the media's digest kept on any row.

The turns and jobs run in this process (`_source_media`).
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest

from tests.integration import _source_media as m
from tests.integration._consolidation import process_stores
from tests.integration._resources import unique_org
from tests.integration.test_knowledge_transcribe_live import transcriber  # noqa: F401

pytestmark = pytest.mark.usefixtures("ch_target_required")

_DIGEST_COLUMNS = (
    "SELECT table, name FROM system.columns WHERE database = 'loom'"
    " AND name IN ('sha256', 'transcript_sha256', 'content_sha256', 'artifact_sha256')"
    " AND table IN (SELECT table FROM system.columns WHERE database = 'loom' AND name = 'org')"
    " AND table IN (SELECT name FROM system.tables WHERE database = 'loom'"
    " AND engine LIKE '%MergeTree')"
)


def _holding(ch: Any, org: str, value: str) -> list[str]:
    """Each `table.column` of the org's rows that holds `value`."""
    held = []
    for table, column in ch.query(_DIGEST_COLUMNS).result_rows:
        found = ch.query(
            f"SELECT count() FROM loom.`{table}` WHERE org = {{org:String}}"
            f" AND toString(`{column}`) = {{v:String}}",
            parameters={"org": org, "v": value},
        ).result_rows[0][0]
        if found:
            held.append(f"{table}.{column}")
    return held


def _sized(ch: Any, org: str, size: int) -> list[str]:
    """Each blob or upload table with a row of the org of `size` bytes."""
    held = []
    for table in ("document_blobs", "knowledge_uploads"):
        found = ch.query(
            f"SELECT count() FROM loom.{table} WHERE org = {{org:String}} AND size = {{n:UInt64}}",
            parameters={"org": org, "n": size},
        ).result_rows[0][0]
        if found:
            held.append(table)
    return held


async def test_no_store_holds_the_media_of_an_ended_job(
    control_plane_url: str,
    ch_client: Any,
    transcriber: list[bytes],  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.knowledge.store import documents

    org = unique_org("src-media-nobytes")
    calls, docs = f"calls-{uuid.uuid4().hex[:6]}", f"docs-{uuid.uuid4().hex[:6]}"
    m.meetings(monkeypatch)
    m.fleet(monkeypatch)
    jobs = m.queued(monkeypatch)
    m.seed_recording(ch_client, org, calls, transcribe=True)
    m.seed_drive(ch_client, org, docs, ["docs", "audio"])

    async with process_stores(control_plane_url), m.folder(monkeypatch):
        await m.sync(org, calls)
        await m.sync(org, docs)
        assert {j.namespace for j in jobs} == {calls, docs}
        for job in jobs:
            ended = await m.run_job(job)
            assert ended["state"] == "ready", ended
            assert ended["sha256"] != m.AUDIO_SHA
            assert await documents.get_one(org, job.namespace, job.ref.address) is not None
    assert transcriber == [m.AUDIO, m.AUDIO]
    assert _holding(ch_client, org, m.AUDIO_SHA) == []
    assert _sized(ch_client, org, len(m.AUDIO)) == []
