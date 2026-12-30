"""The transcription a dry run of an add and a check project, through the real operations
in this process (`_in_process.served`): a folder of one audio file the store gives a size
and no length for answers its hours, estimated, against the namespace's daily quota and
the route of `test_knowledge_transcribe_live`'s transcriber, and the dry run stores
nothing. A source whose `include` names no media answers none, and a listing the store
refuses answers none, marked unread, beside the probe's own answer. A recording source
read by scope over 20 people projects each person's newest month, and a stored recording
source of an id list projects its meeting on its check.

A defect these fail on: an answer that drops the projection or names another route, a
length read as exact when the store gave only a size, a dry run that stores the source, a
failed listing answered as a source with no media or failing the dry run, and a recording
projection that leaves out the people after the first.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
import pytest_asyncio

from tests.integration import _in_process
from tests.integration import _source_media as m
from tests.integration._resources import unique_org
from tests.integration.test_knowledge_transcribe_live import transcriber  # noqa: F401

pytestmark = pytest.mark.usefixtures("ch_target_required")

LINK = f"https://drive.google.com/drive/folders/{m.FOLDER}"
ZOOM_KEY = '{"account_id": "acc", "client_id": "zc", "client_secret": "zs"}'
PEOPLE = [f"person{n}@example.com" for n in range(20)]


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


def _drive_add(org: str, ns: str, **kw: Any) -> dict[str, Any]:
    return {
        "org": org,
        "namespace": ns,
        "name": "standups",
        "kind": "gdrive",
        "credential": m._KEY,
        "links": [LINK],
        "include": ["audio"],
        "dry_run": True,
        **kw,
    }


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
    # One byte a second: the file's 4,099 bytes are 1.1 h, transcribed again every 26 days
    # of the 28-day window (the default 48 h margin).
    monkeypatch.setattr(media_projection, "ASSUMED_BYTES_PER_S", 1)
    hours = round(len(m.AUDIO) / 3600, 1)
    per_window = round(len(m.AUDIO) / 3600 * 28 / 26, 1)
    add = _drive_add(org, ns)
    async with m.folder(monkeypatch) as drive:
        dry = await _post(client, admin, "knowledge.source.add", add)
        t = dry["transcription"]
        assert dry["transcription_unread"] is False
        assert (t["route"], t["files_counted"], t["estimated"]) == ("local", 1, True)
        assert (t["audio_hours_per_window"], t["window_days"], t["daily_quota_hours"]) == (
            per_window,
            28,
            1.0,
        )
        assert (t["fits"], t["backfill_hours"], t["backfill_days"]) == (True, hours, None)
        assert t["backfill_days_at_quota"] == 2 and t["cost_usd_per_window"] is None
        assert t["untranscribed"] == []
        assert await sources_store.latest_source(org, ns, "standups") is None
        assert drive.streams == 0 and transcriber == []

        # A source of documents alone transcribes nothing.
        docs = await _post(client, admin, "knowledge.source.add", add | {"include": ["docs"]})
        assert docs.get("transcription") is None and docs["transcription_unread"] is False

        m.seed_drive(ch_client, org, ns, ["audio"])
        checked = await _post(
            client, admin, "knowledge.source.check", {"org": org, "namespace": ns, "name": m.NAME}
        )
        assert checked["reachable"] is True, checked
        assert checked["transcription"] == t


async def test_a_listing_the_store_refuses_answers_no_projection_beside_the_probe(
    client: Any,
    mint_test_token: Any,
    transcriber: list[bytes],  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The probe lists the folder; the projection's own listing of the files' lengths is
    refused: no projection, marked unread, and the probe answered as ever."""
    from server.clients import gdrive
    from server.clients._vendor import VendorError

    org, ns = unique_org("dry-run-stt-refused"), f"docs-{uuid.uuid4().hex[:6]}"
    admin = mint_test_token(org=org, namespaces=[ns], roles=["admin", "writer"])
    m.fleet(monkeypatch)

    async def refused(*args: Any, **kwargs: Any) -> Any:
        raise VendorError("listing: http_400", status=400)

    async with m.folder(monkeypatch):
        monkeypatch.setattr(gdrive, "list_query", refused)
        dry = await _post(client, admin, "knowledge.source.add", _drive_add(org, ns))
    assert dry["transcription"] is None and dry["transcription_unread"] is True
    assert dry["probe"]["documents"] == 1


async def test_a_recording_dry_run_of_twenty_people_projects_each_one_s_month(
    client: Any,
    mint_test_token: Any,
    transcriber: list[bytes],  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each of the 20 people the scope reads had one hour-long meeting with no transcript
    this month: the probe lists the first, the projection the other 19, and the 20 hours
    are a whole window's, which a quota of an hour a day covers over 20 days. The
    transcriber takes audio alone: each meeting's audio file counts, and video is named as
    taken by no route."""
    import httpx

    from server.clients import recording
    from server.knowledge.store import sources as sources_store
    from server.settings import settings
    from tests.fixtures.recording_store import RecordingStore

    org, ns = unique_org("dry-run-stt-rec"), f"calls-{uuid.uuid4().hex[:6]}"
    admin = mint_test_token(org=org, namespaces=[ns], roles=["admin", "writer"])
    m.fleet(monkeypatch)
    monkeypatch.setattr(settings, "knowledge_stt_daily_audio_seconds", 3600)
    store = RecordingStore()
    started = (datetime.now(UTC) - timedelta(days=3)).strftime("%Y-%m-%dT%H:%M:%SZ")
    for n, email in enumerate(PEOPLE):
        store.add_user(f"u-{n}", email)
        meeting = store.meeting(f"m-{n}", started, transcript=False)
        audio = {"id": f"a-m-{n}", "file_type": "M4A", "status": "completed"}
        meeting["recording_files"].append(audio)
        store.add_meeting(email, meeting | {"duration": 60})
    store_client = httpx.AsyncClient(transport=httpx.MockTransport(store.answer))
    monkeypatch.setattr(recording, "get_client", lambda: store_client)
    config = {"provider": "zoom", "scope": "users", "users": PEOPLE, "transcribe": True}
    body = {
        "org": org,
        "namespace": ns,
        "name": "team-calls",
        "kind": "recording",
        "config": config | {"audience": "namespace"},
        "credential": ZOOM_KEY,
        "dry_run": True,
    }
    try:
        dry = await _post(client, admin, "knowledge.source.add", body)
    finally:
        await store_client.aclose()
    assert dry["probe"]["users"] == 20 and dry["notice"]
    t = dry["transcription"]
    assert (t["route"], t["files_counted"], t["cut"], t["estimated"]) == ("local", 20, False, False)
    assert (t["audio_hours_per_window"], t["window_days"], t["fits"]) == (20.0, 30, True)
    assert (t["backfill_hours"], t["backfill_days"], t["backfill_days_at_quota"]) == (20.0, 30, 20)
    assert t["untranscribed"] == [{"kind": "video", "reason": "no_route"}]
    assert sorted({user for user, *_ in store.listings()}) == sorted(PEOPLE)
    assert await sources_store.latest_source(org, ns, "team-calls") is None


async def test_a_check_of_a_stored_recording_source_projects_its_meetings(
    client: Any,
    ch_client: Any,
    mint_test_token: Any,
    transcriber: list[bytes],  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An id list's one meeting, whose audio the store gives a size and no length for, on a
    stored source that transcribes; a stored source without media answers none."""
    from server.knowledge.app import media_projection

    org, ns = unique_org("check-stt-rec"), f"calls-{uuid.uuid4().hex[:6]}"
    admin = mint_test_token(org=org, namespaces=[ns], roles=["admin", "writer"])
    m.fleet(monkeypatch)
    m.meetings(monkeypatch)
    monkeypatch.setattr(media_projection, "ASSUMED_BYTES_PER_S", 1)
    m.seed_recording(ch_client, org, ns, transcribe=True)
    check = {"org": org, "namespace": ns, "name": m.NAME}
    checked = await _post(client, admin, "knowledge.source.check", check)
    assert checked["reachable"] is True, checked
    t = checked["transcription"]
    assert (t["route"], t["files_counted"], t["estimated"]) == ("local", 1, True)
    hours = round(len(m.AUDIO) / 3600, 1)
    assert (t["audio_hours_per_window"], t["window_days"], t["backfill_days"]) == (hours, 30, 30)

    m.seed_recording(ch_client, org, ns)
    checked = await _post(client, admin, "knowledge.source.check", check)
    assert checked["reachable"] is True, checked
    assert checked["transcription"] is None and checked["transcription_unread"] is False
