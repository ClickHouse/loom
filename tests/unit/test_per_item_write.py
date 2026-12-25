"""A write of an op that stores content, after per-item reads (`labels.label_for_write`
with the run records, fleet, readers and item checks faked): how it is settled and
stored, what its answer says, and what it never names."""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from datetime import datetime
from types import SimpleNamespace
from typing import Any

import pytest

from server.auth import machines
from server.auth.bot_flags import BotFlags
from server.auth.jwt import AuthInfo
from server.auth.namespace_labels import NamespaceLabelFacts
from server.core import label_scope, pg
from server.core.errors import (
    DerivationPendingError,
    DerivedFromMirrorError,
    OverloadedError,
    PerItemLabelOverLimitError,
)
from server.core.label_scope import GrantFacts, ItemRef
from server.identity.app import readers
from server.knowledge.app import item_check
from server.memory.app import labels, run_reads
from server.memory.domain.labels import ItemEntry, LabelSet
from server.memory.domain.run_reads import RunReads, ServedEntry
from server.observability import run_context
from server.operations.registry import OPERATIONS_BY_NAME
from server.settings import settings

ORG = "acme"
MIRROR = "acl-" + "ab" * 12
P1 = "p1@example.com"
PEOPLE = frozenset({P1, "p2@example.com", "p3@example.com"})


def _item(n: int) -> ItemRef:
    return ItemRef(MIRROR, f"https://docs.example.com/{n}")


def _auth(subject: str, token: str, **claims: Any) -> AuthInfo:
    return AuthInfo(
        subject=subject,
        org=ORG,
        namespaces=("team",),
        roles=(),
        is_service_account=claims.pop("is_service_account", False),
        token_id=token,
        **claims,
    )


PERSON = _auth(P1, "jti-p", session_id="sid-1")
BOT = _auth("sa:helper", "jti-b", is_service_account=True, bot_flags=BotFlags())


class World:
    def __init__(self) -> None:
        self.records: dict[str, RunReads] = {}
        self.ready = True
        self.people: frozenset[str] | None = PEOPLE
        self.admitted: frozenset[str] | None = PEOPLE
        self.caller_admitted = True
        self.person_writes = False
        self.stored_sets: list[tuple[int, tuple[ItemRef, ...]]] = []
        self.counted: list[tuple[str, str]] = []
        self.checks: list[bool] = []


def _record(key: str, *items: ItemEntry, entries: Sequence[str] = (), **more: Any) -> RunReads:
    return RunReads(
        run_key=key,
        begin=None,
        entries=frozenset(f"{n}#0" for n in entries),
        audiences=frozenset({""}),
        chain=(key,),
        recorded=bool(entries),
        incomplete=False,
        truncated=False,
        items=items,
        **more,
    )


def _entry(n: int, key: str, person: str = P1) -> ItemEntry:
    return ItemEntry(_item(n), person, "", "", datetime(2026, 1, 1), key)


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> Iterator[World]:
    w = World()
    run_reads._families.clear()
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)
    monkeypatch.setattr(pg, "enabled", lambda: False)
    monkeypatch.setattr(run_context, "claimed_run", lambda: "")
    monkeypatch.setattr(run_context, "current_session_run", lambda: "")

    async def reads_of(
        org: str, key: str, *, chain: bool = True, extra_keys: Sequence[str] = ()
    ) -> RunReads:
        return w.records.get(key, _record(key))

    async def entries_of(org: str, names: Any, *, bot: str = "") -> list[ServedEntry]:
        return [ServedEntry(n, 0) for n in sorted(names)]

    async def grant_facts(org: str, target: str, names: Any) -> GrantFacts:
        return GrantFacts(target=target)

    async def facts(org: str, names: Any) -> dict[str, NamespaceLabelFacts]:
        return {n: NamespaceLabelFacts(label_person_writes=w.person_writes) for n in names}

    async def yes() -> bool:
        return True

    async def fleet_at_cached(migration: int) -> bool:
        return w.ready

    async def people_reading(org: str, namespace: str) -> frozenset[str] | None:
        return w.people

    async def check_for_readers(
        org: str, items: Any, people: Any, *, stop_at_refusal: bool = False
    ) -> frozenset[str] | None:
        w.checks.append(stop_at_refusal)
        return None if w.admitted is None else w.admitted & frozenset(people)

    async def items_admitted(org: str, items: Any) -> frozenset[ItemRef]:
        return frozenset(items) if w.caller_admitted else frozenset()

    async def retired(org: str, set_id: int) -> bool:
        return False

    async def insert_set(org: str, set_id: int, items: Any) -> None:
        w.stored_sets.append((set_id, tuple(items)))

    monkeypatch.setattr(run_reads, "reads_of", reads_of)
    monkeypatch.setattr(run_reads, "entries_of", entries_of)
    monkeypatch.setattr(labels.namespace_labels, "grant_facts", grant_facts)
    monkeypatch.setattr(labels.namespace_labels, "facts", facts)
    monkeypatch.setattr(labels.namespace_labels, "label_writes_ready", yes)
    monkeypatch.setattr(labels.namespace_labels, "removals_ready", yes)
    monkeypatch.setattr(labels.namespace_labels, "items_admitted", items_admitted)
    monkeypatch.setattr(machines, "fleet_at_cached", fleet_at_cached)
    monkeypatch.setattr(readers, "people_reading", people_reading)
    monkeypatch.setattr(item_check, "check_for_readers", check_for_readers)
    monkeypatch.setattr(labels.label_item_sets, "retired", retired)
    monkeypatch.setattr(labels.label_item_sets, "insert_set", insert_set)
    monkeypatch.setattr(
        labels.metrics,
        "count_write_derived_from_mirror",
        lambda outcome, kind: w.counted.append((outcome, kind)),
    )
    yield w
    run_reads._families.clear()


def _ctx(auth: AuthInfo, op: str = "memory.set", **kw: Any) -> labels.WriteContext:
    p = run_reads.principal(auth)
    return labels.WriteContext(ORG, "team", OPERATIONS_BY_NAME[op], auth, p, "", **kw)


async def _write(auth: AuthInfo = PERSON, **kw: Any) -> LabelSet:
    return await labels.label_for_write(_ctx(auth, **kw), labels.Declared())


@pytest.fixture
def person_read(world: World) -> Any:
    def read(*ns: int, entries: Sequence[str] = ()) -> None:
        key = "wid:ses:sid-1"
        world.records[key] = _record(key, *(_entry(n, key) for n in ns), entries=entries)

    return read


@pytest.fixture
def bot_read(world: World) -> Any:
    def read(*ns: int) -> None:
        key = "tok:jti-b::"
        world.records[key] = _record(key, *(_entry(n, "wid:bot:sa:helper", "") for n in ns))

    return read


async def test_a_persons_write_is_kept_when_a_reader_is_left_out(
    world: World, person_read: Any
) -> None:
    person_read(1, 2)
    world.admitted = frozenset({P1})
    got = await _write()
    assert label_scope.kept_entry(P1) in got.entries and got.person == P1
    assert got.items == (_item(1), _item(2)) and got.item_set_id
    assert world.stored_sets == [(got.item_set_id, (_item(1), _item(2)))]
    assert labels.store_namespace("team", got) == "team~derived"
    fields = labels.per_item_fields(got)
    assert fields["withheld_from_readers"] is None
    held = fields["withheld"]
    assert (held.reason, held.kept_in.namespace, held.kept_in.user_id) == (
        "derived_from_mirror",
        "team",
        P1,
    )
    assert held.items == [f"knowledge:{MIRROR}/https://docs.example.com/{n}" for n in (1, 2)]
    assert world.counted == [("kept", "person")] and world.checks == [True]


async def test_the_items_are_named_only_to_a_caller_every_list_admits(
    world: World, person_read: Any
) -> None:
    person_read(1)
    world.admitted, world.caller_admitted = frozenset(), False
    held = labels.per_item_fields(await _write())["withheld"]
    assert held.items is None and held.kept_in is not None


async def test_a_write_every_reader_may_read_is_labelled(world: World, person_read: Any) -> None:
    person_read(1)
    got = await _write()
    assert got.resolved.outcome == "labelled" and not any(
        label_scope.is_kept_entry(e) for e in got.entries
    )
    assert labels.per_item_fields(got) == {"withheld": None, "withheld_from_readers": None}


async def test_a_labelled_request_counts_the_readers_left_out(
    world: World, person_read: Any
) -> None:
    person_read(1)
    world.admitted = frozenset({P1, "p2@example.com"})
    got = await _write(requested="labelled")
    assert got.resolved.outcome == "labelled"
    assert labels.per_item_fields(got) == {"withheld": None, "withheld_from_readers": 1}
    assert world.checks == [False]
    world.people = None
    held = labels.per_item_fields(await _write(requested="labelled"))
    assert held["withheld_from_readers"] is None and held["withheld"].kept_in is None


async def test_a_bots_own_write_is_labelled_and_names_the_admin_routes(
    world: World, bot_read: Any
) -> None:
    bot_read(1)
    got = await _write(BOT)
    assert got.resolved.outcome == "labelled" and got.person == ""
    held = labels.per_item_fields(got)["withheld"]
    assert held.kept_in is None
    assert [w.route for w in held.ways_forward] == ["isolates_contexts", "label_person_writes"]
    assert labels.per_item_applied([got]) is None
    asked = await _write(BOT, requested="kept")
    assert asked.resolved.outcome == "labelled"
    (applied,) = labels.per_item_applied([got, asked]) or []
    assert (applied.field, applied.requested, applied.served, applied.reason) == (
        "per_item_outcome",
        "kept",
        "labelled",
        "no_person",
    )


async def test_a_bot_write_past_the_width_is_kept_for_the_bot_alone(
    world: World, bot_read: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "write_label_max_items", 2)
    bot_read(1, 2, 3)
    got = await _write(BOT, requested="kept")
    assert got.resolved.outcome == "withheld"
    assert label_scope.kept_entry("bot:sa:helper") in got.entries and got.person == ""
    held = labels.per_item_fields(got)["withheld"]
    assert (held.reason, held.kept_in.user_id) == ("per_item_label_too_wide", "-")
    assert labels.per_item_applied([got]) is None


async def test_past_the_kept_limit_nothing_is_stored(
    world: World, person_read: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "write_label_max_items", 1)
    monkeypatch.setattr(settings, "kept_label_max_items", 2)
    person_read(1, 2, 3)
    with pytest.raises(PerItemLabelOverLimitError) as e:
        await _write()
    detail = e.value.to_detail()
    assert (detail["reason"], detail["cause"]) == ("per_item_label_over_limit", "kept_limit")
    assert "the key's current version is unchanged" in detail["message"]
    assert world.stored_sets == []
    with pytest.raises(PerItemLabelOverLimitError) as unkeyed:
        await _write(keyed=False)
    assert "unchanged" not in unkeyed.value.to_detail()["message"]


async def test_a_dry_run_stores_no_item_set(world: World, person_read: Any) -> None:
    person_read(1)
    world.admitted = frozenset()
    got = await _write(dry_run=True)
    assert got.resolved.outcome == "kept" and got.item_set_id
    assert got.item_set_id == label_scope.item_set_id([_item(1)]) and world.stored_sets == []


async def test_an_attributed_write_waits_for_the_fleet(world: World, person_read: Any) -> None:
    person_read(1)
    world.ready = False
    with pytest.raises(OverloadedError) as e:
        await _write()
    assert e.value.extra["reason"] == "rollout_incomplete" and world.stored_sets == []
    del world.records["wid:ses:sid-1"]
    assert (await _write()).resolved is None


async def test_lost_item_reads_hold_the_write(world: World) -> None:
    key = "wid:ses:sid-1"
    world.records[key] = _record(key, _entry(1, key), items_incomplete=True)
    with pytest.raises(DerivationPendingError):
        await _write()
    world.records[key] = _record(key, mirror_reads=frozenset({(key, MIRROR)}))
    with pytest.raises(DerivationPendingError):
        await _write()


async def test_a_mirror_read_no_longer_refuses_a_write_that_stores_content(
    world: World, bot_read: Any
) -> None:
    key = "tok:jti-b::"
    world.records[key] = _record(key, _entry(1, "wid:bot:sa:helper", ""), entries=("r1", MIRROR))
    got = await _write(BOT)
    assert got.entries == ("r1#0",) and got.items == (_item(1),)
    with pytest.raises(DerivedFromMirrorError):
        await _write(BOT, op="memory.copy_to")


async def test_a_revision_keeps_the_items_of_what_it_revises(
    world: World, person_read: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    held = SimpleNamespace(label_set_id=7, item_set_id=70)

    async def shadow_sets(org: str, shadows: Any) -> dict[str, Any]:
        return {"team~derived": (held,)}

    async def item_sets(org: str, ids: Any) -> dict[int, tuple[ItemRef, ...]]:
        return {70: (_item(9),)}

    monkeypatch.setattr(labels.namespace_labels, "shadow_sets", shadow_sets)
    monkeypatch.setattr(labels.namespace_labels, "item_sets", item_sets)
    served = {"namespace": "team~derived", "label_set_id": 7, "input_namespaces": []}
    ctx = _ctx(PERSON)
    plain = await labels.label_for_write(ctx, labels.Declared())
    got = await labels.with_revised_items(ORG, plain, served, ctx=ctx)
    assert got is not None and got.items == (_item(9),) and got.resolved.outcome == "labelled"
    person_read(1)
    world.admitted = frozenset()
    mine = await labels.label_for_write(ctx, labels.Declared())
    got = await labels.with_revised_items(ORG, mine, served, ctx=ctx)
    assert got is not None and got.items == (_item(1), _item(9))
    assert got.resolved.outcome == "kept" and got.resolved.kept_in == ("team", "-")
    internal = await labels.with_revised_items(ORG, None, served, ctx=None)
    assert internal is not None and (internal.items, internal.item_set_id) == ((_item(9),), 70)
    with pytest.raises(DerivedFromMirrorError):
        await labels.label_for_copy(ORG, SimpleNamespace(**served), "other")
