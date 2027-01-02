"""Resolving entity addresses: an address's own key or a record's declared alias reaches
its record exactly, a lookup alias reaches it as verified, several records tie (one key
held in two namespaces included; at most TARGETS_MAX, a cut noted) and none leaves it
unresolved, whatever the number of records a batch reaches, the key read binding each
kind's namespaces and keys apart; only namespaces of the kind the caller may read are
bound into the reads, one whose grant cannot be checked is left out and noted, none with
sign-in on and no caller bound; an address's alias rows are bounded per address and a cut
is noted; and a record describes itself with the records of its namespace joined to it by
a verified key, however many hold another record's keys, in one read per kind.

A mention resolves as a decision alias answers alone, holders of one verified key from
distinct origins join strongly and others stay leads, a `same` decision keeps one record,
a tie within one namespace is broken by the kind's tie rule (the mentioning item's facet,
then recency) and never across namespaces, a tie the rule does not break names only the
leads the rule keeps, narrowed before the bound cuts it, a name-only mention is
`suggested` only where the caller reads an open suggestion, no decision or suggestion is
read before the fleet runs their migration, each link counts once, a recent identity
write makes the alias and decision reads sequential, the decision, suggestion and facet
reads cut their lists to a form field, and the decision read pages on so no decision is
cut."""

from __future__ import annotations

import dataclasses
from collections.abc import Iterator, Mapping, Sequence
from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from server.auth import authz, fail_closed, reach
from server.auth.context import OrgScopeFilter
from server.auth.directory import ClassificationUnavailable
from server.auth.namespace_labels import LabelStateUnavailable
from server.core import ch as ch_mod
from server.core import keyed_hash, request_work
from server.identity.app import namespace_ontology
from server.identity.store import ontology as ontology_store
from server.knowledge.app import entity_link_reads
from server.knowledge.domain.addresses import canonical, key
from server.knowledge.domain.item_links import AliasReason
from server.knowledge.store import item_links as link_store
from server.memory.app import entity_read
from server.memory.domain.entity_kinds import (
    EntityRecord,
    EntitySpec,
    LiveBinding,
    LiveCall,
    TieRule,
    pair_ends,
)
from server.memory.domain.entity_suggest import PairEvidence, PairRow
from server.memory.store import entity_pairs as pairs_store
from server.memory.store import entity_records as store
from server.observability import degradations
from server.settings import settings
from tests.unit.ch_fake import RecordingCH
from tests.unit.principals import acting_as, principal

T0 = datetime(2026, 5, 1, 12, 0, 0)
STORED_BY_KEYS = store.by_keys


SERVICE = EntitySpec(key_pattern="[a-z][a-z0-9-]{1,62}")


def _record(
    ns: str,
    k: str,
    *,
    match: Sequence[str] = (),
    seen: int = 0,
    origin: str = "catalog:repos/list",
    kind: str = "service",
    attributes: dict[str, str] | None = None,
) -> EntityRecord:
    t = T0 + timedelta(seconds=seen)
    return EntityRecord(
        namespace=ns,
        kind=kind,
        key=k,
        origin=origin,
        partition="",
        names=(k.title(),),
        name_keys=(),
        aliases=(),
        match_keys=tuple(match),
        attributes=attributes or {},
        state="live",
        retired_at=None,
        first_seen=t,
        last_seen=t,
        version=1,
    )


class World:
    """Records and alias rows by namespace, the caller's reach, and every read made."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.records: list[EntityRecord] = []
        self.aliases: list[entity_link_reads.AliasRow] = []
        self.kinds: dict[str, tuple[str, ...]] = {"service": ("eng", "ops", "secret")}
        self.reach: dict[str, bool | None] = {"eng": True, "ops": True, "secret": False}
        self.alias_reads: list[list[str]] = []
        # (namespaces, kind, keys) of each key read
        self.key_reads: list[tuple[list[str], str, list[str]]] = []
        self.match_reads: list[list[str]] = []
        self.windows: list[int] = []
        self.specs: dict[str, dict[str, EntitySpec]] = {}
        # unrevoked decisions, as `decisions_among` serves them
        self.decisions: list[PairRow] = []
        # (namespace, kind, name-only address) of each open suggestion
        self.open: list[tuple[str, str, str]] = []
        # (namespace, source_uri) -> the mentioning item's facets
        self.facets: dict[tuple[str, str], dict[str, str]] = {}
        self.fleet = True
        self.marked: frozenset[str] = frozenset()
        # (kind, groups) of each decisions read
        self.decision_reads: list[tuple[str, list[tuple[str, list[str]]]]] = []
        # (kind, namespace -> ends) of each read of the decisions naming a record
        self.naming_reads: list[tuple[str, dict[str, list[str]]]] = []
        self.form_reads: list[tuple[list[str], list[str], list[str]]] = []
        self.facet_reads: list[tuple[list[tuple[str, str]], list[str]]] = []
        self.sequential: list[str] = []
        # the `after` of each read of a kind's namespaces, and the namespaces its scope lists
        self.kind_reads: list[str] = []
        self.kind_scopes: list[set[str] | None] = []
        # the code namespaces: `code` readable org-wide, `configured` read through a grant
        # that names one alone, which the caller's claims and grants list neither of; each
        # trunk's branches that take its readers; whether the classification reads
        self.code: set[str] = set()
        self.configured: set[str] = set()
        self.branches: dict[str, tuple[str, ...]] = {}
        self.classified = True
        # the grants of each subject by namespace, "" the caller's own, and the creator a
        # service account reads through (`service_accounts.inheriting_creator`)
        self.grants: dict[str, dict[str, int]] = {}
        self.inherits: str | None = None
        self.creator_reads: list[str] = []
        # the caller's collections, the reads of them, and the collections each
        # `resolve_my_namespaces` was handed
        self.collections: list[str] = []
        self.collection_reads = 0
        self.shares: list[list[str] | None] = []
        # what a narrowed audience reads, None every namespace; of the namespaces it does
        # not read, those it cuts for their default label
        self.audience: set[str] | None = None
        self.labelled: set[str] = set()

        def gated(ns: str) -> bool | None:
            """The gate's answer for `ns`: its audience step cuts a namespace the caller
            reads and the audience does not, noting it, as `authz` does."""
            ok = self.reach.get(ns, False)
            if ok and reach.narrowed() and self.audience is not None and ns not in self.audience:
                reach.note_withheld(ns, "labelled_namespace" if ns in self.labelled else "audience")
                return False
            return ok

        async def row_reach(org: str, ns: str, role: Any = None) -> bool | None:
            return self.reach.get(ns, False)

        async def verdict(gate: Any, ns: str, role: Any, **kw: Any) -> bool | None:
            return gated(ns)

        async def grants(gate: Any, subject: str | None = None) -> Any:
            return SimpleNamespace(ranks=dict(self.grants.get(subject or "", {})))

        async def inheriting_creator(org: str, subject: str, **kw: Any) -> str | None:
            self.creator_reads.append(subject)
            return self.inherits

        async def resolve_my_namespaces(
            org: str, *a: Any, shares: list[str] | None = None, **kw: Any
        ) -> list[str]:
            # the gate's own check drops a namespace it could not verify, noting the read
            self.shares.append(shares)
            if None in self.reach.values():
                fail_closed.note_unreadable()
            branches = {b for held in self.branches.values() for b in held}
            apart = self.code | self.configured | set(self.collections) | branches
            own = [ns for ns in sorted(self.reach) if ns not in apart and gated(ns)]
            return [*own, *(shares or ())]

        async def readable_collections(org: str) -> list[str]:
            self.collection_reads += 1
            return [c for c in self.collections if gated(c)]

        async def entity_kind_namespaces(
            org: str,
            kind: str,
            *,
            limit: int,
            after: str = "",
            namespaces: Sequence[str] | None = None,
            scope: str = "",
            scope_params: Mapping[str, Any] | None = None,
            **kw: Any,
        ) -> list[str]:
            listed = _bound(scope_params or {}, "kind_reach")
            hidden = _bound(scope_params or {}, "ns_hidden") or set()
            self.kind_reads.append(after)
            self.kind_scopes.append(listed)
            held = sorted(self.kinds.get(kind, ()))
            return [
                ns
                for ns in held
                if ns > after
                and (namespaces is None or ns in namespaces)
                and (listed is None or ns in listed)
                and ns not in hidden
            ][:limit]

        async def alias_rows(
            org: str, keys: Sequence[int], readable: Sequence[str]
        ) -> list[entity_link_reads.AliasRow]:
            self.alias_reads.append(list(readable))
            return [a for a in self.aliases if a.alias_key in keys and a.namespace in readable]

        async def by_keys(
            org: str, namespaces: Sequence[str], kind: str, keys: Sequence[str], **kw: Any
        ) -> list[EntityRecord]:
            self.key_reads.append((list(namespaces), kind, list(keys)))
            self.windows.append(kw["history_days"])
            return [
                r
                for r in self.records
                if r.namespace in namespaces and r.kind == kind and r.key in keys
            ]

        async def by_match_keys(
            org: str, namespaces: Sequence[str], kind: str, mks: Sequence[str], **kw: Any
        ) -> dict[tuple[str, str], list[EntityRecord]]:
            self.match_reads.append(list(namespaces))
            held = sorted(
                (r for r in self.records if r.namespace in namespaces and r.kind == kind),
                key=lambda r: r.key,
            )
            out = {
                (ns, m): [r for r in held if r.namespace == ns and m in r.match_keys][: kw["limit"]]
                for ns in namespaces
                for m in mks
            }
            return {at: rs for at, rs in out.items() if rs}

        async def fleet_at_cached(migration: int) -> bool:
            return self.fleet

        async def load_entity_kinds(org: str, ns: str) -> dict[str, EntitySpec]:
            return self.specs.get(ns, {"service": SERVICE})

        async def decisions_among(
            org: str, kind: str, groups: Sequence[tuple[str, Sequence[str]]], **kw: Any
        ) -> list[PairRow]:
            self.decision_reads.append((kind, [(ns, list(ends)) for ns, ends in groups]))
            if ch_mod.sequential_reads_active():
                self.sequential.append("decisions")
            return [
                d
                for d in self.decisions
                if d.kind == kind
                and any(
                    d.namespace == ns and d.left in ends and d.right in ends for ns, ends in groups
                )
            ]

        async def record_decisions_naming(
            org: str, kind: str, groups: Mapping[str, Sequence[str]], **kw: Any
        ) -> list[PairRow]:
            self.naming_reads.append((kind, {ns: list(ends) for ns, ends in groups.items()}))
            return [
                d
                for d in self.decisions
                if d.kind == kind
                and d.pair_kind == "record_record"
                and not set(d.ends).isdisjoint(groups.get(d.namespace, ()))
            ]

        async def open_suggestion_forms(
            org: str, nss: Sequence[str], kinds: Sequence[str], forms: Sequence[str], **kw: Any
        ) -> set[str]:
            self.form_reads.append((list(nss), list(kinds), list(forms)))
            return {
                form
                for ns, kind, form in self.open
                if ns in nss and kind in kinds and form in forms
            }

        async def context_facets(
            org: str, owners: Sequence[tuple[str, str]], fields: Sequence[str]
        ) -> dict[tuple[str, str], dict[str, str]]:
            self.facet_reads.append((list(owners), list(fields)))
            return {
                o: {f: v for f, v in self.facets[o].items() if f in fields}
                for o in owners
                if o in self.facets
            }

        async def identity_keys_within(org: str, nss: list[str], window: float) -> frozenset[str]:
            return self.marked & set(nss)

        async def ensure() -> None:
            return None

        async def sequenced_alias_rows(
            org: str, keys: Sequence[int], readable: Sequence[str]
        ) -> list[entity_link_reads.AliasRow]:
            if ch_mod.sequential_reads_active():
                self.sequential.append("aliases")
            return await alias_rows(org, keys, readable)

        monkeypatch.setattr(authz, "row_reach", row_reach)
        monkeypatch.setattr(entity_read, "row_reach", row_reach)
        monkeypatch.setattr(authz.CachedGate, "verdict", verdict)
        monkeypatch.setattr(authz.CachedGate, "grants", grants)
        monkeypatch.setattr(entity_read, "resolve_my_namespaces", resolve_my_namespaces)
        monkeypatch.setattr(entity_read, "readable_collections", readable_collections)
        monkeypatch.setattr(entity_read, "inheriting_creator", inheriting_creator)
        monkeypatch.setattr(entity_read, "directory", lambda: _Directory(self))
        # no org-wide page a test before read is kept
        namespace_ontology._kind_pages.clear()
        namespace_ontology._person_pages.clear()
        monkeypatch.setattr(entity_read, "fleet_at_cached", fleet_at_cached)
        monkeypatch.setattr(entity_read, "load_entity_kinds", load_entity_kinds)
        monkeypatch.setattr(entity_read, "context_facets", context_facets)
        monkeypatch.setattr(entity_read.entity_key, "ensure", ensure)
        monkeypatch.setattr(pairs_store, "decisions_among", decisions_among)
        monkeypatch.setattr(pairs_store, "record_decisions_naming", record_decisions_naming)
        monkeypatch.setattr(pairs_store, "open_suggestion_forms", open_suggestion_forms)
        monkeypatch.setattr(
            entity_read.namespace_write_marks, "identity_keys_within", identity_keys_within
        )
        monkeypatch.setattr(keyed_hash, "_label_keys", {})
        keyed_hash.set_entity_key(b"k" * keyed_hash.ENTITY_KEY_BYTES)
        monkeypatch.setattr(ontology_store, "entity_kind_namespaces", entity_kind_namespaces)
        monkeypatch.setattr(entity_read, "entity_alias_rows", sequenced_alias_rows)
        monkeypatch.setattr(store, "by_keys", by_keys)
        monkeypatch.setattr(store, "by_match_keys", by_match_keys)

    def alias(self, ns: str, alias: str, target: str, reason: str, *, owner: str = "") -> None:
        a = canonical(alias)
        self.aliases.append(
            entity_link_reads.AliasRow(key("acme", a), ns, a, target, owner or target, reason)
        )


def _bound(params: Mapping[str, Any], name: str) -> set[str] | None:
    """The namespaces a scope binds under `name` and its parts (`ch_params.one_of`), None
    when it binds none."""
    parts = [v for k, v in params.items() if k == name or k.startswith(f"{name}_")]
    return None if not parts else {ns for part in parts for ns in part}


class _Directory:
    """The namespace directory's code entries, as the world holds them: `code` and
    `configured` are configured, `code` readable org-wide, and `branches` take their
    trunk's readers."""

    def __init__(self, world: World) -> None:
        self.world = world

    def code_entry(self, org: str, ns: str) -> object | None:
        return object() if ns in self.world.code | self.world.configured else None

    async def org_readable_code_namespaces(self, org: str) -> set[str]:
        if not self.world.classified:
            raise ClassificationUnavailable("the restricted set could not be read")
        return set(self.world.code)

    def inheriting_branches(self, org: str, trunks: Sequence[str]) -> dict[str, tuple[str, ...]]:
        return {t: self.world.branches[t] for t in trunks if t in self.world.branches}


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> Iterator[World]:
    """The world, read by a bound caller whose reach `World.reach` answers."""
    with acting_as(principal("viewer", namespaces=("eng", "ops"))):
        yield World(monkeypatch)


async def test_an_address_resolves_by_its_key_a_declared_alias_or_a_lookup_alias(
    world: World,
) -> None:
    world.records += [_record("eng", "billing"), _record("eng", "search")]
    world.alias(
        "eng", "entity:service/payments", "entity:service/billing", AliasReason.EXTERNAL_KEY
    )
    world.alias("eng", "entity:service/SRCH", "entity:service/search", AliasReason.LOOKUP_FORM)
    got = await entity_read.resolve(
        "acme",
        [
            "entity:service/billing",
            "entity:service/payments",
            "entity:service/SRCH",
            "entity:service/nothing",
            "https://example.com/not-an-entity",
        ],
    )
    assert got == {
        "entity:service/billing": entity_read.Resolution(
            ("entity:service/billing",), "strong", "exact"
        ),
        "entity:service/payments": entity_read.Resolution(
            ("entity:service/billing",), "strong", "exact"
        ),
        "entity:service/SRCH": entity_read.Resolution(
            ("entity:service/search",), "strong", "verified"
        ),
        "entity:service/nothing": entity_read.UNRESOLVED,
    }


async def test_the_holders_of_an_address_are_the_namespaces_of_its_live_records(
    world: World,
) -> None:
    """With no reach filter: the link target check asks with no caller."""
    retired = dataclasses.replace(_record("ops", "search"), state="retired")
    world.records += [_record("secret", "billing"), _record("eng", "billing"), retired]
    world.alias(
        "ops", "entity:service/payments", "entity:service/billing", AliasReason.EXTERNAL_KEY
    )
    world.records += [_record("ops", "billing")]
    got = await entity_read.holders(
        "acme",
        [
            "entity:service/billing",
            "entity:service/payments",
            "entity:service/search",
            "https://example.com/not-an-entity",
        ],
    )
    assert got == {
        "entity:service/billing": ("eng", "ops", "secret"),
        "entity:service/payments": ("ops",),
    }


async def test_two_records_one_address_reaches_tie_as_leads(world: World) -> None:
    world.records += [_record("eng", "billing"), _record("ops", "billing-api")]
    world.alias(
        "ops", "entity:service/billing", "entity:service/billing-api", AliasReason.LOOKUP_FORM
    )
    got = await entity_read.resolve("acme", ["entity:service/billing"])
    assert got["entity:service/billing"] == entity_read.Resolution(
        ("entity:service/billing", "entity:service/billing-api"), "lead", "tied"
    )


async def test_one_key_held_in_two_readable_namespaces_ties_as_a_lead(world: World) -> None:
    """Two namespaces' records of one key are two records, each its own origin's: the
    address is a lead, named once, and strong only once one namespace alone holds it."""
    world.records += [_record("eng", "billing"), _record("ops", "billing")]
    got = await entity_read.resolve("acme", ["entity:service/billing"])
    assert got["entity:service/billing"] == entity_read.Resolution(
        ("entity:service/billing",), "lead", "tied"
    )
    world.reach["ops"] = False
    got = await entity_read.resolve("acme", ["entity:service/billing"])
    assert got["entity:service/billing"] == entity_read.Resolution(
        ("entity:service/billing",), "strong", "exact"
    )


async def test_a_tie_past_its_bound_names_the_first_targets_and_is_noted(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    noted: list[tuple[str, str]] = []
    monkeypatch.setattr(degradations, "partial", lambda plane, what: noted.append((plane, what)))
    world.records.append(_record("eng", "billing"))
    for i in range(entity_read.TARGETS_MAX):  # 11 records, its own key's among them
        world.records.append(_record("ops", f"billing-{i:02}"))
        world.alias(
            "ops",
            "entity:service/billing",
            f"entity:service/billing-{i:02}",
            AliasReason.LOOKUP_FORM,
        )
    got = await entity_read.resolve("acme", ["entity:service/billing"])
    tied = ["entity:service/billing"] + [f"entity:service/billing-{i:02}" for i in range(9)]
    assert got["entity:service/billing"] == entity_read.Resolution(tuple(tied), "lead", "tied")
    assert noted == [("identity", "entity_targets_capped")]
    noted.clear()
    world.records.pop()
    got = await entity_read.resolve("acme", ["entity:service/billing"])
    assert len(got["entity:service/billing"].targets) == entity_read.TARGETS_MAX
    assert noted == []


async def test_a_namespace_the_caller_cannot_read_is_never_bound(world: World) -> None:
    world.records += [_record("secret", "billing")]
    world.alias("secret", "entity:service/pay", "entity:service/billing", AliasReason.EXTERNAL_KEY)
    got = await entity_read.resolve("acme", ["entity:service/billing", "entity:service/pay"])
    assert set(got.values()) == {entity_read.UNRESOLVED}
    assert world.alias_reads == [["eng", "ops"]]
    assert world.key_reads and all("secret" not in nss for nss, _kind, _keys in world.key_reads)


async def test_a_grant_that_cannot_be_checked_is_left_out_and_noted(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    noted: list[tuple[str, str]] = []
    monkeypatch.setattr(degradations, "partial", lambda plane, what: noted.append((plane, what)))
    world.reach["ops"] = None
    world.records += [_record("ops", "billing")]
    got = await entity_read.resolve("acme", ["entity:service/billing"])
    assert got["entity:service/billing"] == entity_read.UNRESOLVED
    assert noted == [("identity", "entity_reach_unverified")]


async def test_no_caller_bound_with_sign_in_on_reads_nothing(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A pass that forgot to bind its principal resolves nothing: an unbound read is no
    read of every namespace."""
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda _: True)
    world.records += [_record("eng", "billing")]
    world.alias("eng", "entity:service/pay", "entity:service/billing", AliasReason.EXTERNAL_KEY)
    with acting_as(None):
        got = await entity_read.resolve("acme", ["entity:service/billing", "entity:service/pay"])
        assert await entity_read.served_records("acme", ["entity:service/billing"]) == {}
    assert set(got.values()) == {entity_read.UNRESOLVED}
    assert world.alias_reads == [[]]
    assert all(nss == [] for nss, _kind, _keys in world.key_reads)
    # nor are the kind's namespaces read: none of them could be kept
    assert world.kind_reads == []


def _namespaces(n: int) -> tuple[str, ...]:
    return tuple(f"ns-{i:03}" for i in range(n))


async def test_a_readable_namespace_past_the_first_of_its_kind_serves_with_no_note(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """150 namespaces hold the kind and the caller reads one that sorts past the first 100:
    its record is served, resolved, joined and live-called as when the others do not
    exist, and no answer says a list was cut. Fails when the namespaces of the kind are
    cut before the caller's reach is applied."""
    noted: list[tuple[str, str]] = []
    monkeypatch.setattr(degradations, "partial", lambda plane, what: noted.append((plane, what)))
    world.kinds["service"] = _namespaces(150)
    world.reach = {"ns-120": True}
    world.specs["ns-120"] = {
        "service": SERVICE.model_copy(
            update={
                "live": LiveBinding(registration="inventory", operation="service", key_param="id")
            }
        )
    }
    world.records += [
        _record("ns-120", "billing", match=["ticket:aa"]),
        _record("ns-120", "billing-v2", match=["ticket:aa"]),
    ]
    address = "entity:service/billing"
    served = await entity_read.served_records("acme", [address])
    assert served[address].record.namespace == "ns-120"
    assert await entity_read.resolve("acme", [address]) == {
        address: entity_read.Resolution((address,), "strong", "exact")
    }
    assert await entity_read.joined("acme", [address]) == {address: ["entity:service/billing-v2"]}
    assert await entity_read.live_calls("acme", [address]) == {
        address: LiveCall("inventory", "service", {"id": "billing"})
    }
    assert noted == []
    assert all(nss == ["ns-120"] for nss, _kind, _keys in world.key_reads)


async def test_past_the_cap_the_first_readable_namespaces_are_read_and_noted(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The cap counts the namespaces the caller reads: 101 readable among 300 keep the
    first 100 of them and note the cut; 100 readable among the same 300 are read whole
    with no note, however many the caller cannot read lie between and past them."""
    noted: list[tuple[str, str]] = []
    monkeypatch.setattr(degradations, "partial", lambda plane, what: noted.append((plane, what)))
    world.kinds["service"] = _namespaces(300)
    readable = _namespaces(300)[::2][:101]  # every other one, up to ns-200
    world.reach = dict.fromkeys(readable, True)
    world.records += [_record(ns, "billing") for ns in readable]
    await entity_read.served_records("acme", ["entity:service/billing"])
    assert world.key_reads[-1][0] == list(readable[:100])
    assert noted == [("identity", "entity_namespaces_capped")]
    noted.clear()
    world.reach.pop(readable[-1])
    got = await entity_read.served_records("acme", ["entity:service/billing"])
    assert world.key_reads[-1][0] == list(readable[:100])
    assert got["entity:service/billing"].record.namespace == readable[99]
    assert noted == []


async def test_a_members_read_lists_only_the_namespaces_its_gate_admits(world: World) -> None:
    """A caller that reads no further than its claims and grants binds into the statement
    the namespaces its claims and grants reach and, of the code namespaces the org reads,
    those its gate admits, so the statement finds no namespace it may not read: one read
    of the kind, whatever the org's other namespaces. Fails when the statement reads the
    org's namespaces of the kind past the caller's reach."""
    world.kinds["service"] = (*_namespaces(150), "repo", "repo-closed")
    world.code = {"repo", "repo-closed"}
    world.reach = {"ns-120": True, "repo": True, "repo-closed": False}
    world.records += [_record("repo", "billing")]
    got = await entity_read.served_records("acme", ["entity:service/billing"])
    assert got["entity:service/billing"].record.namespace == "repo"
    assert world.kind_reads == [""]
    assert world.kind_scopes == [{"ns-120", "repo"}]
    assert world.key_reads[-1][0] == ["ns-120", "repo"]


async def test_a_caller_that_reads_past_its_claims_reads_the_org_but_what_it_hides(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A flat `*` claim reads the kind's namespaces org-wide but those an org-wide read
    hides from it (`every_namespace_scope`). Past a full page the gate refused part of,
    the next page is read, until the cap is decided or the namespaces end, with no bound
    and no note: the answer is whole, however many the gate refused."""
    noted: list[tuple[str, str]] = []
    monkeypatch.setattr(degradations, "partial", lambda plane, what: noted.append((plane, what)))

    async def every_namespace_scope(org: str) -> OrgScopeFilter:
        return OrgScopeFilter(
            accessible=True,
            where=" AND namespace NOT IN {ns_hidden:Array(String)}",
            params={"ns_hidden": ["secret"]},
        )

    monkeypatch.setattr(entity_read, "every_namespace_scope", every_namespace_scope)
    world.records += [_record(ns, "billing", seen=i) for i, ns in enumerate(("eng", "secret"))]
    with acting_as(principal("viewer", namespaces=("*",))):
        got = await entity_read.served_records("acme", ["entity:service/billing"])
        assert got["entity:service/billing"].record.namespace == "eng"
        assert world.kind_scopes == [None]
        assert world.key_reads[-1][0] == ["eng", "ops"]
        monkeypatch.setattr(namespace_ontology, "KIND_NAMESPACES_MAX", 10)
        namespace_ontology._kind_pages.clear()  # as the kept pages' TTL ends
        world.kinds["service"] = _namespaces(50)
        world.reach = {"ns-005": True, "ns-025": True, "ns-045": True}
        world.records += [_record(ns, "billing", seen=10 + i) for i, ns in enumerate(world.reach)]
        world.kind_reads.clear()
        got = await entity_read.served_records("acme", ["entity:service/billing"])
    assert got["entity:service/billing"].record.namespace == "ns-045"
    assert world.kind_reads == ["", "ns-010", "ns-021", "ns-032", "ns-043"]
    assert world.key_reads[-1][0] == ["ns-005", "ns-025", "ns-045"]
    assert noted == []


async def test_with_sign_in_off_and_no_caller_every_namespace_of_the_kind_is_read(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With sign-in off and no caller bound, the statement lists no namespace: it reads
    every namespace of the kind but the reserved names, and the gate decides each."""
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda _: False)
    world.records += [_record("eng", "billing")]
    with acting_as(None):
        got = await entity_read.served_records("acme", ["entity:service/billing"])
    assert got["entity:service/billing"].record.namespace == "eng"
    assert world.kind_scopes == [None]
    assert world.key_reads[-1][0] == ["eng", "ops"]


async def test_a_request_reads_a_kinds_namespaces_once_and_notes_each_answer(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A request's reads of one kind share one read of its namespaces, as a links read's
    resolution and live calls do, and each answer still carries the cut it was read with.
    A caller bound anew reads the kind again. Fails when each read of the request reads
    the kind's namespaces again."""
    noted: list[tuple[str, str]] = []
    monkeypatch.setattr(degradations, "partial", lambda plane, what: noted.append((plane, what)))
    world.kinds["service"] = _namespaces(101)
    world.reach = dict.fromkeys(_namespaces(101), True)
    address = "entity:service/billing"
    with request_work.bind(request_work.RequestWork()):
        await entity_read.resolve_links("acme", [entity_read.MentionRef(address)])
        await entity_read.live_calls("acme", [address])
        assert world.kind_reads == [""]
        assert noted == [("identity", "entity_namespaces_capped")] * 2
        with acting_as(principal("viewer", namespaces=("ns-000",))):
            await entity_read.live_calls("acme", [address])
    assert world.kind_reads == ["", ""]


async def test_holders_read_every_namespace_of_the_kind_with_no_cut(world: World) -> None:
    """The link target check finds a live record in a namespace past the kind's first 100:
    every page of the kind's namespaces is read. Fails when holders reads the first 100
    alone, which leaves the link unresolved on every recheck."""
    world.kinds["service"] = _namespaces(150)
    world.records += [_record("ns-120", "billing")]
    with acting_as(None):
        got = await entity_read.holders("acme", ["entity:service/billing"])
    assert got == {"entity:service/billing": ("ns-120",)}
    assert world.kind_reads == ["", "ns-099"]
    assert [nss[-1] for nss, _kind, _keys in world.key_reads] == ["ns-099", "ns-149"]


async def test_a_code_namespace_a_grant_names_enters_the_members_statement(world: World) -> None:
    """A configured code namespace the caller's own grant names, which its claims list
    and the org does not read, is bound into the statement where the gate admits it.
    Fails when the grant-named code namespaces are left out of the candidates."""
    world.kinds["service"] = ("eng", "repo")
    world.configured = {"repo"}
    world.reach["repo"] = True
    world.grants = {"": {"repo": 1}}
    world.records += [_record("repo", "billing")]
    got = await entity_read.served_records("acme", ["entity:service/billing"])
    assert got["entity:service/billing"].record.namespace == "repo"
    assert world.kind_scopes == [{"eng", "ops", "repo"}]


async def test_a_delegated_token_reads_the_code_its_creators_grant_names(world: World) -> None:
    """A delegated token reads a configured code namespace through its creator's grant:
    the creator's map names it, and no service account row is read."""
    world.kinds["service"] = ("repo",)
    world.configured = {"repo"}
    world.reach["repo"] = True
    world.grants = {"alice@example.com": {"repo": 1}}
    world.records += [_record("repo", "billing")]
    delegated = principal("viewer", namespaces=("eng",), creator="alice@example.com")
    with acting_as(delegated):
        got = await entity_read.served_records("acme", ["entity:service/billing"])
    assert got["entity:service/billing"].record.namespace == "repo"
    assert world.creator_reads == []


async def test_a_service_account_reads_the_code_its_inheriting_creators_grant_names(
    world: World,
) -> None:
    """A service account whose row inherits its creator's grants reads a configured code
    namespace the creator's grant names, as the gate admits it (`_grant_role`). Fails
    when the candidates read the grant maps of the subject and a delegated token's
    creator alone."""
    world.kinds["service"] = ("repo",)
    world.configured = {"repo"}
    world.reach["repo"] = True
    world.grants = {"alice@example.com": {"repo": 1}}
    world.inherits = "alice@example.com"
    world.records += [_record("repo", "billing")]
    got = await entity_read.served_records("acme", ["entity:service/billing"])
    assert got["entity:service/billing"].record.namespace == "repo"
    assert world.creator_reads == ["sa:viewer"]
    world.inherits = None
    with request_work.bind(request_work.RequestWork()):
        assert await entity_read.served_records("acme", ["entity:service/billing"]) == {}


async def test_the_branches_of_a_code_namespace_the_caller_reads_enter_the_statement(
    world: World,
) -> None:
    """A branch that takes the readers of a code namespace the caller reads is bound into
    the statement where the gate admits it."""
    world.kinds["service"] = ("repo", "repo@next")
    world.code = {"repo"}
    world.branches = {"repo": ("repo@next",)}
    world.reach.update({"repo": True, "repo@next": True})
    world.records += [_record("repo@next", "billing")]
    got = await entity_read.served_records("acme", ["entity:service/billing"])
    assert got["entity:service/billing"].record.namespace == "repo@next"
    assert world.kind_scopes == [{"eng", "ops", "repo", "repo@next"}]


async def test_a_code_classification_that_cannot_be_read_is_noted(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When the org-readable code cannot be told, the statement lists what the caller's
    claims, grants and collections reach, and the answer notes that more may have been
    left out."""
    noted: list[tuple[str, str]] = []
    monkeypatch.setattr(degradations, "partial", lambda plane, what: noted.append((plane, what)))
    world.classified = False
    world.code = {"repo"}
    world.reach["repo"] = True
    world.records += [_record("eng", "billing")]
    got = await entity_read.served_records("acme", ["entity:service/billing"])
    assert got["entity:service/billing"].record.namespace == "eng"
    assert world.kind_scopes == [{"eng", "ops"}]
    assert noted == [("identity", "entity_reach_unverified")]


@pytest.mark.parametrize("unread", ["label_state", "hidden_set"])
async def test_an_org_wide_scope_that_cannot_be_built_reads_nothing_and_is_noted(
    world: World, monkeypatch: pytest.MonkeyPatch, unread: str
) -> None:
    """A caller that reads past its claims reads nothing of the kind when the namespace
    label state, or the restricted namespaces or repositories an org-wide read hides,
    cannot be read, and the answer says so. Fails when an unreadable hidden set answers
    every entity as missing with no note."""
    noted: list[tuple[str, str]] = []
    monkeypatch.setattr(degradations, "partial", lambda plane, what: noted.append((plane, what)))

    async def every_namespace_scope(org: str) -> OrgScopeFilter:
        if unread == "label_state":
            raise LabelStateUnavailable("the label state could not be read")
        return OrgScopeFilter(accessible=False, where="", params={})

    monkeypatch.setattr(entity_read, "every_namespace_scope", every_namespace_scope)
    world.records += [_record("eng", "billing")]
    with acting_as(principal("viewer", namespaces=("*",))):
        got = await entity_read.served_records("acme", ["entity:service/billing"])
    assert got == {}
    assert world.kind_reads == []
    assert noted == [("identity", "entity_reach_unverified")]


async def test_an_audience_cut_is_noted_only_for_a_namespace_that_holds_the_kind(
    world: World,
) -> None:
    """Under a narrowed audience, a namespace the caller reads and the audience does not
    is noted cut only where the statement found the kind in it, so the coverage of a
    request's other legs does not change for namespaces that hold no entity of the kind:
    the caller's candidates are gathered with their cuts held, and the final gate notes
    the cut of each namespace the statement returns. Fails when gathering the candidates
    notes every namespace the audience cuts."""
    world.kinds["service"] = ("eng",)
    world.reach = {"eng": True, "ops": True, "team": True, "col-me": True}
    world.collections = ["col-me"]
    world.audience = {"eng"}
    world.labelled = {"team"}
    world.records += [_record("eng", "billing"), _record("team", "billing", seen=5)]
    audience = reach.Audience("group", "support", "group:support")
    with (
        request_work.bind(request_work.RequestWork()),
        reach.bound(reach.Reach("acme", audience=audience)),
    ):
        got = await entity_read.served_records("acme", ["entity:service/billing"])
        assert got["entity:service/billing"].record.namespace == "eng"
        assert world.kind_scopes == [{"eng", "ops", "team", "col-me"}]
        assert not reach.audience_cut()
        assert reach.withheld_counts() == {}
    world.kinds["service"] = ("eng", "team")
    with (
        request_work.bind(request_work.RequestWork()),
        reach.bound(reach.Reach("acme", audience=audience)),
    ):
        got = await entity_read.served_records("acme", ["entity:service/billing"])
        assert got["entity:service/billing"].record.namespace == "eng"
        assert reach.withheld_namespaces() == {"team"}
        assert reach.withheld_counts() == {"labelled_namespace": 1}


async def test_a_request_gathers_the_callers_reach_once_for_its_kinds_and_person_kinds(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The entity kinds and the person kinds of one request share one gathering of the
    caller's namespaces, whose collections are read once and handed to
    `resolve_my_namespaces`."""

    async def person_kind_specs(*_: Any, **__: Any) -> list[tuple[str, str, str]]:
        return []

    monkeypatch.setattr(ontology_store, "person_kind_specs", person_kind_specs)
    world.collections = ["col-me"]
    world.reach["col-me"] = True
    with request_work.bind(request_work.RequestWork()):
        await entity_read.served_records("acme", ["entity:service/billing"])
        await entity_read.person_kinds("acme")
    assert world.shares == [["col-me"]]
    assert world.collection_reads == 1


async def test_the_org_wide_read_is_kept_per_process_and_the_gate_decides_each_call(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A caller that reads past its claims takes a kind's org-wide pages from the process
    cache once another request read them, and the gate still decides each namespace at
    every call; a register of the kind drops the pages."""

    async def every_namespace_scope(org: str) -> OrgScopeFilter:
        return OrgScopeFilter(accessible=True, where="", params={})

    monkeypatch.setattr(entity_read, "every_namespace_scope", every_namespace_scope)
    world.records += [_record("eng", "billing"), _record("ops", "billing", seen=5)]
    address = "entity:service/billing"
    with acting_as(principal("viewer", namespaces=("*",))):
        with request_work.bind(request_work.RequestWork()):
            assert (await entity_read.served_records("acme", [address]))[
                address
            ].record.namespace == "ops"
        world.reach["ops"] = False
        with request_work.bind(request_work.RequestWork()):
            assert (await entity_read.served_records("acme", [address]))[
                address
            ].record.namespace == "eng"
        assert world.kind_reads == [""]
        namespace_ontology.forget_rows("acme", "eng", [{"kind": "entity_type", "name": "service"}])
        with request_work.bind(request_work.RequestWork()):
            await entity_read.served_records("acme", [address])
    assert world.kind_reads == ["", ""]


async def test_a_record_carries_its_kinds_live_binding_as_a_call_to_make(world: World) -> None:
    """Fails when a fetched record loses its kind's live binding, or the binding is the
    kind of another namespace's."""
    bound = SERVICE.model_copy(
        update={"live": LiveBinding(registration="inventory", operation="service", key_param="id")}
    )
    world.specs["eng"] = {"service": bound}
    world.records += [_record("eng", "billing", seen=5), _record("ops", "billing", seen=1)]
    view = await _described("entity:service/billing")
    assert view is not None and view.live == LiveCall("inventory", "service", {"id": "billing"})
    # Once ops's record is the one a read serves, ops binds nothing.
    world.records.append(_record("ops", "billing", seen=9))
    other = await _described("entity:service/billing")
    assert other is not None and (other.namespace, other.live) == ("ops", None)


async def _described(address: str) -> entity_read.RecordView | None:
    """The record a fetch of `address` serves the caller, as the fetch describes it."""
    served = (await entity_read.served_records("acme", [address])).get(address)
    return None if served is None else await entity_read.describe_served("acme", served)


async def test_a_resolve_past_its_bound_is_refused(world: World) -> None:
    with pytest.raises(ValueError):
        await entity_read.resolve("acme", ["entity:service/a"] * (entity_read.MAX_ADDRESSES + 1))


async def test_a_record_describes_itself_with_the_records_its_keys_join(world: World) -> None:
    world.records += [
        _record("eng", "billing", match=["ticket:aa"], seen=5),
        _record("eng", "billing-v2", match=["ticket:aa"]),
        _record("eng", "search", match=["ticket:bb"]),
        _record("ops", "billing", seen=1),
    ]
    view = await _described("entity:service/billing")
    assert view is not None
    assert (view.namespace, view.joined) == ("eng", ("entity:service/billing-v2",))
    assert await entity_read.served_records("acme", ["not an address"]) == {}
    joined = await entity_read.joined("acme", ["entity:service/billing", "entity:service/x"])
    assert joined == {
        "entity:service/billing": ["entity:service/billing-v2"],
        "entity:service/x": [],
    }


async def test_the_alias_read_binds_the_readable_namespaces_and_live_entity_rows() -> None:
    ch = RecordingCH().on("FROM loom.address_aliases FINAL", [])
    await link_store.entity_aliases_by_key("acme", [3, 1, 3], ["ops", "eng"], ch=ch)  # type: ignore[arg-type]
    (stmt,) = ch.statements("FROM loom.address_aliases FINAL")
    assert stmt.params == {"org": "acme", "keys": [1, 3], "readable": ["eng", "ops"]}
    sql = " ".join(stmt.sql.split())
    assert "namespace IN {readable:Array(String)} AND removed = 0" in sql
    assert "startsWith(canonical_address, 'entity:')" in sql
    assert f"LIMIT {link_store.ENTITY_ALIASES_PER_KEY + 1} BY alias_key" in sql
    assert await link_store.entity_aliases_by_key("acme", [], ["eng"], ch=ch) == []  # type: ignore[arg-type]
    assert await link_store.entity_aliases_by_key("acme", [1], [], ch=ch) == []  # type: ignore[arg-type]
    assert len(ch.calls) == 1


def _stored(r: EntityRecord) -> dict[str, Any]:
    return dataclasses.asdict(r)


async def test_a_batch_reaching_more_than_500_records_resolves_every_address(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The key read serves every readable hit, however many: 400 addresses reach 600
    records, the last of them (by namespace and key) included, so an address held only
    there resolves, one held in both namespaces ties, and one with its key's record there
    and a lookup alias elsewhere stays tied instead of resolving strongly to the alias's
    record. The read binds the kind's namespaces once and the keys once, never their
    product."""
    world.kinds["service"] = ("eng", "ops")
    keys = [f"svc-{i:03}" for i in range(400)]
    world.records += [_record("eng", k) for k in keys[:200]] + [_record("ops", k) for k in keys]
    world.records.append(_record("eng", "billing"))
    world.alias("eng", "entity:service/svc-399", "entity:service/billing", AliasReason.LOOKUP_FORM)
    stored = {(r.namespace, r.kind, r.key): _stored(r) for r in world.records}

    def held(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        refs = [(ns, params["kind"], k) for ns in params["nss"] for k in params["keys"]]
        return [stored[ref] for ref in refs if ref in stored][: params["limit"]]

    ch = RecordingCH().on("FROM loom.entity_records FINAL", held).install(monkeypatch)
    monkeypatch.setattr(store, "by_keys", STORED_BY_KEYS)
    got = await entity_read.resolve("acme", [f"entity:service/{k}" for k in keys])
    reads = ch.statements("FROM loom.entity_records FINAL")
    assert all(r.params["nss"] == ["eng", "ops"] for r in reads)
    assert sorted(k for r in reads for k in r.params["keys"]) == sorted([*keys, "billing"])
    assert len(got) == 400
    for k in keys[:200]:  # a record in each namespace
        assert got[f"entity:service/{k}"] == entity_read.Resolution(
            (f"entity:service/{k}",), "lead", "tied"
        ), k
    for k in keys[200:399]:
        assert got[f"entity:service/{k}"] == entity_read.Resolution(
            (f"entity:service/{k}",), "strong", "exact"
        ), k
    assert got["entity:service/svc-399"] == entity_read.Resolution(
        ("entity:service/billing", "entity:service/svc-399"), "lead", "tied"
    )


async def test_an_address_past_its_alias_bound_is_cut_there_and_noted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    noted: list[tuple[str, str]] = []
    monkeypatch.setattr(degradations, "partial", lambda plane, what: noted.append((plane, what)))
    bound = link_store.ENTITY_ALIASES_PER_KEY

    def row(k: int, n: int) -> dict[str, Any]:
        target = f"entity:service/s-{n:03}"
        return {
            "alias_key": k,
            "namespace": "eng",
            "alias_address": f"entity:service/a-{k}",
            "canonical_address": target,
            "owner_uri": target,
            "reason": "lookup_form",
        }

    answer = [row(1, n) for n in range(bound + 1)] + [row(2, n) for n in range(2)]
    RecordingCH().on("FROM loom.address_aliases FINAL", answer).install(monkeypatch)
    got = await entity_link_reads.entity_alias_rows("acme", [1, 2], ["eng"])
    assert [r.alias_key for r in got].count(1) == bound
    assert [r.alias_key for r in got].count(2) == 2
    assert noted == [("identity", "entity_aliases_capped")]
    noted.clear()
    RecordingCH().on("FROM loom.address_aliases FINAL", answer[1:]).install(monkeypatch)
    assert len(await entity_link_reads.entity_alias_rows("acme", [1, 2], ["eng"])) == bound + 2
    assert noted == []


async def test_the_joins_of_records_in_several_namespaces_take_one_read_per_kind(
    world: World,
) -> None:
    """A record joins the holders of its keys in its own namespace only, and one read
    binds every namespace the records are in."""
    world.records += [
        _record("eng", "billing", match=["ticket:aa"]),
        _record("eng", "billing-v2", match=["ticket:aa"]),
        _record("ops", "billing", match=["ticket:aa"]),
        _record("ops", "billing-ops", match=["ticket:aa"]),
        _record("eng", "search", match=["ticket:bb"]),
        _record("ops", "search-ops", match=["ticket:bb"]),
    ]
    joined = await entity_read.joined("acme", ["entity:service/billing", "entity:service/search"])
    assert joined == {
        "entity:service/billing": ["entity:service/billing-ops", "entity:service/billing-v2"],
        "entity:service/search": [],
    }
    assert world.match_reads == [["eng", "ops"]]


async def test_a_records_joins_are_not_crowded_out_by_another_records_holders(
    world: World,
) -> None:
    world.records += [_record("eng", "aa-busy", match=["ticket:many"])]
    world.records += [_record("eng", f"ab-{i:02}", match=["ticket:many"]) for i in range(20)]
    world.records += [
        _record("eng", "zy-quiet", match=["ticket:one"]),
        _record("eng", "zz-twin", match=["ticket:one"]),
    ]
    joined = await entity_read.joined("acme", ["entity:service/aa-busy", "entity:service/zy-quiet"])
    assert joined["entity:service/zy-quiet"] == ["entity:service/zz-twin"]
    assert joined["entity:service/aa-busy"] == [
        f"entity:service/ab-{i:02}" for i in range(entity_read.JOINED_MAX)
    ]


async def test_a_record_is_served_within_the_history_window_the_setting_names(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "knowledge_entity_catalog_history_days", 45)
    world.records += [_record("eng", "billing")]
    await entity_read.resolve("acme", ["entity:service/billing"])
    await _described("entity:service/billing")
    assert world.windows == [45, 45]


# ---- the full resolution order ----


def _mk(name: str, value: str) -> str:
    return keyed_hash.match_key("acme", name, value)


def _decision(ns: str, a: str, b: str, state: str, *, keep: str = "", id: str = "d1") -> PairRow:
    left, right = pair_ends(a, b)
    return PairRow(
        namespace=ns,
        kind="service",
        left=left,
        right=right,
        decision_id=id,
        pair_kind="record_record",
        state=state,
        name_score=0.0,
        shared_keys=(),
        co_mentions=0,
        person_keys=(),
        keep=keep,
        reason="",
        opened_at=T0,
        decided_at=T0,
        revoked_at=None,
        version=1,
    )


def _holders(world: World, value: str, origins: Sequence[str], *, name: str = "ticket") -> None:
    """One record per origin in eng, each holding `value` under match key `name`, each
    reached by the lookup alias `entity:service/<value>`."""
    for i, origin in enumerate(origins):
        k = f"holder-{i}"
        world.records.append(_record("eng", k, match=[_mk(name, value)], origin=origin))
        world.alias("eng", f"entity:service/{value}", f"entity:service/{k}", LOOKUP)


LOOKUP = AliasReason.LOOKUP_FORM
CHAT, CODE, THIRD = "stream:chat", "stream:code-host", "catalog:people/list"


async def test_a_decision_alias_answers_exactly_and_names_its_decision(world: World) -> None:
    world.records += [_record("eng", "billing"), _record("eng", "billing-v2")]
    world.alias("eng", "entity:service/pay", "entity:service/billing-v2", LOOKUP)
    world.alias(
        "eng",
        "entity:service/pay",
        "entity:service/billing",
        LOOKUP,
        owner="decision:d7",
    )
    got = await entity_read.resolve("acme", ["entity:service/pay"])
    assert got["entity:service/pay"] == entity_read.Resolution(
        ("entity:service/billing",), "strong", "exact", "decision:d7"
    )


async def test_holders_of_one_verified_key_from_distinct_origins_are_one_identity(
    world: World,
) -> None:
    _holders(world, "t-100", [CHAT, CODE])
    got = await entity_read.resolve("acme", ["entity:service/t-100"])
    assert got["entity:service/t-100"] == entity_read.Resolution(
        ("entity:service/holder-0", "entity:service/holder-1"), "strong", "verified"
    )
    world.records.clear()
    world.aliases.clear()
    _holders(world, "t-100", [CHAT, CODE, THIRD])
    got = await entity_read.resolve("acme", ["entity:service/t-100"])
    assert got["entity:service/t-100"].targets == tuple(
        f"entity:service/holder-{i}" for i in range(3)
    )
    assert got["entity:service/t-100"].outcome == "verified"
    assert got["entity:service/t-100"].strength == "strong"


async def test_a_person_value_folds_before_it_is_matched(world: World) -> None:
    world.kinds["person"] = ("eng",)
    for k, origin in (("ada-chat", CHAT), ("ada-code", CODE)):
        world.records.append(
            _record("eng", k, kind="person", origin=origin, match=[_mk("handle", "Straße")])
        )
        world.alias("eng", "entity:person/strasse", f"entity:person/{k}", LOOKUP)
    got = await entity_read.resolve("acme", ["entity:person/Straße"])
    assert got["entity:person/Straße"] == entity_read.Resolution(
        ("entity:person/ada-chat", "entity:person/ada-code"), "strong", "verified"
    )


async def test_holders_that_are_not_one_identity_stay_leads(world: World) -> None:
    """One origin twice is a reused key, two keys are two values, and a `different`
    keeps two records apart: each leaves the holders a tie."""
    tied = entity_read.Resolution(
        ("entity:service/holder-0", "entity:service/holder-1"), "lead", "tied"
    )
    _holders(world, "t-1", [CHAT, CHAT])
    assert (await entity_read.resolve("acme", ["entity:service/t-1"]))["entity:service/t-1"] == tied
    world.records.clear()
    world.aliases.clear()
    _holders(world, "t-1", [CHAT])
    world.records.append(_record("eng", "holder-1", match=[_mk("handle", "t-1")], origin=CODE))
    world.alias("eng", "entity:service/t-1", "entity:service/holder-1", LOOKUP)
    assert (await entity_read.resolve("acme", ["entity:service/t-1"]))["entity:service/t-1"] == tied
    world.records.clear()
    world.aliases.clear()
    _holders(world, "t-1", [CHAT, CODE])
    world.decisions.append(
        _decision("eng", "entity:service/holder-0", "entity:service/holder-1", "different")
    )
    assert (await entity_read.resolve("acme", ["entity:service/t-1"]))["entity:service/t-1"] == tied


async def test_a_same_decision_keeps_one_record_of_two(world: World) -> None:
    world.records += [_record("eng", "billing"), _record("eng", "billing-v2")]
    for target in ("billing", "billing-v2"):
        world.alias(
            "eng", "entity:service/pay", f"entity:service/{target}", AliasReason.EXTERNAL_KEY
        )
    world.decisions.append(
        _decision(
            "eng",
            "entity:service/billing",
            "entity:service/billing-v2",
            "same",
            keep="entity:service/billing-v2",
            id="d3",
        )
    )
    got = await entity_read.resolve("acme", ["entity:service/pay"])
    assert got["entity:service/pay"] == entity_read.Resolution(
        ("entity:service/billing-v2",), "strong", "exact", "decision:d3"
    )
    assert world.decision_reads == [
        ("service", [("eng", ["entity:service/billing", "entity:service/billing-v2"])])
    ]


def _partitioned(world: World, *, window_s: int = 0) -> None:
    world.specs["eng"] = {
        "service": EntitySpec(
            key_pattern="[a-z-]+",
            context=["partition"],
            tie_rule=TieRule(context="partition", window_s=window_s),
        )
    }
    for k, part, seen in (("billing-eu", "eu", 0), ("billing-us", "us", 120)):
        world.records.append(_record("eng", k, attributes={"partition": part}, seen=seen))
        world.alias(
            "eng", "entity:service/billing", f"entity:service/{k}", AliasReason.EXTERNAL_KEY
        )


async def test_a_tie_rule_picks_by_the_mentioning_items_facet(world: World) -> None:
    _partitioned(world)
    world.facets = {("docs", "eu.md"): {"partition": "eu"}, ("docs", "us.md"): {"partition": "us"}}
    links = [
        entity_read.MentionRef("entity:service/billing", "docs", "eu.md"),
        entity_read.MentionRef("entity:service/billing", "docs", "us.md"),
        entity_read.MentionRef("entity:service/billing", "docs", "none.md"),
    ]
    got = await entity_read.resolve_links("acme", links)
    assert got[0] == entity_read.Resolution(
        ("entity:service/billing-eu",), "strong", "exact", "context:partition"
    )
    assert got[1] == entity_read.Resolution(
        ("entity:service/billing-us",), "strong", "exact", "context:partition"
    )
    assert got[2] == entity_read.Resolution(
        ("entity:service/billing-eu", "entity:service/billing-us"), "lead", "tied"
    )
    assert world.facet_reads == [
        ([("docs", "eu.md"), ("docs", "none.md"), ("docs", "us.md")], ["partition"])
    ]


async def test_no_context_read_when_nothing_ties(world: World) -> None:
    world.records.append(_record("eng", "billing"))
    links = [entity_read.MentionRef("entity:service/billing", "docs", "a.md")]
    assert (await entity_read.resolve_links("acme", links))[0].strength == "strong"
    assert world.facet_reads == []


async def test_a_context_miss_falls_to_recency(world: World) -> None:
    _partitioned(world, window_s=60)
    world.facets = {("docs", "eu.md"): {"partition": "ap"}}
    got = await entity_read.resolve_links(
        "acme", [entity_read.MentionRef("entity:service/billing", "docs", "eu.md")]
    )
    assert got == [
        entity_read.Resolution(("entity:service/billing-us",), "strong", "exact", "recency:60")
    ]


async def test_a_tie_no_rule_settles_names_only_the_leads_the_rule_keeps(world: World) -> None:
    """With no pick, the leads are the tied records that share the mentioning item's
    region, then those within the window of the newest of them, and the rules that
    removed a record are the resolution's rule; one region match is still the pick. A
    record in a namespace the caller cannot read counts in none of it."""
    world.specs["eng"] = {
        "service": EntitySpec(
            key_pattern="[a-z0-9-]+",
            context=["region"],
            tie_rule=TieRule(context="region", window_s=600),
        )
    }
    for k, region, seen in (
        ("svc-eu-1", "eu", 0),
        ("svc-eu-2", "eu", 2_000),
        ("svc-eu-3", "eu", 2_300),
        ("svc-us-1", "us", 2_400),
        ("svc-us-2", "us", 2_450),
        ("svc-ap-1", "ap", 100),
    ):
        world.records.append(_record("eng", k, attributes={"region": region}, seen=seen))
        world.alias("eng", "entity:service/svc", f"entity:service/{k}", AliasReason.EXTERNAL_KEY)
    world.records.append(_record("secret", "svc", attributes={"region": "eu"}, seen=9_000))
    world.facets = {("docs", f"{r}.md"): {"region": r} for r in ("eu", "us", "ap")}
    got = await entity_read.resolve_links(
        "acme",
        [
            entity_read.MentionRef("entity:service/svc", "docs", f"{r}.md")
            for r in ("eu", "us", "ap", "none")
        ],
    )
    assert got == [
        entity_read.Resolution(
            ("entity:service/svc-eu-2", "entity:service/svc-eu-3"),
            "lead",
            "tied",
            "context:region,recency:600",
        ),
        entity_read.Resolution(
            ("entity:service/svc-us-1", "entity:service/svc-us-2"),
            "lead",
            "tied",
            "context:region",
        ),
        entity_read.Resolution(("entity:service/svc-ap-1",), "strong", "exact", "context:region"),
        entity_read.Resolution(
            tuple(f"entity:service/svc-{k}" for k in ("eu-2", "eu-3", "us-1", "us-2")),
            "lead",
            "tied",
            "recency:600",
        ),
    ]


async def test_a_tie_past_its_bound_is_narrowed_before_it_is_cut(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Twelve tied records, two in the mentioning item's region, which sort after the
    other ten: the rule keeps those two before the bound cuts anything, so both are
    listed and no cut is noted."""
    noted: list[tuple[str, str]] = []
    monkeypatch.setattr(degradations, "partial", lambda plane, what: noted.append((plane, what)))
    world.specs["eng"] = {
        "service": EntitySpec(
            key_pattern="[a-z0-9-]+", context=["region"], tie_rule=TieRule(context="region")
        )
    }
    tied = [(f"svc-{i:02}", "us") for i in range(10)] + [("svc-eu-1", "eu"), ("svc-eu-2", "eu")]
    for k, region in tied:
        world.records.append(_record("eng", k, attributes={"region": region}))
        world.alias("eng", "entity:service/svc", f"entity:service/{k}", AliasReason.EXTERNAL_KEY)
    world.facets = {("docs", "eu.md"): {"region": "eu"}}
    got = await entity_read.resolve_links(
        "acme", [entity_read.MentionRef("entity:service/svc", "docs", "eu.md")]
    )
    assert got == [
        entity_read.Resolution(
            ("entity:service/svc-eu-1", "entity:service/svc-eu-2"),
            "lead",
            "tied",
            "context:region",
        )
    ]
    assert noted == []


async def test_records_in_two_namespaces_are_never_tie_broken(world: World) -> None:
    _partitioned(world, window_s=60)
    world.records.append(_record("ops", "billing", seen=900))
    got = await entity_read.resolve("acme", ["entity:service/billing"])
    assert got["entity:service/billing"] == entity_read.Resolution(
        ("entity:service/billing-eu", "entity:service/billing-us", "entity:service/billing"),
        "lead",
        "tied",
    )
    assert world.facet_reads == []


async def test_a_name_only_mention_is_suggested_only_where_the_caller_reads(
    world: World,
) -> None:
    world.open += [("eng", "service", "entity:service/ledger")]
    world.open += [("secret", "service", "entity:service/vault")]
    got = await entity_read.resolve(
        "acme", ["entity:service/ledger", "entity:service/vault", "entity:service/other"]
    )
    assert got == {
        "entity:service/ledger": entity_read.SUGGESTED,
        "entity:service/vault": entity_read.UNRESOLVED,
        "entity:service/other": entity_read.UNRESOLVED,
    }
    assert [nss for nss, _kinds, _forms in world.form_reads] == [["eng", "ops"]]


async def test_name_only_mentions_take_one_suggestion_read(world: World) -> None:
    addresses = [f"entity:service/name-{i:02}" for i in range(20)]
    await entity_read.resolve("acme", addresses)
    assert len(world.form_reads) == 1
    assert sorted(world.form_reads[0][2]) == addresses


async def test_before_the_fleet_holds_pairs_no_decision_or_suggestion_is_read(
    world: World,
) -> None:
    world.fleet = False
    world.records += [_record("eng", "a"), _record("eng", "b")]
    for t in ("a", "b"):
        world.alias("eng", "entity:service/x", f"entity:service/{t}", AliasReason.EXTERNAL_KEY)
    world.open += [("eng", "service", "entity:service/y")]
    got = await entity_read.resolve("acme", ["entity:service/x", "entity:service/y"])
    assert got["entity:service/x"].outcome == "tied"
    assert got["entity:service/y"] == entity_read.UNRESOLVED
    assert world.decision_reads == [] and world.form_reads == []


def _fits_a_field(calls: Sequence[Any]) -> bool:
    from server.core.ch_params import FIELD_BYTES, rendered_width

    return all(
        sum(map(rendered_width, value)) <= FIELD_BYTES
        for stmt in calls
        for value in stmt.params.values()
        if isinstance(value, list)
    )


async def test_the_decision_read_binds_every_group_in_one_read_a_form_field_a_parameter() -> None:
    """Records with long keys outgrow one form field: the decisions read binds the records
    every address reached in one read, their ends in as many parameters as they need, so
    no decision between two of them is lost, and serves each decision once."""
    long = "entity:service/" + "x" * 500
    groups = [("eng", [f"{long}-{i:03}a", f"{long}-{i:03}b"]) for i in range(150)]
    groups.append(groups[0])  # a group named twice, its decisions served once
    stored = [
        pairs_store.pair_row(
            "acme",
            ns,
            PairEvidence("service", left, right, "record_record", 0.0),
            co_mentions=0,
            opened_at=T0,
            version=1,
            actor="human:dana@example.com",
            source_class="direct",
            state="different",
        )
        | {"decision_id": f"d{i:03}"}
        for i, (ns, (left, right)) in enumerate(groups[:-1])
    ]

    def among(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        ends = {e for name, part in params.items() if name.startswith("ends") for e in part}
        return [
            d
            for d in stored
            if d["namespace"] in params["nss"] and {d["left_address"], d["right_address"]} <= ends
        ]

    ch = RecordingCH().on("decision_id != ''", among)
    got = await pairs_store.decisions_among("acme", "service", groups, ch=ch)  # type: ignore[arg-type]
    (read,) = ch.calls
    assert sum(name.startswith("ends") for name in read.params) > 2 and _fits_a_field(ch.calls)
    assert sorted(d.decision_id for d in got) == [d["decision_id"] for d in stored]


async def test_the_decision_read_pages_past_a_full_page_and_cuts_none() -> None:
    """More decisions among the records one read binds than a page serves are read page
    by page in sort key order, each read on from the last decision the one before
    served, so a `different` past the first page still keeps its records apart."""
    ends = [f"entity:service/s{i:02}" for i in range(50)]
    stored = [
        pairs_store.pair_row(
            "acme",
            "eng",
            PairEvidence("service", left, right, "record_record", 0.0),
            co_mentions=0,
            opened_at=T0,
            version=1,
            actor="human:dana@example.com",
            source_class="direct",
            state="different",
        )
        | {"decision_id": f"d{i:02}{j:02}"}
        for i, left in enumerate(ends)
        for j, right in enumerate(ends[i + 1 :])
    ]

    def at(d: dict[str, Any]) -> tuple[str, str, str, str]:
        return (d["namespace"], d["left_address"], d["right_address"], d["decision_id"])

    def among(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        past = (params["dn"], params["dl"], params["dr"], params["dd"])
        return sorted((d for d in stored if at(d) > past), key=at)[: params["n"]]

    ch = RecordingCH().on("decision_id != ''", among)
    got = await pairs_store.decisions_among("acme", "service", [("eng", ends)], ch=ch)  # type: ignore[arg-type]
    assert len(stored) > pairs_store.DECISIONS_READ_MAX
    assert {(d.namespace, d.left, d.right, d.decision_id) for d in got} == set(map(at, stored))
    last = at(sorted(stored, key=at)[pairs_store.DECISIONS_READ_MAX - 1])
    assert [tuple(c.params[k] for k in ("dn", "dl", "dr", "dd")) for c in ch.calls] == [
        ("", "", "", ""),
        last,
    ]
    flat = " ".join(ch.calls[0].sql.split())
    assert flat.endswith(
        "ORDER BY namespace, left_address, right_address, decision_id LIMIT {n:UInt32}"
    )


async def test_the_suggestion_and_facet_reads_cut_their_lists_to_a_form_field() -> None:
    """Long addresses and item URIs outgrow one form field: the open suggestion read and
    the mentioning items' facet read cut them, and each one is answered."""
    from server.knowledge.store import document_facets

    forms = [f"entity:service/{'y' * 500}-{i:04}" for i in range(1_200)]
    ch = RecordingCH().on("SELECT DISTINCT a", lambda sql, p: [{"a": f} for f in p["forms"]])
    got = await pairs_store.open_suggestion_forms("acme", ["eng"], ["service"], forms, ch=ch)  # type: ignore[arg-type]
    assert sorted(got) == forms and len(ch.calls) > 2 and _fits_a_field(ch.calls)
    assert max(len(c.params["forms"]) for c in ch.calls) <= pairs_store.FORMS_READ_MAX

    owners = [("docs", f"https://example.com/{'p' * 500}/{i:03}.md") for i in range(300)]
    ch = RecordingCH().on(
        "uniqExact(value) = 1",
        lambda sql, p: [
            {"namespace": ns, "source_uri": uri, "field": "partition", "only": "eu"}
            for ns, uri in p["owners"]
        ],
    )
    facets = await document_facets.context_facets("acme", owners, ["partition"], ch=ch)  # type: ignore[arg-type]
    assert facets == {o: {"partition": "eu"} for o in owners}
    assert len(ch.calls) > 1 and _fits_a_field(ch.calls)


async def test_an_unreadable_alias_resolves_as_if_it_did_not_exist(world: World) -> None:
    world.records += [_record("secret", "vault"), _record("eng", "vault-eng")]
    world.alias("secret", "entity:service/v", "entity:service/vault", AliasReason.EXTERNAL_KEY)
    with_row = await entity_read.resolve("acme", ["entity:service/v", "entity:service/vault"])
    world.aliases.clear()
    without = await entity_read.resolve("acme", ["entity:service/v", "entity:service/vault"])
    assert (
        with_row
        == without
        == {
            "entity:service/v": entity_read.UNRESOLVED,
            "entity:service/vault": entity_read.UNRESOLVED,
        }
    )


async def test_each_link_counts_once(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    """One counter add per outcome, its links counted together."""
    counted: list[tuple[str, int]] = []
    monkeypatch.setattr(
        entity_read.metrics, "record_entity_resolution", lambda o, n: counted.append((o, n))
    )
    world.records.append(_record("eng", "billing"))
    links = [
        entity_read.MentionRef("entity:service/billing", "docs", "a.md"),
        entity_read.MentionRef("entity:service/billing", "docs", "b.md"),
        entity_read.MentionRef("entity:service/nothing", "docs", "a.md"),
    ]
    await entity_read.resolve_links("acme", links)
    assert sorted(counted) == [("exact", 2), ("unresolved", 1)]


async def test_a_recent_identity_key_reads_aliases_and_decisions_sequentially(
    world: World,
) -> None:
    world.records += [_record("eng", "a"), _record("eng", "b")]
    for t in ("a", "b"):
        world.alias("eng", "entity:service/x", f"entity:service/{t}", AliasReason.EXTERNAL_KEY)
    await entity_read.resolve("acme", ["entity:service/x"])
    assert world.sequential == []
    world.marked = frozenset({"eng"})
    await entity_read.resolve("acme", ["entity:service/x"])
    assert world.sequential == ["aliases", "decisions"]


def test_an_entity_node_is_live_only_when_resolved_strongly() -> None:
    strong = entity_read.Resolution(("entity:service/a",), "strong", "exact")
    lead = entity_read.Resolution(("entity:service/a",), "lead", "tied")
    assert entity_read.node_state(strong) == "live"
    assert entity_read.node_state(lead) == "unresolved"
    assert entity_read.node_state(entity_read.SUGGESTED) == "unresolved"
