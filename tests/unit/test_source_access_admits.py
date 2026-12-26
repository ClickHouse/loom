"""`ReadPlan.admits`: which access sets of a mirrored source's copies admit the plan's
reader now, judged as a copy is, as decision statements, failing closed."""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from server.auth.jwt import AuthInfo
from server.auth.reader_identity import ReaderIdentity
from server.core import ch, request_work
from server.core.diagnostics import public_diagnostics
from server.knowledge.app import connected_accounts, crawl_authority
from server.knowledge.app import source_access as app
from server.knowledge.domain.access_list import AccessList, to_json
from server.knowledge.domain.connected_accounts import ConnectedAccount
from server.knowledge.domain.sources import MIRRORED_ACCESS, KnowledgeSource
from server.knowledge.store import sources as source_store
from server.operations.base import Role
from tests.unit._group_read import answered

SID = "22222222-2222-4222-8222-222222222222"
MIRROR = "acl-" + "2" * 24
NOW = datetime(2026, 1, 1, tzinfo=UTC)
LEE = to_json(AccessList(emails=("lee@example.com",)))
SAM = to_json(AccessList(emails=("sam@example.com",)))
TEAM = to_json(AccessList(groups=("team@example.com",)))
OWNED = to_json(AccessList(owner="lee-subject"))


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> Any:
    token = request_work._current.set(None)
    request_work.begin()
    auth = AuthInfo(
        subject="lee",
        org="acme",
        namespaces=("docs",),
        roles=(Role.VIEWER,),
        session_id="sid",
        is_service_account=False,
    )
    seen: list[tuple[bool, bool, bool]] = []

    async def groups(_org: str, _asked: Any, emails: frozenset[str]) -> list[dict[str, Any]]:
        seen.append(
            (ch.decision_reads_var.get(), ch.sequential_reads_active(), public_diagnostics())
        )
        return answered(mocks["group_rows"], emails)

    mocks: dict[str, Any] = {
        "sources": AsyncMock(return_value=[{"namespace": "docs", "source_id": SID}]),
        "mirrors": AsyncMock(return_value={MIRROR: "docs"}),
        "listings": AsyncMock(
            return_value=[{"namespace": MIRROR, "source_id": SID, "started_at": NOW}]
        ),
        "group_rows": [],
        "seen": seen,
        "reader": AsyncMock(
            return_value=ReaderIdentity("lee", frozenset({"lee@example.com"}), frozenset())
        ),
        "owner": AsyncMock(return_value="lee"),
    }
    monkeypatch.setattr(app, "current_auth", lambda: auth)
    monkeypatch.setattr(app.settings, "auth_required", True)
    monkeypatch.setattr(app.settings, "knowledge_source_acl_stale_seconds", 3600)
    monkeypatch.setattr(app, "now", lambda: NOW)
    monkeypatch.setattr(app, "check_authorized", AsyncMock())
    monkeypatch.setattr(app, "resolve_reader", mocks["reader"])
    monkeypatch.setattr(app, "canonical_subject", mocks["owner"])
    monkeypatch.setattr(app.pg, "enabled", lambda: False)
    monkeypatch.setattr(app.store, "active_sources", mocks["sources"])
    monkeypatch.setattr(app.mirrors_repo, "mirrors_of", mocks["mirrors"])
    monkeypatch.setattr(app.store, "listings", mocks["listings"])
    monkeypatch.setattr(app.store, "group_members", groups)
    yield mocks
    request_work._current.reset(token)


async def test_a_list_naming_the_reader_admits_and_another_does_not(world: Any) -> None:
    plan = await app.prepare("acme", ["docs"])
    sets = [(MIRROR, SID, LEE), (MIRROR, SID, SAM), (MIRROR, "other-source", LEE)]
    assert await plan.admits(sets) == frozenset({(MIRROR, SID, LEE)})
    assert not plan.failed


@pytest.mark.parametrize("mirrors_on", [True, False])
async def test_mirrored_sources_off_leave_a_shared_mirror_read_through_its_lists(
    world: Any, monkeypatch: pytest.MonkeyPatch, mirrors_on: bool
) -> None:
    """A shared source's copies (a chat source's private channels, a tracker source's
    private teams, a recording source's meetings) are read through their lists whether
    the setting is on or off: the plan is the same."""
    monkeypatch.setattr(app.settings, "knowledge_mirrored_sources_enabled", mirrors_on)
    world["sources"].return_value = [
        {"namespace": "docs", "source_id": SID, "credential_mode": "shared"}
    ]
    plan = await app.prepare("acme", ["docs"])
    assert (plan.marked, plan.sources, plan.listing_starts) == (
        True,
        {(MIRROR, SID): "docs"},
        {(MIRROR, SID): NOW},
    )
    sets = [(MIRROR, SID, LEE), (MIRROR, SID, SAM)]
    assert await plan.admits(sets) == frozenset({(MIRROR, SID, LEE)})


CRAWL_SID = "33333333-3333-4333-8333-333333333333"
CONNECTED_SID = "44444444-4444-4444-8444-444444444444"
CRAWL_HASH = hashlib.sha256(b"crawl-key").hexdigest()


@pytest.fixture
def authorities(world: Any, monkeypatch: pytest.MonkeyPatch) -> dict[str, KnowledgeSource]:
    """A crawl and a connected source beside the shared one, each with its listing, whose
    authority checks (`crawl_authority.validate_indexed`, `connected_accounts
    .validate_indexed`) run as a read runs them, over stores that stand behind both."""
    crawl = KnowledgeSource(
        org="acme",
        namespace="docs",
        name="crawl",
        kind="gdrive",
        source_id=CRAWL_SID,
        access=MIRRORED_ACCESS,
        credential_mode="crawl",
        secret_enc="sealed-key",
        registrant_subject="registrant",
        approval_enc="sealed-approval",
        crawl_customer_id="workspace",
        crawl_generation="generation-1",
        crawl_credential_hash=CRAWL_HASH,
        crawl_options={
            "directory_subject": "directory@example.com",
            "subjects": [{"type": "person", "email": "lee@example.com"}],
        },
    )
    connected = KnowledgeSource(
        org="acme",
        namespace="docs",
        name="drive",
        kind="gdrive",
        source_id=CONNECTED_SID,
        access=MIRRORED_ACCESS,
        credential_mode="connected",
        owner_subject="owner",
        connection_id="connection-1",
    )
    registry = {s.name: s for s in (crawl, connected)}
    account = ConnectedAccount(
        org="acme",
        subject="owner",
        kind="gdrive",
        connection_id="connection-1",
        credential_enc="sealed-refresh",
        active=True,
    )
    world["sources"].return_value = [
        {"namespace": "docs", "source_id": SID, "credential_mode": "shared"},
        {"namespace": "docs", "source_id": CRAWL_SID, "credential_mode": "crawl", "name": "crawl"},
        {
            "namespace": "docs",
            "source_id": CONNECTED_SID,
            "credential_mode": "connected",
            "name": "drive",
        },
    ]
    world["listings"].return_value = [
        {"namespace": MIRROR, "source_id": SID, "started_at": NOW},
        {
            "namespace": MIRROR,
            "source_id": CRAWL_SID,
            "started_at": NOW,
            "crawl_generation": "generation-1",
        },
        {"namespace": MIRROR, "source_id": CONNECTED_SID, "started_at": NOW},
    ]

    async def latest(org: str, namespace: str, name: str) -> KnowledgeSource | None:
        return registry.get(name)

    monkeypatch.setattr(source_store, "latest_source", latest)
    monkeypatch.setattr(type(app.settings), "auth_actually_required", lambda self: True)
    # The crawl's approval and namespace stand.
    approval = SimpleNamespace(validate=AsyncMock())
    monkeypatch.setattr(crawl_authority.source_registration, "load", lambda *a, **k: approval)
    monkeypatch.setattr(crawl_authority.source_ops, "_require_source_namespace", AsyncMock())
    monkeypatch.setattr(crawl_authority.source_ops, "_require_no_erasure", AsyncMock())
    # The connected source's owner and connection stand.
    monkeypatch.setattr(connected_accounts, "current_auth", app.current_auth)
    monkeypatch.setattr(connected_accounts.authz, "row_in_scope", AsyncMock(return_value=True))
    monkeypatch.setattr(connected_accounts, "client", lambda kind: object())
    monkeypatch.setattr(connected_accounts.store, "get", AsyncMock(return_value=account))
    monkeypatch.setattr(connected_accounts, "_require_source_fence", AsyncMock())
    monkeypatch.setattr(connected_accounts, "_standing", AsyncMock())
    monkeypatch.setattr(connected_accounts, "owner_writes", AsyncMock(return_value=True))
    monkeypatch.setattr(connected_accounts, "unseal", lambda *a, **k: "refresh")
    return registry


async def test_mirrored_sources_off_drop_a_connected_and_a_crawl_source_and_keep_a_shared_one(
    world: Any, authorities: dict[str, KnowledgeSource], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when `_eligible_sources` stops asking a crawl's or a connection's authority,
    whose checks read the setting: it swallows their refusal, so only the plan shows it."""
    monkeypatch.setattr(app.settings, "knowledge_mirrored_sources_enabled", True)
    every = {(MIRROR, SID): "docs", (MIRROR, CRAWL_SID): "docs", (MIRROR, CONNECTED_SID): "docs"}
    assert (await app.prepare("acme", ["docs"])).sources == every
    monkeypatch.setattr(app.settings, "knowledge_mirrored_sources_enabled", False)
    plan = await app.prepare("acme", ["docs"])
    assert plan.sources == {(MIRROR, SID): "docs"}
    sets = [(MIRROR, SID, LEE), (MIRROR, CRAWL_SID, LEE), (MIRROR, CONNECTED_SID, LEE)]
    assert await plan.admits(sets) == frozenset({(MIRROR, SID, LEE)})


async def test_a_stale_listing_admits_nothing(world: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    plan = await app.prepare("acme", ["docs"])
    monkeypatch.setattr(app, "now", lambda: NOW + timedelta(seconds=3601))
    assert await plan.admits([(MIRROR, SID, LEE)]) == frozenset()


async def test_a_stale_group_read_does_not_admit_through_its_group(world: Any) -> None:
    row = {
        "namespace": MIRROR,
        "source_id": SID,
        "group": "team@example.com",
        "members": ["lee@example.com"],
        "read_at": NOW,
        "deleted": False,
    }
    world["group_rows"] = [row]
    plan = await app.prepare("acme", ["docs"])
    assert await plan.admits([(MIRROR, SID, TEAM)]) == frozenset({(MIRROR, SID, TEAM)})
    world["group_rows"] = [{**row, "read_at": NOW - timedelta(seconds=3601)}]
    assert await plan.admits([(MIRROR, SID, TEAM)]) == frozenset()


async def test_an_owner_list_admits_its_canonical_subject(world: Any) -> None:
    plan = await app.prepare("acme", ["docs"])
    assert await plan.admits([(MIRROR, SID, OWNED)]) == frozenset({(MIRROR, SID, OWNED)})
    world["owner"].assert_awaited_with("acme", "lee-subject")
    world["owner"].return_value = "someone-else"
    assert await plan.admits([(MIRROR, SID, OWNED)]) == frozenset()


async def test_a_failed_read_fails_the_plan_and_admits_nothing(
    world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plan = await app.prepare("acme", ["docs"])
    monkeypatch.setattr(app.store, "listings", AsyncMock(side_effect=RuntimeError("down")))
    assert await plan.admits([(MIRROR, SID, LEE)]) == frozenset()
    assert plan.failed
    monkeypatch.setattr(app.store, "listings", world["listings"])
    assert await plan.admits([(MIRROR, SID, LEE)]) == frozenset()  # failed stays failed


async def test_its_reads_are_private_decision_statements_and_later_ones_are_not(
    world: Any,
) -> None:
    plan = await app.prepare("acme", ["docs"])
    await plan.admits([(MIRROR, SID, TEAM)])
    assert world["seen"] == [(True, True, False)]
    assert ch.decision_reads_var.get() is False
    assert ch.decision_settings() == {"use_query_condition_cache": 0}
