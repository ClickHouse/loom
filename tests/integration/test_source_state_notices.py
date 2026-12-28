# ruff: noqa: F811 — the fixtures are imported and named in signatures
"""A namespace webhook subscribed to `source.state_changed` against a running server: a
document source's sync turns, run in this process on the server's stores, send one signed
event when the source enters a failing state and one when it leaves it, none while it
stays there, and none to a webhook of another namespace or org; a namespace erasure
leaves none of the source's events to send.

The webhook is registered over HTTP; the delivery worker's pass runs here, narrowed to a
namespace, and POSTs to a receiver on 127.0.0.1, as `test_memory_webhooks.py` runs it
(the server and the tests take the same http allowlist)."""

from __future__ import annotations

import json
import time
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any

import httpx
import pytest

from server.core.webhook_secrets import webhook_secret_org_prefix
from server.memory.app import webhooks
from server.memory.workers import webhook_deliver
from tests.integration._resources import unique_org
from tests.integration._sources import CONFIG, NAME, put_source
from tests.integration.test_memory_webhooks import (  # noqa: F401 — fixture reuse
    SECRET,
    Receiver,
    _assert_registered,
    _ch_connected,
    _deliver_until,
    _verify,
    receiver,
)

pytestmark = pytest.mark.asyncio

EVENT = "source.state_changed"
# The wire contract of a source event: every key a body carries, in this order. No name,
# error or upstream text.
BODY_KEYS = [
    "type",
    "event_id",
    "org",
    "namespace",
    "source_id",
    "state",
    "previous_state",
    "actor",
    "request_id",
    "occurred_at",
]
FOLDER = CONFIG["folder_ids"][0]
# The text of the store's 503s, which no event body may carry.
OUTAGE = "folder store is down"
# Each document's `modifiedTime` at the store's revisions.
REVISIONS = {1: "2026-01-01T00:00:00.000Z", 2: "2026-01-02T00:00:00.000Z"}
# Words every document holds, which a search of the namespace finds.
WORDS = "runbook cache warm"
KEY = '{"type": "service_account", "client_email": "a@b", "private_key": "k"}'


def _ref(org: str) -> str:
    return webhook_secret_org_prefix(org) + "SOURCES"


class Folder:
    """A shared folder store of native documents at `revision`, logging each call's time.
    While `down`, every call is answered 503 with `OUTAGE`; while `exports_down`, only each
    document's export is, and the folder and its listing still answer. With `throttle_s`
    set, the next call is answered 429 with that `Retry-After`, at `throttled_at`."""

    def __init__(self) -> None:
        self.ids: list[str] = []
        self.revision = 1
        self.down = False
        self.exports_down = False
        self.throttle_s = 0
        self.throttled_at = 0.0
        self.calls: list[float] = []
        self.client = httpx.AsyncClient(transport=httpx.MockTransport(self.answer))

    def add(self) -> None:
        self.ids.append(f"1{uuid.uuid4().hex}")

    async def answer(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(time.time())
        if self.down:
            return httpx.Response(503, text=OUTAGE)
        if self.throttle_s:
            wait, self.throttle_s, self.throttled_at = self.throttle_s, 0, self.calls[-1]
            return httpx.Response(429, headers={"Retry-After": str(wait)})
        path = request.url.path
        if path == f"/drive/v3/files/{FOLDER}":
            return httpx.Response(200, json={"mimeType": "application/vnd.google-apps.folder"})
        if path == "/drive/v3/files":
            return httpx.Response(200, json={"files": [self.listed(i) for i in self.ids]})
        file_id = path.split("/")[-2] if path.endswith("/export") else ""
        if file_id not in self.ids:
            return httpx.Response(404)
        if self.exports_down:
            return httpx.Response(503, text=OUTAGE)
        n = self.ids.index(file_id)
        return httpx.Response(200, text=f"# Runbook {n}\n\nRevision {self.revision} {WORDS}.\n")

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
    """The store every folder call of this process reaches: empty and answering."""
    from server.clients import gdrive

    async def token(account: Any) -> str:
        return "tok"

    f = Folder()
    monkeypatch.setattr(gdrive, "access_token", token)
    monkeypatch.setattr(gdrive, "get_client", lambda: f.client)
    yield f
    await f.client.aclose()


@dataclass
class Place:
    """A namespace of an org, an admin's client for it, and its source's id."""

    client: httpx.AsyncClient
    token: str
    org: str
    ns: str
    source_id: str = ""

    async def call(self, op: str, **body: Any) -> dict[str, Any]:
        r = await self.client.post(
            f"/v1/{op}",
            json={"org": self.org, "namespace": self.ns, **body},
            headers={"authorization": f"Bearer {self.token}"},
        )
        assert r.status_code == 200, (op, r.status_code, r.text)
        return dict(r.json())

    async def subscribe(self, url: str) -> None:
        """A webhook of the namespace that takes source events alone, read by this
        process's next announcement."""
        r = await self.client.post(
            "/v1/webhook.register",
            json={
                "org": self.org,
                "namespace": self.ns,
                "url": url,
                "secret_ref": _ref(self.org),
                "events": [EVENT],
            },
            headers={"authorization": f"Bearer {self.token}"},
        )
        _assert_registered(r)
        webhooks.forget_registry()

    def add_source(self, ch: Any) -> None:
        """A folder source shown to every reader of the namespace, with a stored
        credential."""
        from server.core.secrets_at_rest import seal

        self.source_id = str(uuid.uuid4())
        put_source(
            ch,
            {
                "org": self.org,
                "namespace": self.ns,
                "name": NAME,
                "source_id": self.source_id,
                "kind": "gdrive",
                "config_json": json.dumps(CONFIG),
                "credential_enc": seal("knowledge_sources.credential", KEY),
                "created_by": "ana@example.com",
                "active": True,
            },
        )

    async def turn(self) -> None:
        """One sync turn of the source, in this process."""
        from server.core.ch import own_write_reads
        from server.knowledge.app import source_sync

        with own_write_reads():
            await source_sync.run_sync(org=self.org, namespace=self.ns, only=NAME)

    async def deliver(self, receiver: Receiver, n: int) -> None:
        """The worker's pass over the namespace until the receiver holds `n` requests."""
        await _deliver_until(receiver, self.ns, n, org=self.org, ref=_ref(self.org))

    async def source_events(self) -> list[dict[str, Any]]:
        listed = await self.call("webhook.deliveries", limit=500)
        return [d for d in listed["deliveries"] if d["event_type"] == EVENT]


@pytest.fixture
async def place(control_plane_url: str, mint_test_token: Any) -> AsyncIterator[Place]:
    org, ns = unique_org("srcnote"), f"docs-{uuid.uuid4().hex[:6]}"
    # org_admin: a namespace erasure needs it.
    token = mint_test_token(org=org, namespaces=["*"], roles=["org_admin", "admin"])
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=60) as client:
        yield Place(client, token, org, ns)


def _transitions(receiver: Receiver) -> list[tuple[str, str]]:
    events = sorted(receiver.events(), key=lambda e: e["occurred_at"])
    return [(e["previous_state"], e["state"]) for e in events]


async def test_fail_and_recover_two_notices(
    place: Place, receiver: Receiver, folder: Folder, ch_client: Any
) -> None:
    await place.subscribe(receiver.url)
    place.add_source(ch_client)
    # Two turns fail while the upstream is down: one event, for the first.
    folder.down = True
    await place.turn()
    await place.turn()
    folder.down = False
    await place.turn()
    await place.deliver(receiver, 2)
    # One more pass sends nothing more.
    await webhook_deliver.deliver_once(
        env={_ref(place.org): SECRET}, org=place.org, namespace=place.ns
    )

    assert _transitions(receiver) == [("ok", "failed"), ("failed", "ok")]
    events = receiver.events()
    assert len({e["event_id"] for e in events}) == 2
    for event in events:
        assert list(event) == BODY_KEYS
        assert (event["type"], event["org"], event["namespace"], event["source_id"]) == (
            EVENT,
            place.org,
            place.ns,
            place.source_id,
        )
    for headers, body in receiver.requests:
        _verify(headers, body)
        assert OUTAGE.encode() not in body and NAME.encode() not in body
    delivered = await place.source_events()
    assert sorted((d["previous_state"], d["source_state"]) for d in delivered) == [
        ("failed", "ok"),
        ("ok", "failed"),
    ]
    assert {(d["source_id"], d["status"]) for d in delivered} == {(place.source_id, "delivered")}


async def test_another_namespace_or_org_gets_nothing(
    place: Place,
    receiver: Receiver,
    folder: Folder,
    ch_client: Any,
    mint_test_token: Any,
) -> None:
    neighbour = Place(place.client, place.token, place.org, f"{place.ns}-b")
    other_org = unique_org("srcnote")
    other = Place(
        place.client,
        mint_test_token(org=other_org, namespaces=[place.ns], roles=["admin"]),
        other_org,
        place.ns,
    )
    for p in (place, neighbour, other):
        await p.subscribe(receiver.url)
    place.add_source(ch_client)
    folder.down = True
    await place.turn()
    await place.deliver(receiver, 1)
    for p in (neighbour, other):
        await webhook_deliver.deliver_once(env={_ref(p.org): SECRET}, org=p.org, namespace=p.ns)

    assert [(e["org"], e["namespace"]) for e in receiver.events()] == [(place.org, place.ns)]
    assert await neighbour.source_events() == []
    assert await other.source_events() == []


async def test_a_namespace_erasure_leaves_no_source_event(
    place: Place, receiver: Receiver, folder: Folder, ch_client: Any
) -> None:
    await place.subscribe(receiver.url)
    place.add_source(ch_client)
    folder.down = True
    await place.turn()
    assert [d["source_state"] for d in await place.source_events()] == ["failed"]

    r = await place.client.post(
        "/v1/erasure.request",
        json={
            "org": place.org,
            "scope_type": "namespace",
            "scope_value": place.ns,
            "requester": "t",
        },
        headers={"authorization": f"Bearer {place.token}"},
    )
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "completed"
    assert await place.source_events() == []
    await webhook_deliver.deliver_once(
        env={_ref(place.org): SECRET}, org=place.org, namespace=place.ns
    )
    assert receiver.requests == []
