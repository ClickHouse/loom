"""A person's connected source leaves to a central copy of the same upstream tenant the
items that copy admits its owner to, and an add of a registered tenant warns
(`server.knowledge.app.source_covering`).

A defect these fail on: a copy covering an owner who does not read its namespace, or one
a read withholds; a failed read that covers; a second central source of one namespace
that hides the first's copies; a listing page decided an address at a time; an item
the gate keeps out counted covered; a mirror readiness wait at the tenant read taken for
an unread tenant; and a covered copy retired outside the pass bound or past a legal
hold."""

from __future__ import annotations

import contextlib
import dataclasses
import json
import time
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from server.auth import aliases, authz, sharing
from server.code.app.index.pass_budget import PassBudget
from server.knowledge.app import (
    catalog_stats,
    connected_accounts,
    copy_freshness,
    mirror_readiness,
    mirrors,
    source_access,
    source_covering,
    source_gate,
    source_sync,
    source_sync_connected,
    source_sync_linear,
    source_sync_mirror,
)
from server.knowledge.domain import access_list, modes, observed
from server.knowledge.domain.connected_accounts import ConnectedAccount
from server.knowledge.domain.sources import (
    MIRRORED_ACCESS,
    OBSERVED_ACCESS,
    KnowledgeSource,
    mirror_uri,
)
from server.knowledge.store import connected_accounts as account_store
from server.knowledge.store import presenters as presenter_store
from server.knowledge.store import source_access as access_store
from server.knowledge.store import sources as source_store
from server.operations.base import Role

ORG = "acme"
OWNER = "ada@example.com"
TENANT = "linear:org-1"
PERSON_SID = "00000000-0000-0000-0000-00000000000a"
WIDE_SID = "00000000-0000-0000-0000-00000000000b"
ITEM_SID = "00000000-0000-0000-0000-00000000000c"
OBSERVED_SID = "00000000-0000-0000-0000-00000000000d"
MIRROR = "acl-" + "e" * 24
NOW = datetime(2026, 12, 1, 12, tzinfo=UTC)

PERSON = KnowledgeSource(
    ORG,
    "ada-notes",
    "issues",
    "linear",
    PERSON_SID,
    access=MIRRORED_ACCESS,
    credential_mode="connected",
    owner_subject=OWNER,
    connection_id="conn-1",
)
# The sync state of the person's source once its tenant is known.
DETAIL = {"tenant_key": TENANT}
# A central copy read collection-wide, and one read per item in its namespace's mirror.
WIDE = KnowledgeSource(ORG, "eng", "wiki", "linear", WIDE_SID, tenant_key=TENANT)
PER_ITEM = KnowledgeSource(
    ORG, "support", "tickets", "linear", ITEM_SID, access=MIRRORED_ACCESS, tenant_key=TENANT
)
# The person's source as its turn runs it, in its namespace's mirror.
HOMED = dataclasses.replace(PERSON, mirror=MIRROR)
# A central copy its presenters' own listings fill, read by the presenter sets.
OBSERVED = KnowledgeSource(
    ORG, "support", "team-issues", "linear", OBSERVED_SID, access=OBSERVED_ACCESS, tenant_key=TENANT
)
# The owner's login handle, the spelling a presenter row and a presenter set keep.
HANDLE = "ada"
# A person's connected page store, whose tenant its connection names.
PAGES = dataclasses.replace(PERSON, name="ada-pages", kind="notion")


def _uri(address: str) -> str:
    """The copy address the person's turn hands its cover."""
    return mirror_uri(address, PERSON_SID)


def _row(namespace: str, uri: str, tag: str, access: str = "", **extra: Any) -> dict[str, Any]:
    return {
        "namespace": namespace,
        "source_uri": uri,
        "tags": [tag],
        "access_json": access,
        "superseded_at": None,
        **extra,
    }


def _listed(**kw: Any) -> str:
    return access_list.to_json(access_list.AccessList(**kw))


class _World:
    """The store and directory the cover reads, faked: the org's sources, the copies by
    (namespace, source_uri), the owner's role and spellings, the mirror's listing."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.sources: list[KnowledgeSource] = [PERSON, WIDE]
        self.rows: dict[tuple[str, str], dict[str, Any]] = {}
        self.role: Role | None = Role.VIEWER
        # Namespaces where the owner's role differs from `role`.
        self.roles: dict[str, Role | None] = {}
        self.role_reads: list[str] = []
        self.spellings = [OWNER, "Ada.L@Example.com"]
        self.listed_at: datetime | None = NOW - timedelta(seconds=60)
        self.reads: list[list[tuple[str, str]]] = []
        self.fail: set[str] = set()
        monkeypatch.setattr(source_store, "shared_sources_of", self._shared)
        monkeypatch.setattr(source_access, "evidence_rows", self._evidence)
        monkeypatch.setattr(source_access, "now", lambda: NOW)
        monkeypatch.setattr(sharing, "person_role", self._role)
        monkeypatch.setattr(aliases, "aliases_of", self._aliases)
        monkeypatch.setattr(mirrors, "mirrors_of", self._mirrors)
        monkeypatch.setattr(access_store, "listings", self._listings)

    async def _shared(self, org: str, kinds: Any, **_kw: Any) -> list[KnowledgeSource]:
        assert org == ORG
        return [s for s in self.sources if s.kind in kinds and s.credential_mode == "shared"]

    async def _evidence(
        self, org: str, pairs: list[tuple[str, str]]
    ) -> tuple[list[dict[str, Any]], dict[Any, Any]]:
        if "evidence" in self.fail:
            raise RuntimeError("store down")
        self.reads.append(list(pairs))
        return [self.rows[p] for p in pairs if p in self.rows], {}

    async def _role(self, org: str, person: str, namespace: str) -> Role | None:
        if "role" in self.fail:
            raise RuntimeError("grants down")
        assert (org, person) == (ORG, OWNER)
        self.role_reads.append(namespace)
        return self.roles.get(namespace, self.role)

    async def _aliases(self, org: str, subject: str) -> list[str]:
        if "aliases" in self.fail:
            raise RuntimeError("directory down")
        return list(self.spellings)

    async def _mirrors(self, org: str, namespaces: list[str], **_kw: Any) -> dict[str, str]:
        return {MIRROR: "support"} if "support" in namespaces else {}

    async def _listings(self, org: str, pairs: list[tuple[str, str]]) -> list[dict[str, Any]]:
        if self.listed_at is None:
            return []
        return [
            {"namespace": ns, "source_id": sid, "started_at": self.listed_at} for ns, sid in pairs
        ]

    def wide_copy(self, address: str, **extra: Any) -> None:
        self.rows[("eng", address)] = _row("eng", address, "source:wiki", **extra)

    def item_copy(self, address: str, access: str) -> None:
        uri = mirror_uri(address, ITEM_SID)
        self.rows[(MIRROR, uri)] = _row(MIRROR, uri, "source-id:" + ITEM_SID, access)


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> _World:
    return _World(monkeypatch)


async def _cover() -> source_covering.Cover:
    cover = await source_covering.cover_for(PERSON, DETAIL)
    assert cover is not None
    return cover


async def test_a_collection_wide_copy_covers_an_owner_whose_grants_read_its_namespace(
    world: _World,
) -> None:
    world.wide_copy("https://linear.app/acme/issue/a")
    cover = await _cover()
    assert cover.registrations is None  # read at the first decision
    assert await cover.covers(_uri("https://linear.app/acme/issue/a"))
    assert not await cover.covers(_uri("https://linear.app/acme/issue/b"))
    assert cover.registrations == [WIDE]  # kept for the turn's overlap count


async def test_no_role_on_the_central_namespace_covers_nothing(world: _World) -> None:
    world.role = None
    world.wide_copy("https://linear.app/acme/issue/a")
    cover = await _cover()
    assert not await cover.covers(_uri("https://linear.app/acme/issue/a"))
    assert world.reads == []  # no central copy left to read


async def test_a_failed_role_read_covers_nothing_that_pass(world: _World) -> None:
    world.fail.add("role")
    world.wide_copy("https://linear.app/acme/issue/a")
    cover = await _cover()
    assert not await cover.covers(_uri("https://linear.app/acme/issue/a"))


async def test_a_retired_or_foreign_copy_at_the_address_covers_nothing(world: _World) -> None:
    world.wide_copy("https://linear.app/acme/issue/a", superseded_at=NOW)
    world.rows[("eng", "https://linear.app/acme/issue/b")] = _row(
        "eng", "https://linear.app/acme/issue/b", "source:other"
    )
    cover = await _cover()
    assert not await cover.covers(_uri("https://linear.app/acme/issue/a"))
    assert not await cover.covers(_uri("https://linear.app/acme/issue/b"))


async def test_a_failed_copy_read_covers_nothing_that_pass(world: _World) -> None:
    world.wide_copy("https://linear.app/acme/issue/a")
    cover = await _cover()
    world.fail.add("evidence")
    assert not await cover.covers(_uri("https://linear.app/acme/issue/a"))


@pytest.mark.parametrize(
    ("access", "covered"),
    [
        (_listed(emails=("ada.l@example.com",)), True),
        (_listed(emails=("bob@example.com",)), False),
        (_listed(groups=("support@example.com",)), False),
        (_listed(domains=("example.com",)), False),
        (_listed(anyone=True), False),
        ("", False),
    ],
    ids=["named", "someone_else", "group", "domain", "link", "unread"],
)
async def test_a_per_item_copy_covers_only_an_owner_its_list_names(
    world: _World, access: str, covered: bool
) -> None:
    world.sources = [PERSON, PER_ITEM]
    world.item_copy("https://linear.app/acme/issue/a", access)
    cover = await _cover()
    assert await cover.covers(_uri("https://linear.app/acme/issue/a")) is covered


async def test_a_per_item_copy_covers_no_owner_who_does_not_read_its_namespace(
    world: _World,
) -> None:
    world.sources = [PERSON, PER_ITEM]
    world.roles["support"] = None  # named on the item's list, but no grant on the namespace
    world.item_copy("https://linear.app/acme/issue/a", _listed(emails=(OWNER,)))
    cover = await _cover()
    assert not await cover.covers(_uri("https://linear.app/acme/issue/a"))
    assert world.reads == []  # no central copy left to read


async def test_a_per_item_copy_past_the_permission_bound_covers_nothing(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.settings import settings

    monkeypatch.setattr(settings, "knowledge_source_acl_stale_seconds", 30)
    world.sources = [PERSON, PER_ITEM]
    world.item_copy("https://linear.app/acme/issue/a", _listed(emails=(OWNER,)))
    cover = await _cover()
    assert not await cover.covers(_uri("https://linear.app/acme/issue/a"))


async def test_a_per_item_copy_in_a_namespace_of_two_live_mirrors_covers_nothing(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def two_mirrors(org: str, namespaces: list[str], **_kw: Any) -> dict[str, str]:
        return {MIRROR: "support", "acl-" + "f" * 24: "support"}

    monkeypatch.setattr(mirrors, "mirrors_of", two_mirrors)
    world.sources = [PERSON, PER_ITEM]
    world.item_copy("https://linear.app/acme/issue/a", _listed(emails=(OWNER,)))
    cover = await _cover()
    # No read binds a per-item copy while its namespace has two live mirrors.
    assert not await cover.covers(_uri("https://linear.app/acme/issue/a"))
    assert world.reads == []


async def test_a_failed_spelling_read_drops_only_the_per_item_copies(world: _World) -> None:
    world.sources = [PERSON, WIDE, PER_ITEM]
    world.fail.add("aliases")
    world.wide_copy("https://linear.app/acme/issue/a")
    world.item_copy("https://linear.app/acme/issue/b", _listed(emails=(OWNER,)))
    cover = await _cover()
    assert await cover.covers(_uri("https://linear.app/acme/issue/a"))
    assert not await cover.covers(_uri("https://linear.app/acme/issue/b"))


async def test_a_page_of_addresses_is_decided_in_one_read_per_parameter(world: _World) -> None:
    addresses = [f"https://linear.app/acme/issue/p{i}" for i in range(1_200)]
    for address in addresses[:1_000]:
        world.wide_copy(address)
    cover = await _cover()
    await cover.prefetch(_uri(a) for a in addresses)
    assert len(world.reads) == 3  # 500 addresses a decision
    hits = [await cover.covers(_uri(a)) for a in addresses]
    assert sum(hits) == 1_000
    assert len(world.reads) == 3  # every address was decided by the prefetch


async def test_a_cover_is_bound_for_a_connected_turn_alone(world: _World) -> None:
    assert await source_covering.cover_for(WIDE, DETAIL) is None
    other = dataclasses.replace(PERSON, kind="gdrive")
    assert await source_covering.cover_for(other, DETAIL) is None
    cover = await _cover()
    with source_covering.bound(cover):
        assert source_covering.current() is cover
    assert source_covering.current() is None


def test_a_page_store_workspace_has_one_tenant_key_however_it_is_spelled() -> None:
    assert source_covering.key_of("notion", "AB12-cd34") == "notion:ab12cd34"
    assert source_covering.key_of("linear", "Org-1") == "linear:Org-1"
    assert source_covering.key_of("notion", "") == ""


@pytest.mark.parametrize(
    ("account", "tenant"),
    [
        (
            ConnectedAccount(
                ORG, OWNER, "notion", "conn-1", workspace_id="WS-1", credential_enc="x", active=True
            ),
            "notion:ws1",
        ),
        (
            ConnectedAccount(
                ORG, OWNER, "notion", "conn-2", workspace_id="WS-1", credential_enc="x", active=True
            ),
            "",
        ),
        (
            ConnectedAccount(
                ORG, OWNER, "notion", "conn-1", workspace_id="WS-1", credential_enc="x"
            ),
            "",
        ),
        (None, ""),
    ],
    ids=["granted", "replaced", "stopped", "none"],
)
async def test_a_page_store_tenant_is_the_workspace_its_connection_was_granted_in(
    monkeypatch: pytest.MonkeyPatch, account: ConnectedAccount | None, tenant: str
) -> None:
    async def get(org: str, subject: str, kind: str, **_kw: Any) -> ConnectedAccount | None:
        assert (org, subject, kind) == (ORG, OWNER, "notion")
        return account

    monkeypatch.setattr(account_store, "get", get)
    assert await source_covering.connected_tenant(PAGES, {}) == tenant
    assert (
        await source_covering.connected_tenant(PAGES, {"tenant_key": "notion:ws1"}) == "notion:ws1"
    )
    assert await source_covering.connected_tenant(PERSON, {}) == ""  # a tracker asks its turn


async def test_a_tracker_learns_its_tenant_with_the_token_its_turn_holds(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked: list[str] = []

    async def tenant_id(kind: str, credential: str, config: dict[str, Any]) -> str:
        asked.append(credential)
        return "ws-1"

    monkeypatch.setattr(source_covering, "tenant_id", tenant_id)
    tracker = PERSON
    world.sources = [tracker, dataclasses.replace(WIDE, tenant_key="linear:ws-1")]
    world.wide_copy("https://linear.app/acme/issue/A-1")
    cover = await source_covering.cover_for(tracker, {})
    assert cover is not None and cover.tenant == ""
    with source_covering.bound(cover):
        await source_covering.prefetch(
            [_uri("https://linear.app/acme/issue/A-1")], credential="token-1"
        )
    assert asked == ["token-1"] and cover.tenant == "linear:ws-1"
    assert await cover.covers(_uri("https://linear.app/acme/issue/A-1"))


async def test_mirror_readiness_not_green_at_the_tenant_read_is_the_turn_s_wait(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def tenant_id(kind: str, credential: str, config: dict[str, Any]) -> str:
        raise connected_accounts.NotServing()  # what the token's checkout raises

    monkeypatch.setattr(source_covering, "tenant_id", tenant_id)
    world.sources = [PERSON, dataclasses.replace(WIDE, tenant_key="linear:ws-1")]
    cover = await source_covering.cover_for(PERSON, {})
    assert cover is not None
    with pytest.raises(mirror_readiness.NotServing):
        await cover.prefetch([_uri("https://linear.app/acme/issue/A-1")], credential="token-1")


async def test_a_tenant_not_yet_known_covers_nothing(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def tenant_id(kind: str, credential: str, config: dict[str, Any]) -> str:
        raise AssertionError("no central source of the kind: the upstream is not asked")

    monkeypatch.setattr(source_covering, "tenant_id", tenant_id)
    tracker = PERSON
    world.sources = [PERSON, dataclasses.replace(WIDE, kind="notion")]
    world.wide_copy("https://linear.app/acme/issue/A-1")
    cover = await source_covering.cover_for(tracker, {})
    assert cover is not None
    await cover.prefetch([_uri("https://linear.app/acme/issue/A-1")], credential="token-1")
    assert not await cover.covers(_uri("https://linear.app/acme/issue/A-1"))
    assert cover.tenant == "" and world.reads == [] and cover.registrations == []


async def test_registrations_are_the_central_copies_of_the_tenant(world: _World) -> None:
    worker = dataclasses.replace(WIDE, source_id="w", credential_mode="worker")
    elsewhere = dataclasses.replace(WIDE, source_id="x", tenant_key="linear:org-2")
    world.sources = [PERSON, WIDE, PER_ITEM, worker, elsewhere]
    found = await source_covering.tenant_registrations(ORG, TENANT)
    assert [s.source_id for s in found] == [WIDE_SID, ITEM_SID]
    assert await source_covering.tenant_registrations(ORG, "") == []


async def test_the_warning_names_only_registrations_the_caller_reads(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the warning names, counts or words a registration in a namespace the
    caller does not read, or warns when every other registration lies in one."""
    hidden = dataclasses.replace(WIDE, namespace="finance", name="ledger", source_id="h")
    world.sources = [WIDE, hidden]

    async def readable(org: str, namespaces: list[str], *, unverified: str) -> list[str]:
        return [ns for ns in namespaces if ns == "eng"]

    monkeypatch.setattr(authz, "readable_among", readable)
    warning = await source_covering.warning_for(ORG, TENANT)
    assert warning is not None and warning.code == "already_registered"
    assert [(r.namespace, r.name) for r in warning.registrations] == [("eng", "wiki")]
    assert warning.message == (
        "this upstream is already registered as eng/wiki; adding it stores it all the same,"
        " and duplicate_reason records why both are kept"
    )
    assert "hidden" not in warning.model_dump()
    assert await source_covering.warning_for(ORG, "linear:org-9") is None
    # Every other registration in a namespace the caller does not read: no warning.
    world.sources = [hidden]
    assert await source_covering.warning_for(ORG, TENANT) is None


async def test_a_second_chat_source_of_one_team_warns_of_nothing(world: _World) -> None:
    """Sources of one chat team each read the channels they name, as several may in one
    namespace: a second one duplicates nothing, so its add answers no warning."""
    team = dataclasses.replace(WIDE, kind="slack", source_id="s", tenant_key="slack:T0TEAM01")
    world.sources = [team]
    assert await source_covering.tenant_registrations(ORG, "slack:T0TEAM01") == [team]
    assert await source_covering.warning_for(ORG, "slack:T0TEAM01") is None


class _Covers(source_covering.Cover):
    """A cover that covers every address it is asked about."""

    def __init__(self) -> None:
        super().__init__(PERSON, TENANT)

    async def covers(self, uri: str) -> bool:
        return True


def _pass(left: int = 5) -> source_sync.Pass:
    start = time.monotonic()
    return source_sync.Pass(budget=PassBudget(start, start + 60.0), left=left)


@pytest.mark.parametrize("stored", [True, False])
async def test_a_covered_item_is_never_fetched_and_its_stored_copy_is_left_to_retire(
    monkeypatch: pytest.MonkeyPatch, stored: bool
) -> None:
    async def retire_page(*_a: Any, **_kw: Any) -> set[str]:
        raise AssertionError("a covered copy is retired after the listing, not per item")

    async def fetch() -> str:
        raise AssertionError("a covered item is not fetched")

    monkeypatch.setattr(source_sync, "retire_page", retire_page)
    uri = _uri("https://linear.app/acme/issue/a")
    f = {"id": "page-a", "modifiedTime": "2026-11-30T00:00:00.000Z"}
    prior = {"source_uri": uri, "source_revision": "2026-11-01T00:00:00.000Z"} if stored else None
    run, turn, cover = _pass(), source_sync.TurnResult(), _Covers()
    with source_covering.bound(cover):
        assert await source_sync.sync_item(PERSON, f, uri, prior, run, turn, fetch)
    assert cover.left == ([uri] if stored else [])
    assert turn.addresses_touched == ({uri} if stored else set())
    assert cover.covered == 1 and run.left == 5 and turn.unchanged == 0


async def test_a_covered_item_s_own_read_costs_one_of_the_pass_bound() -> None:
    reads: list[str] = []

    async def fetch() -> str:
        raise AssertionError("a covered item is not fetched")

    async def read_covered() -> str:
        reads.append("children")
        return ""

    uri = _uri("https://linear.app/acme/issue/a")
    f = {"id": "page-a", "modifiedTime": "2026-11-30T00:00:00.000Z"}
    run, turn, cover = _pass(left=1), source_sync.TurnResult(), _Covers()
    with source_covering.bound(cover):
        assert await source_sync.sync_item(
            PERSON, f, uri, None, run, turn, fetch, read_covered=read_covered
        )
        # The bound spent, the turn stops listing before the next read.
        assert not await source_sync.sync_item(
            PERSON, f, uri, None, run, turn, fetch, read_covered=read_covered
        )
    assert reads == ["children"] and run.left == 0 and turn.cut


class _KeepsOut:
    """A turn's gate whose exclusion rule matches every item."""

    def __init__(self) -> None:
        self.out: list[tuple[str, str, Any]] = []
        self.final: list[bool] = []

    def check(self, meta: Any, *, final: bool = True) -> str:
        self.final.append(final)
        return "rule-1"

    def kept(self, reason: str, meta: Any, *, prior: Any = None) -> None:
        self.out.append((reason, meta.item_id, prior))


async def test_an_item_the_gate_keeps_out_is_neither_covered_nor_read() -> None:
    """Fails when the cover decides before the gate: a covered item an exclusion rule
    matches is counted covered, its stored copy retired as a scope change, and a page's
    blocks are read although the gate promises it is never fetched."""

    async def fetch() -> str:
        raise AssertionError("a kept-out item is not fetched")

    async def read_covered() -> str:
        raise AssertionError("a kept-out item is not read for its children")

    uri = _uri("https://linear.app/acme/issue/a")
    f = {"id": "page-a", "modifiedTime": "2026-11-30T00:00:00.000Z"}
    prior = {"source_uri": uri, "source_revision": "2026-11-01T00:00:00.000Z"}
    run, turn, cover, gate = _pass(), source_sync.TurnResult(), _Covers(), _KeepsOut()
    with source_covering.bound(cover), source_gate.bound(gate):  # type: ignore[arg-type]
        assert await source_sync.sync_item(
            PERSON, f, uri, prior, run, turn, fetch, read_covered=read_covered
        )
    # Recorded in kept_out, its stored copy noted for the rule's removal, checked as an
    # item nothing is written for.
    assert gate.out == [("rule-1", "page-a", prior)] and gate.final == [False]
    assert (cover.covered, cover.left, run.left) == (0, [], 5)


class _Retiring:
    """The holds and the page retirements `retire_left` reaches, faked."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.pages: list[tuple[list[str], str, str]] = []
        self.held: dict[str, tuple[int, ...]] = {}
        self.holds_unread = False
        monkeypatch.setattr(source_sync, "turn_holds", self._holds)
        monkeypatch.setattr(source_sync.legal_holds, "held_documents", self._held)
        monkeypatch.setattr(source_sync, "retire_page", self._retire)

    async def _holds(self, src: KnowledgeSource, turn: Any) -> object | None:
        return None if self.holds_unread else object()

    async def _held(self, org: str, ns: str, uris: Any, **_kw: Any) -> dict[str, Any]:
        return {u: self.held[u] for u in uris if u in self.held}

    async def _retire(
        self, src: KnowledgeSource, page: Any, *, cause: str, decided: Any, pass_id: str
    ) -> set[str]:
        self.pages.append((list(page), cause, decided.mechanism))
        return set(page)


async def test_the_covered_copies_are_retired_within_the_pass_bound_and_past_no_hold(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = _Retiring(monkeypatch)
    uris = [_uri(f"https://linear.app/acme/issue/{n}") for n in "abcd"]
    fake.held[uris[1]] = (7,)
    run, turn = _pass(left=2), source_sync.TurnResult()
    await source_sync.retire_left(HOMED, [*uris, uris[0]], run, turn, mechanism="scope_change")
    # The held copy stays; the pass bound leaves the last for the next pass.
    assert fake.pages == [([uris[0], uris[2]], "store_retired", "scope_change")]
    assert turn.removed == 2 and run.left == 0


async def test_unread_holds_retire_no_covered_copy(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _Retiring(monkeypatch)
    fake.holds_unread = True
    turn = source_sync.TurnResult()
    uri = _uri("https://linear.app/acme/issue/a")
    await source_sync.retire_left(HOMED, [uri], _pass(), turn, mechanism="scope_change")
    assert fake.pages == [] and turn.removed == 0


@pytest.mark.parametrize("complete", [True, False], ids=["every_item", "stopped_short"])
async def test_a_connected_turn_counts_its_covered_items_once_it_handled_every_one(
    monkeypatch: pytest.MonkeyPatch, complete: bool
) -> None:
    """Fails when a turn that fails or stops short writes its own count: the stored one
    drops to what it reached, 0 for a turn refused before its listing, and inspect and
    Connected accounts hide it until a later turn counts again."""
    left: list[list[str]] = []

    @contextlib.asynccontextmanager
    async def in_mirror(src: KnowledgeSource, state: Any) -> AsyncIterator[Any]:
        yield HOMED, dict(DETAIL), ""

    async def native_turn(src: KnowledgeSource, state: Any, run: Any) -> source_sync.TurnResult:
        cover = source_covering.current()
        assert cover is not None
        cover.registrations = [WIDE]
        for n in range(3):
            cover.leave(_uri(f"https://linear.app/acme/issue/{n}"))
        result = source_sync.TurnResult()
        if not complete:
            result.mark(source_sync.TurnMark.PASS_BOUND, bound="documents")
        return result

    async def retire_left(src: KnowledgeSource, uris: list[str], *_a: Any, **_kw: Any) -> None:
        left.append(list(uris))

    monkeypatch.setattr(source_sync_mirror, "in_mirror", in_mirror)
    monkeypatch.setattr(source_sync_linear, "turn", native_turn)
    monkeypatch.setattr(source_sync, "retire_left", retire_left)
    result = await source_sync_connected.turn(PERSON, {}, _pass())
    assert result.kind_state.get("covered") == (3 if complete else None)
    # Its tenant is kept, its cover's registrations handed to the overlap count and its
    # covered copies retired either way.
    assert result.kind_state["tenant_key"] == TENANT and len(left[0]) == 3
    assert result.registrations == [WIDE]


def _clocks(age_s: float, bound_s: int = 7_200) -> tuple[datetime, str]:
    """A clocks row written at NOW whose deletion time is `age_s` old."""
    other = modes.Clock(None, 3_600, "not_applicable")
    deletion = modes.Clock(NOW - timedelta(seconds=age_s), bound_s, "current")
    body = catalog_stats.clocks_body(
        modes.Clocks(other, other, other, deletion), incident_at=None, items=None, counts=None
    )
    return NOW, json.dumps(body)


@pytest.mark.withhold_cards
@pytest.mark.parametrize(
    ("clock", "covered"),
    [(_clocks(age_s=60), True), (_clocks(age_s=7_300), False), (None, False)],
    ids=["within_its_bound", "past_its_bound", "unknown"],
)
async def test_a_central_source_set_to_withhold_covers_only_while_reads_serve_it(
    world: _World,
    monkeypatch: pytest.MonkeyPatch,
    clock: tuple[datetime, str] | None,
    covered: bool,
) -> None:
    async def cards(org: str, namespaces: Any, **_kw: Any) -> list[tuple[str, str, str]]:
        return [("eng", WIDE.name, WIDE_SID)] if "eng" in namespaces else []

    async def sources_in(org: str, namespaces: Any, **_kw: Any) -> list[KnowledgeSource]:
        return [WIDE]

    async def clocks_of(org: str, namespaces: Any, ids: Any, **_kw: Any) -> dict[Any, Any]:
        return {} if clock is None else {("eng", WIDE_SID): clock}

    monkeypatch.setattr(copy_freshness.catalog_store, "withholding_cards", cards)
    monkeypatch.setattr(copy_freshness.store, "coverage_sources_in", sources_in)
    monkeypatch.setattr(copy_freshness.catalog_store, "newest_clocks_of", clocks_of)
    monkeypatch.setattr(copy_freshness, "utc_now", lambda: NOW)
    world.wide_copy("https://linear.app/acme/issue/a")
    cover = await _cover()
    assert await cover.covers(_uri("https://linear.app/acme/issue/a")) is covered


@pytest.mark.parametrize("order", ["held_first", "held_last"])
async def test_two_central_sources_of_one_namespace_each_cover_their_own_copies(
    world: _World, order: str
) -> None:
    handbook = dataclasses.replace(WIDE, name="handbook", source_id="sid-handbook")
    world.sources = [PERSON, WIDE, handbook] if order == "held_first" else [PERSON, handbook, WIDE]
    world.wide_copy("https://linear.app/acme/issue/a")  # tagged source:wiki
    world.rows[("eng", "https://linear.app/acme/issue/b")] = _row(
        "eng", "https://linear.app/acme/issue/b", "source:handbook"
    )
    cover = await _cover()
    await cover.prefetch(_uri(f"https://linear.app/acme/issue/{n}") for n in "ab")
    assert await cover.covers(_uri("https://linear.app/acme/issue/a"))
    assert await cover.covers(_uri("https://linear.app/acme/issue/b"))
    assert len(world.reads) == 1
    assert world.role_reads == ["eng"]  # the namespace's grants, read once for both


class _Presenting:
    """The owner's own presenter row on the observed source and the presenter sets the
    mirror keeps, faked."""

    def __init__(self, world: _World, monkeypatch: pytest.MonkeyPatch) -> None:
        self.row: presenter_store.PresenterRow | None = dataclasses.replace(
            presenter_store.presenter_row(
                ORG,
                "support",
                OBSERVED_SID,
                HANDLE,
                connection_id="conn-1",
                consented_at=NOW - timedelta(days=1),
                notice_version=observed.NOTICE_VERSION,
                version=1,
            ),
            first_listing_state="complete",
            complete_pass="pass-1",
            last_complete_listing_at=NOW - timedelta(seconds=60),
        )
        self.sets: dict[str, tuple[str, ...]] = {}
        self.asked: list[tuple[str, ...]] = []
        self._world = world
        monkeypatch.setattr(aliases, "canonical_subject", self._handle)
        monkeypatch.setattr(presenter_store, "own_rows", self._own_rows)
        monkeypatch.setattr(presenter_store, "sets_naming", self._sets_naming)

    async def _handle(self, org: str, subject: str, **_kw: Any) -> str:
        assert (org, subject) == (ORG, OWNER)
        return HANDLE

    async def _own_rows(
        self, org: str, source_ids: Any, persons: Any, **_kw: Any
    ) -> dict[str, presenter_store.PresenterRow]:
        self.asked.append(tuple(persons))
        if self.row is None or self.row.person not in persons:
            return {}
        return {sid: self.row for sid in source_ids if sid == self.row.source_id}

    async def _sets_naming(
        self, org: str, mirrors: Any, set_ids: Any, spellings: Any, **_kw: Any
    ) -> set[tuple[str, str]]:
        return {
            (m, i) for m in mirrors for i in set_ids if set(spellings) & set(self.sets.get(i, ()))
        }

    def copy(self, address: str, *members: str) -> None:
        set_id = observed.presenter_set_id(members)
        self.sets[set_id] = tuple(sorted(members))
        uri = mirror_uri(address, OBSERVED_SID)
        self._world.rows[(MIRROR, uri)] = _row(
            MIRROR, uri, "source-id:" + OBSERVED_SID, _listed(presenters=set_id)
        )


@pytest.fixture
def presenting(world: _World, monkeypatch: pytest.MonkeyPatch) -> _Presenting:
    world.sources = [PERSON, OBSERVED]
    return _Presenting(world, monkeypatch)


@pytest.mark.parametrize(
    ("change", "members", "covered"),
    [
        ({}, (HANDLE, "bob"), True),
        ({}, ("bob",), False),
        ({"last_complete_listing_at": NOW - timedelta(days=2)}, (HANDLE,), False),
        ({"state": observed.PresenterState.STOPPED}, (HANDLE,), False),
        ({"complete_pass": ""}, (HANDLE,), False),
        (None, (HANDLE,), False),
    ],
    ids=["named", "someone_else", "stale", "stopped", "never_listed", "never_presented"],
)
async def test_an_observed_copy_covers_an_owner_its_set_names_while_they_present_fresh(
    world: _World,
    presenting: _Presenting,
    change: dict[str, Any] | None,
    members: tuple[str, ...],
    covered: bool,
) -> None:
    presenting.row = None if change is None else dataclasses.replace(presenting.row, **change)
    presenting.copy("https://linear.app/acme/issue/a", *members)
    cover = await _cover()
    assert await cover.covers(_uri("https://linear.app/acme/issue/a")) is covered
    # The row is read by every spelling the owner may present under.
    assert presenting.asked == [(HANDLE, OWNER)]


async def test_a_failed_presenter_read_drops_only_the_per_item_copies(
    world: _World, presenting: _Presenting, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def down(*_a: Any, **_kw: Any) -> dict[str, Any]:
        raise RuntimeError("store down")

    monkeypatch.setattr(presenter_store, "own_rows", down)
    world.sources = [PERSON, WIDE, OBSERVED]
    world.wide_copy("https://linear.app/acme/issue/a")
    presenting.copy("https://linear.app/acme/issue/b", HANDLE)
    cover = await _cover()
    assert await cover.covers(_uri("https://linear.app/acme/issue/a"))
    assert not await cover.covers(_uri("https://linear.app/acme/issue/b"))


async def test_an_observed_source_leaves_to_a_collection_wide_copy_in_its_own_collection(
    world: _World,
) -> None:
    mine = dataclasses.replace(OBSERVED, namespace="eng")
    elsewhere = dataclasses.replace(WIDE, namespace="ops", name="ops-wiki", source_id="o")
    world.sources = [mine, WIDE, elsewhere, PER_ITEM]
    world.fail.add("role")  # each presenter reads the collection: no role is asked
    world.wide_copy("https://linear.app/acme/issue/a")
    world.rows[("ops", "https://linear.app/acme/issue/b")] = _row(
        "ops", "https://linear.app/acme/issue/b", "source:ops-wiki"
    )
    world.item_copy("https://linear.app/acme/issue/c", _listed(emails=(OWNER,)))
    cover = await source_covering.cover_for(mine, {})
    assert cover is not None and cover.tenant == TENANT
    own = mirror_uri("https://linear.app/acme/issue/a", OBSERVED_SID)
    assert await cover.covers(own)
    assert not await cover.covers(mirror_uri("https://linear.app/acme/issue/b", OBSERVED_SID))
    assert not await cover.covers(mirror_uri("https://linear.app/acme/issue/c", OBSERVED_SID))
