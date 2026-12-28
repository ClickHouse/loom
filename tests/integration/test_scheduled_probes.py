# ruff: noqa: F811 — the fixtures are imported and named in signatures
"""The scheduled probes on the test's own ClickHouse, each pass in this process.

A live registration whose operation fails its probe three passes in a row reads `failed`
on its catalogue card, after the third pass and not before, while another org's
registration of the same namespace and name keeps its state, and a passing probe gives
it back; the document sources' probe pass sends nothing to a live target. A document
source whose sync turn met its upstream API turned off reads not syncing, with the admin
action, in the org's list of every source and its namespace's list, its namespace webhook
is sent one signed `ok > upstream_disabled`, and it is probed; the probe records its
outcome on that source's sync state alone, which the pass's candidate read and the sync
state read give back; once the API is on again a passing probe releases the source with
a sync request and sends `upstream_disabled > ok`, and the next sync pass gives it its
turn."""

from __future__ import annotations

import asyncio
import json
import uuid
from datetime import timedelta
from typing import Any

import httpx
import pytest

from tests.integration._live_targets import (  # noqa: F401 — fixture reuse
    LiveTargets,
    live_targets,
    post,
    served,
    store,
    token,
)
from tests.integration._resources import unique_org
from tests.integration._sources import CONFIG, put_source
from tests.integration.test_live_probes import NAME, NS, _aged, _failures, _pass, _probe_only
from tests.integration.test_live_probes import _ready as _approved_source
from tests.integration.test_live_registration_ready import _OPS
from tests.integration.test_memory_webhooks import (  # noqa: F401 — fixture reuse
    SECRET,
    Receiver,
    _deliver_until,
    _verify,
    receiver,
)

DOCS_NS = "team-probes"
DOCS = "design-decks"
FOLDER = CONFIG["folder_ids"][0]
KEY = '{"type": "service_account", "client_email": "a@b", "private_key": "k"}'


async def _card_state(served: Any, viewer: str, org: str) -> str:
    listed = await post(served, viewer, "knowledge.catalog", {"org": org, "namespace": NS})
    assert listed.status_code == 200, listed.text[:800]
    [card] = [c for c in listed.json()["sources"] if c["name"] == NAME]
    return str(card["state"])


def _only(monkeypatch: pytest.MonkeyPatch, *orgs: str) -> None:
    """The document sources' probe pass reads these orgs' sources alone: the store holds
    other tests' sources too."""
    from server.knowledge.store import sources

    active = sources.all_active_sources

    async def ours(**kw: Any) -> list[Any]:
        return [s for s in await active(**kw) if s.org in orgs]

    monkeypatch.setattr(sources, "all_active_sources", ours)


def _live_queries(targets: LiveTargets) -> int:
    """The statements this run's live users have sent to the target."""
    targets.ch.command("SYSTEM FLUSH LOGS query_log")
    rows = targets.ch.query(
        "SELECT count() FROM system.query_log WHERE endsWith(user, {suffix:String})",
        parameters={"suffix": f"_{targets.suffix}"},
    ).result_rows
    return int(rows[0][0])


@pytest.mark.lite_differs("creates ClickHouse users; chDB runs every statement as its one user")
async def test_live_registration_probe_fails_three_times(
    served: Any,
    live_targets: LiveTargets,
    ch_client: Any,
    mint_test_token: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.knowledge.app import scheduled_probes
    from server.live.app import cards
    from server.live.store import specs

    healthy = LiveTargets(ch_client)
    try:
        org, _, digest = await _approved_source(served, mint_test_token, live_targets)
        other, _, other_digest = await _approved_source(served, mint_test_token, healthy)
        due = specs.probes_due
        _probe_only(monkeypatch, org)

        async def both(*args: Any, **kw: Any) -> list[Any]:
            return [op for op in await due(*args, **kw) if op.org in (org, other)]

        monkeypatch.setattr(specs, "probes_due", both)
        _only(monkeypatch, org, other)
        viewer = token(mint_test_token, org, NS, "viewer")
        other_viewer = token(mint_test_token, other, NS, "viewer")
        assert await _card_state(served, viewer, org) == "current"
        # Every operation reads the table, the view's included.
        db = live_targets.database
        live_targets.ch.command(f"RENAME TABLE {db}.errors TO {db}.errors_moved")

        for failures in (1, 2):
            await _pass()
            assert await _failures(org, digest) == dict.fromkeys(_OPS, failures)
            cards._OPS.clear()
            assert await _card_state(served, viewer, org) == "current"
            # The document sources' pass sends nothing to a live target.
            sent = _live_queries(live_targets)
            assert (await scheduled_probes.run_once()).planned == 0
            assert _live_queries(live_targets) == sent
            await _aged(org, digest)
            await _aged(other, other_digest)
        await _pass()
        assert await _failures(org, digest) == dict.fromkeys(_OPS, 3)
        cards._OPS.clear()
        assert await _card_state(served, viewer, org) == "failed"
        # The other org's registration of the same namespace and name, probed by the same
        # passes against its own target, keeps its state.
        assert await _failures(other, other_digest) == dict.fromkeys(_OPS, 0)
        assert await _card_state(served, other_viewer, other) == "current"

        # The table back, the next probe passes and the card reads its check state again.
        live_targets.ch.command(f"RENAME TABLE {db}.errors_moved TO {db}.errors")
        await _aged(org, digest)
        await _pass()
        assert await _failures(org, digest) == dict.fromkeys(_OPS, 0)
        cards._OPS.clear()
        assert await _card_state(served, viewer, org) == "current"
    finally:
        healthy.drop()


class _Drive:
    """A shared-folder store that answers every call that its API is turned off until
    `healthy`, then holds no file in the folder; `sent` logs each call's path."""

    def __init__(self) -> None:
        self.healthy = False
        self.sent: list[str] = []
        self.client = httpx.AsyncClient(transport=httpx.MockTransport(self.answer))

    async def answer(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        self.sent.append(path)
        if not self.healthy:
            refused = {"status": "PERMISSION_DENIED", "errors": [{"reason": "accessNotConfigured"}]}
            return httpx.Response(403, json={"error": refused})
        if path == f"/drive/v3/files/{FOLDER}":
            return httpx.Response(200, json={"mimeType": "application/vnd.google-apps.folder"})
        if path == "/drive/v3/files":
            return httpx.Response(200, json={"files": []})
        return httpx.Response(404)


def _registered(ch: Any, org: str) -> str:
    """A folder source shown to its namespace, with a stored credential: its id."""
    from server.core.secrets_at_rest import seal

    source_id = str(uuid.uuid4())
    put_source(
        ch,
        {
            "org": org,
            "namespace": DOCS_NS,
            "name": DOCS,
            "source_id": source_id,
            "kind": "gdrive",
            "config_json": json.dumps(CONFIG),
            "credential_enc": seal("knowledge_sources.credential", KEY),
            "created_by": "alice",
            "active": True,
        },
    )
    return source_id


async def _listed(served: Any, bearer: str, op: str, body: dict[str, Any]) -> dict[str, Any]:
    """`op`'s answer, in a task of its own, so the request's caller stays out of the
    test's context."""
    r = await asyncio.create_task(post(served, bearer, op, body))
    assert r.status_code == 200, (op, r.text[:800])
    answer: dict[str, Any] = r.json()
    return answer


async def test_disabled_source_cleared_by_probe(
    store: Any,
    served: Any,
    receiver: Receiver,
    ch_client: Any,
    mint_test_token: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a turn that meets the API turned off does not hold the source, the
    org's list of every source or the namespace's list does not read the hold with its
    admin action on its next call, a probe's record is not written where the pass's
    candidate read and the sync state read find it, lands on another org's source of the
    same namespace and name, or a passing probe leaves the source unreleased, so the next
    sync pass gives it no turn; or when the hold and the release do not each deliver one
    signed state notice to the namespace's webhook, or another write sends one."""
    from server.clients import gdrive
    from server.core import instances
    from server.core.ch import own_write_reads
    from server.core.datetimes import utc_now
    from server.core.webhook_secrets import webhook_secret_org_prefix
    from server.knowledge.api.models_source_health import SourceListOrgOutput
    from server.knowledge.api.models_sources import KnowledgeSourceListOutput
    from server.knowledge.app import scheduled_probes, source_sync
    from server.knowledge.domain.source_probe_state import PROBED_STATUSES
    from server.knowledge.domain.sources import DISABLED_ACTION
    from server.knowledge.store import sources
    from server.memory.app import webhooks
    from server.memory.workers import webhook_deliver

    org, other = unique_org("probes"), unique_org("probes")
    source_id, other_id = _registered(ch_client, org), _registered(ch_client, other)
    at = utc_now().replace(microsecond=0)
    healthy = {"status": "ok", "last_synced_at": at.isoformat(), "last_ok_at": at.isoformat()}
    await sources.write_state(
        other, DOCS_NS, DOCS, source_id=other_id, state_value="", detail=healthy
    )
    drive = _Drive()

    async def _token(account: Any) -> str:
        return "tok"

    monkeypatch.setattr(gdrive, "access_token", _token)
    monkeypatch.setattr(gdrive, "get_client", lambda: drive.client)
    _only(monkeypatch, org, other)
    clock = [at]
    monkeypatch.setattr(scheduled_probes, "utc_now", lambda: clock[0])
    keys = {(org, DOCS_NS, DOCS): source_id, (other, DOCS_NS, DOCS): other_id}
    org_admin = mint_test_token(
        org=org, namespaces=["*"], roles=["org_admin", "admin"], subject="oa@example.com"
    )

    async def every_replica_current(ch: Any, migration: int) -> bool | None:
        return True  # this process sends no heartbeat

    # The namespace's webhook for source notices, which this process's writes announce to.
    monkeypatch.setattr(instances, "fleet_state", every_replica_current)
    ref = webhook_secret_org_prefix(org) + "PROBES"
    hook = {"url": receiver.url, "secret_ref": ref, "events": ["source.state_changed"]}
    await _listed(served, org_admin, "webhook.register", {"org": org, "namespace": DOCS_NS, **hook})
    webhooks.forget_registry()

    async def notices(n: int) -> list[tuple[str, str]]:
        """The notices the namespace's webhook was sent, once it holds `n`, each signed
        and naming the source."""
        await _deliver_until(receiver, DOCS_NS, n, org=org, ref=ref)
        for headers, body in receiver.requests:
            _verify(headers, body)
        events = receiver.events()
        assert {e["source_id"] for e in events} == {source_id}, events
        return [(e["previous_state"], e["state"]) for e in events]

    async def detail() -> dict[str, Any]:
        stored = await sources.read_states(org, DOCS_NS, {DOCS: source_id})
        return dict(json.loads(stored[DOCS]["detail"]))

    try:
        with own_write_reads():
            # The turn meets the API turned off and holds the source.
            await source_sync.run_sync(org=org, namespace=DOCS_NS, only=DOCS)
            off = await detail()
            assert off["status"] == "upstream_disabled", off
            assert off["disabled"]["reason"] == "accessnotconfigured"
            assert await notices(1) == [("ok", "upstream_disabled")]
            # Health -> Sources and Library -> Sources read the hold on their next call.
            listed = await _listed(served, org_admin, "knowledge.source.list_org", {"org": org})
            [row] = SourceListOrgOutput.model_validate(listed).sources
            assert (row.status, row.state) == ("upstream_disabled", "not_syncing"), row
            assert row.disabled is not None and row.disabled.action == DISABLED_ACTION
            listed = await _listed(
                served, org_admin, "knowledge.source.list", {"org": org, "namespace": DOCS_NS}
            )
            [entry] = KnowledgeSourceListOutput.model_validate(listed).sources
            assert (entry.source_id, entry.sync.status) == (source_id, "upstream_disabled")
            assert entry.sync.disabled == row.disabled, entry.sync
            # The probe meets it still off: recorded on this source's state alone.
            result = await scheduled_probes.run_once()
            read = await sources.read_probe_states(keys, PROBED_STATUSES)
            kept = await sources.read_states(other, DOCS_NS, {DOCS: other_id})
            failed = {
                "status": "failed",
                "at": at.isoformat(),
                "failures": 1,
                "reason": "upstream_disabled",
            }
            assert (result.planned, result.probed, result.failed) == (1, 1, 1), result.errors
            assert read == {
                (org, DOCS_NS, DOCS): {
                    "status": "upstream_disabled",
                    "blocked": None,
                    "probe": failed,
                    "slack_config": None,
                }
            }
            assert await detail() == off | {"probe": failed}
            assert json.loads(kept[DOCS]["detail"]) == healthy
            # The sync pass gives a held source no turn.
            sent = len(drive.sent)
            await source_sync.run_sync(org=org, namespace=DOCS_NS, only=DOCS)
            assert len(drive.sent) == sent

            # The API turned on again, the next due probe passes and releases the source.
            drive.healthy = True
            clock[0] = at + timedelta(hours=1)
            result = await scheduled_probes.run_once()
            released = await detail()
            left = await sources.read_probe_states(keys, PROBED_STATUSES)
            assert (result.probed, result.failed) == (1, 0), result.errors
            stamp = released["requested_at"]
            passed = {"status": "ok", "at": clock[0].isoformat(), "failures": 0, "reason": ""}
            # The status cleared, `disabled` gone, a plain sync request recorded, and the
            # release's notice sent.
            assert await notices(2) == [("ok", "upstream_disabled"), ("upstream_disabled", "ok")]
            assert released["notified"]["state"] == "ok"
            assert stamp and released == {
                **{k: v for k, v in off.items() if k not in ("disabled", "notified")},
                "status": "",
                "error": "",
                "probe": passed,
                "requested_at": stamp,
                "full": False,
                "request_idle_at": "",
                "retry_classes": [],
                "retry_for": stamp,
                "notified": released["notified"],
            }
            assert left == {}
            # The next sync pass gives the released source its turn, which ends ok.
            sent = len(drive.sent)
            await source_sync.run_sync(org=org, namespace=DOCS_NS, only=DOCS)
            turned = await detail()
            assert len(drive.sent) > sent
            assert (turned["status"], turned["probe"]) == ("ok", passed), turned
            await webhook_deliver.deliver_once(env={ref: SECRET}, org=org, namespace=DOCS_NS)
            assert len(receiver.requests) == 2
    finally:
        await drive.client.aclose()
