"""`knowledge.access.explain` over fake stores: which copies a caller may explain is decided
before any document row is read, each code comes from evidence that was read, and a read
that fails refuses 503 rather than answer a code it did not establish."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from server.auth import authz, fail_closed, sharing
from server.auth.jwt import AuthInfo
from server.auth.reader_identity import ReaderIdentity
from server.core import grant_cache
from server.core.errors import BackendUnavailableError
from server.core.principals import personal_name
from server.knowledge.api.models_access_explain import (
    KnowledgeAccessExplainInput,
    KnowledgeAccessExplainOutput,
)
from server.knowledge.api.ops_access_explain import knowledge_access_explain
from server.knowledge.app import access_explain as ae
from server.knowledge.domain.access_list import AccessList, to_json
from server.knowledge.domain.serving import Serving
from server.knowledge.domain.sources import mirror_uri
from server.operations.base import Role

ORG, NS, ITEM = "acme", "docs", "runbooks/restart.md"
MIRROR = "acl-" + "1" * 24
SHARED = "11111111-1111-4111-8111-111111111111"
PERSONAL = "22222222-2222-4222-8222-222222222222"
NOW = datetime(2026, 1, 1, tzinfo=UTC)
ANA = ReaderIdentity("ana", frozenset({"ana@example.com"}), frozenset({"example.com"}))
BOB = ReaderIdentity("bob", frozenset({"bob@example.com"}), frozenset())
ENG = "eng@example.com"
# The grant read the fixture replaces, for the case that reads a collection's grants.
SUBJECT_GRANT_ROLE = authz.subject_grant_role


def _auth(roles: tuple[Role, ...], *, org: str = ORG, namespaces=(NS,), session="sid") -> AuthInfo:
    return AuthInfo(
        subject="admin",
        org=org,
        namespaces=namespaces,
        roles=roles,
        session_id=session,
        is_service_account=False,
    )


NAMESPACE_ADMIN = _auth((Role.ADMIN,))
# Wielded only on a token its principal uses outside a third-party sign-in session.
PLATFORM_ADMIN = _auth((Role.PLATFORM_ADMIN,), org="*", namespaces=("*",), session="")


def _source(source_id: str, *, owner: str = "", mode: str = "shared", **extra) -> dict:
    return {
        "namespace": NS,
        "name": "src-" + source_id[:4],
        "credential_mode": mode,
        "source_id": source_id,
        "owner_subject": owner,
        "worker_subject": "",
        **extra,
    }


def _doc(namespace: str, uri: str, access: AccessList | None = None) -> dict:
    return {
        "org": ORG,
        "namespace": namespace,
        "source_uri": uri,
        "title": "secret title",
        "revision": 0,
        "superseded_at": None,
        "access_json": to_json(access) if access is not None else "",
    }


class World(SimpleNamespace):
    """The registry, documents, listings, memberships, identities and grants one test
    sets, and the mocks that serve them."""

    def doc(self, namespace: str, uri: str, access: AccessList | None = None) -> None:
        self.docs[(namespace, uri)] = _doc(namespace, uri, access)

    def copy(self, source_id: str, access: AccessList) -> str:
        uri = mirror_uri(ITEM, source_id)
        self.doc(MIRROR, uri, access)
        return uri


@pytest.fixture
def world(monkeypatch):
    w = World(
        auth=NAMESPACE_ADMIN,
        sources=[_source(SHARED), _source(PERSONAL, owner="lee", mode="connected")],
        docs={},
        listings={
            (MIRROR, SHARED): NOW - timedelta(minutes=5),
            (MIRROR, PERSONAL): NOW - timedelta(minutes=5),
        },
        members=[],
        readers={"ana@example.com": ANA, "bob@example.com": BOB},
        grants={"ana": Role.VIEWER},
        org_admins=set(),
        restricted=set(),
        repositories=set(),
    )

    async def metadata(org, pairs):
        assert org == ORG
        return [dict(w.docs[p]) for p in pairs if p in w.docs]

    async def listings(org, pairs):
        return [
            {"namespace": ns, "source_id": sid, "started_at": w.listings[ns, sid]}
            for ns, sid in pairs
            if (ns, sid) in w.listings
        ]

    async def group_members(org, groups):
        return [
            dict(m) for m in w.members if (m["namespace"], m["source_id"], m["group"]) in groups
        ]

    async def resolve_reader(org, principal):
        return w.readers.get(principal)

    async def grant_role(org, namespace, subject):
        assert namespace == NS
        return w.grants.get(subject)

    w.metadata = AsyncMock(side_effect=metadata)
    w.listings_read = AsyncMock(side_effect=listings)
    w.group_members = AsyncMock(side_effect=group_members)
    w.grant_role = AsyncMock(side_effect=grant_role)
    w.resolve_reader = AsyncMock(side_effect=resolve_reader)
    w.is_admin = AsyncMock(side_effect=lambda org, subject: subject in w.org_admins)
    directory = SimpleNamespace(
        is_restricted=AsyncMock(side_effect=lambda org, ns: ns in w.restricted),
        is_repository=AsyncMock(side_effect=lambda org, ns, **_: ns in w.repositories),
    )
    monkeypatch.setattr(ae, "current_auth", lambda: w.auth)
    monkeypatch.setattr(ae.settings, "knowledge_source_acl_stale_seconds", 3600)
    monkeypatch.setattr(ae.settings, "knowledge_source_worker_copies_enabled", False)
    monkeypatch.setattr(ae.settings, "platform_admins", "")
    monkeypatch.setattr(ae.org_admins, "is_admin", w.is_admin)
    monkeypatch.setattr(ae, "directory", lambda: directory)
    monkeypatch.setattr(ae.source_access, "now", lambda: NOW)
    monkeypatch.setattr(ae.pg, "enabled", lambda: False)
    monkeypatch.setattr(
        ae.store, "active_sources", AsyncMock(side_effect=lambda *a, **k: w.sources)
    )
    monkeypatch.setattr(
        ae.mirrors_repo, "mirrors_of", AsyncMock(return_value={MIRROR: NS, "acl-other": "ops"})
    )
    monkeypatch.setattr(ae.store, "metadata", w.metadata)
    monkeypatch.setattr(ae.store, "listings", w.listings_read)
    monkeypatch.setattr(ae.store, "group_members", w.group_members)
    monkeypatch.setattr(ae, "resolve_reader", w.resolve_reader)
    monkeypatch.setattr(ae, "canonical_subject", AsyncMock(side_effect=lambda org, s: s.lower()))
    monkeypatch.setattr(authz, "subject_grant_role", w.grant_role)
    fail_closed.reset()
    return w


async def explain(
    principal: str, item: str = ITEM, namespace: str = NS
) -> KnowledgeAccessExplainOutput:
    return await ae.handle_knowledge_access_explain(
        KnowledgeAccessExplainInput(org=ORG, namespace=namespace, item=item, principal=principal)
    )


def test_the_op_is_a_namespace_admins_and_keeps_no_payload():
    op = knowledge_access_explain
    assert op.required_role is Role.ADMIN
    assert not op.read_only
    assert op.idempotent
    assert op.retains_no_payload
    assert not op.replays
    assert set(KnowledgeAccessExplainOutput.model_fields) == {"reads", "codes"}


async def test_a_personal_copy_answers_a_namespace_admin_as_a_missing_item(world):
    world.copy(PERSONAL, AccessList(owner="lee", emails=("ana@example.com",)))

    personal = await explain("ana@example.com")
    personal_reads = world.metadata.await_args_list
    world.metadata.reset_mock()
    missing = await explain("ana@example.com", item="runbooks/absent.md")

    assert personal.model_dump_json() == missing.model_dump_json()
    assert personal == KnowledgeAccessExplainOutput(reads=False, codes=["item_not_found"])
    # The personal copy's address is never read, so the two cost the same reads.
    assert [c.args[1] for c in personal_reads] == [[(NS, ITEM), (MIRROR, mirror_uri(ITEM, SHARED))]]
    absent = "runbooks/absent.md"
    assert [c.args[1] for c in world.metadata.await_args_list] == [
        [(NS, absent), (MIRROR, mirror_uri(absent, SHARED))]
    ]
    world.resolve_reader.assert_not_awaited()
    world.grant_role.assert_not_awaited()


async def test_a_platform_admin_explains_a_personal_copy(world):
    world.auth = PLATFORM_ADMIN
    world.copy(PERSONAL, AccessList(owner="Lee", emails=("ana@example.com",)))
    world.readers["lee@example.com"] = ReaderIdentity(
        "lee", frozenset({"lee@example.com"}), frozenset()
    )
    world.grants["lee"] = Role.WRITER

    assert await explain("lee@example.com") == KnowledgeAccessExplainOutput(
        reads=True, codes=["namespace_grant", "listed_owner"]
    )
    assert await explain("ana@example.com") == KnowledgeAccessExplainOutput(
        reads=True, codes=["namespace_grant", "listed_email"]
    )

    # A platform_admin in a third-party client's session is wielded as no more than writer.
    world.auth = _auth((Role.PLATFORM_ADMIN,), org="*", namespaces=("*",))
    assert await explain("lee@example.com") == KnowledgeAccessExplainOutput(
        reads=False, codes=["item_not_found"]
    )


async def test_a_shared_copy_is_explained_by_grant_and_list(world):
    world.copy(SHARED, AccessList(emails=("ana@example.com",)))

    ana = await explain("ana@example.com")
    bob = await explain("bob@example.com")

    assert ana == KnowledgeAccessExplainOutput(
        reads=True, codes=["namespace_grant", "listed_email"]
    )
    assert bob == KnowledgeAccessExplainOutput(
        reads=False, codes=["no_namespace_grant", "not_listed"]
    )
    assert "secret" not in ana.model_dump_json() + bob.model_dump_json()


async def test_the_namespaces_own_document_needs_only_the_grant(world):
    world.doc(NS, ITEM)

    assert await explain("ana@example.com") == KnowledgeAccessExplainOutput(
        reads=True, codes=["namespace_grant"]
    )
    assert await explain("bob@example.com") == KnowledgeAccessExplainOutput(
        reads=False, codes=["no_namespace_grant"]
    )


async def test_a_listed_but_ungranted_person_does_not_read(world):
    world.copy(SHARED, AccessList(domains=("example.com",)))

    assert await explain("ana@example.com") == KnowledgeAccessExplainOutput(
        reads=True, codes=["namespace_grant", "listed_domain"]
    )
    world.grants.clear()
    assert await explain("ana@example.com") == KnowledgeAccessExplainOutput(
        reads=False, codes=["no_namespace_grant", "listed_domain"]
    )


async def test_a_namespace_is_its_owners_own_without_a_grant(world):
    home = personal_name(ORG, "user:ana")
    world.readers["user:ana"] = ReaderIdentity("user:ana", frozenset(), frozenset())
    world.sources = []
    world.docs[(home, ITEM)] = _doc(home, ITEM)

    answer = await ae.handle_knowledge_access_explain(
        KnowledgeAccessExplainInput(org=ORG, namespace=home, item=ITEM, principal="user:ana")
    )

    assert answer == KnowledgeAccessExplainOutput(reads=True, codes=["namespace_grant"])
    world.grant_role.assert_not_awaited()


async def test_group_evidence_is_judged_by_its_read_time(world):
    world.copy(SHARED, AccessList(groups=(ENG,)))
    member = {
        "namespace": MIRROR,
        "source_id": SHARED,
        "group": ENG,
        "members": ["Ana@Example.com"],
        "read_at": NOW - timedelta(minutes=1),
        "deleted": False,
    }
    world.members = [member]
    assert await explain("ana@example.com") == KnowledgeAccessExplainOutput(
        reads=True, codes=["namespace_grant", "listed_group"]
    )

    world.members = [{**member, "read_at": NOW - timedelta(hours=2)}]
    assert await explain("ana@example.com") == KnowledgeAccessExplainOutput(
        reads=False, codes=["namespace_grant", "membership_stale", "not_listed"]
    )

    world.members = [{**member, "deleted": True}]
    assert await explain("ana@example.com") == KnowledgeAccessExplainOutput(
        reads=False, codes=["namespace_grant", "not_listed"]
    )


async def test_a_list_past_its_bound_or_unread_admits_nobody(world):
    world.copy(SHARED, AccessList(emails=("ana@example.com",)))
    world.listings[(MIRROR, SHARED)] = NOW - timedelta(hours=2)
    assert await explain("ana@example.com") == KnowledgeAccessExplainOutput(
        reads=False, codes=["namespace_grant", "list_stale"]
    )

    del world.listings[(MIRROR, SHARED)]
    assert await explain("ana@example.com") == KnowledgeAccessExplainOutput(
        reads=False, codes=["namespace_grant", "list_stale"]
    )

    world.listings[(MIRROR, SHARED)] = NOW
    world.copy(SHARED, AccessList(unread=True))
    assert await explain("ana@example.com") == KnowledgeAccessExplainOutput(
        reads=False, codes=["namespace_grant", "list_unread"]
    )


async def test_a_crawl_listing_of_an_earlier_generation_is_stale(world, monkeypatch):
    world.sources = [_source(SHARED, mode="crawl")]
    world.copy(SHARED, AccessList(anyone=True))
    registration = SimpleNamespace(source_id=SHARED, access="mirrored", crawl_generation=3)
    monkeypatch.setattr(ae.source_store, "latest_source", AsyncMock(return_value=registration))

    async def listings(org, pairs):
        return [
            {"namespace": MIRROR, "source_id": SHARED, "started_at": NOW, "crawl_generation": 2}
        ]

    world.listings_read.side_effect = listings
    assert await explain("ana@example.com") == KnowledgeAccessExplainOutput(
        reads=False, codes=["namespace_grant", "list_stale"]
    )
    registration.crawl_generation = 2
    assert await explain("ana@example.com") == KnowledgeAccessExplainOutput(
        reads=True, codes=["namespace_grant", "anyone"]
    )


async def test_an_assigned_copy_is_judged_by_its_own_lists_read_time(world, monkeypatch):
    world.sources = [_source(SHARED, mode="worker", worker_subject="sa:fleet:scout")]
    registration = SimpleNamespace(source_id=SHARED, access="mirrored")
    monkeypatch.setattr(ae.source_store, "latest_source", AsyncMock(return_value=registration))
    monkeypatch.setattr(ae, "decode_assigned_source", lambda source: ("config", ()))
    monkeypatch.setattr(ae, "assigned_bound_s", lambda config: 600)
    checked = (NOW - timedelta(minutes=5)).isoformat()
    world.copy(SHARED, AccessList(emails=("ana@example.com",), checked_at=checked))

    assert await explain("ana@example.com") == KnowledgeAccessExplainOutput(
        reads=True, codes=["namespace_grant", "listed_email"]
    )
    world.listings_read.assert_awaited_once_with(ORG, [])

    old = (NOW - timedelta(minutes=15)).isoformat()
    world.copy(SHARED, AccessList(emails=("ana@example.com",), checked_at=old))
    assert await explain("ana@example.com") == KnowledgeAccessExplainOutput(
        reads=False, codes=["namespace_grant", "list_stale"]
    )


async def test_a_bot_reads_only_an_open_list(world):
    world.copy(SHARED, AccessList(emails=("ana@example.com",)))
    world.grants["sa:fleet:scout"] = Role.VIEWER

    assert await explain("sa:fleet:scout") == KnowledgeAccessExplainOutput(
        reads=False, codes=["namespace_grant", "not_a_person", "not_listed"]
    )

    world.copy(SHARED, AccessList(anyone=True))
    assert await explain("sa:fleet:scout") == KnowledgeAccessExplainOutput(
        reads=True, codes=["namespace_grant", "not_a_person", "anyone"]
    )
    world.is_admin.assert_not_awaited()


async def test_an_address_of_several_accounts_is_judged_for_none_of_them(world):
    # The fixture's directory ties `shared@example.com` to more than one account.
    world.doc(NS, ITEM)
    world.copy(SHARED, AccessList(anyone=True))
    world.grants["shared@example.com"] = Role.VIEWER

    assert await explain("shared@example.com") == KnowledgeAccessExplainOutput(
        reads=False, codes=["identity_ambiguous"]
    )
    world.grant_role.assert_not_awaited()
    world.listings_read.assert_not_awaited()


async def test_an_org_admin_reads_a_namespace_with_no_grant_as_the_gate_admits(world):
    world.doc(NS, ITEM)
    world.readers["olu@example.com"] = ReaderIdentity(
        "olu", frozenset({"olu@example.com"}), frozenset()
    )
    world.org_admins.add("olu")

    assert await explain("olu@example.com") == KnowledgeAccessExplainOutput(
        reads=True, codes=["org_admin"]
    )
    # The org admin row is read under the login handle, never the address.
    world.is_admin.assert_awaited_with(ORG, "olu")

    world.restricted.add(NS)
    assert await explain("olu@example.com") == KnowledgeAccessExplainOutput(
        reads=False, codes=["no_namespace_grant"]
    )
    world.restricted.clear()
    world.repositories.add(NS)
    assert await explain("olu@example.com") == KnowledgeAccessExplainOutput(
        reads=False, codes=["no_namespace_grant"]
    )

    # A grant is the reason given first, and then no admin role is read.
    world.is_admin.reset_mock()
    world.grants["olu"] = Role.VIEWER
    assert await explain("olu@example.com") == KnowledgeAccessExplainOutput(
        reads=True, codes=["namespace_grant"]
    )
    world.is_admin.assert_not_awaited()


async def test_a_platform_admin_the_deployment_names_reads_with_no_grant(world, monkeypatch):
    world.doc(NS, ITEM)
    world.readers["pat@example.com"] = ReaderIdentity(
        "pat", frozenset({"pat@example.com"}), frozenset()
    )
    # An address no account verifies is no platform admin, whatever the list says.
    world.readers["zed@example.com"] = ReaderIdentity("zed@example.com", frozenset(), frozenset())
    monkeypatch.setattr(ae.settings, "platform_admins", "Pat@example.com, zed@example.com")
    world.repositories.add(NS)

    assert await explain("pat@example.com") == KnowledgeAccessExplainOutput(
        reads=True, codes=["platform_admin"]
    )
    assert await explain("zed@example.com") == KnowledgeAccessExplainOutput(
        reads=False, codes=["no_namespace_grant"]
    )
    world.restricted.add(NS)
    assert await explain("pat@example.com") == KnowledgeAccessExplainOutput(
        reads=False, codes=["no_namespace_grant"]
    )


async def test_an_admin_role_read_that_failed_refuses(world):
    world.doc(NS, ITEM)
    world.is_admin.side_effect = RuntimeError("store down")

    with pytest.raises(BackendUnavailableError):
        await explain("bob@example.com")


async def test_a_collection_is_read_through_a_groups_or_everyones_grant_above_it(
    world, monkeypatch
):
    team, parent = "col-team", "col-eng"
    world.sources = []
    world.doc(team, ITEM)
    world.readers["cy@example.com"] = ReaderIdentity("cy", frozenset(), frozenset())
    world.org_admins.add("cy")
    ranks = {"group:eng": {parent: 1}, "everyone": {}}
    monkeypatch.setattr(authz, "subject_grant_role", SUBJECT_GRANT_ROLE)
    monkeypatch.setattr(
        sharing, "tree", AsyncMock(return_value=sharing.Tree(parent={team: parent, parent: ""}))
    )
    monkeypatch.setattr(
        sharing,
        "groups_of",
        AsyncMock(side_effect=lambda org, s: ["group:eng"] if s == "ana" else []),
    )
    monkeypatch.setattr(
        grant_cache,
        "grant_map",
        AsyncMock(side_effect=lambda org, s: grant_cache.GrantMap(dict(ranks.get(s, {})))),
    )

    # ana's group holds viewer on the collection above; bob holds nothing.
    assert await explain("ana@example.com", namespace=team) == KnowledgeAccessExplainOutput(
        reads=True, codes=["namespace_grant"]
    )
    assert await explain("bob@example.com", namespace=team) == KnowledgeAccessExplainOutput(
        reads=False, codes=["no_namespace_grant"]
    )
    # An org admin reads no collection without a grant.
    assert await explain("cy@example.com", namespace=team) == KnowledgeAccessExplainOutput(
        reads=False, codes=["no_namespace_grant"]
    )

    world.is_admin.assert_not_awaited()

    ranks["everyone"] = {team: 1}
    assert await explain("bob@example.com", namespace=team) == KnowledgeAccessExplainOutput(
        reads=True, codes=["namespace_grant"]
    )


async def test_a_person_with_no_verified_email_matches_no_email_entry(world):
    world.copy(SHARED, AccessList(emails=("cy@example.com",)))
    world.readers["cy@example.com"] = ReaderIdentity("cy", frozenset(), frozenset())
    world.grants["cy"] = Role.VIEWER

    assert await explain("cy@example.com") == KnowledgeAccessExplainOutput(
        reads=False, codes=["namespace_grant", "no_verified_email", "not_listed"]
    )
    world.group_members.assert_not_awaited()


async def test_a_removed_postgres_head_is_no_item(world, monkeypatch):
    world.copy(SHARED, AccessList(anyone=True))
    pair = (MIRROR, mirror_uri(ITEM, SHARED))
    head = ae.store.ReadHead(world.docs[pair], Serving(True, 0, None, None))
    monkeypatch.setattr(ae.pg, "enabled", lambda: True)
    monkeypatch.setattr(ae.store, "heads", AsyncMock(return_value={pair: head}))

    assert await explain("ana@example.com") == KnowledgeAccessExplainOutput(
        reads=False, codes=["item_not_found"]
    )

    serving = ae.store.ReadHead(world.docs[pair], Serving(False, 0, None, None))
    ae.store.heads.return_value = {pair: serving}
    assert await explain("ana@example.com") == KnowledgeAccessExplainOutput(
        reads=True, codes=["namespace_grant", "anyone"]
    )


async def test_a_grant_read_that_failed_refuses_rather_than_answer_no_grant(world):
    world.copy(SHARED, AccessList(emails=("ana@example.com",)))

    async def unreadable(org, namespace, subject):
        fail_closed.note_unreadable()

    world.grant_role.side_effect = unreadable
    with pytest.raises(BackendUnavailableError):
        await explain("ana@example.com")


async def test_a_membership_read_that_failed_refuses(world):
    world.copy(SHARED, AccessList(groups=(ENG,)))
    world.group_members.side_effect = RuntimeError("store down")

    with pytest.raises(BackendUnavailableError) as raised:
        await explain("ana@example.com")
    assert "store down" not in str(raised.value)


async def test_a_workers_copy_for_its_owner_admits_no_one_else(world, monkeypatch):
    world.auth = PLATFORM_ADMIN
    world.sources = [_source(PERSONAL, owner="lee", mode="worker")]
    world.copy(PERSONAL, AccessList(anyone=True))
    world.readers["lee@example.com"] = ReaderIdentity(
        "lee", frozenset({"lee@example.com"}), frozenset()
    )
    world.grants["lee"] = Role.VIEWER

    assert await explain("ana@example.com") == KnowledgeAccessExplainOutput(
        reads=False, codes=["namespace_grant", "not_listed"]
    )
    assert await explain("lee@example.com") == KnowledgeAccessExplainOutput(
        reads=True, codes=["namespace_grant", "anyone"]
    )
