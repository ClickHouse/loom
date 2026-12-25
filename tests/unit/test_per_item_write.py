"""A write of an op that stores content, after per-item reads or citing items
(`labels.label_for_write`, `labels.with_revised_items` and `labels.record_write` with the
run records, fleet, readers and item checks faked): how it is settled and stored, what its
answer says, and what it never names."""

from __future__ import annotations

import dataclasses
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
    PER_ITEM_OVER_KEPT_LIMIT_NEXT,
    PER_ITEM_OVER_KEPT_LIMIT_TEXT,
    DerivationPendingError,
    DerivedFromMirrorError,
    OverloadedError,
    PerItemLabelOverLimitError,
    ValidationError,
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
    # Settling stores nothing: the item set is stored, and the outcome counted, with the row.
    assert world.stored_sets == [] and world.counted == []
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
    assert world.checks == [True]


async def test_the_item_set_is_stored_once_with_the_write(
    world: World, person_read: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`record_write` stores a settled label's item set before its label set, and counts
    its outcome once; a label no per-item read settled stores no item set."""
    written: list[int] = []

    async def write_set(org: str, shadow: str, label: LabelSet, actor: str) -> None:
        assert world.stored_sets, "the item set is stored before the label set"
        written.append(label.label_set_id)

    monkeypatch.setattr(labels, "_write_set", write_set)
    labels._known_sets.clear()
    person_read(1, 2)
    world.admitted = frozenset({P1})
    got = await _write()
    await labels.record_write(ORG, "team", got, actor=P1)
    assert world.stored_sets == [(got.item_set_id, (_item(1), _item(2)))]
    assert world.counted == [("kept", "person")] and written == [got.label_set_id]
    plain = dataclasses.replace(got, items=(), item_set_id=0, resolved=None)
    assert not plain.attributed
    await labels.record_write(ORG, "team", plain, actor=P1)
    assert len(world.stored_sets) == 1 and len(world.counted) == 1


async def test_a_kept_write_stores_its_persons_row_and_refuses_another_user(
    world: World, person_read: Any
) -> None:
    """A kept write is its person's row: a request that names another user is refused
    (422 `person_entry_user`), as any write that carries a person's entry is."""
    person_read(1)
    world.admitted = frozenset()
    got = await _write()
    assert got.resolved.outcome == "kept"
    assert await labels.person_user(ORG, got, "-") == P1
    assert await labels.person_user(ORG, got, P1.upper()) == P1
    with pytest.raises(ValidationError) as e:
        await labels.person_user(ORG, got, "someone-else")
    assert e.value.to_detail()["reason"] == "person_entry_user"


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
    assert detail["message"] == PER_ITEM_OVER_KEPT_LIMIT_TEXT
    assert detail["next_step"] == PER_ITEM_OVER_KEPT_LIMIT_NEXT
    assert world.stored_sets == [] and world.counted == [("refused", "person")]
    with pytest.raises(PerItemLabelOverLimitError):
        await _write(dry_run=True)
    assert world.counted == [("refused", "person")]


def test_the_kept_limit_refusal_says_what_was_kept_and_what_to_do() -> None:
    """The refusal's text and next step, as the wire answers them."""
    assert PER_ITEM_OVER_KEPT_LIMIT_TEXT == (
        "This write is attributed to reads of more restricted items than one row can carry, "
        "so nothing was stored, and the key's current version is unchanged."
    )
    assert PER_ITEM_OVER_KEPT_LIMIT_NEXT == (
        "Writes from this run and session are attributed to those reads while they last, and "
        "this token's writes for labels_token_run_window_s seconds after each one. Start a new "
        "run only for work unrelated to those items; to share what they say, ask a person "
        "every item's list admits to write it."
    )


async def test_a_dry_run_stores_no_item_set(world: World, person_read: Any) -> None:
    person_read(1)
    world.admitted = frozenset()
    got = await _write(dry_run=True)
    assert got.resolved.outcome == "kept" and got.item_set_id
    assert got.item_set_id == label_scope.item_set_id([_item(1)])
    assert world.stored_sets == [] and world.counted == []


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


@pytest.fixture
def revising(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """A served version in the target's shadow whose label set (7) carries item 9."""
    held = SimpleNamespace(label_set_id=7, item_set_id=70)

    async def shadow_sets(org: str, shadows: Any) -> dict[str, Any]:
        return {"team~derived": (held,)}

    async def item_sets(org: str, ids: Any) -> dict[int, tuple[ItemRef, ...]]:
        return {70: (_item(9),)}

    monkeypatch.setattr(labels.namespace_labels, "shadow_sets", shadow_sets)
    monkeypatch.setattr(labels.namespace_labels, "item_sets", item_sets)
    return {"namespace": "team~derived", "label_set_id": 7, "input_namespaces": []}


async def test_a_revision_keeps_the_items_of_what_it_revises(
    world: World, person_read: Any, revising: dict[str, Any]
) -> None:
    ctx = _ctx(PERSON)
    plain = await labels.label_for_write(ctx, labels.Declared())
    got = await labels.with_revised_items(ORG, plain, revising, ctx=ctx)
    assert got is not None and got.items == (_item(9),) and got.resolved.outcome == "labelled"
    person_read(1)
    world.admitted = frozenset()
    mine = await labels.label_for_write(ctx, labels.Declared())
    got = await labels.with_revised_items(ORG, mine, revising, ctx=ctx)
    assert got is not None and got.items == (_item(1), _item(9))
    # A revision stays the row it revises: kept for its person, under the user it names.
    assert got.resolved.outcome == "kept" and got.resolved.kept_in == ("team", "-")
    assert got.entries == (label_scope.kept_entry(P1),)
    internal = await labels.with_revised_items(ORG, None, revising, ctx=None)
    assert internal is not None and (internal.items, internal.item_set_id) == ((_item(9),), 70)
    with pytest.raises(DerivedFromMirrorError):
        await labels.label_for_copy(ORG, SimpleNamespace(**revising), "other")


async def test_a_person_who_revises_without_reading_is_the_revisions_person(
    world: World, revising: dict[str, Any]
) -> None:
    """The version a person revises was served to them, so its items were read as that
    person: a revision every reader is not admitted to is kept for them."""
    world.admitted = frozenset()
    ctx = _ctx(PERSON)
    got = await labels.with_revised_items(
        ORG, await labels.label_for_write(ctx, labels.Declared()), revising, ctx=ctx
    )
    assert got is not None and got.resolved.person == P1 and got.resolved.outcome == "kept"
    assert got.entries == (label_scope.kept_entry(P1),)


async def test_a_labelled_revision_of_a_kept_row_drops_its_kept_entry(
    world: World, revising: dict[str, Any]
) -> None:
    """A revision carries over the kept entry of the version it replaces only when it is
    kept again: asked for `labelled`, it stores no kept entry; asked for nothing, its
    person's own kept row stays kept."""
    kept = label_scope.kept_entry(P1)
    served = {**revising, "input_namespaces": [kept]}
    asked = _ctx(PERSON, requested="labelled")
    joined = dataclasses.replace(
        await labels.label_for_write(asked, labels.Declared()), entries=(kept,)
    )
    got = await labels.with_revised_items(ORG, joined, served, ctx=asked)
    assert got is not None and got.resolved.outcome == "labelled"
    assert not any(label_scope.is_kept_entry(e) for e in got.entries) and got.person == ""
    again = await labels.with_revised_items(ORG, joined, served, ctx=_ctx(PERSON))
    assert again is not None and again.resolved.outcome == "kept" and again.entries == (kept,)


async def test_a_refused_revision_stores_nothing(
    world: World, person_read: Any, revising: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A write the revised version's items take past the kept limit is refused before
    anything of it is stored, and counted once."""
    monkeypatch.setattr(settings, "kept_label_max_items", 1)
    person_read(1)
    ctx = _ctx(PERSON)
    mine = await labels.label_for_write(ctx, labels.Declared())
    assert mine.items == (_item(1),)
    with pytest.raises(PerItemLabelOverLimitError):
        await labels.with_revised_items(ORG, mine, revising, ctx=ctx)
    assert world.stored_sets == [] and world.counted == [("refused", "person")]


@pytest.fixture
def cite(monkeypatch: pytest.MonkeyPatch) -> Any:
    """`derived_from` items as the writer reads them, by reference text: their namespace,
    what they pass on and their items."""
    found: dict[str, Any] = {}

    async def item(ctx: labels.WriteContext, ref: labels.EvidenceRef) -> Any:
        return found.get(ref.text)

    monkeypatch.setattr(labels, "_item", item)

    def add(ref: labels.EvidenceRef, namespace: str, *items: ItemRef) -> labels.EvidenceRef:
        found[ref.text] = (namespace, (), items)
        return ref

    return add


async def test_a_cited_mirrored_copy_carries_its_item(world: World, cite: Any) -> None:
    """A mirrored copy `derived_from` cites is carried as its item, never refused as a
    whole mirror; the person who cites it is the write's person."""
    copy = cite(
        labels.EvidenceRef("knowledge", MIRROR, "https://docs.example.com/1"), MIRROR, _item(1)
    )
    world.admitted = frozenset()
    got = await labels.label_for_write(_ctx(PERSON), labels.Declared(derived_from=(copy,)))
    assert got.items == (_item(1),) and got.resolved.outcome == "kept" and got.person == P1
    assert not any(e.startswith(MIRROR) for e in got.entries)


async def test_a_cited_row_passes_on_the_items_its_label_carries(world: World, cite: Any) -> None:
    # The key of `notes` is read from its derived shadow, where its labelled version is.
    row = cite(labels.EvidenceRef("memory", "notes", "k"), "notes~derived", _item(5))
    got = await labels.label_for_write(_ctx(BOT), labels.Declared(derived_from=(row,)))
    assert got.items == (_item(5),) and got.resolved.outcome == "labelled"
    assert "notes#0" in got.entries


async def test_a_declared_mirror_is_refused_beside_cited_items(world: World, cite: Any) -> None:
    """`labels` naming a whole mirror cannot be carried, whatever items are cited."""
    copy = cite(
        labels.EvidenceRef("knowledge", MIRROR, "https://docs.example.com/1"), MIRROR, _item(1)
    )
    declared = labels.Declared(derived_from=(copy,), labels=(MIRROR,))
    with pytest.raises(DerivedFromMirrorError):
        await labels.label_for_write(_ctx(PERSON), declared)


async def test_an_op_that_carries_no_items_refuses_cited_ones(world: World, cite: Any) -> None:
    copy = cite(
        labels.EvidenceRef("knowledge", MIRROR, "https://docs.example.com/1"), MIRROR, _item(1)
    )
    with pytest.raises(DerivedFromMirrorError) as e:
        await labels.label_for_write(
            _ctx(PERSON, op="memory.copy_to"), labels.Declared(derived_from=(copy,))
        )
    assert e.value.to_detail()["message"] == labels.UNCARRIED_ITEMS_TEXT


@pytest.mark.parametrize("dry_run", [False, True])
async def test_memory_set_stores_the_label_it_settles_over_the_served_version(
    world: World,
    person_read: Any,
    revising: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    dry_run: bool,
) -> None:
    """memory.set stores one label, the one settled over the version it revises, with its
    item set and its outcome counted once; a dry run stores and counts nothing."""
    import server.memory.store as memory_repo
    from server.memory.api.models_crud import MemorySetInput
    from server.memory.app import conflicts, write
    from server.memory.domain.labels import Pair

    stored: list[LabelSet] = []

    async def key_pair(*a: Any, **kw: Any) -> Pair[Any]:
        return Pair(served=revising, hidden=(), live=(revising,))

    async def record_write(org: str, target: str, label: LabelSet, *, actor: str) -> None:
        stored.append(label)
        await labels.record_items(org, label)

    async def get_by_key(*a: Any, **kw: Any) -> None:
        return None

    ctx = _ctx(PERSON, dry_run=dry_run)
    monkeypatch.setattr(conflicts, "start_write_config", lambda *a: None)
    monkeypatch.setattr(labels, "key_pair", key_pair)
    monkeypatch.setattr(labels, "record_write", record_write)
    monkeypatch.setattr(labels.WriteContext, "current", classmethod(lambda cls, *a, **kw: ctx))
    monkeypatch.setattr(memory_repo, "get_by_key", get_by_key)
    person_read(1)
    world.admitted = frozenset()
    body = MemorySetInput(org=ORG, namespace="team", agent="a", memory_key="k", value="v")
    body.dry_run = dry_run
    body._label = await labels.label_for_write(ctx, labels.Declared())
    _, _, _, body = await write._set_fetch_existing(body)
    assert body._label is not None and body._label.items == (_item(1), _item(9))
    if dry_run:
        assert stored == [] and world.stored_sets == [] and world.counted == []
    else:
        assert stored == [body._label]
        assert world.stored_sets == [(body._label.item_set_id, (_item(1), _item(9)))]
        assert world.counted == [("kept", "person")]
