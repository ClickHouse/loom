"""Source media jobs run in this process against the server's stores: a meeting store
whose one meeting has an audio file and no transcript (`meetings`), a Drive folder whose
one file is audio (`folder`), the transcriber of `test_knowledge_transcribe_live`, and a
job run through the transcribe lane and then the ingest lane, as their workers run it
(`run_job`). `queued` keeps each job a turn queued, with the item it names, and `fleet`
says whether every replica transcribes a source's media. Each store counts the media
streams it opened, so a test tells a turn that fetched nothing from one that did.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest

from server.core import instances
from tests.integration._sources import put_source
from tests.integration.test_knowledge_transcribe_live import AUDIO, SAID

AUDIO_SHA = hashlib.sha256(AUDIO).hexdigest()
NAME = "calls"
MEETING = "84512345678"
INSTANCE = "aB3dE5fG7hJ9kL1mN3pQ5r=="
AUDIO_URL = "https://acme.zoom.us/rec/download/a1"
FOLDER = "1AbCdEfGhIjKlMnOp"
FILE = "1QrStUvWxYz0123456"
# The store's own transcript, which replaces a machine copy once it is listed.
STORE_LINE = "We settle the quarterly harbour budget on Monday."
_KEY = '{"type": "service_account", "client_email": "a@example.com", "private_key": "k"}'

__all__ = [
    "AUDIO",
    "AUDIO_SHA",
    "AUDIO_URL",
    "FILE",
    "FOLDER",
    "NAME",
    "SAID",
    "STORE_LINE",
    "Body",
    "Folder",
    "Meetings",
    "Queued",
    "fleet",
    "folder",
    "meetings",
    "queued",
    "run_job",
    "seed_drive",
    "seed_recording",
    "sync",
    "sync_block",
]


@dataclass(frozen=True)
class Body:
    """A streamed answer of the media as `_vendor.CappedStream` hands it on."""

    size: int | None
    media_type: str

    async def chunks(self) -> AsyncIterator[bytes]:
        for at in range(0, len(AUDIO), 1024):
            yield AUDIO[at : at + 1024]


@dataclass
class Meetings:
    """One meeting of the store, started `started`, with its recording's files; `streams`
    names every media file opened."""

    started: datetime
    files: list[dict[str, Any]]
    streams: list[str] = field(default_factory=list)

    @property
    def at(self) -> str:
        return self.started.strftime("%Y-%m-%dT%H:%M:%SZ")

    def add_transcript(self) -> None:
        """The store finished its own transcript of the meeting."""
        self.files.append(
            {
                "id": "t1",
                "file_type": "TRANSCRIPT",
                "status": "completed",
                "download_url": "https://acme.zoom.us/rec/download/t1.vtt",
                "recording_start": self.at,
            }
        )


def meetings(monkeypatch: pytest.MonkeyPatch, *, hours: int = 49) -> Meetings:
    """The store's answers for one meeting `hours` old, with an audio file, no transcript
    and one participant; the credential opens and reads participants."""
    from server.clients import recording
    from server.knowledge.app import sources as source_ops

    started = (datetime.now(UTC) - timedelta(hours=hours)).replace(microsecond=0)
    audio = {
        "id": "a1",
        "file_type": "M4A",
        "status": "completed",
        "file_size": len(AUDIO),
        "download_url": AUDIO_URL,
    }
    store = Meetings(started, [audio])

    async def token(credential: str) -> Any:
        scopes = {"meeting:read:list_past_participants:admin", "cloud_recording:read:admin"}
        return recording.ZoomToken("zoom-token", frozenset(scopes))

    async def instances(token: str, meeting_id: str) -> list[dict[str, Any]]:
        return [{"uuid": INSTANCE, "start_time": store.at}]

    async def found(token: str, instance: str) -> dict[str, Any]:
        files = [dict(f) for f in store.files]
        return {"topic": "Harbour board", "share_url": "", "recording_files": files}

    async def participants(token: str, instance: str) -> list[dict[str, Any]]:
        return [{"name": "Ana Ruiz", "user_email": "ana@acme.com", "id": "u1"}]

    async def download(token: str, url: str, *, max_bytes: int) -> str:
        return f"WEBVTT\n\n1\n00:00:01.000 --> 00:00:09.000\nAna Ruiz: {STORE_LINE}\n"

    @contextlib.asynccontextmanager
    async def stream_file(token: str, url: str, *, max_bytes: int) -> AsyncIterator[Body]:
        store.streams.append(url)
        yield Body(len(AUDIO), "audio/mp4")

    opened = source_ops.credential_of

    def credential_of(src: Any, *, warn: bool = True) -> Any:
        """The store's credential for a recording source; any other source's own."""
        return '{"account_id": "a"}' if src.kind == "recording" else opened(src, warn=warn)

    monkeypatch.setattr(source_ops, "credential_of", credential_of)
    monkeypatch.setattr(recording, "zoom_token", token)
    monkeypatch.setattr(recording, "zoom_instances", instances)
    monkeypatch.setattr(recording, "zoom_recording", found)
    monkeypatch.setattr(recording, "zoom_participants", participants)
    monkeypatch.setattr(recording, "zoom_download", download)
    monkeypatch.setattr(recording, "stream_file", stream_file)
    return store


@dataclass
class Folder:
    """One shared folder holding one audio file at `modified`, in the trash once `trashed`;
    `streams` counts the downloads of its bytes and `requests` every request the store
    got."""

    modified: str
    trashed: bool = False
    streams: int = 0
    requests: int = 0

    def listed(self) -> dict[str, Any]:
        return {
            "id": FILE,
            "name": "standup.mp3",
            "mimeType": "audio/mpeg",
            "modifiedTime": self.modified,
            "size": str(len(AUDIO)),
            "webViewLink": f"https://drive.example.com/file/d/{FILE}/view",
        }


@contextlib.asynccontextmanager
async def folder(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Folder]:
    """The Drive API for `Folder`: its folder, a listing that holds the audio file when
    the query asks for audio, the file's metadata and its bytes."""
    from server.clients import gdrive

    modified = (datetime.now(UTC) - timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    drive = Folder(modified)

    def answer(request: httpx.Request) -> httpx.Response:
        drive.requests += 1
        path = request.url.path
        if path == f"/drive/v3/files/{FOLDER}":
            return httpx.Response(200, json={"mimeType": "application/vnd.google-apps.folder"})
        if path == "/drive/v3/files":
            asked = "audio/" in request.url.params.get("q", "")
            return httpx.Response(200, json={"files": [drive.listed()] if asked else []})
        if path == f"/drive/v3/files/{FILE}":
            if request.url.params.get("alt") == "media":
                drive.streams += 1
                headers = {"content-type": "audio/mpeg", "content-length": str(len(AUDIO))}
                return httpx.Response(200, content=AUDIO, headers=headers)
            return httpx.Response(200, json={**drive.listed(), "trashed": drive.trashed})
        return httpx.Response(404)

    client = httpx.AsyncClient(transport=httpx.MockTransport(answer))

    async def token(account: Any) -> str:
        return "tok"

    monkeypatch.setattr(gdrive, "access_token", token)
    monkeypatch.setattr(gdrive, "get_client", lambda: client)
    try:
        yield drive
    finally:
        await client.aclose()


def fleet(monkeypatch: pytest.MonkeyPatch, *, transcribes: bool = True) -> None:
    """Whether every replica runs the source media marker, as a job's submit reads it; every
    other migration is run."""
    from server.knowledge.domain import media

    async def at(migration: int) -> bool:
        return transcribes or migration != media.SOURCE_MEDIA_MIGRATION

    monkeypatch.setattr(instances, "fleet_at_cached", at)


@dataclass(frozen=True)
class Queued:
    """A job a turn queued: where it lives, its id and the item it names."""

    org: str
    namespace: str
    id: str
    ref: Any


def queued(monkeypatch: pytest.MonkeyPatch) -> list[Queued]:
    """Every job `media_sources.submit` queues from here on."""
    from server.knowledge.app import media_sources
    from server.knowledge.domain.sources import home

    real = media_sources.submit
    found: list[Queued] = []

    async def submit(src: Any, ref: Any, *, fmt: str, media_type: str) -> str | None:
        job_id = await real(src, ref, fmt=fmt, media_type=media_type)
        if job_id is not None:
            found.append(Queued(src.org, home(src)[0], job_id, ref))
        return job_id

    monkeypatch.setattr(media_sources, "submit", submit)
    return found


def seed_recording(ch: Any, org: str, ns: str, source_id: str = "", **config: Any) -> str:
    """A recording source of the one meeting, as an add stores it, with `config` over
    its cloud-transcript scope, under `source_id` (a new one when empty); its id."""
    source_id = source_id or str(uuid.uuid4())
    stored = {"provider": "zoom", "ids": [MEETING], "transcripts": "cloud", **config}
    put_source(
        ch,
        {
            "org": org,
            "namespace": ns,
            "name": NAME,
            "source_id": source_id,
            "kind": "recording",
            "config_json": json.dumps(stored),
            "credential_enc": "not-sealed",
            "created_by": "ana",
            "active": True,
            "credential_mode": "shared",
        },
    )
    return source_id


def seed_drive(
    ch: Any, org: str, ns: str, include: list[str], *, kind_options: dict[str, Any] | None = None
) -> str:
    """A Drive source of the folder through a shared service account, reading `include`,
    with `kind_options` as an add stores them; its id."""
    from server.core.secrets_at_rest import seal

    source_id = str(uuid.uuid4())
    options = {"options_json": json.dumps({"kind_options": kind_options})} if kind_options else {}
    put_source(
        ch,
        {
            "org": org,
            "namespace": ns,
            "name": NAME,
            "source_id": source_id,
            "kind": "gdrive",
            "config_json": json.dumps({"folder_ids": [FOLDER], "include": include}),
            "credential_enc": seal("knowledge_sources.credential", _KEY),
            "created_by": "ana",
            "active": True,
            **options,
        },
    )
    return source_id


async def sync(org: str, ns: str, *, full: bool = False) -> None:
    """One sync turn of the source, in this process."""
    from server.knowledge.app.source_sync import run_sync

    done = await run_sync(org=org, namespace=ns, only=NAME, full=full)
    assert done.failed == 0, done.errors


async def run_job(job: Queued) -> dict[str, Any]:
    """The job through the transcribe lane and then the ingest lane, as their workers run
    it; the row it ends with."""
    from server.knowledge.app import ingest_jobs, ingest_run
    from server.knowledge.store.ingestions import Lane

    for lane in (Lane.TRANSCRIBE, Lane.INGEST):
        row = await ingest_jobs.get(job.org, job.namespace, job.id)
        assert row is not None, job
        await ingest_run.take_and_run(row, lane=lane)
    ended = await ingest_jobs.get(job.org, job.namespace, job.id)
    assert ended is not None, job
    return ended


def sync_block(base: str, token: str, org: str, ns: str) -> dict[str, Any]:
    """The source's `sync` block as `knowledge.source.list` answers `token`."""
    r = httpx.post(
        f"{base}/v1/knowledge.source.list",
        json={"org": org, "namespace": ns},
        headers={"Authorization": f"Bearer {token}"},
        timeout=60,
    )
    assert r.status_code == 200, r.text[:300]
    (entry,) = [s for s in r.json()["sources"] if s["name"] == NAME]
    return dict(entry["sync"])
