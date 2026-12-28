"""Before every replica runs the source media marker (`media.SOURCE_MEDIA_MIGRATION`), a
recording source cannot be set to transcribe: `knowledge.source.update` answers 503
`rollout_incomplete` and keeps the stored config. A config stored at the gate's edge, which
transcribes, queues no job while a replica still lags, and fetches no media.

A defect these fail on: a transcribing config written while an older replica serves, and
a job queued that an older transcribe worker would take.

The server runs in this process (`_in_process.served`), as do the turns.
"""

from __future__ import annotations

import json
import uuid
from typing import Any

import pytest

from server.core import instances
from tests.integration import _in_process
from tests.integration import _source_media as m
from tests.integration._resources import unique_org

pytestmark = pytest.mark.usefixtures("ch_target_required")


async def test_transcribing_waits_for_every_replica(
    ch_client: Any, mint_test_token: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.knowledge.app import ingest_jobs
    from server.knowledge.domain import media

    org, ns = unique_org("src-media-gate"), f"calls-{uuid.uuid4().hex[:6]}"
    admin = mint_test_token(org=org, namespaces=[ns], roles=["admin"], subject="ana@acme.com")
    store = m.meetings(monkeypatch)
    jobs = m.queued(monkeypatch)
    source_id = m.seed_recording(ch_client, org, ns)

    async def lagging(migration: int) -> bool | None:
        return migration != media.SOURCE_MEDIA_MIGRATION

    async def lagging_fresh(ch: Any, migration: int) -> bool | None:
        return await lagging(migration)

    async with _in_process.served(monkeypatch) as client:
        # Under `machines.require_fleet` and the cached gates alike.
        monkeypatch.setattr(instances, "fleet_state", lagging_fresh)
        monkeypatch.setattr(instances, "fleet_state_cached", lagging)
        m.fleet(monkeypatch, transcribes=False)
        config = {"provider": "zoom", "ids": [m.MEETING], "transcripts": "cloud"}
        sent = {
            "org": org,
            "namespace": ns,
            "name": m.NAME,
            "config": config | {"transcribe": True},
        }
        r = await client.post(
            "/v1/knowledge.source.update", json=sent, headers={"Authorization": f"Bearer {admin}"}
        )
        assert r.status_code == 503 and "rollout_incomplete" in r.text, r.text[:300]
        stored = ch_client.query(
            "SELECT config_json FROM loom.knowledge_sources FINAL"
            " WHERE org = {org:String} AND namespace = {ns:String} AND name = {name:String}",
            parameters={"org": org, "ns": ns, "name": m.NAME},
        ).result_rows
        assert [json.loads(c).get("transcribe") for (c,) in stored] == [None]

        # A config stored at the edge: the turn queues nothing while a replica lags.
        m.seed_recording(ch_client, org, ns, source_id, transcribe=True)
        await m.sync(org, ns)
        assert await ingest_jobs.latest_media_jobs(org, ns, source_id, limit=10) == ({}, True)
    assert jobs == [] and store.streams == []
