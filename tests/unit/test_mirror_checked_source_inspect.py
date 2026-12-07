"""Source inspection reads only the requested source's checked title sample."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from server.auth.jwt import AuthInfo
from server.auth.reader_identity import ReaderIdentity
from server.core import request_work
from server.core.errors import AuthInsufficientError
from server.knowledge.api.models_sources import KnowledgeSourceInspectInput
from server.knowledge.app import connected_accounts, source_access, source_titles
from server.knowledge.app import sources as app
from server.knowledge.domain.sources import KnowledgeSource
from server.knowledge.store import connected_accounts as account_store
from server.operations.base import Role
from tests.unit.ch_fake import RecordingCH

SID = "11111111-1111-4111-8111-111111111111"
MIRROR = "acl-" + "1" * 24
NOW = datetime(2025, 1, 1, tzinfo=UTC)
# The plan as the handler prepares it; `world` puts a stand-in under the module's name.
_PREPARE = source_access.prepare


@pytest.fixture
def world(monkeypatch):
    events = []
    plan = SimpleNamespace(marked=True, failed=False, unread=False)
    src = KnowledgeSource(
        "acme",
        "team",
        "notes",
        "gdrive",
        SID,
        access="mirrored",
        created_by="owner",
        created_at=NOW,
    )

    async def prepare(org, namespaces):
        assert (org, namespaces) == ("acme", ["team"])
        events.append("prepare")
        return plan

    async def registry(*args):
        assert args == ("acme", "team", "notes")
        events.append("registry")
        return src

    async def states(*args):
        assert args == ("acme", "team", ["notes"])
        events.append("states")
        return {}

    async def titles(checked, namespace, *, limit, source_id):
        assert checked is plan and namespace == "team" and limit == 200 and source_id == SID
        events.append("titles")
        return [
            source_titles.Title(
                "gdrive:file#native",
                "Notes",
                "html",
                "gdrive",
                "r1",
                7,
                0,
                NOW,
                SimpleNamespace(mirrored=True, check=AsyncMock(), fresh=lambda: True),
            )
        ]

    monkeypatch.setattr(source_access, "prepare", AsyncMock(side_effect=prepare))
    monkeypatch.setattr(app, "_source_or_404", AsyncMock(side_effect=registry))
    monkeypatch.setattr(app.store, "read_states", AsyncMock(side_effect=states))
    monkeypatch.setattr(
        app.store,
        "source_documents",
        AsyncMock(
            return_value=[
                {
                    "source_uri": "https://example.com/ordinary",
                    "title": "Ordinary",
                    "ingested_at": NOW,
                },
            ]
        ),
    )
    monkeypatch.setattr(source_titles, "collect", AsyncMock(side_effect=titles))
    return plan, src, events


async def inspect():
    return await app.handle_knowledge_source_inspect(
        KnowledgeSourceInspectInput(org="acme", namespace="team", name="notes")
    )


async def test_mirror_source_inspection_checks_own_titles_after_public_registry_state(world):
    output = await inspect()
    assert world[2] == ["prepare", "registry", "states", "titles"]
    assert output.name == "notes" and output.created_by == "owner"
    assert output.config == {}
    assert [doc.model_dump() for doc in output.documents] == [
        {
            "source_uri": "gdrive:file#native",
            "title": "Notes",
            "source_revision": "r1",
            "ingested_at": NOW.isoformat(),
        }
    ]
    app.store.source_documents.assert_not_awaited()


async def test_ordinary_source_inspection_keeps_its_existing_document_lookup(world, monkeypatch):
    monkeypatch.setattr(
        app, "_source_or_404", AsyncMock(return_value=replace(world[1], access="namespace"))
    )
    output = await inspect()
    assert [doc.source_uri for doc in output.documents] == ["https://example.com/ordinary"]
    app.store.source_documents.assert_awaited_once_with("acme", "team", "source:notes")
    source_titles.collect.assert_not_awaited()
    assert world[2] == ["prepare", "states"]


async def test_denied_titles_do_not_expose_document_count_or_status(world):
    world[0].failed = True
    source_titles.collect.side_effect = None
    source_titles.collect.return_value = []
    output = await inspect()
    assert output.documents == []
    assert output.sync.status == ""
    app.store.source_documents.assert_not_awaited()


async def test_source_title_cancellation_propagates(world):
    source_titles.collect.side_effect = asyncio.CancelledError()
    with pytest.raises(asyncio.CancelledError):
        await inspect()


async def test_a_shared_mirrored_source_answers_no_evidence_state(world):
    # The world's source holds a shared credential: only a connected source has an owner
    # to answer the state to.
    assert (await inspect()).permission_evidence == ""


@pytest.fixture
def owned(world, monkeypatch):
    """The source as a connected one that its owner inspects with standing. The handler's
    own decisions and the plan are real; the mocks are the reads under them: the plan's
    (`sources`, `mirrors`, `listings`, `reader`, and `confirmed`, the owner's connection
    for this request), the caller's canonical subject (`caller`), the owner's account
    (`account`) and standing (`standing`), and the title read (`titles`)."""
    src = replace(world[1], credential_mode="connected", owner_subject="owner", connection_id="c-1")
    auth = AuthInfo(
        subject="owner",
        org="acme",
        namespaces=("team",),
        roles=(Role.WRITER,),
        session_id="sid",
        is_service_account=False,
    )
    reads = SimpleNamespace(
        sources=AsyncMock(
            return_value=[
                {
                    "namespace": "team",
                    "name": "notes",
                    "credential_mode": "connected",
                    "source_id": SID,
                    "owner_subject": "owner",
                }
            ]
        ),
        mirrors=AsyncMock(return_value={MIRROR: "team"}),
        listings=AsyncMock(
            return_value=[{"namespace": MIRROR, "source_id": SID, "started_at": NOW}]
        ),
        reader=AsyncMock(
            return_value=ReaderIdentity("owner", frozenset({"owner@example.com"}), frozenset())
        ),
        confirmed=AsyncMock(),
        caller=AsyncMock(return_value=("acme", "owner")),
        account=AsyncMock(return_value=SimpleNamespace()),
        standing=AsyncMock(),
        titles=AsyncMock(return_value=[]),
        at=NOW,
    )
    bound = request_work._current.set(None)
    request_work.begin()
    monkeypatch.setattr(source_access, "prepare", _PREPARE)
    monkeypatch.setattr(source_access, "current_auth", lambda: auth)
    monkeypatch.setattr(source_access.settings, "auth_required", True)
    monkeypatch.setattr(source_access.settings, "knowledge_source_acl_stale_seconds", 3600)
    monkeypatch.setattr(source_access, "now", lambda: reads.at)
    monkeypatch.setattr(source_access, "check_authorized", AsyncMock())
    monkeypatch.setattr(source_access, "resolve_reader", reads.reader)
    monkeypatch.setattr(source_access.store, "active_sources", reads.sources)
    monkeypatch.setattr(source_access.mirrors_repo, "mirrors_of", reads.mirrors)
    monkeypatch.setattr(source_access.store, "listings", reads.listings)
    monkeypatch.setattr(connected_accounts, "validate_indexed", reads.confirmed)
    monkeypatch.setattr(connected_accounts, "own_subject", reads.caller)
    monkeypatch.setattr(connected_accounts, "_source_standing", reads.standing)
    monkeypatch.setattr(account_store, "get", reads.account)
    monkeypatch.setattr(app, "_source_or_404", AsyncMock(return_value=src))
    monkeypatch.setattr(app.store, "latest_source", AsyncMock(return_value=src))
    monkeypatch.setattr(source_titles, "collect", reads.titles)
    yield reads
    request_work._current.reset(bound)


async def test_the_owner_reads_fresh_then_stale_as_the_listing_ages(owned):
    seen = await inspect()
    assert seen.owned_by_caller and seen.permission_evidence == "fresh"
    owned.at = NOW + timedelta(seconds=3600)
    assert (await inspect()).permission_evidence == "fresh"
    # One second past the bound the check holds no current listing and admits nobody.
    owned.at = NOW + timedelta(seconds=3601)
    assert (await inspect()).permission_evidence == "stale"


@pytest.mark.parametrize(
    "subject",
    ["admin", "writer", None],
    ids=["an-admin-of-the-collection", "another-writer", "a-token"],
)
async def test_a_reader_who_is_not_the_owner_gets_no_evidence_state(owned, subject, monkeypatch):
    if subject == "admin":
        # An administrator by the token's role and by the collection's grant.
        admin = replace(source_access.current_auth(), roles=(Role.ADMIN,))
        monkeypatch.setattr(source_access, "current_auth", lambda: admin)
        monkeypatch.setattr(app.authz, "row_in_scope", AsyncMock(return_value=True))
    if subject:
        owned.caller.return_value = ("acme", subject)
    else:
        # A token reads as no person, so it has no canonical subject to own a source by.
        owned.caller.side_effect = AuthInsufficientError("a personal identity is required")
    seen = await inspect()
    owned.caller.assert_awaited_once()
    assert not seen.owned_by_caller and seen.permission_evidence == ""
    # The plan served the source all the while: its owner would have read `fresh`.
    owned.listings.assert_awaited_once()


@pytest.mark.parametrize("lapse", ["grant-lowered", "account-gone"])
async def test_an_owner_without_standing_gets_no_evidence_state(owned, lapse):
    if lapse == "grant-lowered":
        owned.standing.side_effect = connected_accounts.OwnerUnavailable()
    else:
        owned.account.return_value = None
    seen = await inspect()
    assert seen.owned_by_caller and seen.permission_evidence == ""
    owned.titles.assert_not_awaited()


@pytest.mark.parametrize("stage", ["sources", "mirrors", "listings", "reader"])
async def test_an_unreadable_plan_reads_unknown(owned, stage):
    getattr(owned, stage).side_effect = RuntimeError("private row or backend cause")
    seen = await inspect()
    assert seen.owned_by_caller and seen.permission_evidence == "unknown"


async def test_a_plan_that_fails_while_titles_are_read_answers_unknown(owned):
    async def failing(plan, namespace, *, limit, source_id):
        # Up to the title read the plan served the source, which reads as `fresh`.
        assert plan.serves("team", SID) and not plan.failed
        plan.failed = True
        return []

    owned.titles.side_effect = failing
    assert (await inspect()).permission_evidence == "unknown"
    owned.titles.assert_awaited_once()


async def test_an_unmarked_plan_answers_unknown(owned):
    # The plan found no mirrored registration to bind, so it read no listing at all:
    # `stale` would say a sync brings the listing back.
    owned.sources.return_value = []
    seen = await inspect()
    assert seen.owned_by_caller and seen.permission_evidence == "unknown"
    owned.listings.assert_not_awaited()
    plan = owned.titles.await_args.args[0]
    assert not plan.marked and not plan.unread and not plan.failed


@pytest.mark.parametrize(
    "cause", ["no-live-mirror", "two-live-mirrors", "a-connection-not-confirmed"]
)
async def test_a_source_the_check_dropped_reads_stale_never_fresh(owned, cause):
    if cause == "no-live-mirror":
        owned.mirrors.return_value = {}
    elif cause == "two-live-mirrors":
        owned.mirrors.return_value = {MIRROR: "team", "acl-" + "2" * 24: "team"}
    else:
        owned.confirmed.side_effect = connected_accounts.unavailable()
    assert (await inspect()).permission_evidence == "stale"
    plan = owned.titles.await_args.args[0]
    assert plan.marked and not plan.unread and not plan.failed


async def test_the_evidence_state_adds_no_statement(owned, monkeypatch):
    # Every read the handler makes is one of the fixture's; a statement beyond them
    # reaches this client, which records it.
    ch = RecordingCH().install(monkeypatch)
    assert (await inspect()).permission_evidence == "fresh"
    assert len(ch.calls) == 0
    # The plan's reads and the title read, once each: the state is read from that plan.
    for read in (owned.sources, owned.mirrors, owned.listings, owned.reader, owned.titles):
        read.assert_awaited_once()
