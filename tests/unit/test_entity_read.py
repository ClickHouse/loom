"""Resolving entity addresses: an address's own key or a record's declared alias reaches
its record exactly, a lookup alias reaches it as verified, several records tie (one key
held in two namespaces included; at most TARGETS_MAX, a cut noted) and none leaves it
unresolved, whatever the number of records a batch reaches, the key read binding each
kind's namespaces and keys apart; only namespaces of the kind the caller may read are
bound into the reads, one whose grant cannot be checked is left out and noted, none with
sign-in on and no caller bound; an address's alias rows are bounded per address and a cut
is noted; and a record describes itself with the records of its namespace joined to it by
a verified key, however many hold another record's keys, in one read per kind."""

from __future__ import annotations

import dataclasses
from collections.abc import Iterator, Sequence
from datetime import datetime, timedelta
from typing import Any

import pytest

from server.auth import authz
from server.knowledge.app import entity_link_reads
from server.knowledge.domain.addresses import canonical, key
from server.knowledge.domain.item_links import AliasReason
from server.knowledge.store import item_links as link_store
from server.memory.app import entity_read
from server.memory.domain.entity_kinds import EntityRecord
from server.memory.store import entity_records as store
from server.observability import degradations
from server.settings import settings
from tests.unit.ch_fake import RecordingCH
from tests.unit.principals import acting_as, principal

T0 = datetime(2026, 5, 1, 12, 0, 0)
STORED_BY_KEYS = store.by_keys


def _record(ns: str, k: str, *, match: Sequence[str] = (), seen: int = 0) -> EntityRecord:
    t = T0 + timedelta(seconds=seen)
    return EntityRecord(
        namespace=ns,
        kind="service",
        key=k,
        origin="catalog:repos/list",
        partition="",
        names=(k.title(),),
        name_keys=(),
        aliases=(),
        match_keys=tuple(match),
        attributes={},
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

        async def row_reach(org: str, ns: str, role: Any) -> bool | None:
            return self.reach.get(ns, False)

        async def kind_namespaces(org: str, kind: str) -> tuple[str, ...]:
            return self.kinds.get(kind, ())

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

        monkeypatch.setattr(authz, "row_reach", row_reach)
        monkeypatch.setattr(entity_read, "kind_namespaces", kind_namespaces)
        monkeypatch.setattr(entity_read, "entity_alias_rows", alias_rows)
        monkeypatch.setattr(store, "by_keys", by_keys)
        monkeypatch.setattr(store, "by_match_keys", by_match_keys)

    def alias(self, ns: str, alias: str, target: str, reason: str) -> None:
        a = canonical(alias)
        self.aliases.append(
            entity_link_reads.AliasRow(key("acme", a), ns, a, target, target, reason)
        )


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
        assert await entity_read.describe("acme", "entity:service/billing") is None
    assert set(got.values()) == {entity_read.UNRESOLVED}
    assert world.alias_reads == [[]]
    assert all(nss == [] for nss, _kind, _keys in world.key_reads)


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
    view = await entity_read.describe("acme", "entity:service/billing")
    assert view is not None
    assert (view.namespace, view.joined) == ("eng", ("entity:service/billing-v2",))
    pinned = await entity_read.describe("acme", "entity:service/billing", namespace="ops")
    assert pinned is not None and (pinned.namespace, pinned.joined) == ("ops", ())
    assert await entity_read.describe("acme", "entity:service/billing", namespace="secret") is None
    assert await entity_read.describe("acme", "not an address") is None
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
    await entity_read.describe("acme", "entity:service/billing")
    assert world.windows == [45, 45]
