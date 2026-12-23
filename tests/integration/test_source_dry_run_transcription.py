"""The transcription a dry run of a Drive add and a check project, through the real
operations in this process (`_in_process.served`): a folder of one audio file the store
gives a size and no length for answers its hours, estimated, against the namespace's daily
quota and the route of `test_knowledge_transcribe_live`'s transcriber, and the dry run
stores nothing. A source whose `include` names no media answers none.

A defect these fail on: an answer that drops the projection or names another route, a
length read as exact when the store gave only a size, and a dry run that stores the
source.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from typing import Any

import pytest
import pytest_asyncio

from tests.integration import _in_process
from tests.integration import _source_media as m
from tests.integration._resources import unique_org
from tests.integration.test_knowledge_transcribe_live import transcriber  # noqa: F401

pytestmark = pytest.mark.usefixtures("ch_target_required")

LINK = f"https://drive.google.com/drive/folders/{m.FOLDER}"


@pytest_asyncio.fixture
async def client(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Any]:
    """The server in this process (`_in_process.served`)."""
    async with _in_process.served(monkeypatch) as c:
        yield c


async def _post(client: Any, bearer: str, op: str, body: dict[str, Any]) -> dict[str, Any]:
    r = await client.post(
        f"/v1/{op}", json=body, headers={"Authorization": f"Bearer {bearer}"}, timeout=60.0
    )
    assert r.status_code == 200, r.text[:500]
    return dict(r.json())


async def test_a_drive_dry_run_and_a_check_project_the_folder_s_audio(
    client: Any,
    ch_client: Any,
    mint_test_token: Any,
    transcriber: list[bytes],  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.knowledge.app import media_projection
    from server.knowledge.store import sources as sources_store
    from server.settings import settings

    org, ns = unique_org("dry-run-stt"), f"docs-{uuid.uuid4().hex[:6]}"
    admin = mint_test_token(org=org, namespaces=[ns], roles=["admin", "writer"])
    m.fleet(monkeypatch)
    monkeypatch.setattr(settings, "knowledge_stt_daily_audio_seconds", 3600)
    # One byte a second: the file's 4,099 bytes are 1.1 h.
    monkeypatch.setattr(media_projection, "ASSUMED_BYTES_PER_S", 1)
    hours = round(len(m.AUDIO) / 3600, 1)
    add = {
        "org": org,
        "namespace": ns,
        "name": "standups",
        "kind": "gdrive",
        "credential": m._KEY,
        "links": [LINK],
        "include": ["audio"],
        "dry_run": True,
    }
    async with m.folder(monkeypatch) as drive:
        dry = await _post(client, admin, "knowledge.source.add", add)
        t = dry["transcription"]
        assert (t["route"], t["files_counted"], t["estimated"]) == ("local", 1, True)
        assert (t["audio_hours_per_window"], t["window_days"], t["daily_quota_hours"]) == (
            hours,
            28,
            1.0,
        )
        assert (t["fits"], t["backfill_hours"], t["backfill_days"]) == (True, hours, None)
        assert t["backfill_days_at_quota"] == 2 and t["cost_usd_per_window"] is None
        assert await sources_store.latest_source(org, ns, "standups") is None
        assert drive.streams == 0 and transcriber == []

        # A source of documents alone transcribes nothing.
        docs = await _post(client, admin, "knowledge.source.add", add | {"include": ["docs"]})
        assert docs.get("transcription") is None

        m.seed_drive(ch_client, org, ns, ["audio"])
        checked = await _post(
            client, admin, "knowledge.source.check", {"org": org, "namespace": ns, "name": m.NAME}
        )
        assert checked["reachable"] is True, checked
        assert checked["transcription"] == t
