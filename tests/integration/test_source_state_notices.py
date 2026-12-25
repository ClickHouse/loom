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

import asyncio
import json
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any, Literal

import httpx
import pytest

from server.core.webhook_secrets import webhook_secret_org_prefix
from server.memory.app import webhooks
from server.memory.workers import webhook_deliver
from tests.integration._resources import unique_org
from tests.integration._sources import CONFIG, NAME, put_source
from tests.integration.test_memory_webhooks import (  # noqa: F401 — fixture reuse
    SECRET,
    STARTED_WITH_ALLOWLIST,
    Receiver,
    _ch_connected,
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
KEY = '{"type": "service_account", "client_email": "a@b", "private_key": "k"}'


def _ref(org: str) -> str:
    return webhook_secret_org_prefix(org) + "SOURCES"


class Drive:
    """A shared-folder store that answers every call 503 while `mode` is down, that its
    API is turned off while it is disabled, and an empty folder once it is up."""

    def __init__(self) -> None:
        self.mode: Literal["down", "disabled", "up"] = "down"
        self.sent: list[str] = []
        self.client = httpx.AsyncClient(transport=httpx.MockTransport(self.answer))

    async def answer(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        self.sent.append(path)
        if self.mode == "down":
            return httpx.Response(503)
        if self.mode == "disabled":
            refused = {"status": "PERMISSION_DENIED", "errors": [{"reason": "accessNotConfigured"}]}
            return httpx.Response(403, json={"error": refused})
        if path == f"/drive/v3/files/{FOLDER}":
            return httpx.Response(200, json={"mimeType": "application/vnd.google-apps.folder"})
        if path == "/drive/v3/files":
            return httpx.Response(200, json={"files": []})
        return httpx.Response(404)


@pytest.fixture
async def drive(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Drive]:
    from server.clients import gdrive

    async def token(account: Any) -> str:
        return "tok"

    d = Drive()
    monkeypatch.setattr(gdrive, "access_token", token)
    monkeypatch.setattr(gdrive, "get_client", lambda: d.client)
    yield d
    await d.client.aclose()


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
        if r.status_code == 422 and "url refused" in r.text and not STARTED_WITH_ALLOWLIST:
            pytest.skip(
                "the server refuses http to 127.0.0.1: start it and the tests with "
                "LOOM_MEMORY_WEBHOOK_ALLOW_HTTP=true LOOM_MEMORY_WEBHOOK_PRIVATE_HOSTS=127.0.0.1"
            )
        assert r.status_code == 200, r.text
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
        for _ in range(40):
            await webhook_deliver.deliver_once(
                env={_ref(self.org): SECRET}, org=self.org, namespace=self.ns
            )
            if len(receiver.requests) >= n:
                return
            await asyncio.sleep(0.25)
        raise AssertionError(f"{len(receiver.requests)} of {n} deliveries arrived")

    async def source_events(self) -> list[dict[str, Any]]:
        listed = await self.call("webhook.deliveries", limit=500)
        return [d for d in listed["deliveries"] if d["event_type"] == EVENT]


@pytest.fixture
async def place(control_plane_url: str, mint_test_token: Any) -> AsyncIterator[Place]:
    org, ns = unique_org("srcnote"), f"docs-{uuid.uuid4().hex[:6]}"
    # org_admin: a namespace erasure and the org's source list need it.
    token = mint_test_token(org=org, namespaces=["*"], roles=["org_admin", "admin"])
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=60) as client:
        yield Place(client, token, org, ns)


def _transitions(receiver: Receiver) -> list[tuple[str, str]]:
    events = sorted(receiver.events(), key=lambda e: e["occurred_at"])
    return [(e["previous_state"], e["state"]) for e in events]


async def test_fail_and_recover_two_notices(
    place: Place, receiver: Receiver, drive: Drive, ch_client: Any
) -> None:
    await place.subscribe(receiver.url)
    place.add_source(ch_client)
    # Two turns fail while the upstream is down: one event, for the first.
    await place.turn()
    await place.turn()
    drive.mode = "up"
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
        assert b"503" not in body and NAME.encode() not in body
    delivered = await place.source_events()
    assert sorted((d["previous_state"], d["source_state"]) for d in delivered) == [
        ("failed", "ok"),
        ("ok", "failed"),
    ]
    assert {(d["source_id"], d["status"]) for d in delivered} == {(place.source_id, "delivered")}


async def test_disabled_upstream_one_event(
    place: Place, receiver: Receiver, drive: Drive, ch_client: Any
) -> None:
    await place.subscribe(receiver.url)
    place.add_source(ch_client)
    drive.mode = "disabled"
    await place.turn()
    # The next pass gives the held source no turn, and sends nothing.
    sent = len(drive.sent)
    await place.turn()
    assert len(drive.sent) == sent
    await place.deliver(receiver, 1)

    assert _transitions(receiver) == [("ok", "upstream_disabled")]
    listed = await place.call("knowledge.source.list")
    [entry] = [e for e in listed["sources"] if e["name"] == NAME]
    assert entry["source_id"] == place.source_id
    assert entry["sync"]["status"] == "upstream_disabled"
    disabled = entry["sync"]["disabled"]
    assert disabled["reason"] == "accessnotconfigured" and disabled["action"]
    r = await place.client.post(
        "/v1/knowledge.source.list_org",
        json={"org": place.org},
        headers={"authorization": f"Bearer {place.token}"},
    )
    assert r.status_code == 200, r.text
    [row] = [s for s in r.json()["sources"] if (s["namespace"], s["name"]) == (place.ns, NAME)]
    assert (row["status"], row["state"]) == ("upstream_disabled", "not_syncing")
    assert row["disabled"]["action"] == disabled["action"]


async def test_another_namespace_or_org_gets_nothing(
    place: Place,
    receiver: Receiver,
    drive: Drive,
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
    await place.turn()
    await place.deliver(receiver, 1)
    for p in (neighbour, other):
        await webhook_deliver.deliver_once(env={_ref(p.org): SECRET}, org=p.org, namespace=p.ns)

    assert [(e["org"], e["namespace"]) for e in receiver.events()] == [(place.org, place.ns)]
    assert await neighbour.source_events() == []
    assert await other.source_events() == []


async def test_a_namespace_erasure_leaves_no_source_event(
    place: Place, receiver: Receiver, drive: Drive, ch_client: Any
) -> None:
    await place.subscribe(receiver.url)
    place.add_source(ch_client)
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
