"""Setup activation and sync hints stay bound across source lifecycle changes."""

from __future__ import annotations

import asyncio
import base64
import dataclasses
import hashlib
import hmac
import json
import time
import uuid
from contextlib import asynccontextmanager
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from server.clients import _http, upstream_draw
from server.clients._vendor import RateLimited
from server.core import gcra, leases, webhooks
from server.core.errors import ErasureRunningError, OverloadedError
from server.core.paths import MIGRATIONS_DIR
from server.core.upstream_budget import BudgetKey
from server.knowledge.api.models_source_push import (
    PushConfigureInput,
    PushConfirmInput,
    PushStatusInput,
    PushStatusOutput,
)
from server.knowledge.app import source_push as app
from server.knowledge.app import source_push_routes as routes
from server.knowledge.domain.source_push import DeliveryRefused, PushRegistration
from server.knowledge.domain.sources import KINDS, KnowledgeSource
from tests.unit.conftest import RequestMarkers
from tests.unit.upstream_budget_fake import FakeBudgets

_REQUIRE_SERVED = app.sources._require_served


MARKER = ("org", "docs", "source")


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch, request_markers: RequestMarkers) -> SimpleNamespace:
    state = SimpleNamespace(
        markers=request_markers,
        src=KnowledgeSource(
            org="org", namespace="docs", name="source", kind="notion", source_id="source-id"
        ),
        reg=None,
        sync={},
        reads=[],
        writes=[],
        requests=[],
        ready=True,
        leases=0,
    )
    monkeypatch.setattr(app.settings, "public_base_url", "https://loom.example")
    monkeypatch.setattr(app.settings, "knowledge_source_push_enabled", True)
    monkeypatch.setattr(app.settings, "jwt_secret", "source-push-test-root-" * 4)
    monkeypatch.setattr(app.sources, "credential_of", lambda src: "credential")

    @asynccontextmanager
    async def lease(*args: object, **kwargs: object):
        state.leases += 1
        yield

    @asynccontextmanager
    async def renewal_lease(*args: object, **kwargs: object):
        yield True

    @asynccontextmanager
    async def fence(*args: object, **kwargs: object):
        yield lambda uncertain: None

    async def get_source(*args: object, **kwargs: object):
        return state.src

    async def get_reg(org: str, namespace: str, source_id: str, *, ch=None):
        if (
            state.reg
            and state.reg.org == org
            and state.reg.namespace == namespace
            and state.reg.source_id == source_id
        ):
            return state.reg
        return None

    async def put(reg: PushRegistration, *, ch=None):
        state.reg = reg
        state.writes.append(reg)

    async def read_state(src: KnowledgeSource):
        state.reads.append(src)
        return state.sync

    async def update_state(
        src: KnowledgeSource, previous: dict[str, str], changes: dict[str, object]
    ):
        state.requests.append((src, changes))
        detail = json.loads(state.sync.get("detail") or "{}")
        state.sync = {"detail": json.dumps({**detail, **changes})}

    monkeypatch.setattr(app.sources, "sources_lease", lease)
    monkeypatch.setattr(app.leases, "holding", renewal_lease)
    monkeypatch.setattr(app, "fenced", fence)
    monkeypatch.setattr(app.sources, "_source_or_404", get_source)
    monkeypatch.setattr(app.source_store, "get_source", get_source)
    monkeypatch.setattr(app.sources, "_require_served", lambda src: None)
    monkeypatch.setattr(app.sources, "_require_source_namespace", AsyncMock())
    monkeypatch.setattr(app.sources, "_require_no_erasure", AsyncMock())
    monkeypatch.setattr(app.sources, "_read_state", read_state)
    monkeypatch.setattr(app.sources, "_update_state", update_state)
    monkeypatch.setattr(app.source_store, "inactive_namespaces", AsyncMock(return_value=set()))
    monkeypatch.setattr(app.store, "get", get_reg)
    monkeypatch.setattr(app.store, "put", put)
    monkeypatch.setattr(app.machines, "fleet_at", AsyncMock(side_effect=lambda *args: state.ready))
    monkeypatch.setattr(app.notion, "workspace_id", AsyncMock(return_value="workspace"))
    monkeypatch.setattr(app.linear, "organization_id", AsyncMock(return_value="organization"))
    return state


async def setup_notion(env: SimpleNamespace) -> None:
    await app.handle_configure(PushConfigureInput(org="org", namespace="docs", name="source"))


async def capture(env: SimpleNamespace, token: str = "verification-challenge") -> None:
    await app.receive(
        "org",
        "docs",
        "source-id",
        env.reg.generation,
        json.dumps({"verification_token": token}).encode(),
        {},
    )


async def activate(env: SimpleNamespace) -> None:
    await capture(env)
    await app.handle_confirm(
        PushConfirmInput(
            org="org",
            namespace="docs",
            name="source",
            generation=env.reg.generation,
            challenge_fingerprint=app.domain.challenge_fingerprint("verification-challenge"),
        )
    )
    env.reads.clear()  # a setup op's answer reads the state; a delivery's reads follow


@pytest.mark.asyncio
async def test_notion_challenge_does_not_sync_or_activate_and_only_explicitly_reveals(
    env: SimpleNamespace,
) -> None:
    await setup_notion(env)
    await capture(env)
    normal = await app.handle_status(PushStatusInput(org="org", namespace="docs", name="source"))
    assert normal.status == "pending" and normal.verification_token == ""
    reveal = await app.handle_status(
        PushStatusInput(org="org", namespace="docs", name="source", reveal_challenge=True)
    )
    assert reveal.verification_token == "verification-challenge"
    assert env.requests == []
    assert "verification-challenge" not in env.reg.secret_enc
    with pytest.raises(DeliveryRefused, match="already captured"):
        await capture(env, "attacker-replacement")
    await activate(env)
    assert env.reg.status == "active"
    assert (
        await app.handle_status(
            PushStatusInput(org="org", namespace="docs", name="source", reveal_challenge=True)
        )
    ).verification_token == ""


@pytest.mark.asyncio
async def test_confirmation_requires_exact_generation_and_fingerprint(env: SimpleNamespace) -> None:
    await setup_notion(env)
    await capture(env)
    for generation, fingerprint in (
        ("old", app.domain.challenge_fingerprint("verification-challenge")),
        (env.reg.generation, "wrong"),
    ):
        with pytest.raises(app.ValidationError):
            await app.handle_confirm(
                PushConfirmInput(
                    org="org",
                    namespace="docs",
                    name="source",
                    generation=generation,
                    challenge_fingerprint=fingerprint,
                )
            )
    assert env.reg.status == "pending" and not env.requests


def _page_edit() -> tuple[bytes, dict[str, str]]:
    """A signed delivery about a page's content, for the setup `activate` confirmed."""
    raw = json.dumps({"workspace_id": "workspace", "type": "page.content_updated"}).encode()
    signature = "sha256=" + hmac.new(b"verification-challenge", raw, hashlib.sha256).hexdigest()
    return raw, {"x-notion-signature": signature}


async def _deliver(env: SimpleNamespace) -> None:
    raw, headers = _page_edit()
    await app.receive("org", "docs", "source-id", env.reg.generation, raw, headers)


async def _last_delivery_at(env: SimpleNamespace) -> str:
    reads = len(env.reads)
    status = await app.handle_status(PushStatusInput(org="org", namespace="docs", name="source"))
    del env.reads[reads:]  # the status read is not a delivery's
    return status.last_delivery_at


@pytest.mark.asyncio
async def test_active_notion_only_records_one_hint_and_preserves_full_request(
    env: SimpleNamespace,
) -> None:
    await setup_notion(env)
    await activate(env)
    raw, headers = _page_edit()
    for _ in range(2):
        await _deliver(env)
    assert len(env.requests) == 1
    # The second delivery found the first one's marker: one marker row, one state read.
    assert env.markers.writes == [(*MARKER, True)] and len(env.reads) == 1
    # To the microsecond: a hint stamped to the second equals another made in it.
    stamp = str(env.requests[0][1]["requested_at"])
    assert datetime.fromisoformat(stamp).isoformat(timespec="microseconds") == stamp
    # A turn's start cleared the marker, and a full request waits.
    env.markers.pending[MARKER] = False
    env.sync = {"detail": json.dumps({"requested_at": "earlier", "full": True, "cursor": "keep"})}
    await _deliver(env)
    assert json.loads(env.sync["detail"]) == {
        "requested_at": "earlier",
        "full": True,
        "cursor": "keep",
    }
    assert len(env.requests) == 1 and env.markers.pending[MARKER]
    with pytest.raises(DeliveryRefused):
        await app.receive("org", "docs", "source-id", env.reg.generation, raw, {})


@pytest.mark.asyncio
async def test_a_delivery_while_a_request_waits_writes_no_state_row(env: SimpleNamespace) -> None:
    # A burst that read or wrote the megabyte state row per delivery would cost the
    # callback its budget and the table a part per delivery.
    await setup_notion(env)
    await activate(env)
    await _deliver(env)
    reads, requests, marked = len(env.reads), len(env.requests), list(env.markers.writes)
    assert (reads, requests, marked) == (1, 1, [(*MARKER, True)])
    leases = env.leases
    for _ in range(50):
        await _deliver(env)
    assert (len(env.reads), len(env.requests)) == (reads, requests)
    assert env.markers.writes == marked
    # Nor is the namespace's sources lease taken: it would queue a burst on one source.
    assert env.leases == leases
    with pytest.raises(DeliveryRefused):  # the proof still comes first
        await app.receive("org", "docs", "source-id", env.reg.generation, _page_edit()[0], {})


@pytest.mark.asyncio
async def test_a_second_delivery_past_the_marker_read_reads_no_state(env: SimpleNamespace) -> None:
    # Two deliveries can both read no marker before the lease. The second then finds the
    # first one's marker under the lease, and must not read the megabyte state for it.
    env.markers.pending[MARKER] = True
    await app.request_sync(env.src)
    assert env.reads == [] and env.requests == []
    assert env.markers.writes == []


@pytest.mark.asyncio
async def test_a_request_that_is_no_delivery_stamps_no_delivery_time(
    env: SimpleNamespace,
) -> None:
    await app.request_sync(env.src, delivered=False)
    [(_, changes)] = env.requests
    assert set(changes) == {"requested_at", "full"}
    assert "push_delivered_at" not in json.loads(env.sync["detail"])


@pytest.mark.asyncio
async def test_a_delivery_that_fails_its_proof_costs_the_setup_read_only(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A request with no proof must not be answered from the state of the source, its
    # namespace or an erasure, nor cost their reads.
    await setup_notion(env)
    await activate(env)
    setups = AsyncMock(side_effect=app.store.get)
    source = AsyncMock(side_effect=app.source_store.get_source)
    namespace = AsyncMock()
    erasure = AsyncMock(side_effect=ErasureRunningError("an erasure will still run"))
    monkeypatch.setattr(app.store, "get", setups)
    monkeypatch.setattr(app.source_store, "get_source", source)
    monkeypatch.setattr(app.sources, "_require_source_namespace", namespace)
    monkeypatch.setattr(app.sources, "_require_no_erasure", erasure)
    raw, headers = _page_edit()
    with pytest.raises(DeliveryRefused):
        await app.receive("org", "docs", "source-id", env.reg.generation, raw, {})
    assert (setups.await_count, source.await_count) == (1, 0)
    assert (namespace.await_count, erasure.await_count) == (0, 0)
    assert env.markers.reads == []
    # The same delivery with its proof is refused by what the unproven one never reached.
    with pytest.raises(ErasureRunningError):
        await app.receive("org", "docs", "source-id", env.reg.generation, raw, headers)
    # A burst's delivery reads the setup its proof was checked on once.
    monkeypatch.setattr(app.sources, "_require_no_erasure", AsyncMock())
    env.markers.pending[MARKER] = True
    setups.reset_mock()
    await app.receive("org", "docs", "source-id", env.reg.generation, raw, headers)
    assert setups.await_count == 1


@pytest.mark.asyncio
async def test_a_delivery_that_records_a_request_moves_last_delivery_at(
    env: SimpleNamespace,
) -> None:
    # An admin checking that push works reads this time: it must move with the request.
    await setup_notion(env)
    await activate(env)
    assert await _last_delivery_at(env) == ""
    await _deliver(env)
    first = await _last_delivery_at(env)
    assert datetime.fromisoformat(first).tzinfo is not None
    detail = json.loads(env.sync["detail"])
    # One state write carries the request and the time.
    assert detail["push_delivered_at"] == first and len(env.requests) == 1
    assert set(env.requests[0][1]) == {
        "requested_at",
        "full",
        "push_delivered_at",
        "hint_requested_at",
    }
    # The turn that serves the request counts what it writes as a notification's.
    assert detail["hint_requested_at"] == detail["requested_at"]


@pytest.mark.asyncio
async def test_a_delivery_that_joins_a_waiting_request_does_not(env: SimpleNamespace) -> None:
    # Moving the time for a joined delivery would cost a state write per delivery.
    await setup_notion(env)
    await activate(env)
    stored = {"requested_at": "earlier", "push_delivered_at": "2026-01-01T00:00:00+00:00"}
    env.sync = {"detail": json.dumps(stored)}
    for pending in (False, True):  # a turn runs on the request, then its marker waits
        env.markers.pending[MARKER] = pending
        await _deliver(env)
        assert json.loads(env.sync["detail"]) == stored and env.requests == []
        assert await _last_delivery_at(env) == "2026-01-01T00:00:00+00:00"
    assert env.markers.writes == [(*MARKER, True)]


@pytest.mark.asyncio
@pytest.mark.parametrize("refusal", ["failing", "inactive", "erasure"])
async def test_a_delivery_start_soon_refuses_records_the_request_without_a_marker(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, refusal: str
) -> None:
    # A marker for a failing source would give it more provider requests than polling.
    await setup_notion(env)
    await activate(env)
    if refusal == "failing":
        env.sync = {"detail": json.dumps({"status": "rate_limited"})}
    elif refusal == "inactive":
        inactive = AsyncMock(return_value={("org", "docs")})
        monkeypatch.setattr(app.source_store, "inactive_namespaces", inactive)
    else:
        monkeypatch.setattr(app.sources, "erasure_open", AsyncMock(return_value=True))
    for _ in range(3):
        await _deliver(env)
    assert len(env.requests) == 1 and json.loads(env.sync["detail"])["requested_at"]
    assert env.markers.writes == [] and not env.markers.pending.get(MARKER)


def test_push_status_parses_an_answer_without_the_new_field() -> None:
    # A build that does not know the field answers without it: that reads as no delivery,
    # never as a refused answer.
    answer = {"enabled": True, "status": "active", "provider": "notion", "channels": 0}
    assert PushStatusOutput.model_validate(answer).last_delivery_at == ""


async def _active(env: SimpleNamespace, provider: str) -> None:
    """An active setup of `provider` for the env's source."""
    env.src = dataclasses.replace(env.src, kind=provider)
    if provider == "notion":
        await setup_notion(env)
        await activate(env)
    elif provider == "linear":
        pending = await app.handle_configure(
            PushConfigureInput(org="org", namespace="docs", name="source")
        )
        await app.handle_confirm(
            PushConfirmInput(
                org="org",
                namespace="docs",
                name="source",
                generation=pending.generation,
                signing_secret="signing-secret",
            )
        )
    else:
        channel = {
            "id": "channel",
            "token": "channel-token",
            "resource_id": "resource",
            "expiration": time.time() + 3600,
        }
        env.reg = PushRegistration(
            org="org",
            namespace="docs",
            name="source",
            source_id="source-id",
            provider="gdrive",
            generation="generation",
            fingerprint=app._fingerprint(env.src),
            status="active",
            secret_enc=app._sealed({"channels": [channel]}),
        )
    env.reads.clear()  # a setup op's answer reads the state; a delivery's reads follow


def _proven(provider: str, kind: str) -> tuple[bytes, dict[str, str]]:
    """A delivery of `kind` with the proof `_active` set up, as the route passes it."""
    if provider == "linear":
        raw = json.dumps(
            {
                "organizationId": "organization",
                "webhookTimestamp": int(time.time() * 1000),
                "type": kind,
            }
        ).encode()
        proof = hmac.new(b"signing-secret", raw, hashlib.sha256).hexdigest()
        return raw, {"linear-signature": proof}
    if provider == "notion":
        raw = json.dumps({"workspace_id": "workspace", "type": kind}).encode()
        proof = hmac.new(b"verification-challenge", raw, hashlib.sha256).hexdigest()
        return raw, {"x-notion-signature": "sha256=" + proof}
    return b"", {
        "x-goog-channel-id": "channel",
        "x-goog-channel-token": "channel-token",
        "x-goog-resource-id": "resource",
        "x-goog-resource-state": kind,
    }


_IRRELEVANT = [
    (provider, kind)
    for provider, kinds in sorted(app.domain.IRRELEVANT_TYPES.items())
    for kind in sorted(kinds)
] + [("gdrive", "sync")]
_RELEVANT = {"linear": "Document", "notion": "page.content_updated", "gdrive": "change"}


@pytest.mark.asyncio
@pytest.mark.parametrize(("provider", "kind"), _IRRELEVANT)
async def test_an_irrelevant_verified_delivery_reads_and_writes_nothing(
    env: SimpleNamespace, provider: str, kind: str
) -> None:
    await _active(env, provider)
    writes = len(env.writes)

    async def deliver(raw: bytes, headers: dict[str, str]) -> None:
        await app.receive("org", "docs", "source-id", env.reg.generation, raw, headers)

    raw, headers = _proven(provider, kind)
    leases = env.leases
    await deliver(raw, headers)
    assert env.reads == [] and env.requests == [] and len(env.writes) == writes
    assert env.leases == leases
    # The proof comes before relevance: the same delivery without it is refused.
    with pytest.raises(DeliveryRefused):
        await deliver(raw, {})
    assert env.reads == [] and env.requests == [] and len(env.writes) == writes
    # The same setup records a request for a type that is not denied.
    await deliver(*_proven(provider, _RELEVANT[provider]))
    assert len(env.reads) == 1 and len(env.requests) == 1 and len(env.writes) == writes


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", sorted(app.domain.ISSUE_TYPES))
async def test_an_issue_delivery_requests_a_sync_of_a_source_that_reads_teams(
    env: SimpleNamespace, kind: str
) -> None:
    # The deny-listed issue and comment types are what a source of team items writes.
    env.src = dataclasses.replace(env.src, items=[{"type": "team", "id": "team-id"}])
    await _active(env, "linear")
    writes = len(env.writes)
    await app.receive("org", "docs", "source-id", env.reg.generation, *_proven("linear", kind))
    assert len(env.reads) == 1 and len(env.requests) == 1 and len(env.writes) == writes


@pytest.mark.asyncio
async def test_another_deny_listed_delivery_requests_no_sync_of_a_source_that_reads_teams(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A source of team items reads issues and comments alone of the deny-listed types.
    denied = app.domain.IRRELEVANT_TYPES["linear"] | {"Reaction"}
    monkeypatch.setitem(app.domain.IRRELEVANT_TYPES, "linear", denied)
    env.src = dataclasses.replace(env.src, items=[{"type": "team", "id": "team-id"}])
    await _active(env, "linear")
    writes = len(env.writes)
    await app.receive(
        "org", "docs", "source-id", env.reg.generation, *_proven("linear", "Reaction")
    )
    assert env.requests == [] and len(env.writes) == writes
    await app.receive("org", "docs", "source-id", env.reg.generation, *_proven("linear", "Issue"))
    assert len(env.requests) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(("provider", "kind"), _IRRELEVANT)
async def test_an_irrelevant_verified_delivery_to_a_worker_source_is_refused(
    env: SimpleNamespace, provider: str, kind: str
) -> None:
    await _active(env, provider)
    # A worker owns the source now: the callback refuses a proven delivery before its
    # type decides the answer, so a denied type is not answered 200 for a worker source.
    env.src = dataclasses.replace(env.src, credential_mode="worker")
    writes = len(env.writes)
    raw, headers = _proven(provider, kind)
    with pytest.raises(DeliveryRefused, match="^push setup no longer current$"):
        await app.receive("org", "docs", "source-id", env.reg.generation, raw, headers)
    assert env.reads == [] and env.requests == [] and len(env.writes) == writes


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change", ["removed", "replaced", "items", "retired", "other-org", "other-namespace"]
)
async def test_late_delivery_cannot_reach_changed_registration(
    env: SimpleNamespace, change: str
) -> None:
    await setup_notion(env)
    generation = env.reg.generation
    if change == "removed":
        env.src = None
    elif change == "replaced":
        env.src = dataclasses.replace(env.src, source_id="replacement")
    elif change == "items":
        env.src = dataclasses.replace(env.src, items=[{"type": "page", "id": "new"}])
    elif change == "retired":
        await app.retire(env.src)
    before = len(env.writes)
    with pytest.raises(DeliveryRefused):
        await app.receive(
            "other-org" if change == "other-org" else "org",
            "other-docs" if change == "other-namespace" else "docs",
            "source-id",
            generation,
            b'{"verification_token":"verification-challenge"}',
            {},
        )
    assert not env.requests and len(env.writes) == before


@pytest.mark.asyncio
async def test_fleet_downgrade_refuses_unsigned_challenge_write(env: SimpleNamespace) -> None:
    await setup_notion(env)
    env.ready = False
    with pytest.raises(app.BadConfigError):
        await capture(env)
    assert "challenge" not in app._secrets(env.reg)


@pytest.mark.asyncio
async def test_setup_requires_explicit_https_origin(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    for url in (
        "",
        "http://loom.example",
        "https://user:secret@loom.example",
        "https://loom.example/path",
        "https://[broken",
    ):
        monkeypatch.setattr(app.settings, "public_base_url", url)
        with pytest.raises(app.BadConfigError):
            await setup_notion(env)
    assert not env.writes


@pytest.mark.asyncio
async def test_removal_during_drive_watch_cannot_reactivate(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    env.src = dataclasses.replace(env.src, kind="gdrive")
    monkeypatch.setattr(app.gdrive, "parse_service_account", lambda key: object())
    monkeypatch.setattr(app.gdrive, "access_token", AsyncMock(return_value="token"))
    monkeypatch.setattr(app.gdrive_push, "member_drives", AsyncMock(return_value=set()))
    stopped = AsyncMock()
    monkeypatch.setattr(app.gdrive_push, "stop", stopped)

    async def watch(*args: object, **kwargs: object):
        await app.retire(env.src)
        env.src = None
        return {
            "id": kwargs["channel_id"],
            "token": kwargs["channel_token"],
            "resource_id": "resource",
            "expiration": time.time() + 3600,
            "drive_id": "",
        }

    monkeypatch.setattr(app.gdrive_push, "watch", watch)
    with pytest.raises(DeliveryRefused):
        await app.handle_configure(PushConfigureInput(org="org", namespace="docs", name="source"))
    assert env.reg.status == "retired" and env.reg.secret_enc == ""
    stopped.assert_awaited_once()


@pytest.mark.asyncio
async def test_a_drive_source_its_tier_holds_renews_no_channel(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a renewal of the change channels of a source its environment tier holds
    calls the provider; the first renewal once its tier matches watches again."""
    await setup_notion(env)
    env.src = dataclasses.replace(env.src, kind="gdrive", tier="staging")
    env.reg = dataclasses.replace(env.reg, provider="gdrive")
    monkeypatch.setattr(app.settings, "environment_tier", "production")
    token = AsyncMock(return_value="token")
    drives = AsyncMock(return_value=set())
    watch = AsyncMock(
        return_value={
            "id": "created",
            "token": "channel-token",
            "resource_id": "resource",
            "expiration": 4102444800.0,
            "drive_id": "",
        }
    )
    monkeypatch.setattr(app.gdrive, "parse_service_account", lambda key: object())
    monkeypatch.setattr(app.gdrive, "access_token", token)
    monkeypatch.setattr(app.gdrive_push, "member_drives", drives)
    monkeypatch.setattr(app.gdrive_push, "watch", watch)
    monkeypatch.setattr(app.gdrive_push, "stop", AsyncMock())
    kept, writes = env.reg, len(env.writes)
    await app._renew_drive(env.reg, initial=False)
    assert (token.await_count, drives.await_count, watch.await_count) == (0, 0, 0)
    assert env.reg is kept and len(env.writes) == writes
    env.src = dataclasses.replace(env.src, tier="production")
    await app._renew_drive(env.reg, initial=False)
    assert watch.await_count == 1 and env.reg.status == "active"


@pytest.mark.asyncio
async def test_a_renewal_refused_past_its_provider_timeout_is_the_drive_s_rate_limit(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, upstream_budgets: FakeBudgets
) -> None:
    """Fails when a renewal waits for its source's budget past the provider timeout it
    runs under, or sends a request the budget refused."""
    env.src = dataclasses.replace(env.src, kind="gdrive")
    monkeypatch.setattr(app.gdrive, "parse_service_account", lambda key: object())
    monkeypatch.setattr(app.gdrive, "access_token", AsyncMock(return_value="token"))
    monkeypatch.setattr(app.settings, "knowledge_source_push_provider_timeout_s", 3.0)
    key = BudgetKey("org", "source:source-id", "gdrive")
    # Shorter than a sync scope's longest wait, longer than the provider timeout.
    upstream_budgets.rows[key] = dataclasses.replace(
        gcra.EMPTY, paused_until=upstream_budgets.now + 5
    )
    sent: list[httpx.Request] = []

    def answer(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(200, json={})

    async with _http._build(transport=httpx.MockTransport(answer)) as http:
        monkeypatch.setattr(app.gdrive_push, "get_client", lambda: http)
        with pytest.raises(RateLimited) as refused:
            await app.handle_configure(
                PushConfigureInput(org="org", namespace="docs", name="source")
            )
    assert upstream_draw.denial(refused.value) is not None and sent == []
    assert list(upstream_budgets.rows) == [key]


@pytest.mark.asyncio
async def test_pending_secret_read_cannot_enter_idempotency_replay_storage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a keyed push_status reaches the replay store: its answer can carry the
    pending verification token, which `replays=False` keeps out of `loom.idempotency`.
    The read is idempotent, so a resend reads the setup again."""
    from server.core import idempotency
    from server.knowledge.api.ops_source_push import OPERATIONS
    from server.transport import gates

    async def stored(*_: object) -> idempotency.CacheResult:
        raise AssertionError("push_status reached the replay store")

    monkeypatch.setattr(idempotency, "check", stored)
    monkeypatch.setattr(idempotency, "check_owned", stored)
    status = next(op for op in OPERATIONS if op.name.endswith(".push_status"))
    assert status.idempotent and not status.read_only
    target = gates.Target(
        org="org", namespace="docs", named_namespace="docs", register_namespace="docs"
    )
    body = PushStatusInput(org="org", namespace="docs", name="source", reveal_challenge=True)
    replay = await gates.idempotency_check(status, None, target, "k", body, transport="http")
    assert replay == gates.Replay()


def test_setup_audit_accepts_response_and_omits_secrets() -> None:
    body = PushConfirmInput(
        org="org", namespace="docs", name="source", generation="generation", signing_secret="secret"
    )
    assert app.audit_subject(body, {"verification_token": "secret"}) == {
        "org": "org",
        "namespace": "docs",
        "name": "source",
    }


@pytest.mark.asyncio
async def test_reseal_rechecks_row_after_scanning_before_erasure(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    await setup_notion(env)
    scanned = env.reg
    pages = AsyncMock(side_effect=[[scanned], []])
    monkeypatch.setattr(app.store, "sealed_page", pages)
    monkeypatch.setattr(app, "under_target", lambda purpose, value: False)  # another root's

    @asynccontextmanager
    async def erase_before_claim(*args: object, **kwargs: object):
        env.reg = None
        yield

    monkeypatch.setattr(app.sources, "sources_lease", erase_before_claim)
    before = len(env.writes)
    assert await app.reseal_registry(dry_run=False) == (0, [])
    assert env.reg is None and len(env.writes) == before


@pytest.mark.asyncio
async def test_reseal_takes_no_lease_for_a_setup_under_the_current_seal_root(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A reseal runs on every chart upgrade once a sealing root is set: a setup the page
    holds under the current seal root is neither leased nor read again."""
    await setup_notion(env)
    await capture(env)
    assert env.reg.secret_enc
    monkeypatch.setattr(app.store, "sealed_page", AsyncMock(side_effect=[[env.reg], []]))
    leased: list[tuple[object, ...]] = []

    @asynccontextmanager
    async def lease(*args: object, **kwargs: object):
        leased.append(args)
        yield

    monkeypatch.setattr(app.sources, "sources_lease", lease)
    before = len(env.writes)
    assert await app.reseal_registry(dry_run=False) == (0, [])
    assert leased == [] and len(env.writes) == before


@pytest.mark.asyncio
async def test_reseal_uses_current_generation_and_fleet_gate(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    await setup_notion(env)
    scanned = env.reg
    await setup_notion(env)
    generation = env.reg.generation
    monkeypatch.setattr(app.store, "sealed_page", AsyncMock(side_effect=[[scanned], []]))
    monkeypatch.setattr(app, "under_target", lambda purpose, value: False)
    monkeypatch.setattr(app, "resealed", lambda purpose, value: value)
    assert await app.reseal_registry(dry_run=False) == (1, [])
    assert env.reg.generation == generation
    env.ready = False
    monkeypatch.setattr(app.store, "sealed_page", AsyncMock(side_effect=[[env.reg], []]))
    with pytest.raises(app.BadConfigError):
        await app.reseal_registry(dry_run=False)


@pytest.mark.asyncio
async def test_lost_publication_ack_does_not_stop_current_drive_channels(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    env.src = dataclasses.replace(env.src, kind="gdrive")
    monkeypatch.setattr(app.gdrive, "parse_service_account", lambda key: object())
    monkeypatch.setattr(app.gdrive, "access_token", AsyncMock(return_value="token"))
    monkeypatch.setattr(app.gdrive_push, "member_drives", AsyncMock(return_value=set()))
    stopped = AsyncMock()
    monkeypatch.setattr(app.gdrive_push, "stop", stopped)
    original_put = app.store.put

    async def uncertain_put(reg: PushRegistration, *, ch=None):
        await original_put(reg, ch=ch)
        if reg.status == "active":
            raise ConnectionError("ack lost after commit")

    async def watch(*args: object, **kwargs: object):
        return {
            "id": kwargs["channel_id"],
            "token": kwargs["channel_token"],
            "resource_id": "resource",
            "expiration": time.time() + 3600,
            "drive_id": "",
        }

    monkeypatch.setattr(app.store, "put", uncertain_put)
    monkeypatch.setattr(app.gdrive_push, "watch", watch)
    with pytest.raises(ConnectionError, match="ack lost"):
        await app.handle_configure(PushConfigureInput(org="org", namespace="docs", name="source"))
    assert env.reg.status == "active" and app._secrets(env.reg)["channels"]
    stopped.assert_not_awaited()


@pytest.mark.asyncio
async def test_linear_prepares_stable_address_then_requires_exact_confirmation(
    env: SimpleNamespace,
) -> None:
    env.src = dataclasses.replace(env.src, kind="linear")
    pending = await app.handle_configure(
        PushConfigureInput(org="org", namespace="docs", name="source")
    )
    assert pending.status == "pending"
    assert pending.callback_url == (
        f"https://loom.example/hooks/knowledge/docs/source-id/{pending.generation}?org=org"
    )
    generation = pending.generation
    raw = json.dumps(
        {"organizationId": "organization", "webhookTimestamp": int(time.time() * 1000)}
    ).encode()
    signature = hmac.new(b"signing-secret", raw, hashlib.sha256).hexdigest()
    with pytest.raises(DeliveryRefused):
        await app.receive(
            "org", "docs", "source-id", generation, raw, {"linear-signature": signature}
        )
    with pytest.raises(app.ValidationError):
        await app.handle_confirm(
            PushConfirmInput(
                org="org",
                namespace="docs",
                name="source",
                generation="old",
                signing_secret="signing-secret",
            )
        )
    active = await app.handle_confirm(
        PushConfirmInput(
            org="org",
            namespace="docs",
            name="source",
            generation=generation,
            signing_secret="signing-secret",
        )
    )
    assert active.status == "active" and active.callback_url == pending.callback_url
    await app.receive("org", "docs", "source-id", generation, raw, {"linear-signature": signature})
    assert len(env.requests) == 1


@pytest.mark.asyncio
async def test_deployment_opt_out_refuses_setup(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(app.settings, "knowledge_source_push_enabled", False)
    with pytest.raises(app.BadConfigError):
        await setup_notion(env)
    assert not env.writes


@pytest.mark.asyncio
async def test_deployment_opt_out_refuses_existing_delivery(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    await setup_notion(env)
    await activate(env)
    monkeypatch.setattr(app.settings, "knowledge_source_push_enabled", False)
    raw = json.dumps({"workspace_id": "workspace"}).encode()
    signature = "sha256=" + hmac.new(b"verification-challenge", raw, hashlib.sha256).hexdigest()
    with pytest.raises(DeliveryRefused):
        await app.receive(
            "org", "docs", "source-id", env.reg.generation, raw, {"x-notion-signature": signature}
        )
    assert not env.requests


@pytest.mark.asyncio
@pytest.mark.parametrize("origin", ["", "https://[broken"])
async def test_paused_setup_can_be_inspected_and_disabled_without_public_origin(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, origin: str
) -> None:
    await setup_notion(env)
    monkeypatch.setattr(app.settings, "knowledge_source_push_enabled", False)
    monkeypatch.setattr(app.settings, "public_base_url", origin)
    status = await app.handle_status(PushStatusInput(org="org", namespace="docs", name="source"))
    assert not status.enabled and status.callback_url == "" and status.status == "pending"
    disabled = await app.handle_configure(
        PushConfigureInput(org="org", namespace="docs", name="source", enabled=False)
    )
    assert disabled.status == "disabled" and env.reg.secret_enc == ""


@pytest.mark.asyncio
async def test_provider_and_channel_cleanup_read_configured_timeouts(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    waits = []

    @asynccontextmanager
    async def timeout(seconds: float):
        waits.append(seconds)
        yield

    monkeypatch.setattr(app.asyncio, "timeout", timeout)
    monkeypatch.setattr(app.settings, "knowledge_source_push_provider_timeout_s", 17.0)
    monkeypatch.setattr(app.settings, "knowledge_source_push_stop_timeout_s", 1.25)
    monkeypatch.setattr(app.settings, "knowledge_source_push_cleanup_timeout_s", 3.0)
    await setup_notion(env)
    assert waits == [17.0]
    env.src = dataclasses.replace(env.src, kind="gdrive")
    env.reg = dataclasses.replace(env.reg, provider="gdrive")
    monkeypatch.setattr(app.gdrive, "parse_service_account", lambda key: object())
    monkeypatch.setattr(app.gdrive, "access_token", AsyncMock(return_value="token"))
    monkeypatch.setattr(app.gdrive_push, "member_drives", AsyncMock(return_value=set()))
    monkeypatch.setattr(
        app.gdrive_push,
        "watch",
        AsyncMock(
            return_value={
                "id": "created",
                "token": "channel-token",
                "resource_id": "resource",
                "expiration": time.time() + 3600,
                "drive_id": "",
            }
        ),
    )
    stopped = AsyncMock()
    monkeypatch.setattr(app.gdrive_push, "stop", stopped)
    await app._renew_drive(env.reg, initial=True)
    assert waits == [17.0, 17.0, 3.0]
    await app._stop_channels("token", [{"id": "superseded"}])
    assert waits == [17.0, 17.0, 3.0, 1.25]
    stopped.assert_awaited_once_with("token", {"id": "superseded"})


@pytest.mark.parametrize(
    "overrides,error",
    [
        ({"knowledge_source_push_stop_timeout_s": 6.0}, "STOP_TIMEOUT_S"),
        ({"knowledge_source_push_provider_timeout_s": 60.0}, "renewal work window"),
        ({"knowledge_source_push_max_pass_seconds": 50.0}, "MAX_PASS_SECONDS"),
    ],
)
def test_push_budgets_refuse_cleanup_or_attempt_outside_deadline(
    overrides: dict[str, float], error: str
) -> None:
    from pydantic import ValidationError

    from server.settings.catalog import KnowledgeSettings

    with pytest.raises(ValidationError, match=error):
        KnowledgeSettings(**overrides)


def test_push_budgets_accept_configured_deadlines() -> None:
    from server.settings.catalog import KnowledgeSettings

    configured = KnowledgeSettings(
        knowledge_source_push_provider_timeout_s=36.0,
        knowledge_source_push_stop_timeout_s=3.0,
        knowledge_source_push_cleanup_timeout_s=6.0,
        knowledge_source_push_max_pass_seconds=180.0,
    )
    assert configured.knowledge_source_push_provider_timeout_s == 36.0
    assert configured.knowledge_source_push_stop_timeout_s == 3.0
    assert configured.knowledge_source_push_cleanup_timeout_s == 6.0
    assert configured.knowledge_source_push_max_pass_seconds == 180.0


def test_push_budget_boundary_matches_the_actual_renewal_lease_window(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pydantic import ValidationError

    from server.settings.catalog import KnowledgeSettings

    monkeypatch.setattr(app.leases, "time", SimpleNamespace(monotonic=lambda: 100.0))
    lease = app.leases.Lease("push-budget", ttl_s=120, ch=object(), holder="budget-test")
    lease._renewed = 100.0
    work_window = app.leases.work_left(lease, 120)
    assert work_window == 48.0
    with pytest.raises(ValidationError, match="renewal work window"):
        KnowledgeSettings(
            knowledge_source_push_provider_timeout_s=40.0,
            knowledge_source_push_cleanup_timeout_s=work_window - 40.0,
        )
    configured = KnowledgeSettings(
        knowledge_source_push_provider_timeout_s=40.0,
        knowledge_source_push_cleanup_timeout_s=work_window - 41.0,
    )
    assert configured.knowledge_source_push_cleanup_timeout_s == 7.0


@pytest.mark.asyncio
@pytest.mark.parametrize("namespace", ["docs", "other-docs", "missing"])
async def test_registry_lookup_requires_the_namespace_key(namespace: str) -> None:
    from server.knowledge.store import source_push

    rows = [
        PushRegistration(
            org="org",
            namespace=ns,
            name="source",
            source_id="shared-id",
            provider="notion",
            generation=ns,
            fingerprint="fp",
            secret_enc=ns,
        )
        for ns in ("docs", "other-docs")
    ]

    class Ch:
        async def query_one(self, sql: str, params: dict[str, str]):
            assert "org = {org:String} AND namespace = {ns:String}" in sql
            assert "source_id = {source:String}" in sql
            assert params == {"org": "org", "ns": namespace, "source": "shared-id"}
            return next(
                (dataclasses.asdict(row) for row in rows if row.namespace == params["ns"]), None
            )

    result = await source_push.get("org", namespace, "shared-id", ch=Ch())
    assert result == next((row for row in rows if row.namespace == namespace), None)


@pytest.mark.asyncio
@pytest.mark.parametrize("scan", ["drive_page", "sealed_page"])
async def test_registry_maintenance_cursor_follows_the_namespace_key(scan: str) -> None:
    from server.knowledge.store import source_push

    after = ("org", "docs", "shared-id")

    class Ch:
        async def query_all(self, sql: str, params: dict[str, tuple[str, str, str]]):
            assert "(org, namespace, source_id) > {after:Tuple(String, String, String)}" in sql
            assert "ORDER BY org, namespace, source_id LIMIT" in sql
            assert params == {"after": after}
            return []

    assert await getattr(source_push, scan)(after, ch=Ch()) == []


@pytest.mark.asyncio
async def test_confirm_refuses_a_source_a_worker_took_before_the_lease(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    await setup_notion(env)
    await capture(env)
    reads: list[KnowledgeSource] = []

    async def changing(org: str, namespace: str, name: str) -> KnowledgeSource:
        # A worker takes the row right after the unleased read; every later read sees it.
        reads.append(env.src)
        env.src = dataclasses.replace(env.src, credential_mode="worker")
        return reads[-1]

    monkeypatch.setattr(app.sources, "_source_or_404", changing)
    with pytest.raises(app.ValidationError) as refused:
        await app.handle_confirm(
            PushConfirmInput(
                org="org", namespace="docs", name="source", generation=env.reg.generation
            )
        )
    assert refused.value.to_detail()["code"] == "SOURCE_WORKER_OWNED" and len(reads) == 2


@pytest.mark.asyncio
async def test_push_setup_refuses_a_worker_source_for_good(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    await setup_notion(env)
    await capture(env)
    env.src = dataclasses.replace(env.src, credential_mode="worker")
    # The real served check, which also refuses a worker row but as a retryable code.
    monkeypatch.setattr(app.sources, "_require_served", _REQUIRE_SERVED)
    for call in (
        lambda: app.handle_configure(
            PushConfigureInput(org="org", namespace="docs", name="source")
        ),
        lambda: app.handle_status(PushStatusInput(org="org", namespace="docs", name="source")),
        lambda: app.handle_confirm(
            PushConfirmInput(
                org="org", namespace="docs", name="source", generation=env.reg.generation
            )
        ),
    ):
        with pytest.raises(app.ValidationError) as refused:
            await call()
        assert refused.value.to_detail()["code"] == "SOURCE_WORKER_OWNED"
    # Webhook delivery and Drive renewal read the source through `_fresh`, whose refusal
    # names nothing: the public callback answers it with a bare 403.
    with pytest.raises(DeliveryRefused, match="^push setup no longer current$"):
        await app._fresh(env.reg)


@pytest.mark.asyncio
async def test_confirm_refuses_a_source_added_again_before_the_lease(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    await setup_notion(env)
    await capture(env)
    reads: list[KnowledgeSource] = []

    async def changing(org: str, namespace: str, name: str) -> KnowledgeSource:
        # Removed and added again under the same name right after the unleased read.
        reads.append(env.src)
        env.src = dataclasses.replace(env.src, source_id=str(uuid.uuid4()))
        return reads[-1]

    monkeypatch.setattr(app.sources, "_source_or_404", changing)
    writes = len(env.writes)
    with pytest.raises(app.SourceReplacedError):
        await app.handle_confirm(
            PushConfirmInput(
                org="org", namespace="docs", name="source", generation=env.reg.generation
            )
        )
    # Nothing was confirmed: the pending setup stays as it was.
    assert len(reads) == 2 and len(env.writes) == writes and env.reg.status == "pending"


# Built here, so no tracked file holds a value shaped like a signing secret.
HINT_SECRET = "whsec_" + base64.b64encode(b"k" * 32).decode()


@pytest.fixture
def claims(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """The lease store as the duplicate check meets it: each name is held once until its
    claim is released, and `down` makes every take fail as an unanswered store does."""
    state = SimpleNamespace(held={}, taken=[], released=[], down=False)

    class Claim:
        def __init__(self, name: str) -> None:
            self.name = name

        async def release(self) -> None:
            state.released.append(self.name)
            state.held.pop(self.name, None)

    async def take(name: str, *, ttl_s: float, expect_free: bool = False, **_: object):
        assert expect_free and ttl_s == app.domain.HINT_DEDUPE_TTL_S
        if state.down:
            raise leases.LeaseUnavailable("the lease store did not answer")
        state.taken.append(name)
        if name in state.held:
            return None
        state.held[name] = Claim(name)
        return state.held[name]

    monkeypatch.setattr(app.leases, "take", take)
    return state


async def _hinted(env: SimpleNamespace, kind: str = "slack") -> None:
    """An active Standard Webhooks setup for the env's source, of `kind`."""
    env.src = dataclasses.replace(env.src, kind=kind)
    pending = await app.handle_configure(
        PushConfigureInput(org="org", namespace="docs", name="source", scheme="standard_webhooks")
    )
    assert (pending.status, pending.scheme, pending.provider) == (
        "pending",
        "standard_webhooks",
        kind,
    )
    await app.handle_confirm(
        PushConfirmInput(
            org="org",
            namespace="docs",
            name="source",
            generation=pending.generation,
            signing_secret=HINT_SECRET,
        )
    )
    env.reads.clear()


def _hint(
    event: str = "message.posted",
    *,
    msg_id: str = "msg_1",
    secret: str = HINT_SECRET,
    raw: bytes | None = None,
) -> tuple[bytes, dict[str, str]]:
    """A delivery of `event`, or of the body `raw`, signed as Standard Webhooks with
    `secret`, as the route passes its headers."""
    raw = json.dumps({"type": event}).encode() if raw is None else raw
    stamp = int(time.time())
    key = webhooks.secret_bytes(secret)
    return raw, {
        "webhook-id": msg_id,
        "webhook-timestamp": str(stamp),
        "webhook-signature": webhooks.sign(key, msg_id=msg_id, timestamp=stamp, body=raw),
    }


async def _send(env: SimpleNamespace, delivery: tuple[bytes, dict[str, str]]) -> None:
    raw, headers = delivery
    await app.receive("org", "docs", "source-id", env.reg.generation, raw, headers)


def test_the_scheme_gate_names_its_marker_migration() -> None:
    # A renumbered marker must move the gate with it, or configure opens early.
    number = app.domain.STANDARD_WEBHOOKS_MIGRATION
    assert (MIGRATIONS_DIR / f"{number}_standard_webhooks_gate.sql").is_file()


@pytest.mark.asyncio
async def test_each_scheme_serves_its_own_kinds(env: SimpleNamespace) -> None:
    for kind, scheme, kinds in (
        ("notion", "standard_webhooks", app.domain.HINT_KINDS),
        ("slack", "provider", app.domain.PROVIDER_KINDS),
    ):
        env.src = dataclasses.replace(env.src, kind=kind)
        with pytest.raises(app.ValidationError, match="push supports") as refused:
            await app.handle_configure(
                PushConfigureInput(org="org", namespace="docs", name="source", scheme=scheme)
            )
        # The refusal names the kinds the scheme serves, from the set itself.
        assert str(refused.value).endswith(", ".join(sorted(kinds)))
    assert env.writes == []


@pytest.mark.asyncio
async def test_a_standard_webhooks_setup_waits_for_every_replica(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    gate = app.domain.STANDARD_WEBHOOKS_MIGRATION
    fleet = AsyncMock(side_effect=lambda _ch, migration: migration != gate)
    monkeypatch.setattr(app.machines, "fleet_at", fleet)
    env.src = dataclasses.replace(env.src, kind="slack")
    with pytest.raises(OverloadedError) as refused:
        await app.handle_configure(
            PushConfigureInput(
                org="org", namespace="docs", name="source", scheme="standard_webhooks"
            )
        )
    assert str(refused.value) == app.machines.ROLLOUT_INCOMPLETE
    assert refused.value.status_code == 503 and refused.value.code == "OVERLOADED"
    assert refused.value.extra["reason"] == "rollout_incomplete"
    assert refused.value.extra["retry_after_s"] == 30
    assert env.writes == []


@pytest.mark.asyncio
async def test_a_linear_source_takes_either_scheme_and_its_hint_setup_asks_linear_nothing(
    env: SimpleNamespace,
) -> None:
    await _hinted(env, "linear")
    assert env.reg.provider == "standard_webhooks" and env.reg.provider_id == ""
    app.linear.organization_id.assert_not_awaited()
    assert json.loads(app.unseal(app.domain.SECRET_PURPOSE, env.reg.secret_enc)) == {
        "signing_secret": HINT_SECRET
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "secret",
    [
        "a-plain-signing-secret-of-many-bytes",
        "whsec_" + base64.b64encode(b"k" * 23).decode(),
        "whsec_" + base64.b64encode(b"k" * 65).decode(),
        "whsec_not*base64",
    ],
)
async def test_confirm_refuses_a_secret_that_is_no_whsec_value_without_naming_it(
    env: SimpleNamespace, secret: str
) -> None:
    env.src = dataclasses.replace(env.src, kind="slack")
    pending = await app.handle_configure(
        PushConfigureInput(org="org", namespace="docs", name="source", scheme="standard_webhooks")
    )
    with pytest.raises(app.ValidationError) as refused:
        await app.handle_confirm(
            PushConfirmInput(
                org="org",
                namespace="docs",
                name="source",
                generation=pending.generation,
                signing_secret=secret,
            )
        )
    assert refused.value.status_code == 422
    assert str(refused.value) == "the signing secret must be a whsec_ value of 24 to 64 bytes"
    assert env.reg.status == "pending"


@pytest.mark.asyncio
async def test_fresh_takes_a_hint_setup_for_a_hint_kind_only(env: SimpleNamespace) -> None:
    await _hinted(env)
    assert (await app._fresh(env.reg)).kind == "slack"
    env.src = dataclasses.replace(env.src, kind="gdrive")
    with pytest.raises(DeliveryRefused, match="no longer current"):
        await app._fresh(env.reg)


@pytest.mark.asyncio
async def test_a_signed_hint_requests_a_turn_and_a_replay_requests_nothing(
    env: SimpleNamespace, claims: SimpleNamespace
) -> None:
    await _hinted(env)
    delivery = _hint()
    await _send(env, delivery)
    [(_, changes)] = env.requests
    assert changes["full"] is False and changes["hint_requested_at"] == changes["requested_at"]
    assert env.markers.writes == [(*MARKER, True)]
    # A turn cleared the marker; the same delivery again is a replay and asks for nothing.
    env.markers.pending[MARKER] = False
    reads = len(env.reads)
    await _send(env, delivery)
    assert len(env.requests) == 1 and len(env.reads) == reads
    assert env.markers.writes == [(*MARKER, True)]
    assert len(claims.taken) == 2 and len(set(claims.taken)) == 1 and claims.released == []


@pytest.mark.asyncio
async def test_an_unproven_hint_answers_401_and_a_bad_provider_proof_403(
    env: SimpleNamespace, claims: SimpleNamespace
) -> None:
    await _hinted(env)
    raw, headers = _hint()
    for bad in (
        {**headers, "webhook-signature": "v1," + "A" * 44},
        {k: v for k, v in headers.items() if k != "webhook-signature"},
        _hint(secret="whsec_" + base64.b64encode(b"o" * 32).decode())[1],
    ):
        with pytest.raises(DeliveryRefused) as refused:
            await app.receive("org", "docs", "source-id", env.reg.generation, raw, bad)
        assert refused.value.status == 401
    # No claim is taken for an unproven delivery: it must not burn the sender's id.
    assert claims.taken == [] and env.requests == [] and env.reads == []
    # A proven delivery whose body is no JSON object is refused 401 too, after the proof.
    with pytest.raises(DeliveryRefused) as refused:
        await _send(env, _hint(msg_id="msg_2", raw=b"[]"))
    assert refused.value.status == 401 and claims.taken == []
    # A provider scheme keeps its 403.
    env.src = dataclasses.replace(env.src, kind="notion")
    await setup_notion(env)
    await activate(env)
    with pytest.raises(DeliveryRefused) as refused:
        await app.receive("org", "docs", "source-id", env.reg.generation, _page_edit()[0], {})
    assert refused.value.status == 403


@pytest.mark.asyncio
async def test_a_pending_hint_setup_refuses_every_delivery(
    env: SimpleNamespace, claims: SimpleNamespace
) -> None:
    env.src = dataclasses.replace(env.src, kind="slack")
    await app.handle_configure(
        PushConfigureInput(org="org", namespace="docs", name="source", scheme="standard_webhooks")
    )
    with pytest.raises(DeliveryRefused) as refused:
        await _send(env, _hint())
    assert refused.value.status == 401 and claims.taken == [] and env.requests == []


@pytest.mark.asyncio
async def test_a_delivery_to_a_setup_of_an_unknown_scheme_is_refused_unread(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a delivery to an active setup whose `provider` this build does not know
    is answered other than 403, or reads its source or sync state first: a build meets
    the setups of a scheme a newer build writes while the two serve side by side."""
    env.reg = PushRegistration(
        org="org",
        namespace="docs",
        name="source",
        source_id="source-id",
        provider="future_scheme",
        generation="generation",
        fingerprint=app._fingerprint(env.src),
        status="active",
        secret_enc=app._sealed({"signing_secret": "signing-secret"}),
    )
    get_source = AsyncMock(return_value=env.src)
    monkeypatch.setattr(app.source_store, "get_source", get_source)
    with pytest.raises(DeliveryRefused) as refused:
        await app.receive("org", "docs", "source-id", "generation", b"{}", {})
    assert refused.value.status == 403
    get_source.assert_not_awaited()
    assert env.reads == [] and env.requests == [] and env.markers.writes == []


def test_each_push_kind_is_a_source_kind() -> None:
    # A kind no source can have would be offered by every surface that lists push kinds.
    assert app.domain.PROVIDER_KINDS | app.domain.HINT_KINDS <= set(KINDS)


def test_a_claim_outlasts_every_replay_the_tolerance_admits() -> None:
    # A delivery is admitted up to the tolerance either side of its timestamp.
    assert app.domain.HINT_DEDUPE_TTL_S == 2 * webhooks.TIMESTAMP_TOLERANCE_S


@pytest.mark.asyncio
async def test_every_refused_hint_is_logged_by_its_check_and_counted(
    env: SimpleNamespace,
    claims: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Fails when a refusal of a delivery to a Standard Webhooks setup goes unlogged or
    uncounted: one to a pending setup, a body that is no JSON object, and a source that
    changed once the delivery's id was claimed, whose claim is released."""
    counted: list[str] = []
    monkeypatch.setattr(app.metrics, "record_source_hint_event", counted.append)
    env.src = dataclasses.replace(env.src, kind="slack")
    await app.handle_configure(
        PushConfigureInput(org="org", namespace="docs", name="source", scheme="standard_webhooks")
    )
    with caplog.at_level("INFO", logger=app.log.name), pytest.raises(DeliveryRefused):
        await _send(env, _hint())
    await _hinted(env)
    with caplog.at_level("INFO", logger=app.log.name), pytest.raises(DeliveryRefused):
        await _send(env, _hint(msg_id="msg_2", raw=b"[]"))
    replaced = dataclasses.replace(env.src, source_id="replaced-id")
    monkeypatch.setattr(app.source_store, "get_source", AsyncMock(side_effect=[env.src, replaced]))
    with caplog.at_level("INFO", logger=app.log.name), pytest.raises(DeliveryRefused):
        await _send(env, _hint(msg_id="msg_3"))
    assert counted == ["refused"] * 3
    checks = [r.getMessage().rsplit(": ", 1)[1] for r in caplog.records]
    assert checks == ["pending setup", "invalid delivery", "push setup no longer current"]
    assert all("org/docs/source-id" in r.getMessage() for r in caplog.records)
    assert claims.released == claims.taken and env.requests == []


@pytest.mark.asyncio
async def test_a_hint_refused_after_its_proof_is_logged_by_its_code_and_counted(
    env: SimpleNamespace,
    claims: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Fails when a server error raised after the proof goes unlogged or uncounted: an
    open erasure counts as refused, and a sources lease that stayed busy, answered 503
    for the sender to retry, as unavailable, its claim released. Fails too when the
    lease's wait leaves the route's callback deadline no time to answer that refusal."""
    await _hinted(env)
    counted: list[str] = []
    monkeypatch.setattr(app.metrics, "record_source_hint_event", counted.append)
    erasure = AsyncMock(side_effect=ErasureRunningError("an erasure will still run"))
    monkeypatch.setattr(app.sources, "_require_no_erasure", erasure)
    with caplog.at_level("INFO", logger=app.log.name), pytest.raises(ErasureRunningError):
        await _send(env, _hint(msg_id="msg_1"))
    monkeypatch.setattr(app.sources, "_require_no_erasure", AsyncMock())
    waits: list[float] = []

    @asynccontextmanager
    async def busy(org: str, namespace: str, *, wait_s: float = app.sources.SOURCES_LEASE_WAIT_S):
        # Busy past its whole wait, as the real lease refuses.
        waits.append(wait_s)
        raise OverloadedError("source writes are busy in this namespace; retry")
        yield

    monkeypatch.setattr(app.sources, "sources_lease", busy)
    with caplog.at_level("INFO", logger=app.log.name), pytest.raises(OverloadedError):
        await _send(env, _hint(msg_id="msg_2"))
    assert waits == [app.HINT_LEASE_WAIT_S] and 2 * waits[0] <= routes.CALLBACK_TIMEOUT_S
    assert counted == ["refused", "unavailable"]
    assert [r.getMessage() for r in caplog.records] == [
        "source push hint refused for org/docs/source-id: ERASURE_RUNNING",
        "source push hint unavailable for org/docs/source-id: OVERLOADED",
    ]
    assert len(claims.taken) == 1 and claims.released == claims.taken and env.requests == []


@pytest.mark.asyncio
async def test_a_hint_the_callback_deadline_cuts_short_is_logged_and_counted(
    env: SimpleNamespace,
    claims: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Fails when a delivery the route's deadline cancels, which the route answers 503 for
    the sender to retry, goes unlogged or uncounted, or keeps its claim."""
    await _hinted(env)
    counted: list[str] = []
    monkeypatch.setattr(app.metrics, "record_source_hint_event", counted.append)

    @asynccontextmanager
    async def held(*args: object, **kwargs: object):
        await asyncio.Event().wait()  # another writer holds it past the deadline
        yield

    monkeypatch.setattr(app.sources, "sources_lease", held)
    with caplog.at_level("INFO", logger=app.log.name), pytest.raises(TimeoutError):
        async with asyncio.timeout(0.05):  # the route's deadline, shortened
            await _send(env, _hint())
    assert counted == ["unavailable"]
    assert [r.getMessage() for r in caplog.records] == [
        "source push hint unavailable for org/docs/source-id: cancelled"
    ]
    assert len(claims.taken) == 1 and claims.released == claims.taken and env.requests == []


@pytest.mark.asyncio
async def test_a_hint_an_unnamed_error_cuts_short_is_logged_and_counted(
    env: SimpleNamespace,
    claims: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Fails when a delivery cut short by any other error, such as a read that fails for
    good, which the route answers 500 for the sender to retry, goes unlogged or uncounted,
    or keeps its claim."""
    await _hinted(env)
    counted: list[str] = []
    monkeypatch.setattr(app.metrics, "record_source_hint_event", counted.append)
    failed = AsyncMock(side_effect=RuntimeError("the marker read failed"))
    monkeypatch.setattr(app.request_markers, "read", failed)
    with caplog.at_level("INFO", logger=app.log.name), pytest.raises(RuntimeError):
        await _send(env, _hint())
    assert counted == ["unavailable"]
    assert [r.getMessage() for r in caplog.records] == [
        "source push hint unavailable for org/docs/source-id: RuntimeError"
    ]
    assert len(claims.taken) == 1 and claims.released == claims.taken and env.requests == []


@pytest.mark.asyncio
async def test_a_duplicate_check_that_cannot_run_requests_nothing(
    env: SimpleNamespace, claims: SimpleNamespace
) -> None:
    await _hinted(env)
    claims.down = True
    with pytest.raises(app.HintStoreUnavailable):
        await _send(env, _hint())
    assert env.requests == [] and env.reads == [] and env.markers.writes == []


@pytest.mark.asyncio
async def test_a_lifecycle_hint_records_a_full_request_over_a_waiting_one(
    env: SimpleNamespace, claims: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a lifecycle hint makes a waiting plain request full on its stamp: a turn
    that started with that request clears it, and the full turn never runs
    (`test_source_hint_counts.py` runs that turn). Fails too when a delivery is counted
    `verified` though it recorded no request."""
    await _hinted(env)
    counted: list[str] = []
    monkeypatch.setattr(app.metrics, "record_source_hint_event", counted.append)
    await _send(env, _hint(msg_id="msg_1"))
    # A plain hint joins the waiting request: no state is read for it.
    reads = len(env.reads)
    await _send(env, _hint(msg_id="msg_2"))
    assert len(env.requests) == 1 and len(env.reads) == reads
    stamp = json.loads(env.sync["detail"])["requested_at"]
    await _send(env, _hint("container.access_changed", msg_id="msg_3"))
    detail = json.loads(env.sync["detail"])
    assert detail["full"] is True and detail["requested_at"] > stamp
    assert detail["hint_requested_at"] == detail["requested_at"] and len(env.requests) == 2
    # The marker already waits: no second one is written.
    assert env.markers.writes == [(*MARKER, True)]
    # A full request that waits takes no other lifecycle hint's write: that hint joins it.
    await _send(env, _hint("container.deleted", msg_id="msg_4"))
    assert len(env.requests) == 2
    assert counted == ["verified", "joined", "verified", "joined"]


@pytest.mark.asyncio
async def test_a_lifecycle_hint_records_a_full_request_over_one_a_running_walk_took(
    env: SimpleNamespace, claims: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a lifecycle hint joins a full request that a recording walk by scope,
    which began after it, already took: the walk clears that request when it completes,
    and the full turn the event asked for never runs."""
    await _hinted(env, "recording")
    counted: list[str] = []
    monkeypatch.setattr(app.metrics, "record_source_hint_event", counted.append)
    asked = "2026-01-05T09:00:00.000000+00:00"
    walk = {
        "phase": "full",
        "started_at": "2026-01-05T10:00:00+00:00",
        "window": 2,
        "user_key": "",
        "listed_to": "",
    }
    env.sync = {"detail": json.dumps({"requested_at": asked, "full": True, "window_cursor": walk})}
    await _send(env, _hint("container.access_changed"))
    [(_, changes)] = env.requests
    assert changes["full"] is True and changes["requested_at"] > asked
    assert changes["hint_requested_at"] == changes["requested_at"]
    assert counted == ["verified"]


@pytest.mark.asyncio
async def test_a_hint_that_fails_under_its_claim_releases_it(
    env: SimpleNamespace, claims: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _hinted(env)
    update_state = app.sources._update_state
    monkeypatch.setattr(app.sources, "_update_state", AsyncMock(side_effect=ConnectionError))
    delivery = _hint()
    with pytest.raises(ConnectionError):
        await _send(env, delivery)
    assert claims.released == claims.taken and claims.held == {}
    # The sender's retry is a new delivery, not a replay.
    monkeypatch.setattr(app.sources, "_update_state", update_state)
    await _send(env, delivery)
    assert env.requests and len(claims.held) == 1


@pytest.mark.asyncio
async def test_an_obsolete_hint_setup_answers_its_scheme(env: SimpleNamespace) -> None:
    """Fails when the status of a setup whose source changed drops its scheme: the next
    step `push status` prints would start a setup of the provider's own scheme."""
    moved = [{"type": "channel", "id": "C0123ABCE"}]
    await _hinted(env)
    env.src = dataclasses.replace(env.src, items=moved)
    status = await app.handle_status(PushStatusInput(org="org", namespace="docs", name="source"))
    assert (status.status, status.provider, status.scheme) == (
        "obsolete",
        "slack",
        "standard_webhooks",
    )
    env.src = dataclasses.replace(env.src, kind="notion", items=[])
    await setup_notion(env)
    env.src = dataclasses.replace(env.src, items=moved)
    status = await app.handle_status(PushStatusInput(org="org", namespace="docs", name="source"))
    assert (status.status, status.provider, status.scheme) == ("obsolete", "notion", "provider")


@pytest.mark.asyncio
async def test_push_status_answers_the_scheme_and_the_hint_share(env: SimpleNamespace) -> None:
    await _hinted(env)
    status = await app.handle_status(PushStatusInput(org="org", namespace="docs", name="source"))
    assert (status.scheme, status.provider, status.hint_share) == (
        "standard_webhooks",
        "slack",
        None,
    )
    env.sync = {"detail": json.dumps({"hints": {"first_by_hint": 21, "first_by_poll": 29}})}
    status = await app.handle_status(PushStatusInput(org="org", namespace="docs", name="source"))
    assert status.hint_share == 0.42
    env.src = dataclasses.replace(env.src, kind="notion")
    await setup_notion(env)
    status = await app.handle_status(PushStatusInput(org="org", namespace="docs", name="source"))
    assert (status.scheme, status.provider) == ("provider", "notion")
    # No setup held: no scheme, which a slack source could not take as `provider` anyway.
    off = PushConfigureInput(org="org", namespace="docs", name="source", enabled=False)
    status = await app.handle_configure(off)
    assert (status.status, status.scheme) == ("disabled", "")
    status = await app.handle_status(PushStatusInput(org="org", namespace="docs", name="source"))
    assert (status.status, status.scheme) == ("disabled", "")
