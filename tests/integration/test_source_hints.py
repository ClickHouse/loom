"""Standard Webhooks change hints on a chat source, against the store: a signed event
records a sync request and marks it for the request worker, an unsigned one answers 401
and records nothing, a replay of a signed one requests nothing, a lifecycle event leaves
a full request, and the turns a hint and the schedule start make the hint share. On a
repository source, a signed event moves the row's last hint and starts a turn, and an
unsigned one moves neither."""

from __future__ import annotations

import base64
import json
import time
import uuid
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest

from tests.integration._resources import unique_org
from tests.integration.test_source_push import _push_app, _sync_state

pytestmark = pytest.mark.usefixtures("ch_target_required")

# Built here, so no tracked file holds a value shaped like a signing secret.
SECRET = "whsec_" + base64.b64encode(b"k" * 32).decode()
NAME = "team-chat"


def _signed(event: str, msg_id: str) -> tuple[bytes, dict[str, str]]:
    """A delivery of `event` as a sender signs it with SECRET."""
    from server.core import webhooks

    raw = json.dumps({"type": event, "channel": "C0123ABCD"}).encode()
    stamp = int(time.time())
    key = webhooks.secret_bytes(SECRET)
    return raw, {
        "webhook-id": msg_id,
        "webhook-timestamp": str(stamp),
        "webhook-signature": webhooks.sign(key, msg_id=msg_id, timestamp=stamp, body=raw),
    }


async def _shared_source(org: str, namespace: str, kind: str, item: dict[str, str]) -> Any:
    """A shared source of `kind` in `namespace` that reads `item`, written as an add
    stores one: its credential is sealed, and its service is asked nothing."""
    from server.core.secrets_at_rest import seal
    from server.knowledge.app import sources
    from server.knowledge.domain.sources import KnowledgeSource
    from server.knowledge.store import sources as sources_store

    src = KnowledgeSource(
        org=org,
        namespace=namespace,
        name=NAME,
        kind=kind,
        source_id=str(uuid.uuid4()),
        items=[item],
        credential_enc=seal(sources._CREDENTIAL_PURPOSE, "read-only-credential"),
        created_at=datetime.now(UTC).replace(microsecond=0),
        active=True,
    )
    await sources_store.insert_source(src)
    return src


def _every_replica_current(monkeypatch: pytest.MonkeyPatch) -> None:
    """The fleet gate open: this process sends no heartbeat."""
    from server.auth import machines

    async def every_replica_current(ch: Any, migration: int) -> bool | None:
        return True

    monkeypatch.setattr(machines, "fleet_state", every_replica_current)


async def _set_up(post: Any, kind: str) -> str:
    """The path of an active Standard Webhooks setup of the source NAME, of `kind`, set up
    and confirmed with SECRET as an admin does."""
    pending = await post("knowledge.source.push_configure", name=NAME, scheme="standard_webhooks")
    assert (pending["status"], pending["provider"], pending["scheme"]) == (
        "pending",
        kind,
        "standard_webhooks",
    )
    active = await post(
        "knowledge.source.push_confirm",
        name=NAME,
        generation=pending["generation"],
        signing_secret=SECRET,
    )
    assert active["status"] == "active" and active["last_delivery_at"] == ""
    return httpx.URL(active["callback_url"]).raw_path.decode()


async def test_signed_hints_request_turns_and_replayed_or_unsigned_ones_request_nothing(
    ch_client: Any, mint_test_token: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.knowledge.app import source_sync
    from server.knowledge.store import source_requests as markers

    _every_replica_current(monkeypatch)
    org = unique_org("source-hints")
    namespace = "hints"
    async with _push_app(mint_test_token, monkeypatch, org=org, namespace=namespace) as admin:
        client, post = admin.client, admin.post
        await post("namespace.register", owner_email="owner@example.com")
        src = await _shared_source(org, namespace, "slack", {"type": "channel", "id": "C0123ABCD"})
        path = await _set_up(post, "slack")

        async def status() -> dict[str, Any]:
            return await post("knowledge.source.push_status", name=NAME)

        async def marked() -> bool:
            return await markers.read(org, namespace, NAME)

        # Unsigned: 401 with its code, and neither the state nor the delivery time moves.
        before = _sync_state(ch_client, org, namespace, NAME)
        raw, headers = _signed("message.posted", "msg_unsigned")
        refused = await client.post(path, content=raw)
        assert refused.status_code == 401 and refused.json() == {"code": "PUSH_UNVERIFIED"}
        assert _sync_state(ch_client, org, namespace, NAME) == before
        assert (await status())["last_delivery_at"] == "" and not await marked()

        # Signed: a request the hint names, and the marker the request worker serves.
        delivery = _signed("message.posted", "msg_1")
        answered = await client.post(path, content=delivery[0], headers=delivery[1])
        assert answered.status_code == 200, answered.text
        [(_, stored)] = _sync_state(ch_client, org, namespace, NAME)
        detail = json.loads(stored)
        assert detail["requested_at"] and detail["full"] is False
        assert detail["hint_requested_at"] == detail["requested_at"]
        assert (await status())["last_delivery_at"] == detail["push_delivered_at"]
        assert await marked()

        # A turn started, so the marker was cleared: a replay asks for nothing again.
        await markers.write(org, namespace, NAME, pending=False)
        replay = await client.post(path, content=delivery[0], headers=delivery[1])
        assert replay.status_code == 200 and replay.content == b""
        assert [json.loads(d) for _, d in _sync_state(ch_client, org, namespace, NAME)] == [detail]
        assert not await marked()

        # A lifecycle event leaves a full request of its own.
        started = {"detail": stored}
        lifecycle = _signed("container.access_changed", "msg_2")
        answered = await client.post(path, content=lifecycle[0], headers=lifecycle[1])
        assert answered.status_code == 200, answered.text
        [(_, stored)] = _sync_state(ch_client, org, namespace, NAME)
        full = json.loads(stored)
        assert full["full"] is True and full["requested_at"] != detail["requested_at"]
        assert full["hint_requested_at"] == full["requested_at"] and await marked()

        # The turn that started with the plain request writes one document and leaves the
        # full request waiting. The full turn the hint asked for, its marker cleared as the
        # request worker clears it, writes two, and a scheduled turn three.
        fresh = await source_sync._registered(src)
        assert fresh is not None
        [record] = await source_sync._write_state(fresh, started, source_sync.TurnResult(changed=1))
        assert (record.trigger, record.hint_first) == ("hint", 1)
        [(_, stored)] = _sync_state(ch_client, org, namespace, NAME)
        assert json.loads(stored)["requested_at"] == full["requested_at"]
        await markers.write(org, namespace, NAME, pending=False)
        hinted = source_sync.TurnResult(changed=2)
        [record] = await source_sync._write_state(fresh, {"detail": stored}, hinted)
        assert (record.trigger, record.hint_first) == ("hint", 2)
        [(_, stored)] = _sync_state(ch_client, org, namespace, NAME)
        assert "requested_at" not in json.loads(stored)
        scheduled = source_sync.TurnResult(changed=3)
        [record] = await source_sync._write_state(fresh, {"detail": stored}, scheduled)
        assert (record.trigger, record.poll_first) == ("schedule", 3)
        # Three documents a hint's turns wrote, three the schedule's.
        assert (await status())["hint_share"] == 0.5


async def test_a_signed_hint_moves_a_repository_rows_last_hint_and_starts_a_turn(
    ch_client: Any, mint_test_token: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.knowledge.store import source_requests as markers

    _every_replica_current(monkeypatch)
    org = unique_org("source-hints")
    namespace = "hints"
    async with _push_app(mint_test_token, monkeypatch, org=org, namespace=namespace) as admin:
        client, post = admin.client, admin.post
        await post("namespace.register", owner_email="owner@example.com")
        repository = {"type": "repository", "id": "acme/api", "owner": "acme", "name": "api"}
        await _shared_source(org, namespace, "github", repository)
        path = await _set_up(post, "github")

        async def last_hint() -> str:
            return (await post("knowledge.source.inspect", name=NAME))["sync"]["last_hint_at"]

        # Unsigned: 401, and neither the row's last hint nor the request worker's marker moves.
        raw, headers = _signed("issue.updated", "msg_1")
        refused = await client.post(path, content=raw)
        assert refused.status_code == 401 and refused.json() == {"code": "PUSH_UNVERIFIED"}
        assert await last_hint() == "" and not await markers.read(org, namespace, NAME)

        # Signed: the row's last hint is the delivery's, and the marker starts a turn.
        answered = await client.post(path, content=raw, headers=headers)
        assert answered.status_code == 200, answered.text
        [(_, stored)] = _sync_state(ch_client, org, namespace, NAME)
        assert await last_hint() == json.loads(stored)["push_delivered_at"] != ""
        assert await markers.read(org, namespace, NAME)
