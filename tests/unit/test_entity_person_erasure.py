"""What a person's erasure plans of the entity plane, and what its step leaves.

The plan:
- the person's records: those any version of which held a person key, or written under
  their user id;
- one hop from them, by a verified key or an unrevoked `same`, never a second, judged
  over the holders the reads serve; a key many records share is read no further than
  tells it shared;
- the addresses a mention of them names: declared aliases, every alias their records and
  decisions own, retracted ones too, and each mention a `same` tied to a record, never
  one only suggested;
- each address only in the namespace where it is theirs, and none that a record outside
  the plan holds there, unless that record retired past the history window;
- mention links only of the addresses no one else holds in any namespace of the reach
  that holds their kind, every page of those namespaces read now and uncut, never a
  caller's capped list;
- a record's own address naming its pair rows where someone else's alias holds it, and a
  stranger's `same` on it kept;
- under a reach, every read binds it; past a bound, the plan fails closed.

The step, over clickhouse-local: none of the person's rows left and every stranger's
kept, the person's alias row whose owner-keyed copy is missing deleted by its key, and
each row left counted once in each table.
"""

from __future__ import annotations

import functools
from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from itertools import batched
from pathlib import Path
from typing import Any

import pytest

from server.core import keyed_hash
from server.core.errors import LoomServerError
from server.erasure.domain.person_hash import person_hash
from server.identity.app import namespace_ontology
from server.identity.store import ontology as ontology_store
from server.knowledge.app import entity_link_reads
from server.memory.app import entity_person_erasure as plans
from server.memory.domain import entity_kinds as ek
from server.memory.domain.entity_kinds import EntityRecord, EntitySpec, address_of
from server.memory.domain.entity_suggest import PairEvidence, PairKind, PairRow
from server.memory.store import entity_pairs as pairs_store
from server.memory.store import entity_records as records_store
from tests.unit.ch_fake import RecordingCH
from tests.unit.clickhouse_local import CLICKHOUSE

ORG = "acme"
KIND = "employee"
T0 = datetime(2026, 5, 1, 12, 0, 0)
HR, CHAT = "catalog:hr/list", "stream:chat"
SPEC = EntitySpec(
    key_pattern="[a-z][a-z0-9-]{1,40}",
    names=["name"],
    match_keys=[{"name": "email", "contact": True}, {"name": "handle"}],  # type: ignore[list-item]
    person=True,
)


@pytest.fixture(autouse=True)
def entity_hash_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(keyed_hash, "_label_keys", {})
    keyed_hash.set_entity_key(b"k" * keyed_hash.ENTITY_KEY_BYTES)


def _keys(*emails: str) -> list[str]:
    return keyed_hash.contact_keys(person_hash(ORG, "email", e) for e in emails)


def _addr(key: str) -> str:
    return address_of(KIND, key)


@dataclass
class Plane:
    """The entity tables a plan reads, in memory: every version of each record and pair
    row, and the alias addresses each owner asserted. The reads answer as the store's
    statements do, and each records the namespaces it bound."""

    records: list[dict[str, Any]] = field(default_factory=list)
    pairs: list[PairRow] = field(default_factory=list)
    aliases: dict[tuple[str, str], set[str]] = field(default_factory=dict)
    # (namespace, alias address) -> the records its live aliases resolve it to
    targets: dict[tuple[str, str], set[str]] = field(default_factory=dict)
    bound: list[tuple[str, list[str] | None]] = field(default_factory=list)
    history_days: list[int] = field(default_factory=list)
    per_key: list[int] = field(default_factory=list)
    holding_per_key: list[int] = field(default_factory=list)
    # namespaces holding records of the kind whose ontology no longer holds it
    kindless: set[str] = field(default_factory=set)

    def record(
        self,
        key: str,
        *,
        ns: str = "eng",
        origin: str = HR,
        email: str = "",
        handle: str = "",
        aliases: Sequence[str] = (),
        user_id: str = "-",
        version: int = 1,
        retired_days_ago: int | None = None,
    ) -> None:
        values = {"email": [email] if email else [], "handle": [handle] if handle else []}
        r = ek.record_input(ORG, KIND, SPEC, key=key, aliases=aliases, match_values=values)
        retired = None if retired_days_ago is None else T0 - timedelta(days=retired_days_ago)
        self.records.append(
            {
                "namespace": ns,
                "kind": KIND,
                "key": key,
                "origin": origin,
                "aliases": r.aliases,
                "match_keys": r.match_keys,
                "person_keys": r.person_keys,
                "user_id": user_id,
                "version": version,
                "retired_at": retired,
            }
        )

    def decision(
        self,
        a: str,
        b: str,
        decision_id: str,
        *,
        ns: str = "eng",
        state: str = "same",
        pair_kind: str = "record_record",
        keep: str = "",
        revoked: bool = False,
        version: int = 1,
    ) -> None:
        left, right = ek.pair_ends(a, b)
        self.pairs.append(
            pairs_store.as_read(
                pairs_store.decision_row(
                    ORG,
                    ns,
                    kind=KIND,
                    left=left,
                    right=right,
                    decision_id=decision_id,
                    pair_kind=pair_kind,
                    decision=state,
                    keep=keep or left,
                    reason="",
                    actor="human:bo",
                    source_class="direct",
                    person_keys=[],
                    decided_at=T0,
                    version=version,
                    revoked_at=T0 if revoked else None,
                )
            )
        )

    def suggestion(self, mention: str, record: str, *, ns: str = "eng") -> None:
        left, right = ek.pair_ends(mention, record)
        e = ek_evidence(left, right)
        self.pairs.append(
            pairs_store.as_read(
                pairs_store.pair_row(
                    ORG,
                    ns,
                    e,
                    co_mentions=1,
                    opened_at=T0,
                    version=1,
                    actor="process:entity-suggest",
                    source_class="derived",
                )
            )
        )

    @staticmethod
    def _served(r: dict[str, Any], history_days: int) -> bool:
        """Whether a read serves the record: live, or retired within the window as of T0."""
        return r["retired_at"] is None or r["retired_at"] > T0 - timedelta(days=history_days)

    def _newest(self) -> dict[tuple[str, str, str], dict[str, Any]]:
        out: dict[tuple[str, str, str], dict[str, Any]] = {}
        for r in self.records:
            ref = (r["namespace"], r["kind"], r["key"])
            if ref not in out or r["version"] > out[ref]["version"]:
                out[ref] = r
        return out

    @staticmethod
    def _entity(r: dict[str, Any]) -> EntityRecord:
        return EntityRecord(
            namespace=r["namespace"],
            kind=r["kind"],
            key=r["key"],
            origin=r["origin"],
            partition="",
            names=(),
            name_keys=(),
            aliases=tuple(r["aliases"]),
            match_keys=tuple(r["match_keys"]),
            attributes={},
            state="live" if r["retired_at"] is None else "retired",
            retired_at=r["retired_at"],
            first_seen=T0,
            last_seen=T0,
            version=r["version"],
            person_keys=tuple(r["person_keys"]),
        )

    def install(self, monkeypatch: pytest.MonkeyPatch) -> Plane:
        p = self

        async def person_refs(
            org: str,
            contact_keys: Sequence[str],
            user_id: str | None,
            namespaces: Sequence[str] | None,
            *,
            limit: int,
        ) -> list[records_store.PersonRow]:
            p.bound.append(("person_refs", None if namespaces is None else list(namespaces)))
            found: dict[tuple[str, str, str], set[str]] = {}
            for r in p.records:
                held = set(contact_keys) & set(r["person_keys"]) or r["user_id"] == user_id
                if held and (namespaces is None or r["namespace"] in namespaces):
                    found.setdefault((r["namespace"], r["kind"], r["key"]), set()).update(
                        r["aliases"]
                    )
            rows = [records_store.PersonRow(*ref, tuple(sorted(a))) for ref, a in found.items()]
            return rows[: limit + 1]

        async def rows_of_refs(
            org: str, refs: Sequence[tuple[str, str, str]], *, history_days: int | None = None
        ) -> list[EntityRecord]:
            p.bound.append(("rows_of_refs", sorted({ns for ns, _, _ in refs})))
            newest = p._newest()
            return [
                p._entity(newest[ref])
                for ref in refs
                if ref in newest and (history_days is None or p._served(newest[ref], history_days))
            ]

        async def by_match_keys(
            org: str,
            namespaces: Sequence[str],
            kind: str,
            match_keys: Sequence[str],
            *,
            history_days: int,
            limit: int,
        ) -> dict[tuple[str, str], list[EntityRecord]]:
            p.bound.append(("by_match_keys", list(namespaces)))
            p.history_days.append(history_days)
            p.per_key.append(limit)
            out: dict[tuple[str, str], list[EntityRecord]] = {}
            for (ns, k, _), r in sorted(p._newest().items()):
                if ns not in namespaces or k != kind or not p._served(r, history_days):
                    continue
                for mk in set(r["match_keys"]) & set(match_keys):
                    held = out.setdefault((ns, mk), [])
                    if len(held) < limit:
                        held.append(p._entity(r))
            return out

        async def alias_targets(
            org: str, keys: Sequence[int], namespaces: Sequence[str] | None, *, per_key: int
        ) -> dict[tuple[str, int], list[str]]:
            p.bound.append(("alias_targets", None if namespaces is None else list(namespaces)))
            out: dict[tuple[str, int], list[str]] = {}
            for (ns, a), canon in p.targets.items():
                k = plans.address_key(ORG, a)
                if k in keys and (namespaces is None or ns in namespaces):
                    out[(ns, k)] = sorted(canon)[:per_key]
            return out

        async def kind_namespace_pages(
            org: str, kind: str, namespaces: Sequence[str] | None = None
        ) -> AsyncIterator[tuple[str, ...]]:
            p.bound.append(
                ("kind_namespace_pages", None if namespaces is None else list(namespaces))
            )
            held = sorted({r["namespace"] for r in p.records if r["kind"] == kind} - p.kindless)
            held = [ns for ns in held if namespaces is None or ns in namespaces]
            for page in batched(held, namespace_ontology.KIND_NAMESPACES_MAX):
                yield page

        async def capped(*_: Any, **__: Any) -> list[Any]:
            raise AssertionError("an erasure plan reads a kind's namespaces uncut, now")

        async def refs_holding(
            org: str,
            namespaces: Sequence[str],
            kind: str,
            keys: Sequence[str],
            *,
            per_key: int,
            history_days: int,
        ) -> set[tuple[str, str, str]]:
            p.bound.append(("refs_holding", list(namespaces)))
            p.holding_per_key.append(per_key)
            held = (
                ref
                for ref, r in p._newest().items()
                if ref[0] in namespaces
                and ref[1:] in {(kind, k) for k in keys}
                and p._served(r, history_days)
            )
            # ORDER BY key, namespace LIMIT per_key BY key
            out: set[tuple[str, str, str]] = set()
            for ref in sorted(held, key=lambda ref: (ref[2], ref[0])):
                if sum(r[2] == ref[2] for r in out) < per_key:
                    out.add(ref)
            return out

        async def decisions_among(
            org: str, kind: str, groups: Sequence[tuple[str, Sequence[str]]]
        ) -> list[PairRow]:
            namespaces = [ns for ns, _ in groups]
            ends = {e for _, group in groups for e in group}
            p.bound.append(("decisions_among", namespaces))
            newest: dict[tuple[str, str, str, str], PairRow] = {}
            for r in p.pairs:
                k = (r.namespace, r.left, r.right, r.decision_id)
                if k not in newest or r.version > newest[k].version:
                    newest[k] = r
            return [
                r
                for r in newest.values()
                if r.namespace in namespaces and r.in_force and r.left in ends and r.right in ends
            ]

        async def pairs_naming(
            org: str,
            namespaces: Sequence[str],
            kinds: Sequence[str],
            ends: Sequence[str],
            *,
            limit: int,
        ) -> list[PairRow]:
            p.bound.append(("pairs_naming", list(namespaces)))
            return [
                r
                for r in p.pairs
                if r.namespace in namespaces and (r.left in ends or r.right in ends)
            ][: limit + 1]

        async def aliases_owned_by(
            org: str, owners: Sequence[tuple[str, str]], *, limit: int
        ) -> set[tuple[str, str]]:
            p.bound.append(("aliases_owned_by", sorted({ns for ns, _ in owners})))
            return {(o[0], a) for o in owners for a in p.aliases.get(o, set())}

        monkeypatch.setattr(records_store, "person_refs", person_refs)
        monkeypatch.setattr(records_store, "rows_of_refs", rows_of_refs)
        monkeypatch.setattr(records_store, "by_match_keys", by_match_keys)
        monkeypatch.setattr(records_store, "refs_holding", refs_holding)
        monkeypatch.setattr(namespace_ontology, "kind_namespace_pages", kind_namespace_pages)
        # every read of a kind's namespaces but the plan's own pages: a caller's capped list
        monkeypatch.setattr(ontology_store, "entity_kind_namespaces", capped)
        monkeypatch.setattr(ontology_store, "person_kind_specs", capped)
        monkeypatch.setattr(pairs_store, "decisions_among", decisions_among)
        monkeypatch.setattr(pairs_store, "pairs_naming", pairs_naming)
        monkeypatch.setattr(entity_link_reads, "aliases_owned_by", aliases_owned_by)
        monkeypatch.setattr(entity_link_reads, "alias_targets", alias_targets)
        return self


def ek_evidence(left: str, right: str) -> Any:
    from server.memory.domain.entity_suggest import PairEvidence

    return PairEvidence(KIND, left, right, "mention_record", 0.9)


@pytest.fixture
def plane(monkeypatch: pytest.MonkeyPatch) -> Plane:
    return Plane().install(monkeypatch)


def _addresses(p: plans.PersonPlan) -> set[str]:
    return {a for _, a in p.ends}


async def test_a_record_any_version_of_which_held_the_email_is_the_persons(plane: Plane) -> None:
    plane.record("ada", email="ada@example.com", version=1)
    plane.record("ada", version=2)  # the newest no longer holds it
    plane.record("ada-bot", user_id="ada")
    plane.record("bea", email="bea@example.com")
    p = await plans.plan(ORG, _keys(" ADA@Example.com "), user_id="ada")
    assert p.own == (("eng", KIND, "ada"), ("eng", KIND, "ada-bot"))
    assert p.joined == ()
    assert _addr("bea") not in _addresses(p)


async def test_a_verified_key_joins_its_other_holder_and_a_reused_one_joins_none(
    plane: Plane,
) -> None:
    plane.record("ada", email="ada@example.com", handle="ada-l")
    plane.record("ada-chat", origin=CHAT, handle="ada-l")
    # one origin giving a key to two records reuses it: the key names no one identity
    plane.record("cy", email="cy@example.com", handle="cy-h")
    plane.record("cy-chat", origin=CHAT, handle="cy-h")
    plane.record("cy-2", handle="cy-h")
    assert (await plans.plan(ORG, _keys("ada@example.com"), user_id=None)).joined == (
        ("eng", KIND, "ada-chat"),
    )
    p = await plans.plan(ORG, _keys("cy@example.com"), user_id=None)
    assert (p.own, p.joined) == ((("eng", KIND, "cy"),), ())


async def test_a_holder_retired_past_the_history_window_takes_no_part_in_a_join(
    plane: Plane, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The plan joins what the reads join: they serve the holders live or retired within
    the history window, so a long-retired holder neither makes a key look reused nor
    joins a stranger's record."""
    monkeypatch.setattr(plans.settings, "knowledge_entity_catalog_history_days", 30)
    plane.record("ada", email="ada@example.com", handle="ada-l")
    plane.record("ada-chat", origin=CHAT, handle="ada-l")
    plane.record("ada-2019", handle="ada-l", retired_days_ago=90)  # ada's origin again
    plane.record("al-mail", origin="stream:mail", handle="ada-l", retired_days_ago=90)
    p = await plans.plan(ORG, _keys("ada@example.com"), user_id=None)
    assert p.joined == (("eng", KIND, "ada-chat"),)
    assert plane.history_days == [30]


async def test_a_key_joins_nothing_once_the_persons_own_holder_left_the_window(
    plane: Plane, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The person's record holding the handle retired past the history window, and a new
    hire's two records from two origins hold it now: the reads join those two to each
    other, never to the person, so neither is planned."""
    monkeypatch.setattr(plans.settings, "knowledge_entity_catalog_history_days", 30)
    plane.record("ada", email="ada@example.com", handle="ada-l", retired_days_ago=90)
    plane.record("al-hr", handle="ada-l")
    plane.record("al-chat", origin=CHAT, handle="ada-l")
    p = await plans.plan(ORG, _keys("ada@example.com"), user_id=None)
    assert (p.own, p.joined) == ((("eng", KIND, "ada"),), ())


async def test_a_key_many_records_hold_is_read_no_further_and_joins_none(
    plane: Plane, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each key's holders are read to one past what one identity has: a handle a whole
    team shares joins no one, and its holders count toward no plan bound."""
    monkeypatch.setattr(plans, "PLAN_RECORDS_MAX", 3)
    plane.record("ada", email="ada@example.com", handle="team")
    for i in range(20):
        plane.record(f"m{i:02}", origin=f"stream:s{i}", handle="team")
    p = await plans.plan(ORG, _keys("ada@example.com"), user_id=None)
    assert p.joined == ()
    assert plane.per_key == [ek.VERIFIED_HOLDERS_MAX + 1]


async def test_the_different_decisions_are_read_once_per_kind_and_kept_in_their_namespace(
    plane: Plane,
) -> None:
    """`ada` shares the handle `h` with `al` from another origin in both `eng` and `ops`,
    and a `different` keeps the two apart in `ops` alone: one read of the kind's decisions
    serves both namespaces, and `al` joins her in `eng` only."""
    for ns in ("eng", "ops"):
        plane.record("ada", ns=ns, email="ada@example.com", handle="h")
        plane.record("al", ns=ns, origin=CHAT, handle="h")
    plane.decision(_addr("ada"), _addr("al"), "d1", ns="ops", state="different")
    p = await plans.plan(ORG, _keys("ada@example.com"), user_id=None)
    assert p.joined == (("eng", KIND, "al"),)
    assert [b for b in plane.bound if b[0] == "decisions_among"] == [
        ("decisions_among", ["eng", "ops"])
    ]


async def test_a_same_decision_joins_one_hop_and_no_second(plane: Plane) -> None:
    for key in ("ada", "ada-old", "ada-older", "bea"):
        plane.record(key, email="ada@example.com" if key == "ada" else "")
    plane.decision(_addr("ada"), _addr("ada-old"), "d1")
    plane.decision(_addr("ada-old"), _addr("ada-older"), "d2")
    plane.decision(_addr("ada"), _addr("bea"), "d3", revoked=True)
    plane.decision(_addr("ada"), _addr("bea"), "d4", state="different")
    p = await plans.plan(ORG, _keys("ada@example.com"), user_id=None)
    assert p.joined == (("eng", KIND, "ada-old"),)
    # every decision naming a planned record goes with it, and so do the aliases it owns
    assert {o for _, o in p.alias_owners} == {
        _addr("ada"),
        _addr("ada-old"),
        *(f"decision:d{i}" for i in range(1, 5)),
    }
    assert not {_addr("ada-older"), _addr("bea")} & _addresses(p)


async def test_a_decision_revoked_in_a_later_version_joins_nothing(plane: Plane) -> None:
    plane.record("ada", email="ada@example.com")
    plane.record("ada-old")
    plane.decision(_addr("ada"), _addr("ada-old"), "d1", version=1)
    plane.decision(_addr("ada"), _addr("ada-old"), "d1", version=2, revoked=True)
    assert (await plans.plan(ORG, _keys("ada@example.com"), user_id=None)).joined == ()


async def test_the_addresses_are_aliases_owned_and_decided_mentions_never_suggested_ones(
    plane: Plane,
) -> None:
    plane.record("ada", email="ada@example.com", aliases=[_addr("ada-lovelace")])
    plane.decision(
        _addr("a-lovelace"), _addr("ada"), "m1", pair_kind="mention_record", keep=_addr("ada")
    )
    plane.decision(
        _addr("a-l"),
        _addr("ada"),
        "m2",
        pair_kind="mention_record",
        keep=_addr("ada"),
        revoked=True,
    )
    plane.suggestion(_addr("al"), _addr("ada"))
    # a lookup alias the record holds, and one an earlier value held, since retracted
    plane.aliases[("eng", _addr("ada"))] = {_addr("ada-l"), _addr("ada-handle-old")}
    plane.aliases[("eng", "decision:m1")] = {_addr("a-lovelace")}
    p = await plans.plan(ORG, _keys("ada@example.com"), user_id=None)
    assert _addresses(p) == {
        _addr("ada"),
        _addr("ada-lovelace"),
        _addr("ada-l"),
        _addr("ada-handle-old"),
        _addr("a-lovelace"),
        _addr("a-l"),
    }
    assert p.address_keys == tuple(sorted({plans.address_key(ORG, a) for a in _addresses(p)}))
    assert set(p.alias_owners) == {
        ("eng", _addr("ada")),
        ("eng", "decision:m1"),
        ("eng", "decision:m2"),
    }


async def test_an_address_is_the_persons_only_in_the_namespace_where_it_was_found(
    plane: Plane,
) -> None:
    """An entity address names no namespace: a mention `eng` tied to the person may be a
    stranger's in `ops`, where another decision ties it to another record. Each address is
    planned in the namespace of the record, owner or decision it came from."""
    plane.record("ada", email="ada@example.com", aliases=[_addr("ada-lovelace")])
    plane.record("ada", ns="ops", email="ada@example.com")
    plane.record("bea", ns="ops")
    plane.decision(_addr("a-l"), _addr("ada"), "m1", pair_kind="mention_record", keep=_addr("ada"))
    plane.decision(
        _addr("a-l"), _addr("bea"), "m2", ns="ops", pair_kind="mention_record", keep=_addr("bea")
    )
    plane.aliases[("ops", _addr("ada"))] = {_addr("ada-ops")}
    plane.targets[("eng", _addr("a-l"))] = {_addr("ada")}
    plane.targets[("ops", _addr("a-l"))] = {_addr("bea")}  # the alias of `m2`
    p = await plans.plan(ORG, _keys("ada@example.com"), user_id=None)
    assert p.ends == {
        ("eng", _addr("ada")),
        ("eng", _addr("ada-lovelace")),
        ("eng", _addr("a-l")),
        ("ops", _addr("ada")),
        ("ops", _addr("ada-ops")),
    }
    assert ("ops", plans.address_key(ORG, _addr("a-l"))) not in p.end_keys
    assert ("ops", "decision:m2") not in p.alias_owners
    # A mention link names no namespace: one of `a-l` may resolve to bea, so none goes.
    assert plans.address_key(ORG, _addr("a-l")) not in p.address_keys
    assert plans.address_key(ORG, _addr("ada-lovelace")) in p.address_keys


async def test_a_mention_link_goes_by_an_address_no_one_else_holds_in_the_reach(
    plane: Plane,
) -> None:
    """Ada's records are `ada` and `ada-2` in `eng`, and `ops` holds a stranger's record
    keyed `ada-2` too. A mention resolves through every namespace its reader can read, so
    a mention link of `ada-2` may name the stranger and stays, while `ada-2`'s alias and
    pair rows in `eng` go by it. A reach of `eng` alone reads nothing of `ops`, so there
    the links of `ada-2` go."""
    plane.record("ada", email="ada@example.com")
    plane.record("ada-2", email="ada@example.com")
    plane.record("ada-2", ns="ops")
    p = await plans.plan(ORG, _keys("ada@example.com"), user_id=None)
    assert {("eng", _addr("ada")), ("eng", _addr("ada-2"))} <= p.ends
    assert p.address_keys == (plans.address_key(ORG, _addr("ada")),)
    assert ("refs_holding", ["eng", "ops"]) in plane.bound
    scoped = await plans.plan(ORG, _keys("ada@example.com"), user_id=None, namespaces=["eng"])
    assert set(scoped.address_keys) == {plans.address_key(ORG, _addr(k)) for k in ("ada", "ada-2")}


async def test_a_strangers_record_retired_past_the_window_holds_no_address(
    plane: Plane, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A stranger's `ada-2` in `ops` and their `ada-x` in `eng` retired past the history
    window: no read that resolves a mention serves them, so neither holds Ada's address.
    The mention links of `ada-2` go, and `ada-x`, an alias of Ada's record, is hers in
    `eng`. A stranger's record retired within the window still holds `ada-3`."""
    monkeypatch.setattr(plans.settings, "knowledge_entity_catalog_history_days", 30)
    plane.record("ada", email="ada@example.com", aliases=[_addr("ada-x")])
    plane.record("ada-2", email="ada@example.com")
    plane.record("ada-3", email="ada@example.com")
    plane.record("ada-2", ns="ops", retired_days_ago=90)
    plane.record("ada-x", retired_days_ago=90)
    plane.record("ada-3", ns="ops", retired_days_ago=10)
    p = await plans.plan(ORG, _keys("ada@example.com"), user_id=None)
    key = {k: plans.address_key(ORG, _addr(k)) for k in ("ada", "ada-2", "ada-3", "ada-x")}
    assert p.address_keys == tuple(sorted(key[k] for k in ("ada", "ada-2", "ada-x")))
    assert ("eng", key["ada-x"]) in p.end_keys


async def test_a_record_in_a_namespace_that_no_longer_holds_its_kind_keeps_no_link(
    plane: Plane,
) -> None:
    """`ops` holds a record keyed `ada-2` from before its ontology dropped the kind. A
    mention resolves only through the namespaces that hold its kind, so no mention of
    `ada-2` can name that record: the other holders are read in `eng` alone, on the sort
    key, and the mention links of `ada-2` go with Ada's."""
    plane.record("ada", email="ada@example.com")
    plane.record("ada-2", email="ada@example.com")
    plane.record("ada-2", ns="ops")
    plane.kindless = {"ops"}
    p = await plans.plan(ORG, _keys("ada@example.com"), user_id=None)
    assert set(p.address_keys) == {plans.address_key(ORG, _addr(k)) for k in ("ada", "ada-2")}
    assert [b for b in plane.bound if b[0] == "refs_holding"] == [("refs_holding", ["eng"])]


async def test_an_address_a_record_outside_the_plan_holds_too_is_not_the_persons(
    plane: Plane,
) -> None:
    """`ada` and `al` share the handle `h`, with a `different` in force between them, so
    each holds the lookup alias `h`; an admin tied the mention `mo` to `ada`, and a record
    since took `mo` as its key; ten records hold the handle `crew`. A mention of any of the
    three may name someone else: only `ada`'s own handle `ada-x`, which no one else holds,
    is planned, and the rows that tie the others to her still go with her record and
    decisions."""
    plane.record("ada", email="ada@example.com", handle="h")
    plane.record("al", origin=CHAT, handle="h")
    plane.record("mo")
    plane.decision(_addr("ada"), _addr("al"), "d1", state="different")
    plane.decision(_addr("mo"), _addr("ada"), "m1", pair_kind="mention_record", keep=_addr("ada"))
    plane.aliases[("eng", _addr("ada"))] = {_addr("h"), _addr("ada-x"), _addr("crew")}
    plane.aliases[("eng", "decision:m1")] = {_addr("mo")}
    plane.targets[("eng", _addr("h"))] = {_addr("ada"), _addr("al")}
    plane.targets[("eng", _addr("mo"))] = {_addr("ada")}
    plane.targets[("eng", _addr("ada-x"))] = {_addr("ada")}
    plane.targets[("eng", _addr("crew"))] = {_addr("ada"), *(_addr(f"c{i}") for i in range(9))}
    p = await plans.plan(ORG, _keys("ada@example.com"), user_id=None)
    assert p.joined == ()
    assert p.ends == {("eng", _addr("ada")), ("eng", _addr("ada-x"))}
    assert set(p.alias_owners) == {
        ("eng", _addr("ada")),
        ("eng", "decision:d1"),
        ("eng", "decision:m1"),
    }
    assert ("alias_targets", None) in plane.bound


async def test_an_address_a_stranger_holds_in_its_namespace_is_found_past_the_key_bound(
    plane: Plane,
) -> None:
    """Ada's record in `sales` owns the lookup alias `bob`, and a stranger's records keyed
    `bob` are in `eng`, `hr` and `sales`. The read that tells whether anyone else holds
    `bob` in the reach stops at `eng` and `hr`; the point read of `bob` in `sales` still
    finds the stranger there, so neither the alias rows keyed by `bob` nor the pair rows
    naming it in `sales` are hers, and no mention link of it goes."""
    plane.record("ada", ns="sales", email="ada@example.com")
    for ns in ("eng", "hr", "sales"):
        plane.record("bob", ns=ns)
    plane.aliases[("sales", _addr("ada"))] = {_addr("bob")}
    p = await plans.plan(ORG, _keys("ada@example.com"), user_id=None)
    ada = plans.address_key(ORG, _addr("ada"))
    assert p.ends == {("sales", _addr("ada"))}
    assert (p.end_keys, p.address_keys) == ((("sales", ada),), (ada,))
    assert plane.holding_per_key == [2]


async def test_a_records_own_address_another_alias_holds_names_only_its_pair_rows(
    plane: Plane,
) -> None:
    """A stranger's record `al` holds the handle `ada`, so its lookup alias resolves the
    address of Ada's record to `al`. The pair rows naming Ada's record still go by that
    address, but the stranger's alias row keyed by it stays, and so do its mention links,
    which may name `al`; Ada's own alias rows go by their owner."""
    plane.record("ada", email="ada@example.com")
    plane.record("al", origin=CHAT, handle="ada")
    plane.targets[("eng", _addr("ada"))] = {_addr("al")}
    p = await plans.plan(ORG, _keys("ada@example.com"), user_id=None)
    assert p.ends == {("eng", _addr("ada"))}
    assert (p.end_keys, p.address_keys) == ((), ())
    assert p.alias_owners == (("eng", _addr("ada")),)


async def test_a_strangers_same_on_a_records_own_address_is_kept(plane: Plane) -> None:
    """Before Ada's record took `ada` as its key, an admin tied the mention `ada` to the
    stranger `al`, revoked that and tied it again; the live decision's alias still
    resolves the mention to `al`. Both decisions are the stranger's: the plan keeps their
    pair rows, the pair's suggestion row they wrote as `decided`, the aliases they own and
    the mention links of `ada`, which may name `al`, while the pair rows naming her record
    still go by its address."""
    plane.record("ada", email="ada@example.com")
    plane.record("al", origin=CHAT)
    for decision_id, revoked in (("m1", True), ("m2", False)):
        plane.decision(
            _addr("ada"),
            _addr("al"),
            decision_id,
            pair_kind="mention_record",
            keep=_addr("al"),
            revoked=revoked,
        )
    plane.aliases[("eng", "decision:m2")] = {_addr("ada")}
    plane.targets[("eng", _addr("ada"))] = {_addr("al")}
    p = await plans.plan(ORG, _keys("ada@example.com"), user_id=None)
    left, right = ek.pair_ends(_addr("ada"), _addr("al"))
    assert p.joined == ()
    assert p.kept_rows == tuple(("eng", left, right, d) for d in ("", "m1", "m2"))
    assert p.alias_owners == (("eng", _addr("ada")),)
    assert p.ends == {("eng", _addr("ada"))}
    assert (p.end_keys, p.address_keys) == ((), ())


async def test_under_a_reach_every_read_binds_it_and_nothing_outside_is_planned(
    plane: Plane,
) -> None:
    plane.record("ada", email="ada@example.com", handle="ada-l")
    plane.record("ada", ns="ops", email="ada@example.com")
    plane.record("ada-chat", origin=CHAT, handle="ada-l")
    plane.decision(_addr("ada"), _addr("ada-old"), "d1", ns="ops")
    p = await plans.plan(ORG, _keys("ada@example.com"), user_id=None, namespaces=["eng"])
    assert {ns for ns, _, _ in (*p.own, *p.joined)} == {"eng"}
    assert {ns for ns, _ in p.alias_owners} == {"eng"}
    assert plane.bound[0] == ("person_refs", ["eng"])
    assert all(bound is not None and set(bound) <= {"eng"} for _, bound in plane.bound)
    assert await plans.plan(ORG, _keys("ada@example.com"), user_id=None, namespaces=[]) == (
        plans.PersonPlan()
    )


@pytest.mark.parametrize(
    "bound", ["PLAN_RECORDS_MAX", "PLAN_PAIRS_MAX", "PLAN_ADDRESSES_MAX", "PLAN_KEPT_MAX"]
)
async def test_a_plan_past_a_bound_fails_closed(
    plane: Plane, monkeypatch: pytest.MonkeyPatch, bound: str
) -> None:
    plane.record("ada", email="ada@example.com", aliases=[_addr("ada-lovelace")])
    plane.record("ada-2", email="ada@example.com")
    plane.record("al", origin=CHAT)
    plane.decision(_addr("ada"), _addr("ada-2"), "d1")
    plane.decision(_addr("ada"), _addr("bea"), "d2", state="different")
    for decision_id in ("m1", "m2"):  # a stranger's, tying the mention `ada-2` to `al`
        plane.decision(
            _addr("ada-2"), _addr("al"), decision_id, pair_kind="mention_record", keep=_addr("al")
        )
    monkeypatch.setattr(plans, bound, 1)
    with pytest.raises(LoomServerError, match="nothing was erased"):
        await plans.plan(ORG, _keys("ada@example.com"), user_id=None)


async def test_the_records_a_decision_joins_count_toward_the_joined_bound(
    plane: Plane, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No key joins a record to Ada's, and `same` decisions tie it to two others: those
    count toward the joined bound as the records a key joins do."""
    plane.record("ada", email="ada@example.com")
    for other in ("bo", "cy"):
        plane.decision(_addr("ada"), _addr(other), f"d-{other}")
    monkeypatch.setattr(plans, "PLAN_RECORDS_MAX", 1)
    with pytest.raises(LoomServerError, match="joined records exceed 1; nothing was erased"):
        await plans.plan(ORG, _keys("ada@example.com"), user_id=None)


async def test_a_kind_more_namespaces_hold_than_one_page_is_read_in_full(
    plane: Plane, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Ada's records are `ada` and `ada-2` in `eng`; `hr` holds the kind, and a stranger's
    `ada-2` is in `ops`, past the first page of the namespaces holding the kind. Every
    page is read, so the stranger keeps the mention links of `ada-2`. Under a reach the
    read binds it, and a namespace outside is never read."""
    plane.record("ada", email="ada@example.com")
    plane.record("ada-2", email="ada@example.com")
    plane.record("hr-1", ns="hr")
    plane.record("ada-2", ns="ops")
    monkeypatch.setattr(namespace_ontology, "KIND_NAMESPACES_MAX", 1)
    p = await plans.plan(ORG, _keys("ada@example.com"), user_id=None)
    assert p.address_keys == (plans.address_key(ORG, _addr("ada")),)
    holding = [b for b in plane.bound if b[0] == "refs_holding"]
    assert holding == [("refs_holding", [ns]) for ns in ("eng", "hr", "ops")]
    plane.bound.clear()
    await plans.plan(ORG, _keys("ada@example.com"), user_id=None, namespaces=["hr", "eng"])
    assert ("kind_namespace_pages", ["eng", "hr"]) in plane.bound
    assert [b for b in plane.bound if b[0] == "refs_holding"] == [
        ("refs_holding", ["eng"]),
        ("refs_holding", ["hr"]),
    ]


async def test_kept_rows_past_one_form_field_fail_closed(plane: Plane) -> None:
    """The pair deletes bind the rows they keep as one list: strangers' decisions on Ada's
    record address whose rows, though under the count bound, take more than one form field
    to bind fail the plan before anything is erased."""
    plane.record("ada", email="ada@example.com")
    for i in range(80):
        stranger = _addr(f"al-{i:02}-{'x' * 400}")
        plane.decision(_addr("ada"), stranger, f"m{i}", pair_kind="mention_record", keep=stranger)
    with pytest.raises(LoomServerError, match="exceed 1000 or one form field; nothing was"):
        await plans.plan(ORG, _keys("ada@example.com"), user_id=None)


async def test_the_pair_bound_counts_the_rows_read_before_any_is_dropped(
    plane: Plane, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The pair read binds the plan's namespaces times its addresses, so it also returns
    the rows naming `ada`'s address in `ops`, where it is no record of hers. Past the
    bound, one of those may stand in for a row of hers the read cut: the plan fails
    closed though the rows naming her records are within it."""
    plane.record("ada", email="ada@example.com")
    plane.record("ada-ops", ns="ops", email="ada@example.com")
    plane.decision(_addr("ada"), _addr("bo"), "d1", ns="ops", state="different")
    plane.decision(_addr("ada"), _addr("cy"), "d2", ns="ops", state="different")
    monkeypatch.setattr(plans, "PLAN_PAIRS_MAX", 1)
    with pytest.raises(LoomServerError, match="pair rows exceed 1"):
        await plans.plan(ORG, _keys("ada@example.com"), user_id=None)


async def test_with_nothing_to_find_a_person_by_no_statement_is_sent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ch = RecordingCH()
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
    assert await plans.plan(ORG, [], user_id=None) == plans.PersonPlan()
    assert await plans.plan(ORG, [], user_id="ada", namespaces=[]) == plans.PersonPlan()
    assert ch.calls == []


# ---- the statements ----


async def test_the_person_read_takes_every_version_and_binds_the_reach() -> None:
    ch = RecordingCH().on("groupUniqArrayArray(aliases)", [])
    await records_store.person_refs(ORG, ["k2", "k1"], "ada", ["ops", "eng"], limit=5, ch=ch)  # type: ignore[arg-type]
    await records_store.person_refs(ORG, ["k1"], None, None, limit=5, ch=ch)  # type: ignore[arg-type]
    scoped, org_wide = ch.calls
    assert "FINAL" not in scoped.sql and "FINAL" not in org_wide.sql
    # the census's own predicates, so the plan finds what the census counts, each column
    # in a branch of its own under one outer limit
    reach = " AND namespace IN {reach:Array(String)}"
    assert f" AND {ek.PERSON_KEYS_SQL}{reach} UNION ALL " in scoped.sql
    assert f" AND {ek.USER_RECORD_SQL}{reach}) GROUP BY " in scoped.sql
    assert " OR " not in scoped.sql
    assert scoped.sql.endswith(" LIMIT {limit:UInt32}") and scoped.sql.count("LIMIT") == 1
    assert f" AND {ek.PERSON_KEYS_SQL}) GROUP BY " in org_wide.sql
    assert "user_id" not in org_wide.sql and "UNION ALL" not in org_wide.sql
    assert "reach" not in org_wide.sql and "reach" not in org_wide.params
    assert scoped.params == {
        "org": ORG,
        "contact_keys": ["k1", "k2"],
        "uid": "ada",
        "reach": ["eng", "ops"],
        "limit": 6,
    }


async def test_the_key_holders_read_takes_the_sort_key_prefix_and_bounds_each_key() -> None:
    ch = RecordingCH().on("FROM loom.entity_records", [{"namespace": "ops", "key": "ada"}])
    keys = ["ada", "a-l"]
    held = functools.partial(records_store.refs_holding, per_key=3, history_days=30, ch=ch)
    assert await held(ORG, ["ops", "eng"], KIND, keys) == {("ops", KIND, "ada")}
    (stmt,) = ch.calls
    # the newest version of each record, as the reads that resolve a mention serve it
    assert " FROM loom.entity_records FINAL WHERE " in stmt.sql
    assert (
        "WHERE org = {org:String} AND namespace IN {reach:Array(String)} "
        f"AND kind = {{kind:String}} AND key IN {{keys:Array(String)}} AND {records_store.LIVE_WINDOW} "
    ) in stmt.sql
    assert stmt.sql.endswith(" LIMIT {per_key:UInt32} BY key")
    assert stmt.params == {
        "org": ORG,
        "reach": ["eng", "ops"],
        "kind": KIND,
        "per_key": 3,
        "history_days": 30,
        "keys": sorted(keys),
    }
    assert await held(ORG, [], KIND, keys) == set()
    assert await held(ORG, ["eng"], KIND, []) == set()
    assert len(ch.calls) == 1


async def test_the_point_read_of_other_holders_takes_the_window_and_the_plans_does_not() -> None:
    ch = RecordingCH().on("FROM loom.entity_records FINAL", [])
    refs = [("eng", KIND, "ada")]
    await records_store.rows_of_refs(ORG, refs, ch=ch)  # type: ignore[arg-type]
    await records_store.rows_of_refs(ORG, refs, history_days=30, ch=ch)  # type: ignore[arg-type]
    own, others = ch.calls
    assert records_store.LIVE_WINDOW not in own.sql and "history_days" not in own.params
    assert others.sql == f"{own.sql} AND {records_store.LIVE_WINDOW}"
    assert others.params == {**own.params, "history_days": 30}


async def test_the_alias_targets_read_keys_each_address_in_every_namespace_of_the_reach() -> None:
    from server.knowledge.store import item_links as links_store

    ch = RecordingCH().on(
        "FROM loom.address_aliases FINAL",
        [{"namespace": "eng", "alias_key": 7, "canonical_address": _addr("al")}],
    )
    got = await links_store.entity_alias_targets(ORG, [7, 3], ["ops", "eng"], per_key=9, ch=ch)  # type: ignore[arg-type]
    assert got == {("eng", 7): [_addr("al")]}
    await links_store.entity_alias_targets(ORG, [7], None, per_key=9, ch=ch)  # type: ignore[arg-type]
    scoped, org_wide = ch.calls
    for stmt in (scoped, org_wide):
        assert "alias_key IN {keys:Array(UInt64)}" in stmt.sql and "removed = 0" in stmt.sql
        assert stmt.sql.endswith(" LIMIT {per_key:UInt32} BY namespace, alias_key")
    assert scoped.params == {"org": ORG, "keys": [3, 7], "reach": ["eng", "ops"], "per_key": 9}
    assert "reach" not in org_wide.sql and org_wide.params == {
        "org": ORG,
        "keys": [7],
        "per_key": 9,
    }


async def test_the_pair_read_takes_every_version_under_one_outer_limit() -> None:
    ch = RecordingCH().on("FROM loom.entity_pairs", [])
    await pairs_store.pairs_naming(ORG, ["eng"], [KIND], [_addr("ada")], limit=7, ch=ch)  # type: ignore[arg-type]
    (stmt,) = ch.calls
    assert "FINAL" not in stmt.sql
    assert stmt.sql.endswith(") LIMIT {limit:UInt32}") and stmt.sql.count("LIMIT") == 1
    assert stmt.params["limit"] == 8


async def test_the_alias_read_keys_each_owner_by_its_namespace_with_tombstones() -> None:
    ch = RecordingCH().on(
        "FROM loom.address_alias_owners", [{"namespace": "eng", "alias_address": _addr("ada-l")}]
    )
    from server.knowledge.store import item_links as links_store

    got = await links_store.entity_aliases_owned(ORG, [("eng", _addr("ada"))], limit=3, ch=ch)  # type: ignore[arg-type]
    assert got == {("eng", _addr("ada-l"))}
    (stmt,) = ch.calls
    assert stmt.sql.startswith("SELECT DISTINCT namespace, alias_address ")
    assert "(namespace, owner_uri) IN {owners:Array(Tuple(String, String))}" in stmt.sql
    assert "FINAL" not in stmt.sql and "removed" not in stmt.sql


# ---- the step over clickhouse-local ----


def _local(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    """A clickhouse-local database with the entity and link tables, every read and write
    of the step sent to it."""
    from tests.unit import item_link_rows as rows
    from tests.unit.clickhouse_local import ddl

    assert rows.ORG == ORG
    ch = rows.kept(tmp_path, ddl("entity_records"), ddl("entity_pairs"))
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)

    async def kind_namespace_pages(
        org: str, kind: str, namespaces: Sequence[str] | None = None
    ) -> AsyncIterator[tuple[str, ...]]:
        every = ("eng", "hr", "ops", "sales")  # every namespace a case writes holds the kind
        yield tuple(ns for ns in every if namespaces is None or ns in namespaces)

    monkeypatch.setattr(namespace_ontology, "kind_namespace_pages", kind_namespace_pages)
    return ch


def record(key: str, version: int = 1, *, ns: str = "eng", **values: Any) -> dict[str, Any]:
    aliases = values.pop("aliases", ())
    r = ek.record_input(ORG, KIND, SPEC, key=key, aliases=aliases, match_values=values)
    return records_store.record_row(
        ORG,
        ns,
        KIND,
        CHAT if key.endswith("chat") else HR,
        r,
        actor="process:entity-import",
        source_class="external",
        first_seen=T0,
        now=T0,
        version=version,
        digest="d",
    )


def decision(
    a: str,
    b: str,
    decision_id: str,
    *,
    ns: str = "eng",
    pair_kind: str = "record_record",
    keep: str = "",
    state: str = "same",
) -> dict[str, Any]:
    left, right = ek.pair_ends(a, b)
    return pairs_store.decision_row(
        ORG,
        ns,
        kind=KIND,
        left=left,
        right=right,
        decision_id=decision_id,
        pair_kind=pair_kind,
        decision=state,
        keep=keep or left,
        reason="",
        actor="human:bo",
        source_class="direct",
        person_keys=[],
        decided_at=T0,
        version=1,
    )


def suggestion(
    a: str, b: str, *, pair_kind: PairKind = "record_record", state: str = "decided"
) -> dict[str, Any]:
    left, right = ek.pair_ends(a, b)
    return pairs_store.pair_row(
        ORG,
        "eng",
        PairEvidence(KIND, left, right, pair_kind, 0.9),
        co_mentions=1,
        opened_at=T0,
        version=2,
        actor="process:entity-suggest",
        source_class="derived",
        state=state,
    )


@pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")
async def test_the_step_leaves_none_of_the_persons_rows_and_every_strangers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.erasure.app import saga_steps
    from server.erasure.store import steps_entities
    from tests.unit import item_link_rows as rows

    ch = _local(tmp_path, monkeypatch)
    await rows.insert(
        ch,
        "loom.entity_records",
        [
            record("ada", 1, email=["ada@example.com"], handle=["ada-l"]),
            record("ada", 2, handle=["ada-l"], aliases=[_addr("ada-lovelace")]),
            record("ada-chat", handle=["ada-l"]),
            record("ada-old"),
            record("ada-older"),
            record("bea", email=["bea@example.com"]),
        ],
    )
    await rows.insert(
        ch,
        "loom.entity_pairs",
        [
            decision(_addr("ada"), _addr("ada-old"), "d1"),
            decision(_addr("ada-older"), _addr("bea"), "d2"),
            decision(
                _addr("a-lovelace"),
                _addr("ada"),
                "m1",
                pair_kind="mention_record",
                keep=_addr("ada"),
            ),
        ],
    )
    await rows.insert(
        ch,
        "loom.address_aliases",
        [
            rows.alias(_addr("ada"), _addr("ada-l"), _addr("ada"), ns="eng"),
            rows.alias(
                _addr("ada"), _addr("ada-x"), _addr("ada"), ns="eng", version=2, removed=True
            ),
            rows.alias("decision:m1", _addr("a-lovelace"), _addr("ada"), ns="eng"),
            rows.alias(_addr("bea"), _addr("bea-b"), _addr("bea"), ns="eng"),
        ],
    )
    doc = "kb://notes.md"
    mentioned = ("ada", "ada-l", "ada-x", "a-lovelace", "ada-old", "ada-chat")
    kept = ("bea", "bea-b", "ada-older", "al")
    await rows.insert(ch, "loom.item_links", [rows.link(doc, _addr(k)) for k in mentioned + kept])
    await rows.insert(
        ch, "loom.link_target_checks", [rows.check(doc, _addr(k)) for k in mentioned + kept]
    )

    keys = _keys("ada@example.com")
    assert await saga_steps.erase_entity_person(ORG, keys, user_id=None) > 0
    left = await ch.query_all("SELECT DISTINCT key FROM loom.entity_records ORDER BY key")
    assert [r["key"] for r in left] == ["ada-older", "bea"]
    pairs = await ch.query_all("SELECT DISTINCT decision_id FROM loom.entity_pairs")
    assert [r["decision_id"] for r in pairs] == ["d2"]
    for table in ("loom.address_aliases", "loom.address_alias_owners"):
        held = await ch.query_all(f"SELECT DISTINCT alias_address FROM {table}")
        assert [r["alias_address"] for r in held] == [_addr("bea-b")]
    for table in ("loom.item_links", "loom.link_target_checks"):
        links = await ch.query_all(f"SELECT DISTINCT to_address FROM {table} ORDER BY 1")
        assert [r["to_address"] for r in links] == sorted(_addr(k) for k in kept)
    ends = await ch.query_all(
        "SELECT DISTINCT end_address FROM loom.item_link_ends WHERE direction = 'in' ORDER BY 1"
    )
    assert [r["end_address"] for r in ends] == sorted(_addr(k) for k in kept)
    residue = await saga_steps.entity_person_residue(ORG, keys, None)
    assert set(residue) == {*steps_entities.DEPENDENT_TABLES, steps_entities.RECORDS_TABLE}
    assert not any(residue.values())


@pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")
async def test_a_strangers_rows_naming_the_persons_address_in_another_namespace_stay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The person has records in `eng` and `ops`, and `eng` tied the mention `a-l` to them.
    In `ops` an admin tied the same mention to a stranger: that decision, its alias and the
    suggestion on it stay, and so does every mention link of `a-l`, in `ops` or elsewhere,
    since a mention resolves through every namespace its reader can read. Before the
    erasure, the step's count of a row owned by a planned record and keyed by a planned
    address counts it once."""
    from server.erasure.app import saga_steps
    from server.erasure.store import steps_entities as steps
    from tests.unit import item_link_rows as rows

    ch = _local(tmp_path, monkeypatch)
    await rows.insert(
        ch,
        "loom.entity_records",
        [
            record("ada", email=["ada@example.com"], handle=["ada-l"]),
            record("ada", ns="ops", email=["ada@example.com"]),
            record("bea", ns="ops"),
        ],
    )
    await rows.insert(
        ch,
        "loom.entity_pairs",
        [
            decision(
                _addr("a-l"), _addr("ada"), "m1", pair_kind="mention_record", keep=_addr("ada")
            ),
            decision(
                _addr("a-l"),
                _addr("bea"),
                "m2",
                ns="ops",
                pair_kind="mention_record",
                keep=_addr("bea"),
            ),
            pairs_store.pair_row(
                ORG,
                "ops",
                ek_evidence(*ek.pair_ends(_addr("a-l"), _addr("bea"))),
                co_mentions=1,
                opened_at=T0,
                version=1,
                actor="process:entity-suggest",
                source_class="derived",
            ),
        ],
    )
    await rows.insert(
        ch,
        "loom.address_aliases",
        [
            # the record's lookup alias: owned by the record, keyed by a planned address
            rows.alias(_addr("ada"), _addr("ada-l"), _addr("ada"), ns="eng"),
            rows.alias("decision:m1", _addr("a-l"), _addr("ada"), ns="eng"),
            rows.alias("decision:m2", _addr("a-l"), _addr("bea"), ns="ops"),
        ],
    )
    doc = "kb://notes.md"
    links = [rows.link(doc, _addr(k), ns=ns) for ns in ("ops", "pub") for k in ("a-l", "ada")]
    await rows.insert(ch, "loom.item_links", links)
    keys = _keys("ada@example.com")
    before = await saga_steps.entity_person_residue(ORG, keys, None)
    # each alias row once in each table a statement reads: both are owned by the plan,
    # and keyed by a planned address in `eng`
    assert (before[steps.ALIAS_OWNERS_TABLE], before[steps.ALIAS_TABLE]) == (2, 2)
    assert before[steps.PAIRS_TABLE] == 1 and before[steps.RECORDS_TABLE] == 2
    assert before[steps.LINK_TABLE] == 2  # the links of `ada`, in both namespaces
    await saga_steps.erase_entity_person(ORG, keys, user_id=None)
    linked = await ch.query_all(
        "SELECT namespace, to_address FROM loom.item_links ORDER BY namespace"
    )
    assert [(r["namespace"], r["to_address"]) for r in linked] == [
        ("ops", _addr("a-l")),
        ("pub", _addr("a-l")),
    ]
    ends = await ch.query_all(
        "SELECT DISTINCT end_address FROM loom.item_link_ends WHERE direction = 'in'"
    )
    assert [r["end_address"] for r in ends] == [_addr("a-l")]
    left = await ch.query_all(
        "SELECT namespace, decision_id, state FROM loom.entity_pairs ORDER BY decision_id"
    )
    assert [(r["namespace"], r["decision_id"], r["state"]) for r in left] == [
        ("ops", "", "open"),
        ("ops", "m2", "same"),
    ]
    for table in ("loom.address_aliases", "loom.address_alias_owners"):
        held = await ch.query_all(f"SELECT namespace, owner_uri FROM {table}")
        assert [(r["namespace"], r["owner_uri"]) for r in held] == [("ops", "decision:m2")]
    records = await ch.query_all("SELECT namespace, key FROM loom.entity_records")
    assert [(r["namespace"], r["key"]) for r in records] == [("ops", "bea")]
    assert not any((await saga_steps.entity_person_residue(ORG, keys, None)).values())


@pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")
async def test_an_address_the_person_shares_with_a_stranger_keeps_the_strangers_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`ada` and `al-chat` both hold the handle `h`, with a `different` in force between
    them, so each owns the lookup alias `h`, and an admin decided the mention `h` is
    `al-chat`. The erasure takes `ada`'s record, her alias rows, the `different` naming
    her and the mention links of her own handle `ada-x`; `al-chat`'s alias, the admin's
    decision with its alias, the suggestion on `h` and the mention links of `h` stay."""
    from server.erasure.app import saga_steps
    from tests.unit import item_link_rows as rows

    ch = _local(tmp_path, monkeypatch)
    await rows.insert(
        ch,
        "loom.entity_records",
        [
            record("ada", email=["ada@example.com"], handle=["h", "ada-x"]),
            record("al-chat", handle=["h"]),
        ],
    )
    await rows.insert(
        ch,
        "loom.entity_pairs",
        [
            decision(_addr("ada"), _addr("al-chat"), "d1", state="different"),
            decision(
                _addr("h"),
                _addr("al-chat"),
                "m9",
                pair_kind="mention_record",
                keep=_addr("al-chat"),
            ),
            pairs_store.pair_row(
                ORG,
                "eng",
                ek_evidence(*ek.pair_ends(_addr("h"), _addr("al-chat"))),
                co_mentions=1,
                opened_at=T0,
                version=1,
                actor="process:entity-suggest",
                source_class="derived",
            ),
        ],
    )
    await rows.insert(
        ch,
        "loom.address_aliases",
        [
            rows.alias(_addr("ada"), _addr("h"), _addr("ada"), ns="eng"),
            rows.alias(_addr("ada"), _addr("ada-x"), _addr("ada"), ns="eng"),
            rows.alias(_addr("al-chat"), _addr("h"), _addr("al-chat"), ns="eng"),
            rows.alias("decision:m9", _addr("h"), _addr("al-chat"), ns="eng"),
        ],
    )
    doc = "kb://notes.md"
    await rows.insert(
        ch, "loom.item_links", [rows.link(doc, _addr(k)) for k in ("ada", "ada-x", "h", "al-chat")]
    )
    keys = _keys("ada@example.com")
    await saga_steps.erase_entity_person(ORG, keys, user_id=None)
    left = await ch.query_all("SELECT DISTINCT key FROM loom.entity_records")
    assert [r["key"] for r in left] == ["al-chat"]
    pairs = await ch.query_all("SELECT decision_id FROM loom.entity_pairs ORDER BY decision_id")
    assert [r["decision_id"] for r in pairs] == ["", "m9"]
    for table in ("loom.address_aliases", "loom.address_alias_owners"):
        held = await ch.query_all(
            f"SELECT DISTINCT owner_uri, alias_address FROM {table} ORDER BY owner_uri"
        )
        assert [(r["owner_uri"], r["alias_address"]) for r in held] == [
            ("decision:m9", _addr("h")),
            (_addr("al-chat"), _addr("h")),
        ], table
    links = await ch.query_all("SELECT DISTINCT to_address FROM loom.item_links ORDER BY 1")
    assert [r["to_address"] for r in links] == [_addr("al-chat"), _addr("h")]
    assert not any((await saga_steps.entity_person_residue(ORG, keys, None)).values())


@pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")
async def test_an_address_a_strangers_records_hold_in_many_namespaces_keeps_their_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Ada's record in `sales` owns the lookup alias `bob`, and a stranger's records keyed
    `bob` are in `eng`, `hr` and `sales`, more namespaces than the read of other holders
    reaches; a decision and a suggestion in `sales` name `bob`. And `al` holds the handle
    `ada`, so its alias resolves Ada's own address to `al`. The erasure takes Ada's record,
    her alias row and the pair naming her record; the stranger's decision and suggestion
    on `bob`, `al`'s alias keyed by Ada's address and the mention links of both
    addresses stay."""
    from server.erasure.app import saga_steps
    from tests.unit import item_link_rows as rows

    ch = _local(tmp_path, monkeypatch)
    await rows.insert(
        ch,
        "loom.entity_records",
        [
            record("ada", ns="sales", email=["ada@example.com"]),
            *(record("bob", ns=ns) for ns in ("eng", "hr", "sales")),
            record("bob-chat", ns="sales"),
            record("al", ns="sales", handle=["ada"]),
        ],
    )
    await rows.insert(
        ch,
        "loom.entity_pairs",
        [
            decision(_addr("ada"), _addr("al"), "d1", ns="sales", state="different"),
            decision(_addr("bob"), _addr("bob-chat"), "d7", ns="sales"),
            pairs_store.pair_row(
                ORG,
                "sales",
                ek_evidence(*ek.pair_ends(_addr("b"), _addr("bob"))),
                co_mentions=1,
                opened_at=T0,
                version=1,
                actor="process:entity-suggest",
                source_class="derived",
            ),
        ],
    )
    await rows.insert(
        ch,
        "loom.address_aliases",
        [
            rows.alias(_addr("ada"), _addr("bob"), _addr("ada"), ns="sales"),
            rows.alias(_addr("al"), _addr("ada"), _addr("al"), ns="sales"),
        ],
    )
    doc = "kb://notes.md"
    await rows.insert(ch, "loom.item_links", [rows.link(doc, _addr(k)) for k in ("ada", "bob")])
    keys = _keys("ada@example.com")
    await saga_steps.erase_entity_person(ORG, keys, user_id=None)
    left = await ch.query_all(
        "SELECT DISTINCT namespace, key FROM loom.entity_records ORDER BY 1, 2"
    )
    assert [(r["namespace"], r["key"]) for r in left] == [
        ("eng", "bob"),
        ("hr", "bob"),
        ("sales", "al"),
        ("sales", "bob"),
        ("sales", "bob-chat"),
    ]
    pairs = await ch.query_all("SELECT decision_id FROM loom.entity_pairs ORDER BY decision_id")
    assert [r["decision_id"] for r in pairs] == ["", "d7"]
    for table in ("loom.address_aliases", "loom.address_alias_owners"):
        held = await ch.query_all(f"SELECT owner_uri, alias_address FROM {table}")
        assert [(r["owner_uri"], r["alias_address"]) for r in held] == [
            (_addr("al"), _addr("ada"))
        ], table
    links = await ch.query_all("SELECT DISTINCT to_address FROM loom.item_links ORDER BY 1")
    assert [r["to_address"] for r in links] == [_addr("ada"), _addr("bob")]
    assert not any((await saga_steps.entity_person_residue(ORG, keys, None)).values())


@pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")
async def test_a_strangers_decision_on_the_persons_record_address_stays(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Before Ada's record took `ada` as its key, an admin tied the mention `ada` to the
    stranger `al`, and that decision's alias still resolves the mention to `al`. The
    erasure takes Ada's record, the `different` between her and `bo` with its suggestion
    row, her lookup alias, her declared alias, whose owner-keyed copy is missing, and the
    mention links of both; the stranger's decision, the suggestion row it decided, its
    alias and the mention links of `ada` stay."""
    from server.erasure.app import saga_steps
    from tests.unit import item_link_rows as rows

    ch = _local(tmp_path, monkeypatch)
    await rows.insert(
        ch,
        "loom.entity_records",
        [
            record("ada", email=["ada@example.com"], aliases=[_addr("ada-lovelace")]),
            record("al"),
            record("bo"),
        ],
    )
    await rows.insert(
        ch,
        "loom.entity_pairs",
        [
            decision(_addr("ada"), _addr("al"), "m1", pair_kind="mention_record", keep=_addr("al")),
            suggestion(_addr("ada"), _addr("al"), pair_kind="mention_record"),
            decision(_addr("ada"), _addr("bo"), "d1", state="different"),
            suggestion(_addr("ada"), _addr("bo")),
        ],
    )
    await rows.insert(
        ch,
        "loom.address_aliases",
        [
            rows.alias("decision:m1", _addr("ada"), _addr("al"), ns="eng"),
            rows.alias(_addr("ada"), _addr("ada-l"), _addr("ada"), ns="eng"),
            rows.alias(_addr("ada"), _addr("ada-lovelace"), _addr("ada"), ns="eng"),
        ],
    )
    # a view insert that never wrote the declared alias's owner-keyed copy
    await ch.execute(
        "DELETE FROM loom.address_alias_owners WHERE alias_address = {a:String}",
        params={"a": _addr("ada-lovelace")},
    )
    doc = "kb://notes.md"
    mentioned = ("ada", "ada-l", "ada-lovelace", "al")
    await rows.insert(ch, "loom.item_links", [rows.link(doc, _addr(k)) for k in mentioned])
    keys = _keys("ada@example.com")
    await saga_steps.erase_entity_person(ORG, keys, user_id=None)
    left = await ch.query_all("SELECT key FROM loom.entity_records ORDER BY key")
    assert [r["key"] for r in left] == ["al", "bo"]
    pairs = await ch.query_all(
        "SELECT left_address, right_address, decision_id, state FROM loom.entity_pairs"
        " ORDER BY decision_id"
    )
    kept = ek.pair_ends(_addr("ada"), _addr("al"))
    assert [
        (r["left_address"], r["right_address"], r["decision_id"], r["state"]) for r in pairs
    ] == [
        (*kept, "", "decided"),
        (*kept, "m1", "same"),
    ]
    for table in ("loom.address_aliases", "loom.address_alias_owners"):
        held = await ch.query_all(f"SELECT owner_uri, alias_address FROM {table}")
        assert [(r["owner_uri"], r["alias_address"]) for r in held] == [
            ("decision:m1", _addr("ada"))
        ], table
    links = await ch.query_all("SELECT DISTINCT to_address FROM loom.item_links ORDER BY 1")
    assert [r["to_address"] for r in links] == [_addr("ada"), _addr("al")]
    assert not any((await saga_steps.entity_person_residue(ORG, keys, None)).values())
