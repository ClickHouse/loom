"""With no transcriber for the format, a source that transcribes counts its media items
`no_extractor` and fetches nothing: a recording source's settled meeting with an audio
file and no transcript, and a Drive source's audio file. Neither store is asked for the
media's bytes, and no job is queued.

A defect these fail on: media streamed, or a job queued that no transcriber could take.

The turns run in this process (`_source_media`).
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest

from tests.integration import _source_media as m
from tests.integration._consolidation import process_stores
from tests.integration._resources import unique_org

pytestmark = pytest.mark.usefixtures("ch_target_required")


@pytest.fixture
def no_route(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.knowledge.app import extractors

    async def none(fmt: str, media_type: str = "") -> None:
        return None

    monkeypatch.setattr(extractors, "media_route", none)


@pytest.mark.usefixtures("no_route")
async def test_a_recording_source_counts_no_extractor_and_fetches_nothing(
    control_plane_url: str, ch_client: Any, mint_test_token: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.knowledge.app import ingest_jobs

    org, ns = unique_org("src-media-noroute"), f"calls-{uuid.uuid4().hex[:6]}"
    viewer = mint_test_token(org=org, namespaces=[ns], roles=["viewer"], subject="vic@acme.com")
    store = m.meetings(monkeypatch)
    m.fleet(monkeypatch)
    jobs = m.queued(monkeypatch)
    source_id = m.seed_recording(ch_client, org, ns, transcribe=True)

    async with process_stores(control_plane_url):
        await m.sync(org, ns)
        assert await ingest_jobs.latest_media_jobs(org, ns, source_id, limit=10) == ({}, True)
    assert jobs == [] and store.streams == []
    block = m.sync_block(control_plane_url, viewer, org, ns)
    assert block["unconverted_reasons"] == {"no_extractor": 1}, block
    assert block["pending_transcription"] == 0


@pytest.mark.usefixtures("no_route")
async def test_a_drive_source_counts_no_extractor_and_fetches_nothing(
    control_plane_url: str, ch_client: Any, mint_test_token: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.knowledge.app import ingest_jobs

    org, ns = unique_org("src-media-noroute-drive"), f"docs-{uuid.uuid4().hex[:6]}"
    viewer = mint_test_token(org=org, namespaces=[ns], roles=["viewer"], subject="vic@acme.com")
    m.fleet(monkeypatch)
    jobs = m.queued(monkeypatch)
    source_id = m.seed_drive(ch_client, org, ns, ["docs", "audio"])

    async with process_stores(control_plane_url), m.folder(monkeypatch) as drive:
        await m.sync(org, ns)
        assert await ingest_jobs.latest_media_jobs(org, ns, source_id, limit=10) == ({}, True)
    assert jobs == [] and drive.streams == 0
    block = m.sync_block(control_plane_url, viewer, org, ns)
    assert block["unconverted_reasons"] == {"no_extractor": 1}, block
