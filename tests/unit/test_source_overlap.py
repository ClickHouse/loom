"""After a turn that ends a full listing, a source counts the items it and each other
registration of its upstream tenant both hold; a shared source with no tenant learns it
after any turn that ends ok; and inspect names only the registrations the caller reads
(`server.knowledge.app.overlap`)."""

from __future__ import annotations

import dataclasses
import json
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import pytest

from server.auth import authz
from server.clients import upstream_draw
from server.core import upstream_budget
from server.knowledge.app import mirrors, overlap, source_covering, source_draw, source_sync
from server.knowledge.app import sources as source_ops
from server.knowledge.app.source_sync import TurnResult
from server.knowledge.domain.sources import MIRRORED_ACCESS, OBSERVED_ACCESS, KnowledgeSource
from server.knowledge.store import documents
from server.knowledge.store import sources as source_store
from tests.unit.upstream_budget_fake import FakeBudgets

ORG = "acme"
TENANT = "linear:org-1"
MIRROR = "acl-" + "f" * 24

WIKI = KnowledgeSource(ORG, "eng", "docs", "linear", "sid-docs", tenant_key=TENANT)
TEAMS = KnowledgeSource(
    ORG, "support", "teams", "linear", "sid-teams", access=MIRRORED_ACCESS, tenant_key=TENANT
)
LEDGER = KnowledgeSource(ORG, "finance", "ledger", "linear", "sid-ledger", tenant_key=TENANT)
# A person's connected source of the tenant, whose turn keeps the tenant in its state.
PERSON = KnowledgeSource(
    ORG,
    "ada-notes",
    "issues",
    "linear",
    "sid-ada",
    access=MIRRORED_ACCESS,
    credential_mode="connected",
    owner_subject="ada@example.com",
)


class _World:
    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.sources = [WIKI, TEAMS, LEDGER]
        self.counted: list[tuple[documents.CopySet, documents.CopySet]] = []
        self.inserted: list[KnowledgeSource] = []
        self.registry_reads = 0
        self.fail = False
        monkeypatch.setattr(source_store, "shared_sources_of", self._registry)
        monkeypatch.setattr(mirrors, "mirrors_of", self._mirrors)
        monkeypatch.setattr(documents, "shared_items", self._shared)
        monkeypatch.setattr(source_store, "latest_source", self._latest)
        monkeypatch.setattr(source_store, "insert_source", self._insert)
        monkeypatch.setattr(source_ops, "sources_lease", self._lease)

    async def _registry(self, org: str, kinds: Any, **_kw: Any) -> list[KnowledgeSource]:
        self.registry_reads += 1
        return [s for s in self.sources if s.kind in kinds]

    async def _mirrors(self, org: str, namespaces: list[str], **_kw: Any) -> dict[str, str]:
        return {MIRROR: "support"} if "support" in namespaces else {}

    async def _shared(self, org: str, a: documents.CopySet, b: documents.CopySet) -> int:
        if self.fail:
            raise RuntimeError("store down")
        self.counted.append((a, b))
        return {"eng": 7, MIRROR: 3, "finance": 0}[b.namespace]

    async def _latest(self, org: str, namespace: str, name: str) -> KnowledgeSource | None:
        return next((s for s in self.sources if (s.namespace, s.name) == (namespace, name)), None)

    async def _insert(self, src: KnowledgeSource, **_kw: Any) -> None:
        self.inserted.append(src)

    @asynccontextmanager
    async def _lease(self, org: str, namespace: str) -> AsyncIterator[None]:
        yield


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> _World:
    return _World(monkeypatch)


def _turn(**kw: Any) -> TurnResult:
    return dataclasses.replace(TurnResult(), **kw)


async def test_a_full_turn_counts_each_other_registration_in_one_read(world: _World) -> None:
    turn = _turn(full=True)
    await overlap.after_turn(WIKI, {}, turn, deadline=0.0)
    assert turn.kind_state[overlap.OVERLAPS_KEY] == {"sid-teams": 3, "sid-ledger": 0}
    own = documents.CopySet("eng", "source:docs", "")
    assert world.counted == [
        (own, documents.CopySet(MIRROR, "source-id:sid-teams", "#sid-teams")),
        (own, documents.CopySet("finance", "source:ledger", "")),
    ]


@pytest.mark.parametrize(
    "turn",
    [_turn(full=False), _turn(full=False, changed=3, removed=1), _turn(full=True, complete=False)],
    ids=["quiet", "changing", "cut"],
)
async def test_a_turn_that_ends_no_full_listing_counts_nothing(
    world: _World, turn: TurnResult
) -> None:
    await overlap.after_turn(WIKI, {}, turn, deadline=0.0)
    assert overlap.OVERLAPS_KEY not in turn.kind_state and world.counted == []


@pytest.mark.parametrize("kind", ["notion", "slack"], ids=["workspace walk", "channel walk"])
async def test_a_walk_learns_its_tenant_and_counts_once_it_ends_its_full_listing(
    world: _World, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    async def tenant_id(kind: str, credential: Any, config: dict[str, Any]) -> str:
        return "t1"

    async def credential_for(src: KnowledgeSource, *, deadline: float) -> str:
        return "token"

    monkeypatch.setattr(source_covering, "tenant_id", tenant_id)
    monkeypatch.setattr(source_ops, "credential_for", credential_for)
    tenant = f"{kind}:t1"
    walker = KnowledgeSource(
        ORG, "eng", "walker", kind, "sid-walker", items=[{"type": "workspace"}]
    )
    other = KnowledgeSource(ORG, "finance", "other", kind, "sid-other", tenant_key=tenant)
    world.sources = [walker, other]
    # A walk's turn is never full: its listing ends with the turn that moves `full_listed_at`.
    state = {"detail": json.dumps({"full_listed_at": "2026-12-01T00:00:00+00:00"})}
    walking = _turn(kind_state={"full_listed_at": "2026-12-01T00:00:00+00:00"})
    await overlap.after_turn(walker, state, walking, deadline=0.0)
    assert [s.tenant_key for s in world.inserted] == [tenant]
    assert overlap.OVERLAPS_KEY not in walking.kind_state and world.counted == []
    ended = _turn(kind_state={"full_listed_at": "2026-12-02T00:00:00+00:00"})
    await overlap.after_turn(world.inserted[-1], state, ended, deadline=0.0)
    assert ended.kind_state[overlap.OVERLAPS_KEY] == {"sid-other": 0}
    assert len(world.inserted) == 1  # a kept tenant is not asked again


async def test_a_failed_count_keeps_the_stored_counts(world: _World) -> None:
    world.fail = True
    turn = _turn(full=True)
    await overlap.after_turn(WIKI, {}, turn, deadline=0.0)
    assert overlap.OVERLAPS_KEY not in turn.kind_state


async def test_a_mirrored_source_counts_from_its_mirror(world: _World) -> None:
    turn = _turn(full=True, mirror=MIRROR)
    await overlap.after_turn(TEAMS, {}, turn, deadline=0.0)
    mine = documents.CopySet(MIRROR, "source-id:sid-teams", "#sid-teams")
    assert [a for a, _ in world.counted] == [mine, mine]
    assert turn.kind_state[overlap.OVERLAPS_KEY] == {"sid-docs": 7, "sid-ledger": 0}


async def test_an_observed_registration_is_counted_in_its_namespaces_mirror(
    world: _World,
) -> None:
    """Fails when an observed registration, whose copies live in its namespace's mirror as
    a mirrored one's do, is counted in its namespace, which holds none of them."""
    world.sources = [WIKI, dataclasses.replace(TEAMS, access=OBSERVED_ACCESS), LEDGER]
    turn = _turn(full=True)
    await overlap.after_turn(WIKI, {}, turn, deadline=0.0)
    assert turn.kind_state[overlap.OVERLAPS_KEY] == {"sid-teams": 3, "sid-ledger": 0}
    theirs = documents.CopySet(MIRROR, "source-id:sid-teams", "#sid-teams")
    assert [b for _, b in world.counted][0] == theirs


async def test_a_shared_source_without_a_tenant_learns_and_keeps_it(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    unknown = dataclasses.replace(WIKI, tenant_key="")
    world.sources = [unknown, TEAMS]

    async def tenant_id(kind: str, credential: Any, config: dict[str, Any]) -> str:
        return "org-1"

    async def credential_for(src: KnowledgeSource, *, deadline: float) -> str:
        return "lin_api_key"

    monkeypatch.setattr(source_covering, "tenant_id", tenant_id)
    monkeypatch.setattr(source_ops, "credential_for", credential_for)
    turn = _turn(full=True)
    await overlap.after_turn(unknown, {}, turn, deadline=0.0)
    assert [s.tenant_key for s in world.inserted] == [TENANT]
    assert turn.kind_state[overlap.OVERLAPS_KEY] == {"sid-teams": 3}


async def test_a_shared_source_learns_its_tenant_after_any_turn_that_ends_ok(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    unknown = dataclasses.replace(WIKI, tenant_key="")
    world.sources = [unknown, TEAMS]
    asked: list[str] = []

    async def tenant_id(kind: str, credential: Any, config: dict[str, Any]) -> str:
        asked.append(credential)
        return "org-1"

    async def credential_for(src: KnowledgeSource, *, deadline: float) -> str:
        return "lin_api_key"

    monkeypatch.setattr(source_covering, "tenant_id", tenant_id)
    monkeypatch.setattr(source_ops, "credential_for", credential_for)
    failed = _turn()
    failed.fail("credential_invalid", "refused")
    await overlap.after_turn(unknown, {}, failed, deadline=0.0)
    assert asked == [] and world.inserted == []
    quiet = _turn(full=False)  # a changed copy or a walk step: no full listing ended
    await overlap.after_turn(unknown, {}, quiet, deadline=0.0)
    assert asked == ["lin_api_key"] and [s.tenant_key for s in world.inserted] == [TENANT]
    assert overlap.OVERLAPS_KEY not in quiet.kind_state and world.counted == []


async def test_a_budget_store_outage_while_the_tenant_is_asked_leaves_the_turn_ok(
    world: _World, monkeypatch: pytest.MonkeyPatch, upstream_budgets: FakeBudgets
) -> None:
    """The tenant is asked in a draw scope of its own: an outage there leaves the turn's
    scope as it was, and a turn whose own scope met one asks for no tenant."""
    unknown = dataclasses.replace(WIKI, tenant_key="")
    world.sources = [unknown, TEAMS]
    asked: list[str] = []

    async def tenant_id(kind: str, credential: Any, config: dict[str, Any]) -> str:
        asked.append(credential)
        await upstream_draw.draw()
        return "org-1"

    async def credential_for(src: KnowledgeSource, *, deadline: float) -> str:
        return "lin_api_key"

    monkeypatch.setattr(source_covering, "tenant_id", tenant_id)
    monkeypatch.setattr(source_ops, "credential_for", credential_for)
    upstream_budgets.down = True
    deadline = time.monotonic() + 60
    with source_draw.sync_scope(unknown, deadline=deadline) as draws:
        turn = _turn()
        await overlap.after_turn(unknown, {}, turn, deadline=deadline)
        assert asked == ["lin_api_key"] and world.inserted == []
        assert not draws.unavailable and source_sync.ends_ok(turn)
        with pytest.raises(upstream_budget.Unavailable):
            await upstream_draw.draw()
        assert draws.unavailable and not source_sync.ends_ok(turn)
        await overlap.after_turn(unknown, {}, turn, deadline=deadline)
    assert asked == ["lin_api_key"]


async def test_a_rotation_during_the_turn_keeps_its_own_tenant(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a turn writes the tenant its old credential reads into the row a
    rotation gave a new one while the turn ran."""

    async def tenant_id(kind: str, credential: Any, config: dict[str, Any]) -> str:
        return "org-1"

    async def credential_for(src: KnowledgeSource, *, deadline: float) -> str:
        return "lin_api_key"

    monkeypatch.setattr(source_covering, "tenant_id", tenant_id)
    monkeypatch.setattr(source_ops, "credential_for", credential_for)
    unknown = dataclasses.replace(WIKI, tenant_key="", credential_enc="sealed-old")
    world.sources = [dataclasses.replace(unknown, credential_enc="sealed-new"), TEAMS]
    await overlap.after_turn(unknown, {}, _turn(full=True), deadline=0.0)
    assert world.inserted == []


async def test_a_mirrored_turn_reads_its_mirror_row_once(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    reads: list[str] = []

    async def mirror_state(src: KnowledgeSource, mirror: str) -> dict[str, str]:
        reads.append(mirror)
        return {"detail": json.dumps({"full_listed_at": "2026-12-01T00:00:00+00:00"})}

    monkeypatch.setattr(source_sync, "mirror_state", mirror_state)
    walked = _turn(mirror=MIRROR, kind_state={"full_listed_at": "2026-12-02T00:00:00+00:00"})
    await overlap.after_turn(TEAMS, {}, walked, deadline=0.0)
    assert walked.kind_state[overlap.OVERLAPS_KEY] == {"sid-docs": 7, "sid-ledger": 0}
    # The unread record asks the same of the turn and reads the row no more.
    assert await source_sync.ended_full_listing(TEAMS, {}, walked)
    assert reads == [MIRROR]


async def test_a_connected_source_counts_by_the_tenant_its_turn_kept(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def credential_for(src: KnowledgeSource, *, deadline: float) -> str:
        raise AssertionError("a connected source's tenant is never asked with a new token")

    monkeypatch.setattr(source_ops, "credential_for", credential_for)
    quiet = _turn(full=True, mirror=MIRROR)
    await overlap.after_turn(PERSON, {}, quiet, deadline=0.0)
    assert overlap.OVERLAPS_KEY not in quiet.kind_state  # no tenant known yet
    turn = _turn(full=True, mirror=MIRROR, kind_state={source_covering.TENANT_STATE: TENANT})
    await overlap.after_turn(PERSON, {}, turn, deadline=0.0)
    assert turn.kind_state[overlap.OVERLAPS_KEY] == {
        "sid-docs": 7,
        "sid-teams": 3,
        "sid-ledger": 0,
    }
    assert world.inserted == [] and world.registry_reads == 1


@pytest.mark.parametrize(
    ("registrations", "counts"),
    [([LEDGER], {"sid-ledger": 0}), ([], {})],
    ids=["read_by_its_cover", "none"],
)
async def test_a_connected_turn_counts_against_the_registrations_its_cover_read(
    world: _World, registrations: list[KnowledgeSource], counts: dict[str, int]
) -> None:
    """Fails when the count reads the org's shared-source registry again after the cover
    read it, or sends a statement when the cover found no registration."""
    turn = _turn(
        full=True,
        mirror=MIRROR,
        kind_state={source_covering.TENANT_STATE: TENANT},
        registrations=registrations,
    )
    await overlap.after_turn(PERSON, {}, turn, deadline=0.0)
    assert turn.kind_state[overlap.OVERLAPS_KEY] == counts
    assert world.registry_reads == 0
    assert len(world.counted) == len(counts)


async def test_inspect_names_only_active_registrations_the_caller_reads(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    gone = dataclasses.replace(LEDGER, source_id="sid-gone", active=False)

    async def latest_by_id(org: str, ids: list[str]) -> list[KnowledgeSource]:
        return [s for s in [WIKI, TEAMS, LEDGER, gone] if s.source_id in ids]

    async def readable(org: str, namespaces: list[str], *, unverified: str) -> list[str]:
        return [ns for ns in namespaces if ns != "finance"]

    monkeypatch.setattr(source_store, "latest_by_id", latest_by_id)
    monkeypatch.setattr(authz, "readable_among", readable)
    detail = {overlap.OVERLAPS_KEY: {"sid-teams": 3, "sid-ledger": 9, "sid-gone": 4, "x": "y"}}
    shown = await overlap.shown(WIKI, detail, figures=True)
    assert shown is not None
    assert [(o.namespace, o.name, o.items) for o in shown] == [
        ("", "", 9),
        ("support", "teams", 3),
    ]
    assert await overlap.shown(WIKI, {}, figures=True) is None


async def test_a_count_against_copies_read_per_item_goes_to_a_caller_shown_their_figures(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a reader below platform admin is shown how many items a registration
    whose copies are read per item also holds: a count of copies some readers of its
    namespace may not read."""

    async def latest_by_id(org: str, ids: list[str]) -> list[KnowledgeSource]:
        return [s for s in [TEAMS, LEDGER] if s.source_id in ids]

    async def readable(org: str, namespaces: list[str], *, unverified: str) -> list[str]:
        return namespaces

    monkeypatch.setattr(source_store, "latest_by_id", latest_by_id)
    monkeypatch.setattr(authz, "readable_among", readable)
    detail = {overlap.OVERLAPS_KEY: {"sid-teams": 3, "sid-ledger": 9}}
    reader = await overlap.shown(WIKI, detail, figures=False)
    assert reader is not None and [(o.name, o.items) for o in reader] == [("ledger", 9)]
    admin = await overlap.shown(WIKI, detail, figures=True)
    assert admin is not None and [(o.name, o.items) for o in admin] == [
        ("ledger", 9),
        ("teams", 3),
    ]
