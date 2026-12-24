"""A rolling Drive source's machine transcript on the real schema: the turn 26 days after
a job wrote the copy of an audio file hands the file to transcription again at its same
revision, the new job writes the copy again with a new derivation time, and the source's
`sync` block counts the job in `rederive_queued`, never in `rederived_total`; the job books
the quota of its own namespace alone. With the namespace's daily quota at 0 the job waits
`over_quota`, the governance sweep at the window's end removes the copy with cause
`rolling_expired`, and once the quota is raised the waiting job writes a fresh copy. A
strict window's copy is handed to no job and is removed at the window's end.

A defect these fail on: a transcript left past its window, a due copy fetched by the turn
instead of transcribed, a job counted as a copy derived again, a copy the quota holds kept
past its window or never written again, a strict copy transcribed again, and a job booked
in another namespace.

The turns, the jobs and the sweep run in this process (`_source_media`), at a turn time
set 26 or 27 days ahead.
"""

from __future__ import annotations

import json
import time
import uuid
from datetime import datetime, timedelta
from typing import Any

import pytest

from tests.integration import _in_process
from tests.integration import _source_media as m
from tests.integration._consolidation import process_stores
from tests.integration._resources import unique_org
from tests.integration.test_knowledge_transcribe_live import transcriber  # noqa: F401

pytestmark = pytest.mark.usefixtures("ch_target_required")

DUE = timedelta(days=26, hours=1)  # past the 28-day window's 48-hour margin
EXPIRED = timedelta(days=27, hours=1)  # past its expire age


def _at(monkeypatch: pytest.MonkeyPatch, module: Any, when: datetime) -> None:
    """`module` reads the time as `when`."""
    monkeypatch.setattr(module, "utc_now", lambda: when)


async def _swept(org: str, ns: str) -> Any:
    """The source's sweep by the governance pass's rolling leg; its tally."""
    from server.code.app.index.pass_budget import PassBudget
    from server.knowledge.app import rolling_sweep
    from server.knowledge.domain.sources import SYNC_WORKER_ACTOR
    from server.knowledge.store import sources as sources_store
    from server.memory.domain.provenance import pipeline_actor

    src = await sources_store.latest_source(org, ns, m.NAME)
    assert src is not None
    started = time.monotonic()
    with pipeline_actor(SYNC_WORKER_ACTOR):
        return await rolling_sweep.sweep(src, budget=PassBudget(started, started + 120))


async def _transcribed(
    jobs: list[m.Queued], org: str, ns: str
) -> tuple[m.Queued, dict[str, Any], datetime]:
    """The first turn's job run to its end: the job, its copy's metadata and when the copy
    was derived."""
    from server.core.datetimes import parse_iso_aware
    from server.knowledge.store import documents

    await m.sync(org, ns)
    (job,) = jobs
    ended = await m.run_job(job)
    assert (ended["state"], ended["error_code"]) == ("ready", ""), ended
    copy = await documents.get_one(org, ns, job.ref.address)
    assert copy is not None
    meta = json.loads(copy.metadata)
    derived = parse_iso_aware(meta.get("derived_at"))
    assert derived is not None and meta["source_terms"]
    return job, meta, derived


async def test_a_due_transcript_is_transcribed_again_before_its_window_ends(
    control_plane_url: str,
    ch_client: Any,
    mint_test_token: Any,
    transcriber: list[bytes],  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.knowledge.app import source_sync
    from server.knowledge.store import documents

    org, ns = unique_org("rolling-media"), f"docs-{uuid.uuid4().hex[:6]}"
    viewer = mint_test_token(org=org, namespaces=[ns], roles=["viewer"], subject="vic@acme.com")
    m.fleet(monkeypatch)
    jobs = m.queued(monkeypatch)
    m.seed_drive(ch_client, org, ns, ["audio"])

    async with process_stores(control_plane_url), m.folder(monkeypatch) as drive:
        first, _, derived = await _transcribed(jobs, org, ns)
        assert drive.streams == 1

        # Not due yet: the copy stands, and nothing is queued.
        _at(monkeypatch, source_sync, derived + timedelta(days=25))
        await m.sync(org, ns, full=True)
        assert len(jobs) == 1

        now = derived + DUE
        _at(monkeypatch, source_sync, now)
        await m.sync(org, ns, full=True)
        assert [j.ref.revision for j in jobs] == [drive.modified] * 2
        again = jobs[1]
        assert again.ref.address == first.ref.address and drive.streams == 1
        block = m.sync_block(control_plane_url, viewer, org, ns)
        assert (block["rederive_queued"], block["rederived_total"]) == (1, 0)

        ended = await m.run_job(again)
        assert (ended["state"], ended["error_code"]) == ("ready", ""), ended
        assert drive.streams == 2
        copy = await documents.get_one(org, ns, first.ref.address)
        assert copy is not None
        meta = json.loads(copy.metadata)
        assert meta["derived_at"] == now.isoformat()
        assert meta["source_revision"] == drive.modified and m.SAID[0] in copy.content

        # Derived again: the next turn finds it within its window.
        await m.sync(org, ns, full=True)
        assert len(jobs) == 2


async def test_a_due_transcript_the_quota_holds_is_removed_at_its_window_s_end(
    ch_client: Any,
    transcriber: list[bytes],  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.knowledge.app import (
        document_removals,
        ingest_jobs,
        ingest_run,
        rolling_sweep,
        source_sync,
    )
    from server.knowledge.store import documents
    from server.knowledge.store.ingestions import Lane
    from server.settings import settings

    org, ns = unique_org("rolling-media-quota"), f"docs-{uuid.uuid4().hex[:6]}"
    m.fleet(monkeypatch)
    jobs = m.queued(monkeypatch)
    m.seed_drive(ch_client, org, ns, ["audio"])

    async with _in_process.stores(), m.folder(monkeypatch) as drive:
        first, _, derived = await _transcribed(jobs, org, ns)
        monkeypatch.setattr(settings, "knowledge_stt_daily_audio_seconds", 0)
        _at(monkeypatch, source_sync, derived + DUE)
        await m.sync(org, ns, full=True)
        again = jobs[1]
        row = await ingest_jobs.get(org, ns, again.id)
        assert row is not None
        await ingest_run.take_and_run(row, lane=Lane.TRANSCRIBE)
        waiting = await ingest_jobs.get(org, ns, again.id)
        assert waiting is not None
        assert (waiting["state"], waiting["error_code"]) == ("pending", "over_quota"), waiting
        assert drive.streams == 1 and transcriber == [m.AUDIO]

        _at(monkeypatch, rolling_sweep, derived + EXPIRED)
        assert (await _swept(org, ns)).purged_unrederived == 1
        assert await documents.get_one(org, ns, first.ref.address) is None
        (record,) = await document_removals.removals_where(org, ns, state="removed", limit=10)
        assert (record.cause, record.source_name) == ("rolling_expired", m.NAME)

        # The quota raised, the waiting job writes a fresh copy, derived now: no copy
        # older than the window is served.
        now = derived + EXPIRED
        _at(monkeypatch, source_sync, now)
        monkeypatch.setattr(settings, "knowledge_stt_daily_audio_seconds", 86_400)
        ended = await m.run_job(again)
        assert (ended["state"], ended["error_code"]) == ("ready", ""), ended
        assert drive.streams == 2 and transcriber == [m.AUDIO, m.AUDIO]
        copy = await documents.get_one(org, ns, first.ref.address)
        assert copy is not None and m.SAID[0] in copy.content
        assert json.loads(copy.metadata)["derived_at"] == now.isoformat()


async def test_a_strict_window_s_transcript_is_removed_at_its_end_and_not_transcribed_again(
    ch_client: Any,
    transcriber: list[bytes],  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.knowledge.app import rolling_sweep, source_sync
    from server.knowledge.domain import rolling
    from server.knowledge.store import documents

    org, ns = unique_org("rolling-media-strict"), f"docs-{uuid.uuid4().hex[:6]}"
    m.fleet(monkeypatch)
    jobs = m.queued(monkeypatch)
    m.seed_drive(ch_client, org, ns, ["audio"], kind_options={rolling.REDERIVE_KEY: False})

    async with _in_process.stores(), m.folder(monkeypatch) as drive:
        first, _, derived = await _transcribed(jobs, org, ns)

        # Past the margin: a strict window hands nothing to transcription again.
        _at(monkeypatch, source_sync, derived + DUE)
        await m.sync(org, ns, full=True)
        assert len(jobs) == 1

        _at(monkeypatch, rolling_sweep, derived + EXPIRED)
        assert (await _swept(org, ns)).purged_unrederived == 1
        assert await documents.get_one(org, ns, first.ref.address) is None

        # Listed again at its revision, the file is skipped: no job, no copy.
        _at(monkeypatch, source_sync, derived + EXPIRED)
        await m.sync(org, ns, full=True)
        assert len(jobs) == 1 and drive.streams == 1 and transcriber == [m.AUDIO]
        assert await documents.get_one(org, ns, first.ref.address) is None


async def test_a_transcript_transcribed_again_books_its_own_namespace_s_quota(
    ch_client: Any,
    transcriber: list[bytes],  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.knowledge.app import media as app_media
    from server.knowledge.app import source_sync

    org = unique_org("rolling-media-tenants")
    ns_a, ns_b = (f"docs-{uuid.uuid4().hex[:6]}" for _ in range(2))
    m.fleet(monkeypatch)
    jobs = m.queued(monkeypatch)
    for ns in (ns_a, ns_b):
        m.seed_drive(ch_client, org, ns, ["audio"])

    async def used() -> dict[str, float]:
        return {ns: (await app_media.audio_seconds_today(org, ns))[0] for ns in (ns_a, ns_b)}

    async with _in_process.stores(), m.folder(monkeypatch):
        _, _, derived = await _transcribed(jobs, org, ns_a)
        await m.sync(org, ns_b)
        ended = await m.run_job(jobs[1])
        assert (jobs[1].namespace, ended["state"]) == (ns_b, "ready"), ended
        assert await used() == {ns_a: 95.0, ns_b: 95.0}

        _at(monkeypatch, source_sync, derived + DUE)
        await m.sync(org, ns_a, full=True)
        again = jobs[2]
        assert (len(jobs), again.namespace) == (3, ns_a)
        ended = await m.run_job(again)
        assert (ended["state"], ended["error_code"]) == ("ready", ""), ended
        assert await used() == {ns_a: 190.0, ns_b: 95.0}
