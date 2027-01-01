"""knowledge.source.consolidate over fakes of its reads and writes: what a dry run lists
(who loses reach and who is named, the grants that keep it, the items only a retiring copy
holds and who is told their names, the rows carrying a copy no survivor's stands in for),
the hash a confirm needs and the outcomes it covers, what a confirm reads before its hash
matches and under the tenant's lease, what a confirm does for each outcome and that a
confirm sent again after a crash redoes nothing a step finished, the refusals of a registration
Duplicates does not list, of an extension that cannot be made, of copies that cannot be
found and of labelled rows no label entry can carry over, and the readiness rule that
blocks a survivor."""

from __future__ import annotations

import asyncio
import contextlib
import json
from collections.abc import AsyncIterator
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import Any, cast

import pytest

from server.auth import authz, fail_closed, sharing
from server.cli import journal_replay
from server.core import diagnostics, governance_journal, leases, request_work
from server.core.errors import AuthInsufficientError, BackendUnavailableError, LoomServerError
from server.core.label_scope import ItemRef, ItemsChecked
from server.identity.api.models_grants import GrantRenewalPreview
from server.identity.app import collection_readers
from server.knowledge.api.models_sources import (
    KnowledgeSourceConsolidateInput,
    KnowledgeSourceConsolidateOutput,
)
from server.knowledge.app import (
    collection_wide_ack,
    consolidate,
    copy_freshness,
    document_rules,
    document_state,
    item_check,
    mirrors,
    source_covering,
    sources,
)
from server.knowledge.app.document_state import HeadFacts
from server.knowledge.domain.sources import KnowledgeSource
from server.knowledge.store import catalog as catalog_store
from server.knowledge.store import documents
from server.knowledge.store import sources as store
from server.memory.app import decision_lineage, labels
from server.memory.domain.lineage import EXTRACTOR_AGENT, LineageEdge
from server.memory.store import decision_sources as lineage_store
from server.observability import degradations
from server.operations.base import Role

# The gate the `world` fixture replaces: the cases that fake `row_reach` run it.
_READABLE_AMONG = authz.readable_among

ORG = "acme"
SURVIVOR = "col-company"
TEAM = "col-team"
OPS = "col-ops"
MIRROR = "acl-team"
TENANT = "notion:ws1"
TEAM_COPIES = f"source:wiki@{TEAM}"  # the retiring registration's copies, collection-wide


def _clocks(at: datetime | None, state: str = "current") -> str:
    """A clocks row's body whose permission clock was last read `at`, with a one-hour
    bound; every other clock does not apply."""
    clock = {"at": at.isoformat() if at else None, "bound_s": 3600, "state": state}
    other = {"at": None, "bound_s": 0, "state": "not_applicable"}
    names = ("content", "permissions", "discoverability", "deletion")
    return json.dumps({"clocks": {n: clock if n == "permissions" else other for n in names}})


def _per_item(world: World, *namespaces: str) -> list[KnowledgeSource]:
    """The registrations of `namespaces` read per item, their copies in the mirror, which
    no registry row names."""
    for ns in namespaces:
        world.rows[(ns, "wiki")] = replace(world.rows[(ns, "wiki")], access="observed")
    return [world.rows[(ns, "wiki")] for ns in namespaces]


def _src(namespace: str, name: str, **over: Any) -> KnowledgeSource:
    base: dict[str, Any] = {
        "org": ORG,
        "namespace": namespace,
        "name": name,
        "kind": "notion",
        "source_id": f"id-{namespace}-{name}",
        "tenant_key": TENANT,
        "credential_mode": "shared",
    }
    return KnowledgeSource(**(base | over))


@dataclass
class World:
    """The registrations, the items each copy set holds, who reads each namespace, the
    grants on each lineage, and every write the op made."""

    rows: dict[tuple[str, str], KnowledgeSource] = field(default_factory=dict)
    held: dict[str, set[str]] = field(default_factory=dict)  # copy tag -> item addresses
    readers: dict[str, frozenset[str]] = field(default_factory=dict)
    grants: list[tuple[str, str, int]] = field(default_factory=list)
    members: dict[str, list[str]] = field(default_factory=dict)
    admitted: set[str] = field(default_factory=set)
    admins_of: set[str] = field(default_factory=lambda: {SURVIVOR, TEAM})
    lines: dict[str, list[str]] = field(default_factory=lambda: {TEAM: [TEAM, SURVIVOR]})
    hidden: set[str] = field(default_factory=set)  # collections the caller may not list
    under: list[str] = field(default_factory=lambda: [TEAM])  # those under the survivor's
    unread: set[str] = field(default_factory=set)  # namespaces the gate refuses the caller
    withheld: set[str] = field(default_factory=set)  # stored addresses past a source's bound
    label_hidden: set[str] = field(default_factory=set)  # those the label condition hides
    homes: dict[str, str] = field(default_factory=dict)  # namespace -> its one live mirror
    others: list[KnowledgeSource] = field(default_factory=list)
    clocks: str = field(default_factory=lambda: _clocks(datetime.now(UTC)))
    labelled: set[str] = field(default_factory=set)  # stored addresses labelled rows carry
    left: bool = False  # whether a label re-point leaves a row behind
    public: set[str] = field(default_factory=set)  # namespaces a public grant opens
    wide: dict[str, int] = field(default_factory=dict)  # everyone's namespaces: the others
    private_writes: list[str] = field(default_factory=list)  # writes run as private work
    journal: list[governance_journal.Change] = field(default_factory=list)
    repointed: list[dict[Any, Any]] = field(default_factory=list)
    labels_repointed: list[dict[ItemRef, ItemRef]] = field(default_factory=list)
    removed: list[str] = field(default_factory=list)
    updated: list[list[dict[str, Any]]] = field(default_factory=list)
    kept: list[tuple[str, str]] = field(default_factory=list)
    # (read, copy set) of each read of the copies, the item check, the labelled rows and
    # the decision tally, in order
    reads: list[tuple[str, str]] = field(default_factory=list)
    grant_reads: int = 0
    person: bool = True
    marked: bool = True


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> World:
    w = World()
    w.rows[(SURVIVOR, "wiki")] = _src(SURVIVOR, "wiki")
    w.rows[(TEAM, "wiki")] = _src(TEAM, "wiki")
    w.held = {f"source:wiki@{SURVIVOR}": {"u1", "u2"}, f"source:wiki@{TEAM}": {"u1", "v1"}}
    w.readers = {SURVIVOR: frozenset({"person:ann"}), TEAM: frozenset({"person:ann", "person:bo"})}
    w.grants = [(TEAM, "group:team", 10), (SURVIVOR, "person:ann", 10)]
    w.members = {"group:team": ["person:bo", "person:ann"]}

    def tag(cs: documents.CopySet) -> str:
        return f"{cs.tag}@{cs.namespace}"

    def copy_set(src: KnowledgeSource, mirror: str) -> documents.CopySet | None:
        if src.access == "namespace":
            return documents.CopySet(src.namespace, f"source:{src.name}", "")
        if not mirror:
            return None
        return documents.CopySet(mirror, f"source-id:{src.source_id}", f"#{src.source_id}")

    async def latest_source(org: str, ns: str, name: str) -> KnowledgeSource | None:
        return w.rows.get((ns, name))

    async def single_live_mirrors(org: str, namespaces: Any) -> dict[str, str]:
        return {ns: w.homes.get(ns, MIRROR) for ns in namespaces if w.homes.get(ns, MIRROR)}

    async def held_items(org: str, cs: documents.CopySet, **_: Any) -> int:
        w.reads.append(("held_items", tag(cs)))
        return len(w.held.get(tag(cs), set()))

    async def shared_items(org: str, own: documents.CopySet, other: documents.CopySet) -> int:
        w.reads += [("shared_items", tag(own)), ("shared_items", tag(other))]
        return len(w.held.get(tag(own), set()) & w.held.get(tag(other), set()))

    async def item_addresses(
        org: str, own: documents.CopySet, other: documents.CopySet, *, after: str, limit: int
    ) -> documents.AddressPage:
        w.reads.append(("item_addresses", tag(own)))
        mine, theirs = w.held.get(tag(own), set()), w.held.get(tag(other), set())
        stored = sorted(u for u in (a + own.suffix for a in mine) if u > after)[:limit]
        page = documents.AddressPage([], [], stored[-1] if len(stored) == limit else "")
        for address in (u.removesuffix(own.suffix) for u in stored):
            (page.shared if address in theirs else page.only).append(address)
        return page

    async def served(org: str, ns: str, uris: list[str]) -> list[str]:
        return [u for u in uris if u not in w.withheld]

    async def label_hidden(org: str, ns: str, uris: list[str]) -> set[str]:
        assert w.withheld.isdisjoint(uris)
        return w.label_hidden & set(uris)

    async def source_decisions(org: str, ns: str, name: str) -> decision_lineage.SourceTally:
        w.reads.append(("source_decisions", ""))
        return decision_lineage.SourceTally(unfrozen=2, frozen=1)

    async def readers_in(
        org: str, nss: list[str], *, grants_read: Any = None
    ) -> dict[str, collection_readers.Readers]:
        assert grants_read is not None  # the plan's one read, passed along
        return {
            ns: collection_readers.Readers(
                w.readers.get(ns, frozenset()), ns in w.public, ns in w.wide, w.wide.get(ns, 0)
            )
            for ns in nss
        }

    async def lineage(org: str, ns: str) -> list[str]:
        return w.lines.get(ns, [ns])

    async def below(org: str, ns: str) -> list[str]:
        return [ns, *w.under]

    async def readable_among(org: str, nss: Any, *, unverified: str) -> list[str]:
        return [ns for ns in nss if ns not in w.unread]

    async def grants_on(org: str, places: list[str]) -> list[tuple[str, str, int]]:
        w.grant_reads += 1
        return [g for g in w.grants if g[0] in places]

    async def listed_to_caller(org: str, collections: Any) -> set[str]:
        return set(collections) - w.hidden

    async def members_by_group(org: str, groups: Any) -> dict[str, list[str]]:
        return {g: w.members[g] for g in groups if g in w.members}

    async def renew_for_grant(org: str, ns: str, subject: str, role: str, **_: Any) -> Any:
        return collection_wide_ack.GrantRenewal(renewal=GrantRenewalPreview())

    async def active_sources_in(org: str, nss: list[str]) -> list[KnowledgeSource]:
        return [s for s in w.rows.values() if s.namespace in nss and s.active]

    async def tenant_registrations(org: str, tenant: str) -> list[KnowledgeSource]:
        return [s for s in w.rows.values() if s.active and s.tenant_key == tenant] + w.others

    async def newest_clocks_of(org: str, nss: list[str], ids: list[str]) -> dict[Any, Any]:
        # The sync files a per-item source's clocks under its mirror.
        [ns], [source_id] = nss, ids
        per_item = any(
            s.source_id == source_id and s.access != "namespace" for s in w.rows.values()
        )
        filed = w.homes.get(SURVIVOR, MIRROR) if per_item else SURVIVOR
        return {(ns, source_id): (datetime.now(UTC), w.clocks)} if w.clocks and ns == filed else {}

    async def check(org: str, items: list[ItemRef]) -> ItemsChecked:
        w.reads.append(("check", ""))
        return ItemsChecked(frozenset(i for i in items if i.source_uri in w.admitted))

    async def rows_carrying_items(org: str, items: Any, limit: int) -> tuple[int, bool]:
        w.reads.append(("rows_carrying_items", ""))
        return len([i for i in items if i.source_uri in w.labelled]), False

    async def row_in_scope(org: str, ns: str, role: Any = None, **_: Any) -> bool:
        return ns in w.admins_of

    async def record(changes: Any, **_: Any) -> list[str]:
        w.journal.append(changes)
        return [changes.record_id]

    async def repoint_edges(org: str, mapping: Any, **_: Any) -> int:
        w.repointed.append(dict(mapping))
        return len(mapping)

    async def repoint_items(org: str, mapping: dict[ItemRef, ItemRef]) -> int:
        w.labels_repointed.append(dict(mapping))
        return len(mapping)

    async def repoint_left(org: str, mapping: dict[ItemRef, ItemRef]) -> bool:
        return w.left

    async def remove(input: Any) -> Any:
        if diagnostics.codes_only():
            w.private_writes.append("remove")
        w.removed.append(input.name)
        assert input.delete_documents and input.confirm == input.name
        w.rows[(input.namespace, input.name)] = replace(
            w.rows[(input.namespace, input.name)], active=False
        )

    async def update(input: Any) -> Any:
        if input.duplicate_reason is not None:
            w.kept.append((input.name, input.duplicate_reason))
        else:
            w.updated.append(input.add_items)
            row = w.rows[(input.namespace, input.name)]
            w.rows[(input.namespace, input.name)] = replace(
                row, items=[*row.items, *input.add_items]
            )

    @contextlib.asynccontextmanager
    async def cluster_lease(name: str, **_: Any) -> AsyncIterator[None]:
        yield

    def require_person(act: str, **_: Any) -> None:
        if not w.person:
            raise AuthInsufficientError("only a person", reason="person_only")

    monkeypatch.setattr(consolidate.overlap, "copy_set", copy_set)
    monkeypatch.setattr(store, "latest_source", latest_source)
    monkeypatch.setattr(store, "active_sources_in", active_sources_in)
    monkeypatch.setattr(mirrors, "single_live_mirrors", single_live_mirrors)
    monkeypatch.setattr(documents, "held_items", held_items)
    monkeypatch.setattr(documents, "shared_items", shared_items)
    monkeypatch.setattr(documents, "item_addresses", item_addresses)
    monkeypatch.setattr(copy_freshness, "served", served)
    monkeypatch.setattr(documents, "label_hidden", label_hidden)
    monkeypatch.setattr(decision_lineage, "source_decisions", source_decisions)
    monkeypatch.setattr(decision_lineage, "repoint_edges", repoint_edges)
    monkeypatch.setattr(collection_readers, "readers_in", readers_in)
    monkeypatch.setattr(collection_readers, "lineage", lineage)
    monkeypatch.setattr(collection_readers, "below", below)
    monkeypatch.setattr(collection_readers, "grants_on", grants_on)
    monkeypatch.setattr(collection_readers, "listed_to_caller", listed_to_caller)
    monkeypatch.setattr(sharing, "members_by_group", members_by_group)
    monkeypatch.setattr(collection_wide_ack, "renew_for_grant", renew_for_grant)
    monkeypatch.setattr(source_covering, "tenant_registrations", tenant_registrations)
    monkeypatch.setattr(catalog_store, "newest_clocks_of", newest_clocks_of)
    monkeypatch.setattr(item_check, "check", check)
    monkeypatch.setattr(labels, "rows_carrying_items", rows_carrying_items)
    monkeypatch.setattr(labels, "repoint_items", repoint_items)
    monkeypatch.setattr(labels, "repoint_left", repoint_left)
    monkeypatch.setattr(authz, "row_in_scope", row_in_scope)
    monkeypatch.setattr(authz, "readable_among", readable_among)
    monkeypatch.setattr(authz, "org_reach", lambda auth, org: True)
    monkeypatch.setattr(governance_journal, "record", record)
    monkeypatch.setattr(sources, "handle_knowledge_source_remove", remove)
    monkeypatch.setattr(sources, "handle_knowledge_source_update", update)
    monkeypatch.setattr(leases, "cluster_lease", cluster_lease)
    monkeypatch.setattr(document_rules, "require_person", require_person)
    monkeypatch.setattr(request_work, "mark_mirrored", lambda: w.marked)
    monkeypatch.setattr(consolidate, "writer_actor", lambda: "person:host")
    return w


def _call(**over: Any) -> KnowledgeSourceConsolidateOutput:
    body: dict[str, Any] = {
        "org": ORG,
        "survivor": {"namespace": SURVIVOR, "name": "wiki"},
        "retiring": [{"namespace": TEAM, "name": "wiki"}],
    } | over
    return asyncio.run(
        consolidate.handle_knowledge_source_consolidate(KnowledgeSourceConsolidateInput(**body))
    )


def _refused(**over: Any) -> LoomServerError:
    with pytest.raises(LoomServerError) as refused:
        _call(**over)
    return refused.value


def test_a_dry_run_lists_who_loses_reach_and_the_grant_that_keeps_it(world: World) -> None:
    world.rows[(TEAM, "notes")] = _src(TEAM, "notes", tenant_key="notion:ws2")
    world.held[f"source:notes@{TEAM}"] = {"n1", "n2", "n3"}
    out = _call()
    assert out.dry_run and out.losing_reach == ["person:bo"] and not out.losing_reach_truncated
    assert out.losing_reach_count == 1
    [offer] = out.offers
    assert (offer.namespace, offer.subject, offer.role, offer.keeps) == (
        SURVIVOR,
        "group:team",
        "viewer",
        1,
    )
    # The grant opens another source under the survivor, never one the confirm retires.
    assert [(o.namespace, o.name, o.items) for o in offer.opens] == [(TEAM, "notes", 3)]
    [retiring] = out.retiring
    assert (retiring.items, retiring.shared, retiring.only_here) == (2, 1, 1)
    assert retiring.only_here_named == ["v1"] and retiring.outcome == "retire"
    assert (retiring.decisions, retiring.decisions_kept) == (3, 1)
    assert len(out.preview_sha256) == 64
    assert world.journal == [] and world.removed == [] and world.repointed == []
    assert world.grant_reads == 1  # the lineage grants, read once for the whole plan


def test_a_parent_the_caller_cannot_list_names_no_one_it_admits(world: World) -> None:
    """Fails when the dry run names a person, or offers a subject, that only a grant on a
    collection above the retiring one admits where the caller holds no viewer, or does not
    say more lose reach than it names."""
    world.lines[TEAM] = [TEAM, "col-parent"]
    world.grants.append(("col-parent", "person:cy", 10))
    world.readers[TEAM] = frozenset({"person:ann", "person:bo", "person:cy"})
    world.hidden = {"col-parent"}
    out = _call()
    assert out.losing_reach == ["person:bo"] and out.losing_reach_truncated
    assert out.losing_reach_count == 2  # the person only the hidden grant admits is counted
    assert [o.subject for o in out.offers] == ["group:team"]
    world.hidden = set()
    out = _call()
    assert out.losing_reach == ["person:bo", "person:cy"] and not out.losing_reach_truncated
    assert [o.subject for o in out.offers] == ["group:team", "person:cy"]


def test_everyone_and_a_public_grant_on_a_retiring_copy_lose_reach(world: World) -> None:
    """Fails when the dry run says no one loses reach while a public grant opens a
    retiring copy and not the survivor, or counts everyone losing reach as one person
    rather than the org's people who would not read the survivor."""
    world.readers[SURVIVOR] = world.readers[TEAM]
    world.public = {TEAM}
    out = _call()
    assert (out.losing_reach, out.losing_reach_count, out.offers) == (["public"], 0, [])
    world.readers[SURVIVOR] = frozenset({"person:ann"})
    world.grants.append((TEAM, "everyone", 10))
    world.wide = {TEAM: 5}
    out = _call()
    assert out.losing_reach == ["everyone", "person:bo", "public"]
    assert out.losing_reach_count == 6  # ann, bo and 5 others read it; ann reads the survivor


def test_a_grant_on_the_survivor_leaves_no_one_losing_reach(world: World) -> None:
    before = _call().preview_sha256
    world.grants.append((SURVIVOR, "group:team", 10))
    world.readers[SURVIVOR] = frozenset({"person:ann", "person:bo"})
    out = _call()
    assert out.losing_reach == [] and out.offers == []
    assert out.preview_sha256 != before  # the grant is in the hash


def test_a_kept_registration_keeps_its_readers_and_an_offer_opens_it(world: World) -> None:
    """Fails when the dry run counts the readers of a registration it keeps with a reason,
    or extends, as losing reach and offers them a grant on the survivor, or leaves such a
    registration, which stays, out of what an offered grant opens."""
    kept = _call(keep_reason="read by support only")
    assert kept.retiring[0].outcome == "keep"
    assert (kept.losing_reach, kept.losing_reach_count, kept.offers) == ([], 0, [])
    p1, p2 = {"type": "page", "id": "p1"}, {"type": "page", "id": "p2"}
    world.rows[(SURVIVOR, "wiki")] = replace(world.rows[(SURVIVOR, "wiki")], items=[p1])
    world.rows[(TEAM, "wiki")] = replace(world.rows[(TEAM, "wiki")], items=[p2])
    extended = _call(extend=True)
    assert extended.retiring[0].outcome == "extend"
    assert (extended.losing_reach, extended.offers) == ([], [])
    # Beside it, a registration that retires: its reader loses reach, and the grant that
    # keeps them opens the kept registration under the survivor.
    world.rows[(OPS, "wiki")] = _src(OPS, "wiki")
    world.held[f"source:wiki@{OPS}"] = {"u1"}
    world.readers[OPS] = frozenset({"person:cy"})
    world.grants.append((OPS, "person:cy", 10))
    world.admins_of.add(OPS)
    both = [{"namespace": TEAM, "name": "wiki"}, {"namespace": OPS, "name": "wiki"}]
    out = _call(retiring=both, keep_reason="read by support only")
    assert [r.outcome for r in out.retiring] == ["keep", "retire"]
    assert (out.losing_reach, out.losing_reach_count) == (["person:cy"], 1)
    [offer] = out.offers
    assert offer.subject == "person:cy"
    assert [(o.namespace, o.name, o.items) for o in offer.opens] == [(TEAM, "wiki", 2)]


def test_an_offer_opens_no_source_of_a_collection_its_caller_does_not_read(world: World) -> None:
    """Fails when the dry run lists, under an offered grant, a source of a collection under
    the survivor's that the gate refuses its caller, counts that source's items, or says
    the grant opens more sources than listed on its account."""
    world.under.append(OPS)
    world.rows[(OPS, "notes")] = _src(OPS, "notes", tenant_key="notion:ws2")
    world.held[f"source:notes@{OPS}"] = {"n1"}
    world.unread.add(OPS)
    [offer] = _call().offers
    assert (offer.opens, offer.opens_truncated) == ([], False)
    assert ("held_items", f"source:notes@{OPS}") not in world.reads
    world.unread.clear()  # the same source, in a collection the caller reads
    [offer] = _call().offers
    assert [(o.namespace, o.name, o.items) for o in offer.opens] == [(OPS, "notes", 1)]


def test_an_offer_opens_only_a_source_every_reader_of_its_namespace_reads(world: World) -> None:
    """Fails when the dry run lists, under an offered grant, a source read per item or a
    person's connected one, or counts its copies: a grant opens of them only what each
    item's list admits, and their count is a figure a namespace's admin is not shown."""
    drive = _src(TEAM, "drive", kind="gdrive", tenant_key="gdrive:d1", access="observed")
    # A person's connected source is stored mirrored: its copies live in the mirror too.
    # Its row is the one its add writes: the account's connection and no tenant key, which
    # its sync state holds.
    mine = _src(
        TEAM,
        "mine",
        tenant_key="",
        access="mirrored",
        credential_mode="connected",
        owner_subject="ann",
        connection_id="conn-ann",
        mine_decisions=False,
        created_by="ann",
    )
    world.rows[(TEAM, "drive")], world.rows[(TEAM, "mine")] = drive, mine
    world.held[f"source-id:{drive.source_id}@{MIRROR}"] = {"d1", "d2"}
    world.held[f"source-id:{mine.source_id}@{MIRROR}"] = {"m1"}
    world.rows[(TEAM, "notes")] = _src(TEAM, "notes", tenant_key="notion:ws2")
    world.held[f"source:notes@{TEAM}"] = {"n1", "n2", "n3"}
    [offer] = _call().offers
    assert [(o.namespace, o.name, o.items) for o in offer.opens] == [(TEAM, "notes", 3)]
    counted = {tag for read, tag in world.reads if read == "held_items"}
    assert counted.isdisjoint({f"source-id:{s.source_id}@{MIRROR}" for s in (drive, mine)})


@pytest.mark.parametrize(("listable", "truncated"), [(20, False), (21, True)])
def test_an_offer_bounds_and_counts_only_the_sources_it_may_list(
    world: World, listable: int, truncated: bool
) -> None:
    """Fails when a source the offer leaves out, one of a collection its caller does not
    read or one read per item, takes one of its 20 rows or counts toward
    `opens_truncated`, or when a 21st source it may list does not set the flag: both
    sources left out sort before every one listed."""
    world.under.append(OPS)
    world.unread.add(OPS)
    world.rows[(OPS, "notes")] = _src(OPS, "notes", tenant_key="notion:ws2")
    world.rows[(TEAM, "drive")] = _src(
        TEAM, "drive", kind="gdrive", tenant_key="gdrive:d1", access="observed"
    )
    names = [f"s{n:02d}" for n in range(listable)]
    for name in names:
        world.rows[(TEAM, name)] = _src(TEAM, name, tenant_key=f"notion:{name}")
        world.held[f"source:{name}@{TEAM}"] = {"a"}
    [offer] = _call().offers
    assert offer.opens_truncated is truncated
    assert [(o.namespace, o.name, o.items) for o in offer.opens] == [
        (TEAM, name, 1) for name in names[:20]
    ]


def test_an_offer_asks_viewer_on_each_namespace_and_notes_one_it_could_not_verify(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the dry run asks another role than viewer on a namespace holding a
    source an offered grant opens, lists a source of a namespace whose grant could not be
    verified, or answers without `identity: source_opens_unverified` in `degraded`."""
    world.under.append(OPS)
    world.rows[(OPS, "notes")] = _src(OPS, "notes", tenant_key="notion:ws2")
    world.rows[(TEAM, "notes")] = _src(TEAM, "notes", tenant_key="notion:ws3")
    world.held[f"source:notes@{TEAM}"] = {"n1"}
    asked: list[tuple[str, Role]] = []

    async def row_reach(org: str, ns: str, role: Role = Role.VIEWER) -> bool | None:
        asked.append((ns, role))
        return None if ns == OPS else True

    monkeypatch.setattr(authz, "readable_among", _READABLE_AMONG)
    monkeypatch.setattr(authz, "row_reach", row_reach)
    degradations.begin()
    out = _call()
    [offer] = out.offers
    assert sorted(asked) == [(OPS, Role.VIEWER), (TEAM, Role.VIEWER)]
    assert [(o.namespace, o.name, o.items) for o in offer.opens] == [(TEAM, "notes", 1)]
    assert degradations.on_response(out.model_dump())["degraded"] == [
        "identity: source_opens_unverified"
    ]


def test_an_offer_names_no_collection_its_caller_is_refused_and_notes_nothing(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the answer to a dry run whose survivor has a collection under it that its
    caller is refused viewer on names that collection, lists or counts a source of it, or
    notes the refusal in `degraded`: `authz.readable_among` leaves a refused namespace out
    and notes only one whose grant could not be verified."""
    world.under.append(OPS)
    world.rows[(OPS, "notes")] = _src(OPS, "notes", tenant_key="notion:ws2")
    world.held[f"source:notes@{OPS}"] = {"n1"}
    world.rows[(TEAM, "notes")] = _src(TEAM, "notes", tenant_key="notion:ws3")
    world.held[f"source:notes@{TEAM}"] = {"n1", "n2"}

    async def row_reach(org: str, ns: str, role: Role = Role.VIEWER) -> bool | None:
        return ns != OPS  # a verified refusal, never None

    monkeypatch.setattr(authz, "readable_among", _READABLE_AMONG)
    monkeypatch.setattr(authz, "row_reach", row_reach)
    degradations.begin()
    out = _call()
    [offer] = out.offers
    assert [(o.namespace, o.name, o.items) for o in offer.opens] == [(TEAM, "notes", 2)]
    assert OPS not in out.model_dump_json()
    assert ("held_items", f"source:notes@{OPS}") not in world.reads
    assert "degraded" not in degradations.on_response(out.model_dump())


def test_a_per_item_copy_names_only_the_items_its_list_admits(world: World) -> None:
    [team] = _per_item(world, TEAM)
    world.held[f"source-id:{team.source_id}@{MIRROR}"] = {"u1", "v1", "v2"}
    world.admitted = {f"v2#{team.source_id}"}
    world.labelled = {f"v1#{team.source_id}", f"v2#{team.source_id}"}
    [retiring] = _call().retiring
    assert retiring.only_here == 2 and retiring.only_here_named == ["v2"]
    assert retiring.only_here_named_truncated and retiring.labelled_rows == 2


def test_a_collection_wide_copy_names_only_the_items_a_read_serves(world: World) -> None:
    """Fails when a dry run names an address that knowledge.source.inspect leaves out: one
    of a source withheld past its deletion bound, or of a row whose label the caller does
    not hold. Both stay in the count."""
    world.held[TEAM_COPIES] = {"u1", "v1", "v2", "v3"}
    world.withheld, world.label_hidden = {"v1"}, {"v3"}
    [retiring] = _call().retiring
    assert retiring.only_here == 3 and retiring.only_here_named == ["v2"]
    assert retiring.only_here_named_truncated


@pytest.mark.parametrize("survivor_per_item", [True, False])
def test_a_label_condition_that_could_not_verify_marks_the_dry_run_the_servers(
    world: World, monkeypatch: pytest.MonkeyPatch, survivor_per_item: bool
) -> None:
    """Fails when a dry run whose survivor's copies live in a mirror, which reads them as
    private work on a request marked as reading one, drops the mark of the label condition
    that names a collection-wide copy's items when it rests on a grant that could not be
    read (`namespace_labels._scope` notes it): the request's ledger row counts it as the
    server's failure, as on a dry run that reads no mirror."""
    if survivor_per_item:
        [survivor] = _per_item(world, SURVIVOR)
        world.held[f"source-id:{survivor.source_id}@{MIRROR}"] = world.held.pop(
            f"source:wiki@{SURVIVOR}"
        )
    world.held[TEAM_COPIES] = {"u1", "v1"}
    hidden = documents.label_hidden

    async def label_hidden(org: str, ns: str, uris: list[str]) -> set[str]:
        fail_closed.note_answered_unverified()
        return await hidden(org, ns, uris)

    monkeypatch.setattr(documents, "label_hidden", label_hidden)
    bag = request_work.RequestWork()
    with request_work.bind(bag):
        [retiring] = _call().retiring
    assert retiring.only_here_named == ["v1"] and bag.answered_unverified


def test_labelled_rows_no_label_entry_can_carry_over_refuse_the_retirement(
    world: World,
) -> None:
    """Fails when a per-item copy whose item a collection-wide survivor also holds is
    retired while a labelled or kept row carries it: no label entry names a collection-wide
    copy, so the row would be served to nobody where the survivor's readers who read the
    retiring namespace should keep it. Checked by the dry run and again, over every page,
    by the confirm."""
    [team] = _per_item(world, TEAM)
    world.held[f"source-id:{team.source_id}@{MIRROR}"] = {"u1", "v1"}
    sent = _call().preview_sha256  # no row carries u1 yet
    world.labelled = {f"u1#{team.source_id}"}
    refused = _refused()
    assert (refused.code, refused.extra["reason"]) == (
        "PRECONDITION_FAILED",
        "labels_not_repointable",
    )
    assert _refused(dry_run=False, preview_sha256=sent).extra["reason"] == "labels_not_repointable"
    assert world.journal == [] and world.removed == []
    # Kept with its reason, the registration stays and no row loses its reader.
    kept = _call(keep_reason="read by support only").retiring[0]
    assert kept.outcome == "keep"


def test_a_per_item_survivor_stands_in_for_the_copies_both_hold(world: World) -> None:
    """Fails when the rows carrying an item a per-item survivor also holds, whose label
    entries the confirm re-points, are counted as served to nobody."""
    survivor, team = _per_item(world, SURVIVOR, TEAM)
    world.held[f"source-id:{survivor.source_id}@{MIRROR}"] = {"u1"}
    world.held[f"source-id:{team.source_id}@{MIRROR}"] = {"u1", "v1", "v2"}
    world.labelled = {f"{a}#{team.source_id}" for a in ("u1", "v1", "v2")}
    [retiring] = _call().retiring
    assert (retiring.shared, retiring.only_here, retiring.labelled_rows) == (1, 2, 2)


def test_per_item_copies_on_a_request_that_reads_no_mirror_are_refused(world: World) -> None:
    _per_item(world, TEAM)
    world.marked = False
    assert _refused().code == "BACKEND_UNAVAILABLE"


def test_a_confirm_needs_the_dry_runs_hash(world: World) -> None:
    """Fails when a confirm without the dry run's hash reads any copies before it is
    refused, or one with a stale hash reads more than the counts its hash covers."""
    assert _refused(dry_run=False).extra["reason"] == "preview_required"
    assert world.reads == []
    assert _refused(dry_run=False, preview_sha256="0" * 64).extra["reason"] == "preview_changed"
    assert {read for read, _ in world.reads} == {"held_items", "shared_items"}
    assert world.journal == [] and world.removed == []


def test_an_outcome_changed_since_the_dry_run_asks_for_a_new_one(world: World) -> None:
    """Fails when a confirm retires a registration its dry run showed as extended, whose
    readers that dry run left out, once the survivor's listing holds its items: the
    outcome is in the hash, so the confirm answers preview_changed and removes nothing."""
    p1, p2 = {"type": "page", "id": "p1"}, {"type": "page", "id": "p2"}
    world.rows[(SURVIVOR, "wiki")] = replace(world.rows[(SURVIVOR, "wiki")], items=[p1])
    world.rows[(TEAM, "wiki")] = replace(world.rows[(TEAM, "wiki")], items=[p1, p2])
    dry = _call(extend=True)
    assert dry.retiring[0].outcome == "extend" and dry.losing_reach == []
    world.held[f"source:wiki@{SURVIVOR}"].add("v1")  # the survivor's next listing holds it
    refused = _refused(dry_run=False, preview_sha256=dry.preview_sha256, extend=True)
    assert refused.extra["reason"] == "preview_changed"
    assert world.journal == [] and world.removed == [] and world.updated == []
    again = _call(extend=True)
    assert again.retiring[0].outcome == "retire" and again.losing_reach == ["person:bo"]


def test_a_confirm_that_waited_on_another_skips_what_that_one_retired(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a confirm reads its registrations before it holds the tenant's lease: one
    that waited while another confirm retired a registration removes it a second time and
    records the steps again."""
    sent = _call().preview_sha256

    @contextlib.asynccontextmanager
    async def after_another(name: str, **_: Any) -> AsyncIterator[None]:
        # The confirm that held the lease first retired the registration meanwhile.
        world.rows[(TEAM, "wiki")] = replace(world.rows[(TEAM, "wiki")], active=False)
        yield

    monkeypatch.setattr(leases, "cluster_lease", after_another)
    out = _call(dry_run=False, preview_sha256=sent)
    assert [r.done for r in out.retiring] == [True]
    assert world.removed == [] and world.journal == []


def test_a_confirm_from_no_person_is_refused(world: World) -> None:
    world.person = False
    sent = _call().preview_sha256
    assert _refused(dry_run=False, preview_sha256=sent).extra["reason"] == "person_only"
    assert world.removed == []


def test_a_confirm_repoints_what_both_hold_and_retires_the_duplicate(world: World) -> None:
    sent = _call().preview_sha256
    out = _call(dry_run=False, preview_sha256=sent)
    assert [r.done for r in out.retiring] == [True] and out.preview_sha256 == ""
    assert world.repointed == [{(TEAM, "u1"): (SURVIVOR, "u1")}]
    assert world.labels_repointed == []  # a collection-wide survivor takes no item entry
    assert world.removed == ["wiki"]
    assert [c.body["step"] for c in world.journal] == ["repoint", "retire"]
    # Evidence records a restore reads and never makes again, so `loom reconcile` knows them.
    assert journal_replay.family(consolidate.JOURNAL_KIND) == "evidence"
    assert {(c.kind, c.effect) for c in world.journal} == {
        (consolidate.JOURNAL_KIND, "restrictive")
    }
    team_id = world.rows[(TEAM, "wiki")].source_id
    assert [c.record_id for c in world.journal] == [
        governance_journal.stable_record_id(consolidate.JOURNAL_KIND, f"{sent}:{team_id}:{step}")
        for step in ("repoint", "retire")
    ]
    # Sent again after a crash: the retired registration is skipped, nothing is redone.
    again = _call(dry_run=False, preview_sha256=sent)
    assert [r.done for r in again.retiring] == [True]
    assert world.removed == ["wiki"] and len(world.repointed) == 1


def test_per_item_copies_repoint_their_label_entries(world: World) -> None:
    survivor, team = _per_item(world, SURVIVOR, TEAM)
    world.held[f"source-id:{survivor.source_id}@{MIRROR}"] = {"u1"}
    world.held[f"source-id:{team.source_id}@{MIRROR}"] = {"u1"}
    sent = _call().preview_sha256
    _call(dry_run=False, preview_sha256=sent)
    old = ItemRef(MIRROR, f"u1#{team.source_id}")
    assert world.labels_repointed == [{old: ItemRef(MIRROR, f"u1#{survivor.source_id}")}]
    assert world.repointed == []  # a copy in a mirror is never mined: no decision cites it
    assert world.private_writes == []  # only the reads of the copies run as private work


def test_a_row_the_repoint_left_keeps_the_registration_until_a_resend(world: World) -> None:
    """Fails when a registration is retired while a live row still carries one of its
    copies that the re-point moves, as one does whose head another write moved: the row
    would be served to nobody, and a resend skips a retired registration."""
    survivor, team = _per_item(world, SURVIVOR, TEAM)
    world.held[f"source-id:{survivor.source_id}@{MIRROR}"] = {"u1"}
    world.held[f"source-id:{team.source_id}@{MIRROR}"] = {"u1"}
    sent = _call().preview_sha256
    world.left = True
    refused = _refused(dry_run=False, preview_sha256=sent)
    assert (refused.code, refused.extra["reason"]) == ("OVERLOADED", "labels_moving")
    assert refused.extra["retryable"] is True
    assert world.removed == [] and [c.body["step"] for c in world.journal] == ["repoint"]
    world.left = False
    assert _call(dry_run=False, preview_sha256=sent).retiring[0].done
    assert world.removed == ["wiki"] and len(world.labels_repointed) == 2


def test_only_a_held_lease_answers_that_another_consolidation_runs(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a confirm whose tenant lease another holds is not answered OVERLOADED, or
    when a LeaseBusy a step raises once the lease is held, such as a removal's, is answered
    as another consolidation running."""
    sent = _call().preview_sha256

    @contextlib.asynccontextmanager
    async def held(name: str, **_: Any) -> AsyncIterator[None]:
        raise leases.LeaseBusy(name)
        yield  # pragma: no cover — a generator for asynccontextmanager

    async def remove(input: Any) -> Any:
        raise leases.LeaseBusy("sources")

    with monkeypatch.context() as patched:
        patched.setattr(leases, "cluster_lease", held)
        assert _refused(dry_run=False, preview_sha256=sent).code == "OVERLOADED"
    assert world.journal == [] and world.removed == []
    monkeypatch.setattr(sources, "handle_knowledge_source_remove", remove)
    with pytest.raises(leases.LeaseBusy):
        _call(dry_run=False, preview_sha256=sent)


def test_a_kept_registration_records_its_reason_and_stays(world: World) -> None:
    """Fails when the reason is stored other than through knowledge.source.update, its one
    write path, or the registration is removed."""
    sent = _call(keep_reason="a second permission path").preview_sha256
    out = _call(dry_run=False, preview_sha256=sent, keep_reason="a second permission path")
    assert out.retiring[0].outcome == "keep" and out.retiring[0].done
    assert world.kept == [("wiki", "a second permission path")] and world.removed == []


def test_an_extension_adds_the_retiring_items_and_leaves_it(world: World) -> None:
    world.rows[(SURVIVOR, "wiki")] = replace(
        world.rows[(SURVIVOR, "wiki")], items=[{"type": "page", "id": "p1"}]
    )
    world.rows[(TEAM, "wiki")] = replace(
        world.rows[(TEAM, "wiki")],
        items=[{"type": "page", "id": "p1"}, {"type": "page", "id": "p2"}],
    )
    sent = _call(extend=True).preview_sha256
    out = _call(dry_run=False, preview_sha256=sent, extend=True)
    assert out.retiring[0].outcome == "extend" and not out.retiring[0].done
    assert world.updated == [[{"type": "page", "id": "p2"}]] and world.removed == []


def test_a_confirm_sent_again_after_its_extension_ran_reaches_the_next_registration(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a confirm sent again after its extend step ran refuses not_extendable,
    since the survivor's list then names every entry of the extended registration's, so
    the registration whose step failed is never retired; or when the resend extends the
    survivor again or records the step under another id."""
    p1, p2 = {"type": "page", "id": "p1"}, {"type": "page", "id": "p2"}
    world.rows[(SURVIVOR, "wiki")] = replace(world.rows[(SURVIVOR, "wiki")], items=[p1])
    world.rows[(TEAM, "wiki")] = replace(world.rows[(TEAM, "wiki")], items=[p1, p2])
    world.rows[(TEAM, "docs")] = _src(TEAM, "docs")
    world.held[f"source:docs@{TEAM}"] = {"u1"}  # nothing only it holds: it retires
    both = [{"namespace": TEAM, "name": "wiki"}, {"namespace": TEAM, "name": "docs"}]
    sent = _call(retiring=both, extend=True).preview_sha256
    removal = sources.handle_knowledge_source_remove

    async def failing(input: Any) -> Any:
        raise BackendUnavailableError("the store is unavailable")

    monkeypatch.setattr(sources, "handle_knowledge_source_remove", failing)
    with pytest.raises(BackendUnavailableError):
        _call(dry_run=False, preview_sha256=sent, retiring=both, extend=True)
    assert world.updated == [[p2]] and world.removed == []
    monkeypatch.setattr(sources, "handle_knowledge_source_remove", removal)
    out = _call(dry_run=False, preview_sha256=sent, retiring=both, extend=True)
    assert [(r.outcome, r.done) for r in out.retiring] == [("extend", False), ("retire", True)]
    assert world.updated == [[p2]] and world.removed == ["docs"]
    extends = [c.record_id for c in world.journal if c.body["step"] == "extend"]
    assert len(extends) == 2 and len(set(extends)) == 1
    # A dry run still refuses it: an extension adds nothing there.
    assert _refused(retiring=both[:1], extend=True).extra["reason"] == "not_extendable"


def test_an_extension_where_no_item_list_is_read_is_refused(world: World) -> None:
    """Fails when `extend` for a registration whose items the survivor cannot take quietly
    retires it with them instead of refusing."""
    refused = _refused(extend=True)
    assert (refused.code, refused.extra["reason"]) == ("BAD_CONFIG", "not_extendable")
    assert world.journal == [] and world.removed == []


def test_an_extension_that_adds_no_entry_is_refused(world: World) -> None:
    """Fails when `extend` is offered or confirmed for a registration whose item list the
    survivor's names whole already: no entry is added, so the registration would stay with
    outcome `extend` at every consolidation after."""
    page = [{"type": "page", "id": "p1"}]
    world.rows[(SURVIVOR, "wiki")] = replace(world.rows[(SURVIVOR, "wiki")], items=page)
    world.rows[(TEAM, "wiki")] = replace(world.rows[(TEAM, "wiki")], items=page)
    assert _call().retiring[0].extendable is False
    assert _refused(extend=True).extra["reason"] == "not_extendable"
    assert world.updated == [] and world.removed == []


def test_a_per_item_registration_whose_copies_cannot_be_found_is_refused(world: World) -> None:
    """Fails when a registration read per item whose namespace has no single live mirror is
    previewed or retired without the re-point its copies need."""
    _per_item(world, TEAM)
    world.homes[TEAM] = ""
    refused = _refused()
    assert (refused.code, refused.extra["reason"]) == ("PRECONDITION_FAILED", "copies_unresolved")
    assert world.removed == []


def test_a_registration_duplicates_does_not_list_is_refused(world: World) -> None:
    """Fails when two chat registrations of one team, each reading the channels it names,
    are consolidated."""
    for ns in (SURVIVOR, TEAM):
        world.rows[(ns, "wiki")] = replace(
            world.rows[(ns, "wiki")], kind="slack", tenant_key="slack:T1"
        )
    assert _refused().extra["reason"] == "not_central"


def _retiring_copies_read(world: World) -> bool:
    """Whether any read reached the retiring registration's copies."""
    return any(copies == TEAM_COPIES for _, copies in world.reads)


def test_more_than_one_copy_per_item_blocks_the_survivor(world: World) -> None:
    """Fails when a survivor whose items are stored more than the bound times per item is
    taken, or is refused only after the retiring registration's copies are read."""
    world.others = [_src("other", "wiki")]
    world.held["source:wiki@other"] = {"u1"}
    refused = _refused()
    assert refused.code == "PRECONDITION_FAILED"
    assert refused.extra["reason"] == "consolidation_blocked"
    assert refused.extra["measure"] == "copies_per_item"
    assert not _retiring_copies_read(world)
    world.others = [_src("other", "wiki", duplicate_reason="segmentation")]
    assert _call().dry_run  # a kept registration with its reason is reported apart


def test_every_other_registration_counts_against_the_survivor(world: World) -> None:
    """Fails when the readiness check stops counting after some number of the tenant's
    other registrations, or counts as nothing one whose copies it cannot find."""
    world.others = [_src(f"other-{i:02d}", "wiki") for i in range(30)]
    world.held["source:wiki@other-29"] = {"u1", "u2"}
    assert _refused().extra["measure"] == "copies_per_item"
    world.held.pop("source:wiki@other-29")
    world.others.append(_src("other-mirrored", "wiki", access="observed"))
    world.homes["other-mirrored"] = ""
    refused = _refused()
    assert (refused.extra["reason"], refused.extra["measure"]) == (
        "consolidation_blocked",
        "copies_per_item",
    )


def test_a_permission_lag_past_its_bound_for_a_week_blocks_the_survivor(world: World) -> None:
    _per_item(world, SURVIVOR)
    world.clocks = _clocks(datetime.now(UTC) - timedelta(days=9), "withheld")
    assert _refused().extra["measure"] == "permission_lag"
    assert not _retiring_copies_read(world)  # the readiness is checked first


def test_a_permission_clock_not_known_blocks_a_per_item_survivor(world: World) -> None:
    """Fails when a survivor read per item whose permission clock was never computed, or
    cannot be read, is taken as ready; a collection-wide survivor keeps no such clock."""
    world.clocks = ""
    assert _call().dry_run
    _per_item(world, SURVIVOR)
    assert _refused().extra["measure"] == "permission_lag"
    world.clocks = "{}"
    assert _refused().extra["measure"] == "permission_lag"


def test_a_registration_of_another_tenant_is_refused(world: World) -> None:
    world.rows[(TEAM, "wiki")] = replace(world.rows[(TEAM, "wiki")], tenant_key="notion:ws2")
    assert _refused().extra["reason"] == "not_same_tenant"


def test_a_namespace_the_caller_does_not_administer_answers_as_missing(world: World) -> None:
    world.admins_of = {SURVIVOR}
    assert _refused().to_detail()["code"] == "SOURCE_NOT_FOUND"


def test_extend_and_keep_reason_are_not_sent_together(world: World) -> None:
    assert _refused(extend=True, keep_reason="x").code == "VALIDATION_FAILED"


def _edge(doc_ns: str, uri: str, **over: Any) -> LineageEdge:
    edge = LineageEdge(
        org=ORG,
        key=(TEAM, EXTRACTOR_AGENT, "-", "-", "k1"),
        doc_namespace=doc_ns,
        source_uri=uri,
        memory_id="00000000-0000-0000-0000-000000000001",
        section="",
        doc_revision=1,
        origin="meeting",
        item_type="",
        item_time=None,
        quotes=(),
        outcome_quote_sha256="",
        check_flags=(),
        state="live",
        cause="",
        kept_by="",
        pass_id="",
        source_name="wiki",
        version=7,
    )
    return replace(edge, **over)


def test_a_repoint_cites_the_survivors_copy_once(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when a decision citing a retiring copy gains no edge at the survivor's copy,
    or gains a second one when the call runs again."""
    stored = [_edge(TEAM, "u1"), _edge(TEAM, "u2", state="deleted")]
    written: list[LineageEdge] = []

    async def edges_of_documents(org: str, doc_ns: str, uris: list[str]) -> list[LineageEdge]:
        return [e for e in stored if e.address[0] == doc_ns and e.source_uri in uris]

    async def edges_of_decisions(org: str, keys: list[Any]) -> dict[Any, list[LineageEdge]]:
        return {k: [e for e in stored if e.key == k] for k in keys}

    async def head_facts(org: str, ns: str, uris: Any) -> dict[str, Any]:
        head = HeadFacts(5, False, None, "-", "d1", 4, {}, ())
        return dict.fromkeys(uris, head)

    async def write_edges(edges: list[LineageEdge], **_: Any) -> None:
        written.extend(edges)
        stored.extend(edges)

    monkeypatch.setattr(lineage_store, "edges_of_documents", edges_of_documents)
    monkeypatch.setattr(lineage_store, "edges_of_decisions", edges_of_decisions)
    monkeypatch.setattr(lineage_store, "write_edges", write_edges)
    monkeypatch.setattr(document_state, "head_facts", head_facts)
    mapping = {(TEAM, "u1"): (SURVIVOR, "u1"), (TEAM, "u2"): (SURVIVOR, "u2")}

    def run() -> int:
        return asyncio.run(
            decision_lineage.repoint_edges(
                ORG, mapping, source_name="handbook", pass_id="consolidation:id-1"
            )
        )

    assert run() == 1
    [edge] = written
    assert edge.address == (SURVIVOR, "u1") and edge.key == stored[0].key
    assert (edge.doc_revision, edge.source_name, edge.pass_id) == (
        4,
        "handbook",
        "consolidation:id-1",
    )
    assert edge.state == "live" and edge.version == 0
    assert run() == 0 and len(written) == 1


def test_a_page_of_addresses_reads_the_other_set_only_at_its_own() -> None:
    """Fails when a page of one copy set's items reads the other set at other than the
    page's addresses with the other's suffix, splits them by other than whether the other
    set holds each, or asks for another page after a short one."""

    class _CH:
        def __init__(self) -> None:
            self.calls: list[dict[str, Any]] = []

        async def query_all(self, sql: str, params: dict[str, Any], **_: Any) -> list[Any]:
            self.calls.append(params)
            if "ORDER BY source_uri LIMIT" in sql:
                return [{"source_uri": u} for u in ("a#s1", "b#s1")][: params["limit"]]
            return [{"source_uri": "a"}]

    own = documents.CopySet(MIRROR, "source-id:s1", "#s1")
    other = documents.CopySet(SURVIVOR, "source:wiki", "")
    ch = _CH()

    def read(limit: int) -> documents.AddressPage:
        return asyncio.run(
            documents.item_addresses(ORG, own, other, after="", limit=limit, ch=cast(Any, ch))
        )

    assert read(2) == documents.AddressPage(["a"], ["b"], "b#s1")
    assert (ch.calls[1]["ns"], ch.calls[1]["uris"]) == (SURVIVOR, ["a", "b"])
    assert read(3).after == ""  # a short page is the last
