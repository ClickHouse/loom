"""Observed sources through the real routes in this process, against the ClickHouse at
LOOM_CH_HOST: `knowledge.source.add` with `access: observed` refuses a kind whose release
did not prove `person_listing`, waits for every process to run the presenter migration,
and needs mirrored sources on and mirror readiness green, storing nothing on any refusal;
`knowledge.source.presenter_set` takes a present only from a person's own sign-in session
over HTTP, under the current notice, from a reader of the source's collection, and
records it and its audit row; a stop needs neither notice nor grant; and a person who does
not read the collection is answered as for a source that does not exist, in
`knowledge.source.list` with `presentable` and in a present.

The servers here run in this process, which turns mirrored sources on and stands in for a
kind's live verdict, the fleet, mirror readiness and a delegation's consent checks, as
each case says. The connected account's provider client is not configured here: an
active account row of the kind stands in for a usable one. Skips without LOOM_CH_HOST.
"""

from __future__ import annotations

import json
import math
import time
import uuid
from collections.abc import AsyncIterator, Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from types import MappingProxyType
from typing import Any

import httpx
import pytest
import pytest_asyncio

from server.auth import consent
from server.auth.jwt import mint_token
from server.core import instances
from server.core.ch import get_client, sequential_reads, set_query_tag
from server.knowledge.app import conformance, connected_accounts, mirror_readiness
from server.knowledge.domain import observed
from server.knowledge.domain import sources as domain
from server.knowledge.domain.connected_accounts import ConnectedAccount
from server.knowledge.domain.native_proof import NativePersonListing
from server.knowledge.domain.source_contract import PERSON_LISTING
from server.knowledge.store import connected_accounts as connection_store
from server.knowledge.store import sources as source_store
from server.settings import settings
from tests.integration import _in_process
from tests.integration._delegation import add_grant, add_namespace
from tests.integration._eventually import eventually
from tests.integration._resources import mirrored_sources_on, unique_org

pytestmark = pytest.mark.asyncio

OP = "knowledge.source.presenter_set"
NO_HEADERS: Mapping[str, str] = MappingProxyType({})
KIND = "notion"
# A Drive add's config and credential, refused before the credential is read.
DRIVE = {
    "kind": "gdrive",
    "config": {"folder_ids": ["1AbCdEfGhIjKlMnOp"]},
    "credential": '{"type": "service_account", "client_email": "a@b", "private_key": "k"}',
}


@dataclass
class World:
    """An org with an observed source of `KIND` on `ns`, which ada reads and has an active
    account of the kind for, and another collection `other` only bob reads."""

    client: httpx.AsyncClient
    mint: Callable[..., str]
    org: str
    ns: str
    other: str
    ada: str
    bob: str
    source_id: str
    grants: dict[str, str] = field(default_factory=dict)

    def session(self, person: str, **claims: Any) -> str:
        """A person's own primary sign-in session, naming the collection their grant is
        on: what they read, their grants decide."""
        claims = {"session_id": f"s-{uuid.uuid4().hex[:8]}", "first_party": True, **claims}
        return str(
            self.mint(
                org=self.org,
                namespaces=[self.grants[person]],
                roles=["viewer"],
                subject=person,
                is_service_account=False,
                **claims,
            )
        )

    def admin(self) -> str:
        """A service token that administers the source's collection."""
        return str(self.mint(org=self.org, namespaces=[self.ns], roles=["admin"]))

    async def call(
        self, token: str, op: str, body: dict[str, Any], headers: Mapping[str, str] = NO_HEADERS
    ) -> httpx.Response:
        return await self.client.post(
            f"/v1/{op}",
            json={"org": self.org, **body},
            headers={"Authorization": f"Bearer {token}", **headers},
        )

    async def present(
        self, token: str, headers: Mapping[str, str] = NO_HEADERS, **body: Any
    ) -> httpx.Response:
        sent = {"source_id": self.source_id, "present": True}
        if body.get("present", True):
            sent["notice_version"] = observed.NOTICE_VERSION
        return await self.call(token, OP, {**sent, **body}, headers)


async def _usable(account: ConnectedAccount) -> bool:
    return account.active


@pytest_asyncio.fixture
async def world(
    monkeypatch: pytest.MonkeyPatch, mint_test_token: Callable[..., str]
) -> AsyncIterator[World]:
    set_query_tag("test.observed_presenting")
    mirrored_sources_on(monkeypatch)
    monkeypatch.setattr(connected_accounts, "available", _usable)
    tag = uuid.uuid4().hex[:6]
    org, domain_name = unique_org("observed"), f"{tag}.example.com"
    async with _in_process.served(monkeypatch) as client:
        w = World(
            client=client,
            mint=mint_test_token,
            org=org,
            ns=f"support-{tag}",
            other=f"sales-{tag}",
            ada=f"ada@{domain_name}",
            bob=f"bob@{domain_name}",
            source_id=str(uuid.uuid4()),
        )
        ch = get_client()
        for ns in (w.ns, w.other):
            await add_namespace(ch, org, ns, classification="standard")
        for person, ns in ((w.ada, w.ns), (w.bob, w.other)):
            await add_grant(ch, org, ns, person, "viewer")
            w.grants[person] = ns
        await source_store.insert_source(
            domain.KnowledgeSource(
                org=org,
                namespace=w.ns,
                name="team-wiki",
                kind=KIND,
                source_id=w.source_id,
                access=domain.OBSERVED_ACCESS,
            )
        )
        account = ConnectedAccount(
            org,
            w.ada,
            KIND,
            connected_accounts._next_connection(),
            credential_enc="sealed",
            active=True,
            connected_at=datetime.now(UTC),
        )
        await connection_store.put(account)
        yield w


async def _presenter_rows(w: World) -> list[dict[str, Any]]:
    """The org's presenter rows, newest version of each."""
    with sequential_reads():
        return await get_client().query_all(
            "SELECT person, connection_id, notice_version, state FROM "
            "loom.knowledge_source_presenters FINAL WHERE org = {org:String} ORDER BY person",
            params={"org": w.org},
        )


async def _audit_subjects(w: World) -> list[dict[str, Any]]:
    """The subjects of the org's presenter_set audit rows, once the queue is flushed."""
    await get_client().execute("SYSTEM FLUSH ASYNC INSERT QUEUE loom.audit_log")
    rows = await get_client().query_all(
        "SELECT subject FROM loom.audit_log WHERE org = {org:String} AND event_type = {op:String}",
        params={"org": w.org, "op": OP},
    )
    return [json.loads(r["subject"]) for r in rows]


def _detail(r: httpx.Response) -> dict[str, Any]:
    return dict(r.json()["detail"])


# -- registration -------------------------------------------------------------------------


def _verdict(monkeypatch: pytest.MonkeyPatch, kind: str, listing: NativePersonListing) -> None:
    """`kind`'s committed live verdict on `person_listing`, as a release that ships one."""
    monkeypatch.setattr(conformance, "NATIVE_PERSON_LISTING", MappingProxyType({kind: listing}))


async def _added(w: World, **body: Any) -> httpx.Response:
    sent = {"namespace": w.ns, "name": "team-decks", "access": "observed", **DRIVE, **body}
    return await w.call(w.admin(), "knowledge.source.add", sent)


async def _stored_names(w: World) -> list[str]:
    listed = await w.call(w.admin(), "knowledge.source.list", {"namespace": w.ns})
    assert listed.status_code == 200, listed.text[:300]
    return sorted(s["name"] for s in listed.json()["sources"])


async def test_an_add_on_a_kind_whose_listing_is_not_proven_is_refused_and_stores_nothing(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A kind with no verdict, and one whose verdict failed a probe, is refused."""
    w = world
    refused = await _added(w)
    assert refused.status_code == 422, refused.text[:300]
    detail = _detail(refused)
    assert (detail["code"], detail["reason"]) == ("BAD_CONFIG", "capability_missing")
    assert (detail["word"], detail["probe"]) == (PERSON_LISTING, "no_release_proof")
    failed = NativePersonListing(False, "failed:revocation:still_listed", None)
    _verdict(monkeypatch, "gdrive", failed)
    refused = await _added(w)
    assert refused.status_code == 422, refused.text[:300]
    assert (_detail(refused)["word"], _detail(refused)["probe"]) == (PERSON_LISTING, "revocation")
    assert await _stored_names(w) == ["team-wiki"]


async def test_an_add_before_the_fleet_mark_answers_rollout_incomplete(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One live process below the presenter migration holds every observed add back."""
    w = world
    _verdict(monkeypatch, "gdrive", NativePersonListing(True, "", True))

    async def below_the_mark(ch: Any, migration: int) -> bool | None:
        return migration < observed.OBSERVED_MIGRATION

    monkeypatch.setattr(instances, "fleet_state", below_the_mark)
    refused = await _added(w)
    assert refused.status_code == 503, refused.text[:300]
    detail = _detail(refused)
    assert (detail["code"], detail["reason"]) == ("OVERLOADED", "rollout_incomplete")
    assert detail["retry_after_s"] == 30
    assert await _stored_names(w) == ["team-wiki"]


async def test_an_add_needs_mirrored_sources_on_and_readiness_green(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    w = world
    _verdict(monkeypatch, "gdrive", NativePersonListing(True, "", True))
    monkeypatch.setattr(settings, "knowledge_mirrored_sources_enabled", False)
    off = await _added(w)
    assert off.status_code == 409, off.text[:300]
    assert (_detail(off)["code"], _detail(off)["reason"]) == (
        "PRECONDITION_FAILED",
        "mirrored_sources_off",
    )

    async def red() -> mirror_readiness.Readiness:
        sinks = mirror_readiness.Result(
            "sinks_checked", mirror_readiness.State.RED, "every sink is checked"
        )
        return mirror_readiness.Readiness(mirror_readiness.State.RED, (sinks,))

    monkeypatch.setattr(settings, "knowledge_mirrored_sources_enabled", True)
    monkeypatch.setattr(mirror_readiness, "_kept", (math.inf, False))
    monkeypatch.setattr(mirror_readiness, "state", red)
    waits = await _added(w)
    assert waits.status_code == 409, waits.text[:300]
    detail = _detail(waits)
    assert (detail["reason"], detail["red"]) == ("mirror_readiness_red", ["sinks_checked"])
    assert await _stored_names(w) == ["team-wiki"]


# -- presenting ---------------------------------------------------------------------------


async def test_a_person_s_own_session_presents_and_the_act_is_audited(world: World) -> None:
    """Over HTTP the row records the notice version and the connection, and the audit row
    the act."""
    w = world
    out = await w.present(w.session(w.ada), opt_in_spaces=["space-b", "space-a"])
    assert out.status_code == 200, out.text[:300]
    answer = out.json()
    assert (answer["presenter_state"], answer["notice_version"], answer["changed"]) == (
        "presenting",
        observed.NOTICE_VERSION,
        True,
    )
    [row] = await _presenter_rows(w)
    assert (row["person"], row["state"], row["notice_version"]) == (
        w.ada,
        "presenting",
        observed.NOTICE_VERSION,
    )
    assert row["connection_id"]

    async def audited() -> list[dict[str, Any]]:
        return await _audit_subjects(w)

    [subject] = await eventually(audited, max_wait=30, description="the present's audit row")
    assert subject == {
        "source_id": w.source_id,
        "present": True,
        "notice_version": observed.NOTICE_VERSION,
        "single_presenter_opt_in": False,
        "opt_in_spaces": 2,
    }


async def _consent_stands(_auth: Any) -> None:
    """The consent behind a delegation token is live, its bot and its person active."""


async def test_no_bot_service_minted_delegated_or_acting_call_presents(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each answers 403 and nothing is recorded, though ada reads the collection and holds
    an account of its kind: only her own sign-in session presents. A bot trusted to act
    for people stands in for the gateway, and the delegation token's consent checks, which
    are tested apart, pass."""
    w = world
    bot = f"sa:desk-{uuid.uuid4().hex[:6]}"
    monkeypatch.setattr(settings, "trusted_callers", bot)
    monkeypatch.setattr(consent, "verify", _consent_stands)
    delegated = consent.token_claims(
        w.ada, bot, uuid.uuid4().hex, {w.ns: "viewer"}, since=int(time.time()), ttl=300
    )
    acting_for_ada = {"X-Loom-On-Behalf-Of": w.ada}
    calls: dict[str, tuple[str, dict[str, str]]] = {
        "service": (w.mint(org=w.org, namespaces=[w.ns], roles=["viewer"], subject=w.ada), {}),
        "a bot's own": (
            mint_token(
                bot, w.org, [w.ns], ["viewer"], ttl_seconds=300, bot_flags={"read_only": True}
            ),
            {},
        ),
        "a bot acting for the person": (
            mint_token(bot, w.org, [w.ns], ["viewer"], ttl_seconds=300),
            acting_for_ada,
        ),
        "a bot reading as the person under their consent": (
            mint_token(w.ada, w.org, [w.ns], [], **delegated),
            {},
        ),
        "minted by the person": (
            mint_token(w.ada, w.org, [w.ns], ["viewer"], is_service_account=False, creator=w.ada),
            {},
        ),
        "a client's sign-in that is not first-party": (w.session(w.ada, first_party=False), {}),
    }
    for who, (token, headers) in calls.items():
        refused = await w.present(token, headers=headers)
        assert refused.status_code == 403, (who, refused.text[:300])
        assert _detail(refused)["reason"] == "sign_in_session_required", who
    assert await _presenter_rows(w) == []


async def test_mcp_never_offers_the_present(world: World) -> None:
    """Neither under a listed tool's name nor through loom_op."""
    w = world
    arguments = {"org": w.org, "source_id": w.source_id, "present": True, "notice_version": 1}
    calls = [
        {"name": "loom_knowledge_source_presenter_set", "arguments": arguments},
        {"name": "loom_op", "arguments": {"op": OP, "arguments": arguments}},
    ]
    for call in calls:
        r = await w.client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": call},
            headers={"Authorization": f"Bearer {w.session(w.ada)}"},
        )
        assert r.status_code == 200, r.text[:300]
        result = r.json()["result"]
        assert result["isError"] is True, result
        assert result["structuredContent"]["code"] == "OP_NOT_ON_MCP", result
    assert await _presenter_rows(w) == []


async def test_a_present_under_an_old_notice_records_nothing(world: World) -> None:
    """A stale notice leaves no presenter row and no audit row."""
    w = world
    stale = await w.present(w.session(w.ada), notice_version=observed.NOTICE_VERSION + 1)
    assert stale.status_code == 409, stale.text[:300]
    detail = _detail(stale)
    assert (detail["code"], detail["reason"]) == ("PRECONDITION_FAILED", "preview_changed")
    assert detail["notice_version"] == observed.NOTICE_VERSION
    assert await _presenter_rows(w) == []
    assert await _audit_subjects(w) == []


async def test_a_stop_needs_no_notice_and_without_a_row_is_missing(world: World) -> None:
    """A stop with a stale notice, or none, stops; one from a person who never presented
    gets the missing-row answer."""
    w = world
    never = await w.present(w.session(w.bob), present=False)
    assert (never.status_code, _detail(never)["code"]) == (404, "SOURCE_NOT_FOUND")
    assert (await w.present(w.session(w.ada))).status_code == 200
    stopped = await w.present(w.session(w.ada), present=False, notice_version=0)
    assert stopped.status_code == 200, stopped.text[:300]
    assert (stopped.json()["presenter_state"], stopped.json()["changed"]) == ("stopped", True)
    again = await w.present(w.session(w.ada), present=False)
    assert (again.json()["presenter_state"], again.json()["changed"]) == ("stopped", False)
    assert [r["state"] for r in await _presenter_rows(w)] == ["stopped"]


async def test_a_person_who_does_not_read_the_collection_is_shown_none_of_it(
    world: World,
) -> None:
    """The presentable list omits the source, and a present answers as for a source that
    does not exist and records nothing."""
    w = world
    listed = await w.call(
        w.session(w.bob), "knowledge.source.list", {"namespace": w.other, "presentable": True}
    )
    assert listed.status_code == 200, listed.text[:300]
    assert listed.json()["presentable"] == []
    shown = await w.call(
        w.session(w.ada), "knowledge.source.list", {"namespace": w.ns, "presentable": True}
    )
    assert [(p["id"], p["presenter_state"]) for p in shown.json()["presentable"]] == [
        (w.source_id, "")
    ]
    refused = await w.present(w.session(w.bob))
    assert (refused.status_code, _detail(refused)["code"]) == (404, "SOURCE_NOT_FOUND")
    assert await _presenter_rows(w) == []


async def test_knowledge_source_presenter_set_out_of_reach_answers_as_missing(
    world: World,
) -> None:
    """A present to a real observed source on a collection the caller does not read is
    answered as one to an id no source holds, naming neither; the collection's reader is
    answered for the same source, so it is there to be hidden."""
    w = world
    bob = w.session(w.bob)
    real = await w.present(bob)
    unknown = await w.present(bob, source_id=str(uuid.uuid4()))
    assert real.status_code == unknown.status_code == 404, real.text[:300]
    assert _detail(real) == _detail(unknown)
    assert w.source_id not in real.text and w.ns not in real.text
    held = await w.present(w.session(w.ada))
    assert held.status_code == 200, held.text[:300]
    assert held.json()["source_id"] == w.source_id
    assert [r["person"] for r in await _presenter_rows(w)] == [w.ada]
