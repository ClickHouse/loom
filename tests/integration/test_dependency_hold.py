"""A dependency outage holds an ingest job or a synced source instead of charging it, end
to end on the server's stores. With the embedder not answering, the job's run goes back to
pending (`dependency_hold`, class `dependency`) with its attempt refunded, and the process
holds its passes; once the embedder answers again, the job's next run publishes it and
ends the hold. With a source's upstream not answering, its turn stores the upstream's hold
in its sync state and charges no item; a sync asked for once the upstream answers ends the
hold and writes the item. The job and the sync pass run in this process, as their workers
run them (the server under test runs no workers), with the reference extractor served in
process and the folder store answered here."""

from __future__ import annotations

import hashlib
import uuid
from typing import Any

import httpx
import pytest

from tests.integration._resources import unique_org
from tests.integration._source_states import stored_detail
from tests.integration._sources import seed_source
from tests.integration.test_knowledge_sources import DESIGN, FOLDER
from tests.integration.test_knowledge_sources import _ch_connected as _ch_connected  # the fixture

pytestmark = pytest.mark.usefixtures("ch_target_required")

SQL = b"-- Raw events are kept for 30 days.\nCREATE TABLE marmot_events (id UInt64) ENGINE = MergeTree ORDER BY id;\n"
NS = "team-holds"
KEY = '{"type": "service_account", "client_email": "a@b", "private_key": "k"}'


async def _op(c: httpx.AsyncClient, op: str, **body: Any) -> dict[str, Any]:
    r = await c.post(f"/v1/{op}", json=body)
    assert r.status_code == 200, r.text
    return dict(r.json())


async def _ingest(c: httpx.AsyncClient, org: str, ns: str, uri: str) -> str:
    r = await c.post(
        "/v1/knowledge.upload",
        params={
            "org": org,
            "namespace": ns,
            "filename": "retention.sql",
            "sha256": hashlib.sha256(SQL).hexdigest(),
        },
        content=SQL,
    )
    assert r.status_code == 201, r.text
    job = await _op(
        c,
        "knowledge.ingest",
        org=org,
        namespace=ns,
        upload_id=r.json()["upload_id"],
        source_uri=uri,
    )
    return str(job["ingestion_id"])


async def _work(org: str, ns: str, ingestion_id: str) -> tuple[str | None, dict[str, Any]]:
    """Run the job once in this process, as a worker pass that took it does: the state the
    run answers, and the job's row after it."""
    from server.core.ch import get_client, own_write_reads
    from server.knowledge.app import ingest_run
    from server.knowledge.store import ingestions

    ch = get_client()
    await ch.connect()
    try:
        job = await ingestions.get_ingestion(org, ns, ingestion_id)
        assert job is not None, ingestion_id
        state = await ingest_run.take_and_run(job)
        with own_write_reads():
            row = await ingestions.get_ingestion(org, ns, ingestion_id)
        assert row is not None, ingestion_id
        return state, row
    finally:
        await ch.disconnect()


@pytest.mark.usefixtures("reference_extractor")
@pytest.mark.asyncio
async def test_an_embedder_outage_holds_the_job_uncharged_and_its_recovery_publishes_it(
    control_plane_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One attempt allowed: a charged failure would fail the job, so a pending job after
    the outage is one whose attempt the hold refunded."""
    from server.core.errors import ProviderUnavailableError
    from server.embedding import get_embedder
    from server.knowledge.app import dependency_holds
    from server.settings import settings

    async def unanswered(texts: list[str]) -> list[list[float]]:
        raise ProviderUnavailableError("no answer", provider="fake", model="fake")

    org, ns = unique_org("dependency-hold"), "docs"
    uri = f"repo://retention-{uuid.uuid4().hex[:6]}.sql"
    monkeypatch.setattr(settings, "knowledge_ingest_max_attempts", 1)
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=60) as c:
        job_id = await _ingest(c, org, ns, uri)
        with monkeypatch.context() as m:
            # The probe that confirms the outage goes unanswered too.
            m.setattr(get_embedder(), "embed_many", unanswered)
            state, row = await _work(org, ns, job_id)
        assert state == "pending"
        assert (row["attempts"], row["failure_class"]) == (0, "dependency"), row
        held = await _op(c, "knowledge.ingest_status", org=org, namespace=ns, ingestion_id=job_id)
        assert (held["state"], held["error_code"], held["attempts"]) == (
            "pending",
            "dependency_hold",
            0,
        ), held
        hold = dependency_holds.held_shared()
        assert hold is not None and hold.dependency == "embedder"

        state, row = await _work(org, ns, job_id)
        assert state == "ready"
        assert (row["attempts"], row["failure_class"]) == (1, ""), row
        done = await _op(c, "knowledge.ingest_status", org=org, namespace=ns, ingestion_id=job_id)
        assert (done["state"], done["error_code"]) == ("ready", ""), done
        assert dependency_holds.held_shared() is None
        assert "embedder" in dependency_holds.recovered_since(None)
        doc = await _op(c, "knowledge.get", org=org, namespace=ns, source_uri=uri)
        assert "marmot_events" in doc["content"]


class _Drive:
    """A shared-folder store holding one native document. While `down`, the document's
    export answers 503, and so does every folder check after a refused export: the store
    stopped answering mid-turn, so the probe that confirms the outage goes unanswered too."""

    def __init__(self, file_id: str) -> None:
        self.file_id = file_id
        self.down = False
        self.refused = 0  # exports answered 503
        self.requests = 0
        self.client = httpx.AsyncClient(transport=httpx.MockTransport(self.answer))

    def answer(self, request: httpx.Request) -> httpx.Response:
        self.requests += 1
        path = request.url.path
        if path == f"/drive/v3/files/{FOLDER}":
            if self.down and self.refused:
                return httpx.Response(503)
            return httpx.Response(200, json={"mimeType": "application/vnd.google-apps.folder"})
        if path == "/drive/v3/files":
            listed = {
                "id": self.file_id,
                "name": "Join design",
                "mimeType": "application/vnd.google-apps.document",
                "modifiedTime": "2026-01-01T00:00:00.000Z",
                "webViewLink": f"https://docs.example.com/document/d/{self.file_id}/edit",
            }
            return httpx.Response(200, json={"files": [listed]})
        if path == f"/drive/v3/files/{self.file_id}/export":
            if self.down:
                self.refused += 1
                return httpx.Response(503)
            return httpx.Response(200, text=DESIGN.format(title="Join order"))
        return httpx.Response(404)


def _documents(ch: Any, org: str) -> int:
    rows = ch.query(
        "SELECT count() FROM loom.documents FINAL WHERE org = {org:String} "
        "AND namespace = {ns:String} AND superseded_at IS NULL",
        parameters={"org": org, "ns": NS},
    ).result_rows
    return int(rows[0][0])


@pytest.mark.asyncio
async def test_an_upstream_outage_holds_the_synced_source_until_a_sync_is_asked(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch, _ch_connected: Any
) -> None:
    """The export and the probe after it go unanswered: the turn ends `dependency_hold`
    with the upstream's first hold stored and no item charged, and the next pass skips
    the source. Once the store answers, a sync asked for after the hold began ends it,
    and the document is written."""
    from server.clients import gdrive
    from server.core.secrets_at_rest import seal
    from server.knowledge.app.source_sync import run_sync
    from server.knowledge.domain import failures
    from server.knowledge.domain.sources import sync_of_state

    async def _token(account: Any) -> str:
        return "tok"

    org, name = unique_org("dependency-hold-sync"), f"decks-{uuid.uuid4().hex[:6]}"
    seed_source(ch_client, org, NS, name, credential=seal("knowledge_sources.credential", KEY))
    drive = _Drive(f"1{uuid.uuid4().hex}")
    drive.down = True
    monkeypatch.setattr(gdrive, "access_token", _token)
    monkeypatch.setattr(gdrive, "get_client", lambda: drive.client)
    try:
        await run_sync(org=org, namespace=NS, only=name)
        detail = stored_detail(ch_client, org, NS, name)
        assert (detail["status"], detail["error"]) == ("dependency_hold", "upstream unavailable")
        hold = detail["dependency_hold"]
        assert (hold["dependency"], hold["backoff_s"]) == ("upstream", failures.HOLD_FIRST_S)
        # The stored state keeps the waits; a reader counts them.
        no_item = {"item": 0, "dependency": 0, "queued": 0}
        assert sync_of_state(detail)["failed_counts"] == no_item
        assert drive.refused == 1 and _documents(ch_client, org) == 0

        sent = drive.requests
        await run_sync(org=org, namespace=NS, only=name)
        assert drive.requests == sent, "the held source started no turn"

        drive.down = False
        await run_sync(org=org, namespace=NS, only=name, full=True)  # a sync asked for
        detail = stored_detail(ch_client, org, NS, name)
        assert detail["status"] == "ok" and "dependency_hold" not in detail
        assert sync_of_state(detail)["failed_counts"] == no_item
        assert _documents(ch_client, org) == 1
    finally:
        await drive.client.aclose()
