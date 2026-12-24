"""A recording source that transcribes, on the server's stores: a meeting two days old
with an audio file and no transcript is queued as one source media job, which the
transcribe lane streams to the transcriber and the ingest lane writes as the source's
machine copy at the meeting's address, at the revision `stt:<start>`, by the sync worker,
class `imported`. The store's own transcript, once listed, replaces it at the next full
listing, and nothing is queued again; one listed while the job waits is kept, and the job
ends `ready`/`superseded` with nothing written. A source that does not transcribe counts
the meeting `no_transcript` and queues nothing.

A defect these fail on: a job queued for a meeting not yet settled or for a source that
does not transcribe, a copy written at another address or revision, a machine copy that
outlives or overwrites the store's transcript, and media fetched by a turn.

The turns and jobs run in this process (`_source_media`).
"""

from __future__ import annotations

import json
import uuid
from typing import Any

import pytest

from tests.integration import _source_media as m
from tests.integration._consolidation import process_stores
from tests.integration._resources import unique_org
from tests.integration.test_knowledge_transcribe_live import transcriber  # noqa: F401

pytestmark = pytest.mark.usefixtures("ch_target_required")


async def test_a_settled_meeting_with_no_transcript_is_transcribed_into_its_copy(
    control_plane_url: str,
    ch_client: Any,
    mint_test_token: Any,
    transcriber: list[bytes],  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.knowledge.app import ingest_jobs
    from server.knowledge.domain import media
    from server.knowledge.domain.sources import SYNC_WORKER_ACTOR
    from server.knowledge.store import documents

    org, ns = unique_org("src-media-rec"), f"calls-{uuid.uuid4().hex[:6]}"
    viewer = mint_test_token(org=org, namespaces=[ns], roles=["viewer"], subject="vic@acme.com")
    store = m.meetings(monkeypatch)
    m.fleet(monkeypatch)
    jobs = m.queued(monkeypatch)
    source_id = m.seed_recording(ch_client, org, ns, transcribe=True)

    async with process_stores(control_plane_url):
        await m.sync(org, ns)
        (job,) = jobs
        assert (job.org, job.namespace, job.ref.revision) == (org, ns, store.at)
        assert (job.ref.kind, job.ref.file_id) == ("recording", "a1")
        row = await ingest_jobs.get(org, ns, job.id)
        assert row is not None and row["state"] == "pending"
        assert row["source_uri"] == media.job_uri(source_id, job.ref.address)
        assert store.streams == []  # the turn fetched no media
        assert m.sync_block(control_plane_url, viewer, org, ns)["pending_transcription"] == 1

        ended = await m.run_job(job)
        assert (ended["state"], ended["error_code"]) == ("ready", ""), ended
        assert store.streams == [m.AUDIO_URL] and transcriber == [m.AUDIO]
        copy = await documents.get_one(org, ns, job.ref.address)
        assert copy is not None
        meta = json.loads(copy.metadata)
        assert meta["source_revision"] == media.machine_revision(store.at)
        assert meta[media.TRANSCRIBED_BY_KEY]["model"] == "transducer-0.6b-int8"
        assert (copy.actor, copy.source_class) == (SYNC_WORKER_ACTOR, "imported")
        assert m.SAID[0] in copy.content

        # The store's own transcript comes: the next full listing writes it over the copy.
        store.add_transcript()
        await m.sync(org, ns, full=True)
        replaced = await documents.get_one(org, ns, job.ref.address)
        assert replaced is not None
        revision = json.loads(replaced.metadata)["source_revision"]
        assert not media.is_machine(revision), revision
        assert m.STORE_LINE in replaced.content and m.SAID[0] not in replaced.content
        assert len(jobs) == 1 and store.streams == [m.AUDIO_URL]
    assert m.sync_block(control_plane_url, viewer, org, ns)["pending_transcription"] == 0


async def test_a_store_transcript_listed_while_the_job_waits_is_kept(
    control_plane_url: str,
    ch_client: Any,
    transcriber: list[bytes],  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.knowledge.domain import media
    from server.knowledge.store import documents

    org, ns = unique_org("src-media-sup"), f"calls-{uuid.uuid4().hex[:6]}"
    store = m.meetings(monkeypatch)
    m.fleet(monkeypatch)
    jobs = m.queued(monkeypatch)
    m.seed_recording(ch_client, org, ns, transcribe=True)

    async with process_stores(control_plane_url):
        await m.sync(org, ns)
        (job,) = jobs
        # The store finishes its transcript before the job runs: a listing writes it.
        store.add_transcript()
        await m.sync(org, ns, full=True)
        head = await documents.get_one(org, ns, job.ref.address)
        assert head is not None and m.STORE_LINE in head.content

        ended = await m.run_job(job)
        assert (ended["state"], ended["error_code"]) == ("ready", "superseded"), ended
        kept = await documents.get_one(org, ns, job.ref.address)
        assert kept is not None
        assert not media.is_machine(json.loads(kept.metadata)["source_revision"])
        assert m.STORE_LINE in kept.content and m.SAID[0] not in kept.content
        assert len(jobs) == 1


async def test_a_source_that_does_not_transcribe_queues_nothing(
    control_plane_url: str,
    ch_client: Any,
    mint_test_token: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.knowledge.app import ingest_jobs

    org, ns = unique_org("src-media-off"), f"calls-{uuid.uuid4().hex[:6]}"
    viewer = mint_test_token(org=org, namespaces=[ns], roles=["viewer"], subject="vic@acme.com")
    store = m.meetings(monkeypatch)
    m.fleet(monkeypatch)
    jobs = m.queued(monkeypatch)
    source_id = m.seed_recording(ch_client, org, ns)

    async with process_stores(control_plane_url):
        await m.sync(org, ns)
        assert await ingest_jobs.latest_media_jobs(org, ns, source_id, limit=10) == ({}, True)
    assert jobs == [] and store.streams == []
    block = m.sync_block(control_plane_url, viewer, org, ns)
    assert block["unconverted_reasons"] == {"no_transcript": 1}, block
