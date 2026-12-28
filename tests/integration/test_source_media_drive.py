"""A Drive source whose `include` names `audio`, on the server's stores: the folder's audio
file is queued as one source media job in the namespace while its turn fetches nothing,
and `knowledge.source.list` counts it `pending_transcription: 1`. The transcribe lane
streams the file's bytes to the transcriber and the ingest lane writes the transcript as
the source's copy at the file's address, at the file's own revision. The next turn finds
the copy unchanged and queues nothing. A file changed or trashed while its job waits
cancels the job `source_changed` with nothing streamed, and a changed one is queued at its
new revision by the next listing. With the upstream budget refusing, the job waits
`rate_limited` and asks the store for nothing.

A defect these fail on: a copy at another address or revision, a file transcribed again
while it is unchanged, an older revision's media streamed, a changed file never queued
again, media fetched by a turn, and a request sent past a refused draw.

The turns and jobs run in this process (`_source_media`).
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime
from typing import Any

import pytest

from tests.integration import _source_media as m
from tests.integration._consolidation import process_stores
from tests.integration._resources import unique_org
from tests.integration.test_knowledge_transcribe_live import transcriber  # noqa: F401

pytestmark = pytest.mark.usefixtures("ch_target_required")


async def test_an_audio_file_is_transcribed_once_into_its_copy(
    control_plane_url: str,
    ch_client: Any,
    mint_test_token: Any,
    transcriber: list[bytes],  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.knowledge.app import ingest_jobs
    from server.knowledge.domain import media
    from server.knowledge.store import documents

    org, ns = unique_org("src-media-drive"), f"docs-{uuid.uuid4().hex[:6]}"
    viewer = mint_test_token(org=org, namespaces=[ns], roles=["viewer"], subject="vic@acme.com")
    m.fleet(monkeypatch)
    jobs = m.queued(monkeypatch)
    source_id = m.seed_drive(ch_client, org, ns, ["docs", "audio"])

    async with process_stores(control_plane_url), m.folder(monkeypatch) as drive:
        await m.sync(org, ns)
        (job,) = jobs
        assert (job.org, job.namespace) == (org, ns)
        assert (job.ref.kind, job.ref.item_id, job.ref.revision) == (
            "gdrive",
            m.FILE,
            drive.modified,
        )
        row = await ingest_jobs.get(org, ns, job.id)
        assert row is not None and row["state"] == "pending"
        assert row["source_uri"] == media.job_uri(source_id, job.ref.address)
        assert drive.streams == 0
        block = m.sync_block(control_plane_url, viewer, org, ns)
        assert block["pending_transcription"] == 1 and block.get("transcription_codes") is None

        ended = await m.run_job(job)
        assert (ended["state"], ended["error_code"]) == ("ready", ""), ended
        assert drive.streams == 1 and transcriber == [m.AUDIO]
        copy = await documents.get_one(org, ns, job.ref.address)
        assert copy is not None
        meta = json.loads(copy.metadata)
        assert meta["source_revision"] == drive.modified
        assert meta[media.TRANSCRIBED_BY_KEY]["model"] == "transducer-0.6b-int8"
        assert m.SAID[0] in copy.content

        # Unchanged at the store: the next turn queues nothing and fetches nothing.
        await m.sync(org, ns)
        assert len(jobs) == 1 and drive.streams == 1
    assert m.sync_block(control_plane_url, viewer, org, ns)["pending_transcription"] == 0


@pytest.mark.parametrize("change", ["modified", "trashed"])
async def test_a_file_changed_while_its_job_waits_cancels_the_job(
    control_plane_url: str,
    ch_client: Any,
    transcriber: list[bytes],  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    change: str,
) -> None:
    from server.knowledge.app import ingest_jobs, ingest_run
    from server.knowledge.store.ingestions import Lane

    org, ns = unique_org("src-media-changed"), f"docs-{uuid.uuid4().hex[:6]}"
    m.fleet(monkeypatch)
    jobs = m.queued(monkeypatch)
    m.seed_drive(ch_client, org, ns, ["docs", "audio"])

    async with process_stores(control_plane_url), m.folder(monkeypatch) as drive:
        await m.sync(org, ns)
        (job,) = jobs
        if change == "trashed":
            drive.trashed = True
        else:
            drive.modified = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        row = await ingest_jobs.get(org, ns, job.id)
        assert row is not None
        await ingest_run.take_and_run(row, lane=Lane.TRANSCRIBE)
        ended = await ingest_jobs.get(org, ns, job.id)
        assert ended is not None
        assert (ended["state"], ended["error_code"]) == ("cancelled", "source_changed"), ended
        assert drive.streams == 0 and transcriber == []
        if change == "modified":
            # The next listing finds the new revision and queues it.
            await m.sync(org, ns)
            assert [j.ref.revision for j in jobs] == [job.ref.revision, drive.modified]


async def test_a_refused_draw_makes_the_job_wait_with_no_request(
    control_plane_url: str,
    ch_client: Any,
    transcriber: list[bytes],  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.core import upstream_budget
    from server.knowledge.app import ingest_jobs, ingest_run
    from server.knowledge.store.ingestions import Lane

    org, ns = unique_org("src-media-deny"), f"docs-{uuid.uuid4().hex[:6]}"
    m.fleet(monkeypatch)
    jobs = m.queued(monkeypatch)
    m.seed_drive(ch_client, org, ns, ["docs", "audio"])

    async with process_stores(control_plane_url), m.folder(monkeypatch) as drive:
        await m.sync(org, ns)
        (job,) = jobs
        sent = drive.requests

        async def paused(*args: Any, **kwargs: Any) -> upstream_budget.Deny:
            return upstream_budget.Deny(45.0, "paused", None)

        monkeypatch.setattr(upstream_budget, "acquire", paused)
        row = await ingest_jobs.get(org, ns, job.id)
        assert row is not None
        await ingest_run.take_and_run(row, lane=Lane.TRANSCRIBE)
        waiting = await ingest_jobs.get(org, ns, job.id)
        assert waiting is not None
        assert (waiting["state"], waiting["error_code"]) == ("pending", "rate_limited"), waiting
        assert int(waiting["attempts"]) == int(row["attempts"])
        assert drive.requests == sent and transcriber == []
