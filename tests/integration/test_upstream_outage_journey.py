# ruff: noqa: F811 — the fixtures are imported and named in signatures
"""An upstream that rate-limits a shared document source, then goes down, then answers
again, against a running server. The owner's webhook gets one `source.state_changed` as
the source starts failing and one as it recovers, and none for the rate-limited turn. No
copy is retired or lost on the way. Once the store answers, a retry of the source's
dependency failures re-queues what the org's list of every source counts. The retry is
asked through the op Health -> Sources sends and through `loom knowledge source sync-now
--retry`, and the turn it starts writes every changed document.

The source's turns run in this process on the server's stores, against a folder store
answered here, and so does the delivery worker's pass, as `test_source_state_notices.py`
runs it. The server under test answers every op, each answer read through its op's
output model."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest
from pydantic import BaseModel

from server.cli import app as cli_app
from server.knowledge.api.models_source_health import OrgSourceRow, SourceListOrgOutput
from server.knowledge.api.models_sources import (
    FailedCountsOut,
    KnowledgeSourceInspectOutput,
    KnowledgeSourceListOutput,
    KnowledgeSourceSync,
    KnowledgeSourceSyncNowOutput,
)
from server.memory.workers import webhook_deliver
from tests.integration._sources import NAME
from tests.integration.test_knowledge_sources import _ch_connected  # noqa: F401 — fixture reuse
from tests.integration.test_memory_webhooks import (
    SECRET,
    Receiver,
    receiver,  # noqa: F401 — fixture reuse
)
from tests.integration.test_source_state_notices import (
    FOLDER,
    OUTAGE,
    Place,
    _ref,
    _transitions,
    place,  # noqa: F401 — fixture reuse
)

pytestmark = pytest.mark.asyncio

DOCUMENTS = 3
# Each document's `modifiedTime` at the store's revisions.
REVISIONS = {1: "2026-01-01T00:00:00.000Z", 2: "2026-01-02T00:00:00.000Z"}
NO_FAILURES = FailedCountsOut(item=0, dependency=0, queued=0)


class Folder:
    """A shared folder of native documents at `revision`. With `throttled`, its next call
    is answered 429 with a one-second `Retry-After`; while `down`, every call is answered
    503 with `OUTAGE`."""

    def __init__(self) -> None:
        self.ids = [f"1{uuid.uuid4().hex}" for _ in range(DOCUMENTS)]
        self.revision = 1
        self.throttled = False
        self.down = False
        self.client = httpx.AsyncClient(transport=httpx.MockTransport(self.answer))

    async def answer(self, request: httpx.Request) -> httpx.Response:
        if self.throttled:
            self.throttled = False
            return httpx.Response(429, headers={"Retry-After": "1"})
        if self.down:
            return httpx.Response(503, text=OUTAGE)
        path = request.url.path
        if path == f"/drive/v3/files/{FOLDER}":
            return httpx.Response(200, json={"mimeType": "application/vnd.google-apps.folder"})
        if path == "/drive/v3/files":
            return httpx.Response(200, json={"files": [self.listed(i) for i in self.ids]})
        file_id = path.split("/")[-2] if path.endswith("/export") else ""
        if file_id in self.ids:
            n = self.ids.index(file_id)
            text = f"# Runbook {n}\n\nRevision {self.revision} keeps the cache warm.\n"
            return httpx.Response(200, text=text)
        return httpx.Response(404)

    def listed(self, file_id: str) -> dict[str, str]:
        return {
            "id": file_id,
            "name": f"Runbook {self.ids.index(file_id)}",
            "mimeType": "application/vnd.google-apps.document",
            "modifiedTime": REVISIONS[self.revision],
            "webViewLink": f"https://docs.example.com/document/d/{file_id}/edit",
        }


@pytest.fixture
async def folder(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Folder]:
    from server.clients import gdrive

    async def token(account: Any) -> str:
        return "tok"

    f = Folder()
    monkeypatch.setattr(gdrive, "access_token", token)
    monkeypatch.setattr(gdrive, "get_client", lambda: f.client)
    yield f
    await f.client.aclose()


async def _read[M: BaseModel](place: Place, op: str, model: type[M], **body: Any) -> M:
    """`op`'s answer to the place's admin, read through `model`, the op's output model."""
    r = await place.client.post(
        f"/v1/{op}",
        json={"org": place.org, **body},
        headers={"authorization": f"Bearer {place.token}"},
    )
    assert r.status_code == 200, (op, r.status_code, r.text)
    return model.model_validate(r.json())


async def _sync(place: Place) -> KnowledgeSourceSync:
    """The source's sync block, as `knowledge.source.list` shows it."""
    listed = await _read(
        place, "knowledge.source.list", KnowledgeSourceListOutput, namespace=place.ns
    )
    [entry] = [e for e in listed.sources if e.name == NAME]
    return entry.sync


async def _row(place: Place) -> OrgSourceRow:
    """The source's row in the org's list of every source, which Health -> Sources shows."""
    page = await _read(place, "knowledge.source.list_org", SourceListOrgOutput)
    [row] = [r for r in page.sources if (r.namespace, r.name) == (place.ns, NAME)]
    return row


async def _copies(place: Place) -> dict[str, str]:
    """Each copy the source serves, by address, with the revision it was written from."""
    seen = await _read(
        place,
        "knowledge.source.inspect",
        KnowledgeSourceInspectOutput,
        namespace=place.ns,
        name=NAME,
    )
    return {d.source_uri: d.source_revision for d in seen.documents}


async def _cli_retry(
    url: str, place: Place, capsys: pytest.CaptureFixture[str]
) -> KnowledgeSourceSyncNowOutput:
    """`loom knowledge source sync-now --retry dependency --json` as the place's admin."""
    argv = ["knowledge", "source", "sync-now", "--namespace", place.ns, "--org", place.org]
    argv += ["--name", NAME, "--retry", "dependency", "--json"]
    argv += ["--server-url", url, "--token", place.token]
    capsys.readouterr()
    code = await asyncio.to_thread(cli_app.main, argv)
    out, err = capsys.readouterr()
    assert code == 0, err
    return KnowledgeSourceSyncNowOutput.model_validate_json(out)


async def test_a_rate_limit_then_an_outage_notifies_once_each_way_and_a_retry_recovers(
    place: Place,
    receiver: Receiver,
    folder: Folder,
    ch_client: Any,
    control_plane_url: str,
    capsys: pytest.CaptureFixture[str],
    _ch_connected: Any,
) -> None:
    await place.subscribe(receiver.url)
    place.add_source(ch_client)
    await place.turn()
    synced = await _copies(place)
    assert len(synced) == DOCUMENTS and set(synced.values()) == {REVISIONS[1]}, synced
    # Every document changes upstream, so the next turns must fetch each one again.
    folder.revision = 2

    # The store answers the first call with a rate limit: the turn lists nothing.
    folder.throttled = True
    await place.turn()
    sync = await _sync(place)
    assert (sync.status, sync.documents_seen, sync.changed) == ("rate_limited", 0, 0), sync
    assert sync.paused_until, sync

    # Then the store goes down, and the next two turns fail. Nothing is retired.
    folder.down = True
    await place.turn()
    await place.turn()
    down = await _row(place)
    assert down.status == "failed", down
    assert await _copies(place) == synced
    await place.deliver(receiver, 1)
    assert _transitions(receiver) == [("ok", "failed")]

    # The store answers again. The admin retries the dependency failures, through the op
    # and through the CLI, and each re-queues what the row counts.
    folder.down = False
    assert down.failed_counts is not None, down
    requeued = {"dependency": down.failed_counts.dependency}
    asked = await _read(
        place,
        "knowledge.source.sync_now",
        KnowledgeSourceSyncNowOutput,
        namespace=place.ns,
        name=NAME,
        retry=["dependency"],
    )
    assert asked.requeued == requeued, asked
    assert (await _cli_retry(control_plane_url, place, capsys)).requeued == requeued
    await place.turn()
    await place.deliver(receiver, 2)
    # One more pass sends nothing more.
    await webhook_deliver.deliver_once(
        env={_ref(place.org): SECRET}, org=place.org, namespace=place.ns
    )

    assert _transitions(receiver) == [("ok", "failed"), ("failed", "ok")]
    assert len({e["event_id"] for e in receiver.events()}) == 2
    row = await _row(place)
    assert (row.status, row.state, row.failed_counts) == ("ok", "current", NO_FAILURES)
    # Every copy is still served, now at the store's new revision.
    assert await _copies(place) == dict.fromkeys(synced, REVISIONS[2])
