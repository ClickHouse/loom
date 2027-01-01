"""A write of an op that stores content, after per-item reads or citing items
(`labels.label_for_write`, `labels.with_revised_items` and `labels.record_write` with the
run records, fleet, readers and item checks faked): how it is settled and stored, what its
answer says, and what it never names."""

from __future__ import annotations

import dataclasses
from collections.abc import Iterator, Sequence
from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from annotated_types import Le
from fastapi import HTTPException

from server.auth import context as auth_context
from server.auth import machines
from server.auth.bot_flags import BotFlags
from server.auth.jwt import AuthInfo, mint_token, verify_token
from server.auth.namespace_labels import NamespaceLabelFacts, ShadowSet, ShadowSets
from server.core import instances, label_scope, naming, pg
from server.core.errors import (
    PER_ITEM_OVER_KEPT_LIMIT_NEXT,
    PER_ITEM_OVER_KEPT_LIMIT_TEXT,
    DerivationPendingError,
    DerivationRequiredError,
    DerivedFromMirrorError,
    LabelTooWideError,
    OverloadedError,
    PerItemLabelOverLimitError,
    ValidationError,
    classified,
)
from server.core.hashing import sha256_value
from server.core.label_scope import ItemRef, TargetGrants
from server.identity.app import readers
from server.knowledge.app import item_check
from server.memory.api.models_crud import MemorySetInput
from server.memory.api.models_labels import WITHHELD_ITEMS_MAX, KeptIn
from server.memory.app import labels, pin_guard, run_reads, write
from server.memory.domain import fact_scope
from server.memory.domain.labels import ItemEntry, LabelSet, MirrorRead, Resolved
from server.memory.domain.run_reads import BeginRow, RunReads
from server.memory.store.conflict_candidates import PinnedHolder
from server.memory.store.key_write_lock import KeyBusy
from server.observability import run_context
from server.operations.registry import OPERATIONS_BY_NAME
from server.settings import Settings, settings
from tests.unit.memory_rows import memory_head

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
        self.recorded = True
        # The latest time a read may have recorded no items; None: it cannot be read.
        self.unrecorded_until: datetime | None = datetime(2025, 1, 1)
        self.people: frozenset[str] | None = PEOPLE
        self.admitted: frozenset[str] | None = PEOPLE
        self.caller_admitted = True
        self.person_writes = False
        self.stored_sets: list[tuple[int, tuple[ItemRef, ...]]] = []
        self.counted: list[tuple[str, str]] = []
        self.checks: list[bool] = []
        self.identities: list[dict[str, Any] | None] = []
        self.retired_reads: list[int] = []
        # The newest lost-read marker of the writer identity asked about; None for none.
        self.lost_at: datetime | None = None
        self.lost_asked: list[str] = []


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


# When the window a writer identity's entries count in starts.
SINCE = datetime(2026, 1, 1)


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> Iterator[World]:
    w = World()
    run_reads._families.clear()
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)
    monkeypatch.setattr(pg, "enabled", lambda: False)
    monkeypatch.setattr(run_context, "claimed_run", lambda: "")
    monkeypatch.setattr(run_context, "current_session_run", lambda: "")

    async def label_reads(
        org: str, key: str, *, chain: bool = True, extra_keys: Sequence[str] = ()
    ) -> RunReads:
        return w.records.get(key, _record(key))

    async def target_grants(org: str, target: str, names: Any) -> TargetGrants:
        return TargetGrants(target=target)

    async def facts(org: str, names: Any) -> dict[str, NamespaceLabelFacts]:
        return {n: NamespaceLabelFacts(label_person_writes=w.person_writes) for n in names}

    async def yes() -> bool:
        return True

    async def fleet_at_cached(migration: int) -> bool:
        return w.ready

    async def unrecorded_until() -> datetime:
        if w.unrecorded_until is None:
            raise run_reads.RunReadsUnavailable("down")
        return w.unrecorded_until

    async def identity_lost_at(org: str, key: str) -> datetime | None:
        w.lost_asked.append(key)
        return w.lost_at

    async def people_reading(org: str, namespace: str) -> frozenset[str] | None:
        return w.people

    async def check_for_readers(
        org: str,
        items: Any,
        people: Any,
        *,
        stop_at_refusal: bool = False,
        identities: dict[str, Any] | None = None,
    ) -> frozenset[str] | None:
        w.checks.append(stop_at_refusal)
        w.identities.append(identities)
        return None if w.admitted is None else w.admitted & frozenset(people)

    async def items_admitted(org: str, items: Any, *, read: bool = True) -> frozenset[ItemRef]:
        assert not read, "a write's check of its items is no read"
        return frozenset(items) if w.caller_admitted else frozenset()

    async def retired(org: str, set_id: int) -> bool:
        w.retired_reads.append(set_id)
        return False

    async def insert_set(org: str, set_id: int, items: Any) -> None:
        w.stored_sets.append((set_id, tuple(items)))

    async def account_handle(org: str, person: str) -> None:
        return None  # a person is stored by the address their entry names

    async def canonical_subject(org: str, subject: str, **_: Any) -> str:
        return subject.lower()

    monkeypatch.setattr(run_reads, "label_reads", label_reads)
    monkeypatch.setattr(run_reads, "marked_reads", label_reads)
    monkeypatch.setattr(labels.namespace_labels, "target_grants", target_grants)
    monkeypatch.setattr(labels.namespace_labels, "facts", facts)
    monkeypatch.setattr(labels.namespace_labels, "label_writes_ready", yes)
    monkeypatch.setattr(labels.namespace_labels, "removals_ready", yes)
    monkeypatch.setattr(labels.namespace_labels, "items_admitted", items_admitted)
    monkeypatch.setattr(instances, "fleet_at_cached", fleet_at_cached)
    monkeypatch.setattr(run_reads, "items_recorded", lambda: w.recorded)
    monkeypatch.setattr(run_reads, "unrecorded_until", unrecorded_until)
    monkeypatch.setattr(run_reads, "window_start", lambda: SINCE)
    monkeypatch.setattr(run_reads, "identity_lost_at", identity_lost_at)
    monkeypatch.setattr(readers, "people_reading", people_reading)
    monkeypatch.setattr(item_check, "check_for_readers", check_for_readers)
    monkeypatch.setattr(labels.label_item_sets, "retired", retired)
    monkeypatch.setattr(labels.label_item_sets, "insert_set", insert_set)
    monkeypatch.setattr(labels.aliases, "account_handle", account_handle)
    monkeypatch.setattr(labels.aliases, "canonical_subject", canonical_subject)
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
    """The bot's token run read items `ns` of the mirror: its row of the mirror, and an item
    entry under the bot's writer identity for each."""

    def read(*ns: int) -> None:
        key = "tok:jti-b::"
        items = (_entry(n, "wid:bot:sa:helper", "") for n in ns)
        world.records[key] = _record(key, *items, entries=(MIRROR,))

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
    ctx = _ctx(PERSON)
    assert await labels.person_user(ctx, got, "-") == P1
    assert await labels.person_user(ctx, got, P1.upper()) == P1
    with pytest.raises(ValidationError) as e:
        await labels.person_user(ctx, got, "someone-else")
    assert e.value.to_detail()["reason"] == "person_entry_user"


async def test_the_items_are_named_only_to_a_caller_every_list_admits(
    world: World, person_read: Any
) -> None:
    person_read(1)
    world.admitted, world.caller_admitted = frozenset(), False
    held = labels.per_item_fields(await _write())["withheld"]
    assert held.items is None and held.items_total is None and held.kept_in is not None


async def test_an_answer_names_at_most_the_width_of_items_and_counts_them_all(
    world: World, person_read: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a kept answer lists every item its row carries, up to
    `kept_label_max_items` on each result of a bulk call."""
    monkeypatch.setattr(settings, "write_label_max_items", 2)
    person_read(1, 2, 3)
    held = labels.per_item_fields(await _write())["withheld"]
    assert held.reason == "per_item_label_too_wide"
    assert held.items == [f"knowledge:{MIRROR}/https://docs.example.com/{n}" for n in (1, 2)]
    assert held.items_total == 3


def test_the_wire_list_of_items_holds_the_widest_write_label_max_items() -> None:
    """Fails when the setting's ceiling and the answer's list bound part: a wider setting
    would build an answer naming more items than its list holds."""
    field = Settings.model_fields["write_label_max_items"]
    assert [m.le for m in field.metadata if isinstance(m, Le)] == [WITHHELD_ITEMS_MAX]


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


async def test_a_failed_read_of_the_readers_keeps_the_write(
    world: World, person_read: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a directory read that fails reaches the write as a 5xx: the readers
    count as not all admitted, so the write is kept, and a labelled one answers no count."""

    async def down(org: str, namespace: str) -> frozenset[str] | None:
        raise RuntimeError("directory down")

    monkeypatch.setattr(readers, "people_reading", down)
    person_read(1)
    assert (await _write()).resolved.outcome == "kept"
    held = labels.per_item_fields(await _write(requested="labelled"))
    assert held["withheld_from_readers"] is None and held["withheld"].kept_in is None
    assert world.checks == []


async def test_unread_item_evidence_keeps_the_write(world: World, person_read: Any) -> None:
    """Fails when a reader check that cannot be read (`check_for_readers` answering None)
    admits the target's readers: the write is kept, and a labelled one answers no count."""
    world.admitted = None
    person_read(1)
    assert (await _write()).resolved.outcome == "kept"
    held = labels.per_item_fields(await _write(requested="labelled"))
    assert held["withheld_from_readers"] is None and held["withheld"].kept_in is None
    assert world.checks == [True, False]


async def test_a_calls_entries_settle_the_same_items_once(
    world: World, person_read: Any, cite: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A bulk write's entries that share their items, person and requested outcome read
    the items' lists and whether their item set is retired once (`labels.one_call`);
    another set of items is settled on its own, over the target's readers read once for
    the call and the reader identities the first check resolved."""
    asked: list[str] = []

    async def people_reading(org: str, namespace: str) -> frozenset[str] | None:
        asked.append(namespace)
        return world.people

    monkeypatch.setattr(readers, "people_reading", people_reading)
    person_read(1)
    copy = cite(
        labels.EvidenceRef("knowledge", MIRROR, "https://docs.example.com/2"), MIRROR, _item(2)
    )
    ctx = _ctx(PERSON)
    with labels.one_call():
        first = await labels.label_for_write(ctx, labels.Declared())
        again = await labels.label_for_write(ctx, labels.Declared())
        other = await labels.label_for_write(ctx, labels.Declared(derived_from=(copy,)))
    assert first.resolved == again.resolved and first.items == (_item(1),)
    assert other.items == (_item(1), _item(2))
    assert asked == ["team"] and world.checks == [True, True]
    first_memo, other_memo = world.identities
    assert first_memo is not None and first_memo is other_memo
    assert world.retired_reads == [first.item_set_id, other.item_set_id]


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


CREATOR = _auth(P1, "jti-c", reads_as_creator=True)
APART = _auth(
    "sa:helper", "jti-a", is_service_account=True, bot_flags=BotFlags(isolates_contexts=True)
)


@pytest.mark.parametrize(
    ("auth", "outcome", "person", "routes"),
    [
        pytest.param(CREATOR, "kept", P1, ("publish_in_dashboard",), id="creator-kept"),
        pytest.param(PERSON, "kept", P1, (), id="session-kept"),
        pytest.param(
            BOT, "labelled", "", ("isolates_contexts", "label_person_writes"), id="bot-labelled"
        ),
        pytest.param(APART, "labelled", "", ("label_person_writes",), id="apart-bot-labelled"),
        pytest.param(PERSON, "labelled", P1, (), id="person-labelled"),
        pytest.param(BOT, "withheld", "", (), id="bot-withheld"),
    ],
)
async def test_the_ways_forward_follow_the_outcome_and_the_writer(
    world: World, auth: AuthInfo, outcome: Any, person: str, routes: tuple[str, ...]
) -> None:
    """A kept write of a token that reads as its creator offers the dashboard; a labelled
    write with no person offers the admin routes, `isolates_contexts` first and only to a
    bot without the flag; any other outcome offers none."""
    resolved = Resolved(outcome, (_item(1),), person, "derived_from_mirror")
    assert await labels._routes(_ctx(auth), resolved) == routes


async def test_a_creators_kept_write_offers_request_publication_when_someone_could_publish(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a kept write of a token that reads as its creator is not offered
    `request_publication` while someone could publish it to its target, or is offered it
    when no one could, when the holders cannot be read, or in a personal collection, which
    has no target of its own."""
    from server.memory.app import publish_requests

    asked: list[tuple[Any, ...]] = []
    # What the holders' read answers: the holders, or the error it raises.
    answer: dict[str, Any] = {"holders": ("h@example.com",)}

    async def holders_for(org: str, entries: Any, items: Any, target: str) -> Any:
        asked.append((tuple(entries), tuple(items), target))
        if isinstance(answer["holders"], Exception):
            raise answer["holders"]
        return answer["holders"]

    monkeypatch.setattr(publish_requests, "holders_for", holders_for)
    resolved = Resolved("kept", (_item(1),), P1, "derived_from_mirror")
    both = ("publish_in_dashboard", "request_publication")
    assert await labels._routes(_ctx(CREATOR), resolved) == both
    assert asked == [((), (_item(1),), "team")]
    for answer["holders"] in ((), RuntimeError("the grant store cannot be read")):
        assert await labels._routes(_ctx(CREATOR), resolved) == ("publish_in_dashboard",)
    answer["holders"] = ("h@example.com",)
    monkeypatch.setattr("server.auth.sharing.is_personal", lambda ns: ns == "team")
    asked.clear()
    assert await labels._routes(_ctx(CREATOR), resolved) == ("publish_in_dashboard",)
    assert asked == []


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


async def test_a_calls_settles_for_two_users_keep_each_ones_row(
    world: World, bot_read: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the settles of one call share their outcome across users: a withheld row
    is kept under the user its write names, so two writes of the same items for two users
    each answer their own."""
    monkeypatch.setattr(settings, "write_label_max_items", 2)
    bot_read(1, 2, 3)
    with labels.one_call():
        first = await labels.label_for_write(_ctx(BOT, user_id="u1"), labels.Declared())
        second = await labels.label_for_write(_ctx(BOT, user_id="u2"), labels.Declared())
    assert first.resolved.kept_in == ("team", "u1")
    assert second.resolved.kept_in == ("team", "u2")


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
    """The refusal's text and next step, as the wire answers them: the next step says how long
    writes stay attributed and never sends the content to another writer."""
    detail = PerItemLabelOverLimitError(cause="kept_limit").to_detail()
    assert (detail["message"], detail["next_step"]) == (
        PER_ITEM_OVER_KEPT_LIMIT_TEXT,
        PER_ITEM_OVER_KEPT_LIMIT_NEXT,
    )
    assert PER_ITEM_OVER_KEPT_LIMIT_TEXT == (
        "This write is attributed to reads of more restricted items than one row can carry, "
        "so nothing was stored, and the key's current version is unchanged."
    )
    assert PER_ITEM_OVER_KEPT_LIMIT_NEXT == (
        "Writes from this run and session are attributed to those reads while they last, and "
        "this token's writes for labels_token_run_window_s seconds after each one. Start a new "
        "run only for work unrelated to those items."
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


def _classified(e: DerivationPendingError) -> dict[str, Any]:
    return classified(e.to_detail(), e.status_code)


async def test_reads_a_run_lost_hold_its_writes_for_good_and_a_resend_is_not_asked_for(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a run's lost item reads, or its mirror read with no item entry under it,
    answer a retryable 503: no resend passes, since the run's record keeps them. Each is
    `run_incomplete`: not `retryable`, classed `configuration`, with no retry hint and the
    step to write from a new run, storing nothing."""

    async def family(org: str, run_id: str, *, fresh: bool = False) -> BeginRow:
        return BeginRow(run_reads.principal(PERSON).family, SINCE)

    monkeypatch.setattr(run_reads, "family_of_run", family)
    monkeypatch.setattr(run_context, "claimed_run", lambda: "r1")
    key = "run:r1"
    for record in (
        _record(key, _entry(1, key), items_lost=frozenset({key})),
        _record(key, mirror_reads=frozenset({MirrorRead(key, MIRROR, SINCE)})),
    ):
        world.records[key] = record
        with pytest.raises(DerivationPendingError) as e:
            await _write()
        detail = _classified(e.value)
        assert (detail["retryable"], detail["category"]) == (False, "configuration")
        assert e.value.headers() is None and detail["message"] == labels.RUN_ITEMS_LOST_TEXT
        assert labels.RUN_ITEMS_LOST_TEXT.endswith(detail["next_step"])
    assert world.stored_sets == []


async def test_reads_the_writer_identity_lost_hold_its_writes_for_the_window(
    world: World,
) -> None:
    """Fails when the writer identity key's lost item reads tell the writer to write from a
    new run, which they hold too, or to resend in 5 seconds: they hold every write of that
    writer until they leave the window, whose length bounds the retry hint when no
    marker's time is read."""
    key = "wid:ses:sid-1"
    world.records[key] = _record(key, _entry(1, key), items_lost=frozenset({key}))
    with pytest.raises(DerivationPendingError) as e:
        await _write()
    detail = _classified(e.value)
    window = int(settings.labels_token_run_window_s)
    assert (detail["retryable"], detail["category"]) == (True, "dependency")
    assert detail["retry_after_s"] == window and detail["next_step"].startswith(
        f"Retry after {window} seconds"
    )
    assert detail["message"] == labels.IDENTITY_ITEMS_LOST_TEXT and world.stored_sets == []
    assert world.lost_asked == [key]


async def test_the_writer_identitys_hold_lasts_until_its_newest_marker_leaves_the_window(
    world: World,
) -> None:
    """Fails when a writer whose newest lost-read marker leaves the window in 90 seconds
    is told to wait the whole window: an agent that follows the hint would stop writing
    for hours after the hold ended."""
    key = "wid:ses:sid-1"
    world.records[key] = _record(key, _entry(1, key), items_lost=frozenset({key}))
    world.lost_at = SINCE + timedelta(seconds=90)
    with pytest.raises(DerivationPendingError) as e:
        await _write()
    detail = _classified(e.value)
    assert (detail["retryable"], detail["retry_after_s"]) == (True, 90)
    assert detail["next_step"].startswith("Retry after 90 seconds")


async def test_item_reads_are_read_with_their_markers(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a content write reads its item reads without the separate marker read: a
    level is read at sequential consistency, which misses an `item_incomplete` marker
    written while the quorum was lost, so the write would drop those items. Its own run,
    its token run and the run it cites are each read with their markers."""
    marked: list[str] = []

    async def marked_reads(
        org: str, key: str, *, chain: bool = True, extra_keys: Sequence[str] = ()
    ) -> RunReads:
        marked.append(key)
        return _record(key, items_lost=frozenset({key}))

    async def family(org: str, run_id: str, *, fresh: bool = False) -> BeginRow:
        return BeginRow(run_reads.principal(BOT).family, datetime(2026, 1, 1))

    async def cited(org: str, run_id: str, p: Any, *, marked: bool = False) -> RunReads:
        assert marked, "the cited run is read with its markers"
        return _record(f"run:{run_id}")

    monkeypatch.setattr(run_reads, "marked_reads", marked_reads)
    monkeypatch.setattr(run_reads, "family_of_run", family)
    monkeypatch.setattr(run_reads, "cited", cited)
    monkeypatch.setattr(run_context, "claimed_run", lambda: "r1")
    with pytest.raises(DerivationPendingError):
        await labels.label_for_write(_ctx(BOT), labels.Declared(derived_from_run="c1"))
    assert sorted(marked) == ["run:r1", "tok:jti-b::"]


async def test_a_mirror_read_no_longer_refuses_a_write_that_stores_content(
    world: World, bot_read: Any
) -> None:
    key = "tok:jti-b::"
    world.records[key] = _record(key, _entry(1, "wid:bot:sa:helper", ""), entries=("r1", MIRROR))
    got = await _write(BOT)
    assert got.entries == ("r1#0",) and got.items == (_item(1),)
    with pytest.raises(DerivedFromMirrorError):
        await _write(BOT, op="memory.copy_to")


# The ops that upload a source's copy (`ingest`).
UPLOADS = ("knowledge.source.worker.put", "knowledge.source.worker.put_batch")


@pytest.mark.parametrize("op", UPLOADS)
async def test_an_upload_drawn_from_items_is_refused(
    world: World, monkeypatch: pytest.MonkeyPatch, op: str
) -> None:
    """Fails when a source's upload that per-item reads attribute is labelled without
    their items: its copy is stored in its home, where no item's list is checked, so every
    reader of the namespace would read text drawn from documents their lists refuse them.
    The items here came through a labelled row of the target's shadow, whose record holds
    the target's entry and the items but no entry of the mirror, so no mirror read refuses
    the upload. Refused under its writer's token run, under the run it cites, and for a
    person; an upload whose reads hold no item keeps its implicit label."""
    implicit = await labels.label_for_write(_ctx(BOT, op), labels.Declared.implicit_empty())
    assert (implicit.entries, implicit.items, implicit.declaration) == ((), (), "implicit")
    key = "tok:jti-b::"
    world.records[key] = _record(key, _entry(1, "wid:bot:sa:helper", ""), entries=("team",))
    with pytest.raises(DerivedFromMirrorError) as e:
        await labels.label_for_write(_ctx(BOT, op), labels.Declared.implicit_empty())
    assert e.value.to_detail()["message"] == labels.COPY_FROM_ITEMS_TEXT
    del world.records[key]

    async def cited(org: str, run_id: str, p: Any, *, marked: bool = False) -> RunReads:
        return _record(f"run:{run_id}", _entry(1, f"run:{run_id}", ""), entries=("team",))

    monkeypatch.setattr(run_reads, "cited", cited)
    with pytest.raises(DerivedFromMirrorError):
        await labels.label_for_write(_ctx(BOT, op), labels.Declared(derived_from_run="c1"))
    key = "wid:ses:sid-1"
    world.records[key] = _record(key, _entry(1, key))
    with pytest.raises(DerivedFromMirrorError):
        await labels.label_for_write(_ctx(PERSON, op), labels.Declared.implicit_empty())
    assert world.counted == [("refused", "service_account")] * 2 + [("refused", "person")]


@pytest.mark.parametrize("op", UPLOADS)
async def test_an_upload_whose_writer_identity_lost_item_reads_is_held(
    world: World, op: str
) -> None:
    """Fails when an upload is stored, or refused, while its writer identity's item reads
    within the window are not all recorded: what they held cannot be told apart from
    nothing, and every upload of that writer passes once they leave the window, so it is
    held 503, retryable, as a content write is, and not counted as a refused write."""
    key = "tok:jti-b::"
    writer = "wid:bot:sa:helper"
    world.records[key] = _record(key, items_lost=frozenset({writer}))
    with pytest.raises(DerivationPendingError) as e:
        await labels.label_for_write(_ctx(BOT, op), labels.Declared.implicit_empty())
    detail = _classified(e.value)
    assert (detail["retryable"], detail["message"]) == (True, labels.IDENTITY_ITEMS_LOST_TEXT)
    assert detail["retry_after_s"] == int(settings.labels_token_run_window_s)
    assert world.lost_asked == [writer] and world.counted == []


@pytest.mark.parametrize("op", UPLOADS)
async def test_an_upload_whose_run_lost_item_reads_is_refused_as_its_document(
    world: World, monkeypatch: pytest.MonkeyPatch, op: str
) -> None:
    """Fails when an upload citing a run that lost item reads is stored, or held 503 as a
    content write is: no resend passes such a hold, so a source's sync would stop at the
    document for as long as the run's record lives. It is refused 422
    `derived_from_mirror` as that one document, which the worker counts failed while its
    turn goes on, and counted as a refused write. Its `next_step` is the message's own, to
    upload from a new run, and not the reason's step to write with an op that stores
    content, which the same run's reads would hold too."""

    async def cited(org: str, run_id: str, p: Any, *, marked: bool = False) -> RunReads:
        run = f"run:{run_id}"
        return _record(run, entries=("team",), items_lost=frozenset({run}))

    monkeypatch.setattr(run_reads, "cited", cited)
    with pytest.raises(DerivedFromMirrorError) as e:
        await labels.label_for_write(_ctx(BOT, op), labels.Declared(derived_from_run="c1"))
    detail = classified(e.value.to_detail(), e.value.status_code)
    assert (e.value.status_code, detail["reason"]) == (422, "derived_from_mirror")
    assert detail["message"] == labels.COPY_ITEMS_LOST_TEXT
    assert detail["next_step"].startswith("Upload from a new run")
    assert labels.COPY_ITEMS_LOST_TEXT.endswith(detail["next_step"])
    assert world.counted == [("refused", "service_account")]


# A service account's token that names the person credential kind and does not read as its
# creator, as a gateway in LOOM_JWT_PUBLIC_KEYS_JSON may sign one: the source worker ops take
# it, and its writes follow the person rules. Signed here with a test secret.
GATEWAY_SECRET = "g7" * 16


def _gateway_person() -> AuthInfo:
    token = mint_token(
        "sa:gateway-sync",
        ORG,
        ["team"],
        ["writer"],
        credential_kind="person",
        secret=GATEWAY_SECRET,
    )
    return verify_token(token, secret=GATEWAY_SECRET)


def _person_run_lost(monkeypatch: pytest.MonkeyPatch, world: World, route: str) -> str:
    """A target that labels people's writes, and a run that lost reads by `route`: the run
    the write cites, or the request's own run. The `derived_from_run` to send."""

    async def person_writes(org: str, namespace: str) -> bool:
        return True

    monkeypatch.setattr(labels.namespace_labels, "label_person_writes", person_writes)
    if route == "cited":

        async def cited(org: str, run_id: str, p: Any, *, marked: bool = False) -> RunReads:
            run = _record(f"run:{run_id}", entries=("team",))
            return dataclasses.replace(run, incomplete=True)

        monkeypatch.setattr(run_reads, "cited", cited)
        return "c1"
    family = run_reads.principal(_gateway_person()).family

    async def begun(org: str, run_id: str, *, fresh: bool = False) -> BeginRow:
        return BeginRow(family, SINCE)

    monkeypatch.setattr(run_reads, "family_of_run", begun)
    monkeypatch.setattr(run_context, "claimed_run", lambda: "r1")
    world.records["run:r1"] = dataclasses.replace(
        _record("run:r1", entries=("team",)), incomplete=True
    )
    return ""


@pytest.mark.parametrize("route", ["cited", "own"])
@pytest.mark.parametrize("op", UPLOADS)
async def test_an_upload_under_the_person_rules_whose_run_lost_reads_is_refused_as_its_document(
    world: World, monkeypatch: pytest.MonkeyPatch, op: str, route: str
) -> None:
    """Fails when an upload under the person rules into a target that labels people's
    writes, whose run or cited run lost reads, is stored, or held 503 as a person's content
    write is: no resend of the document passes, so a source worker would end each turn at
    it for as long as the run's record lives. It is refused 422 `derivation_required` with
    cause `run_incomplete` as that one document, which the worker counts failed while its
    turn goes on, with the step to upload from a new run. Not counted as a write drawn
    from a mirror or as a bot's undeclared write."""
    auth = _gateway_person()
    assert run_reads.principal(auth).rule == "person"
    cites = _person_run_lost(monkeypatch, world, route)
    missing: list[str] = []
    monkeypatch.setattr(labels.metrics, "count_write_derivation_missing", missing.append)
    with pytest.raises(DerivationRequiredError) as e:
        await labels.label_for_write(_ctx(auth, op), labels.Declared(derived_from_run=cites))
    detail = classified(e.value.to_detail(), e.value.status_code)
    assert (e.value.status_code, detail["reason"], detail["cause"]) == (
        422,
        "derivation_required",
        "run_incomplete",
    )
    assert (detail["category"], detail["retryable"]) == ("input", False)
    assert detail["message"] == labels.COPY_RUN_LOST_TEXT and detail["namespaces"] == []
    assert detail["next_step"].startswith("Upload from a new run")
    assert labels.COPY_RUN_LOST_TEXT.endswith(detail["next_step"])
    assert world.counted == [] and missing == []


@pytest.mark.parametrize("route", ["cited", "own"])
@pytest.mark.parametrize("op", ["memory.set", "knowledge.upsert"])
async def test_a_content_write_under_the_person_rules_whose_run_lost_reads_is_still_held(
    world: World, monkeypatch: pytest.MonkeyPatch, op: str, route: str
) -> None:
    """Fails when the same write on an op that is no upload stops answering 503
    `derivation_pending`, not retryable, classed `configuration`, with the step to write
    from a new run: its caller is shown the remedy at once and no SDK resends it."""
    cites = _person_run_lost(monkeypatch, world, route)
    with pytest.raises(DerivationPendingError) as e:
        await labels.label_for_write(
            _ctx(_gateway_person(), op), labels.Declared(derived_from_run=cites)
        )
    detail = _classified(e.value)
    assert (e.value.status_code, detail["reason"]) == (503, "derivation_pending")
    assert (detail["category"], detail["retryable"]) == ("configuration", False)
    assert detail["message"] == labels.RUN_INCOMPLETE_TEXT


@pytest.mark.parametrize("op", UPLOADS)
async def test_an_upload_whose_item_reads_are_too_many_to_read_is_refused(
    world: World, op: str
) -> None:
    """Fails when an upload whose writer's item reads hold more than one read takes is
    stored: the items left unread could be any, so it is refused 422 `label_too_wide`
    with cause `reads`, as a content write is."""
    key = "tok:jti-b::"
    world.records[key] = _record(key, items_truncated=True)
    with pytest.raises(LabelTooWideError) as e:
        await labels.label_for_write(_ctx(BOT, op), labels.Declared.implicit_empty())
    assert e.value.to_detail()["cause"] == "reads"


async def test_a_record_takes_its_runs_reads_and_no_item(world: World, bot_read: Any) -> None:
    """Fails when memory.record.write's label leaves out a namespace its writer's token run
    read, or takes per-item reads into it: a record is stored in its namespace, where no
    item's list is checked, so a mirror read refuses it, as it refuses a copy."""
    key = "tok:jti-b::"
    world.records[key] = _record(key, entries=("r1",))
    got = await _write(BOT, op="memory.record.write")
    assert (got.entries, got.items, got.stored_apart) == (("r1#0",), (), True)
    world.records[key] = _record(key, _entry(1, "wid:bot:sa:helper", ""), entries=("r1", MIRROR))
    with pytest.raises(DerivedFromMirrorError):
        await _write(BOT, op="memory.record.write")


async def test_a_record_drawn_from_items_is_refused_with_its_own_text(
    world: World, person_read: Any
) -> None:
    """Fails when a record per-item reads attribute is written, or refused in a
    decision's words."""
    from server.memory.app import records

    ctx = _ctx(PERSON, "memory.record.write")
    await labels.refuse_drawn_from_items(ctx, records.RECORD_FROM_ITEMS_TEXT)
    person_read(1)
    with pytest.raises(DerivedFromMirrorError) as e:
        await labels.refuse_drawn_from_items(ctx, records.RECORD_FROM_ITEMS_TEXT)
    assert e.value.to_detail()["message"] == records.RECORD_FROM_ITEMS_TEXT


async def test_a_decisions_text_dry_run_refuses_uncounted(world: World, person_read: Any) -> None:
    """Fails when a dry run of decision review text drawn from items passes, or is counted
    as a refused write: it stores nothing."""
    person_read(1)
    with pytest.raises(DerivedFromMirrorError):
        await labels.refuse_drawn_from_items(_ctx(PERSON, "decision.review", dry_run=True))
    assert world.counted == []
    with pytest.raises(DerivedFromMirrorError):
        await labels.refuse_drawn_from_items(_ctx(PERSON, "decision.review"))
    assert world.counted == [("refused", "person")]


# The item a decision stored in the mirror is read through.
READ_THROUGH = _item(1)


class _Own:
    """The item a decision stored in the mirror is read through, as its active record names
    it (`own`; None for none), and how often it was asked."""

    def __init__(self, own: ItemRef | None = READ_THROUGH) -> None:
        self.own, self.asked = own, 0

    async def __call__(self) -> ItemRef | None:
        self.asked += 1
        return self.own


async def _refuse_other(own: _Own | None = None, **kw: Any) -> None:
    ctx = _ctx(PERSON, "decision.review", **kw)
    await labels.refuse_drawn_from_other_items(ctx, own or _Own())


async def test_review_text_drawn_from_the_decisions_own_item_alone_passes_unchecked(
    world: World, person_read: Any
) -> None:
    """Fails when review text of a decision stored in a mirror, drawn only from the item
    the decision is read through, is refused or has any list checked, or when that item is
    read for a writer with no per-item read: every read of the decision checks the item's
    list."""
    own = _Own()
    await _refuse_other(own)
    assert own.asked == 0
    person_read(1)
    await _refuse_other(own)
    assert own.asked == 1 and world.checks == [] and world.counted == []


async def test_review_text_drawn_from_another_item_is_refused_whatever_its_list_admits(
    world: World, person_read: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when review text drawn from an item other than the one the decision is read
    through passes, even with every reader of the decision on that item's list: the
    decision keeps no record of that item, so no later read checks its list. Fails too
    when the refusal is in another text, names or counts the items to a caller one of
    their lists leaves out, names more of them than `write_label_max_items` or counts
    fewer than all, or is counted on a dry run."""
    monkeypatch.setattr(settings, "write_label_max_items", 1)
    person_read(1, 2, 3)
    with pytest.raises(DerivedFromMirrorError) as e:
        await _refuse_other()
    detail = e.value.to_detail()
    assert detail["message"] == labels.DECISION_FROM_OTHER_ITEMS_TEXT
    assert detail["items"] == [f"knowledge:{MIRROR}/https://docs.example.com/2"]
    assert detail["items_total"] == 2
    assert world.checks == [] and world.counted == [("refused", "person")]
    world.caller_admitted = False
    with pytest.raises(DerivedFromMirrorError) as e:
        await _refuse_other(dry_run=True)
    detail = e.value.to_detail()
    assert "items" not in detail and "items_total" not in detail
    assert world.counted == [("refused", "person")]


async def test_review_text_of_a_decision_read_through_no_item_is_refused_for_any_read(
    world: World, person_read: Any
) -> None:
    """Fails when review text drawn from an item passes for a decision whose active record
    names no item it is read through: every item read is then another."""
    person_read(1)
    with pytest.raises(DerivedFromMirrorError):
        await _refuse_other(_Own(None))


async def test_review_text_whose_item_reads_were_lost_is_held_before_its_item_is_read(
    world: World,
) -> None:
    """Fails when review text of a decision stored in a mirror passes while the writer's
    item reads it may draw on were lost, its own item's read alone recorded, or when the
    decision's own item is read first: it is held as a memory write is."""
    key = "wid:ses:sid-1"
    world.records[key] = _record(key, _entry(1, key), items_lost=frozenset({key}))
    own = _Own()
    with pytest.raises(DerivationPendingError):
        await _refuse_other(own)
    assert own.asked == 0 and world.counted == []


async def test_a_restore_labels_a_row_it_writes_as_content_as_a_write_of_its_text(
    world: World,
) -> None:
    """Fails when the rows a restore writes as its caller's content, which Loom could not
    verify, take the caller's per-item reads alone: the namespaces the caller's run read
    label them as they label `memory.set` of the same text, beside each row's own entries,
    and its item reads settle them."""
    key = "tok:jti-b::"
    world.records[key] = _record(key, _entry(1, "wid:bot:sa:helper", ""), entries=("r1", MIRROR))
    written = await _write(BOT)
    ctx = _ctx(BOT, op="namespace.restore")
    with labels.one_call():
        read, found = await labels.restore_reads(ctx)
        got = await labels.restored_label(ctx, (("ops#5",), ()), read, found)
    assert read.entries == written.entries == ("r1#0",)
    assert got.entries == ("ops#5", "r1#0") and got.items == written.items == (_item(1),)


async def test_a_restore_by_a_bot_that_read_nothing_is_not_refused(world: World) -> None:
    """A bot's `memory.set` that declares nothing after reading nothing is refused; the
    rows a restore writes as that bot's content carry what the payload names, as an
    ingest write's implicit `labels: []` does."""
    with pytest.raises(DerivationRequiredError):
        await _write(BOT)
    read, _ = await labels.restore_reads(_ctx(BOT, op="namespace.restore"))
    assert (read.entries, read.declaration) == ((), "implicit")


async def test_a_person_entry_is_its_writers_by_person_or_writer_identity_in_any_case(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a restore keeps a row whose person entry, plain or kept, names someone
    other than its writer, which would file the row in that person's scope, or refuses the
    writer's own: a kept entry lower-cases the writer identity. A line keeps that identity
    as spelled, so its writes and its reads hold it at that spelling alone, and agree."""
    other = "p2@example.com"
    mine = (f"user:{P1}", f"user:{P1.upper()}/helper", label_scope.kept_entry(P1))
    theirs = (f"user:{other}", f"user:{other}/helper", label_scope.kept_entry(other))
    assert all(labels.held_by_writer(_ctx(PERSON), e) for e in mine)
    assert not any(labels.held_by_writer(_ctx(PERSON), e) for e in theirs)
    bot = _auth("sa:Helper", "jti-h", is_service_account=True, bot_flags=BotFlags())
    assert label_scope.kept_entry("bot:sa:Helper") == "user:bot:sa:helper#kept"
    assert labels.held_by_writer(_ctx(bot), label_scope.kept_entry("bot:sa:Helper"))
    assert not labels.held_by_writer(_ctx(bot), label_scope.kept_entry("bot:sa:other"))
    monkeypatch.setattr(auth_context, "current_auth", lambda: bot)
    ctx = _ctx(bot, "task.complete")
    for holder, held in (("bot:sa:Helper", True), ("bot:sa:helper", False)):
        assert labels.holds_line(holder) is held, holder
        # A write that read no item over the line describes it as its own or another's.
        left = (await labels.line_label(ctx, stored=labels.Line(5, holder))).left
        assert left is not None and (left.message != labels.LINE_HELD_MESSAGE) is held, holder


async def test_a_calls_rows_kept_for_one_person_read_the_directory_once(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when each row of one call that is kept for the same person reads the directory
    for that person's login handle again, as a restore's rows written as its caller's
    content would, one read after another before the first write."""
    asked: list[str] = []

    async def account_handle(org: str, person: str) -> str:
        asked.append(person)
        return "Ana"

    monkeypatch.setattr(labels.aliases, "account_handle", account_handle)
    label = LabelSet((label_scope.kept_entry("ana"),), (), "person", "person")
    ctx = _ctx(PERSON)
    with labels.one_call():
        assert [await labels.person_user(ctx, label, "-") for _ in range(3)] == ["Ana"] * 3
    assert asked == ["ana"]
    # Outside a call, each read stands alone.
    await labels.person_user(ctx, label, "-")
    assert asked == ["ana", "ana"]


async def test_a_mirror_read_waits_for_the_rollout_while_items_are_not_recorded(
    world: World, bot_read: Any, cite: Any
) -> None:
    """Fails when a mirror read gives way to item entries before every live replica
    records them, since its write would be stored for every reader of the target, or when
    such a write of an op that stores content is refused 422 `derived_from_mirror`, whose
    next step it already follows. It is held 503 `rollout_incomplete`, storing nothing; a
    copy, and a write whose `labels` declare the mirror, are refused 422 as before."""
    world.recorded = False
    bot_read()
    with pytest.raises(OverloadedError) as e:
        await _write(BOT)
    assert e.value.extra["reason"] == "rollout_incomplete"
    assert world.stored_sets == [] and world.counted == []
    with pytest.raises(DerivedFromMirrorError):
        await _write(BOT, op="memory.copy_to")
    copy = cite(
        labels.EvidenceRef("knowledge", MIRROR, "https://docs.example.com/1"), MIRROR, _item(1)
    )
    declared = labels.Declared(derived_from=(copy,), labels=(MIRROR,))
    with pytest.raises(DerivedFromMirrorError):
        await labels.label_for_write(_ctx(PERSON), declared)


async def test_a_token_runs_mirror_read_made_when_items_may_have_gone_unrecorded_holds_the_window(
    world: World,
) -> None:
    """Fails when a writer identity's item entry of a mirror covers a token run's read of it
    first made when a read may have recorded no items: under Postgres a repeated read keeps
    its row's first time, so the read may stand for one within the window that recorded
    none, and the write would be labelled with the later item alone. While that time is
    within the window it is held 503 `derivation_pending`, retryable once that time has
    left the window, which a new run does not hasten, and stores nothing; then the write
    is attributed to the entry. A fleet whose beats cannot be read holds it for a resend."""
    key = "tok:jti-b::"
    read = MirrorRead(key, MIRROR, SINCE - timedelta(days=2))
    item = _entry(2, "wid:bot:sa:helper", "")
    world.records[key] = _record(key, item, entries=("r1", MIRROR), mirror_reads=frozenset({read}))
    world.unrecorded_until = SINCE + timedelta(seconds=90)
    with pytest.raises(DerivationPendingError) as e:
        await _write(BOT)
    detail = _classified(e.value)
    assert (detail["retryable"], detail["retry_after_s"]) == (True, 90)
    assert detail["message"] == labels.IDENTITY_ITEMS_LOST_TEXT
    assert "new run is held" in detail["next_step"] and world.stored_sets == []
    world.unrecorded_until = None
    with pytest.raises(DerivationPendingError) as e:
        await _write(BOT)
    assert e.value.message == labels.DERIVATION_PENDING_TEXT and e.value.headers() == {
        "Retry-After": "5"
    }
    world.unrecorded_until = SINCE - timedelta(seconds=1)
    got = await _write(BOT)
    assert got.entries == ("r1#0",) and got.items == (_item(2),)


@pytest.fixture
def revising(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """A served version in the target's shadow whose label set (7) carries item 9."""
    held = ShadowSet(7, (), item_set_id=70, item_count=1)

    async def shadow_sets(org: str, shadows: Any) -> dict[str, ShadowSets]:
        return {"team~derived": ShadowSets((held,))}

    async def item_sets(org: str, ids: Any) -> dict[int, tuple[ItemRef, ...]]:
        return {70: (_item(9),)}

    monkeypatch.setattr(labels.namespace_labels, "shadow_sets", shadow_sets)
    monkeypatch.setattr(labels.namespace_labels, "item_sets", item_sets)
    return {
        "namespace": "team~derived",
        "label_set_id": 7,
        "input_namespaces": [],
        "memory_id": "m-shared",
        "memory_key": "k",
    }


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
        await labels.label_for_copy(
            ORG, SimpleNamespace(**revising), "other", _ctx(PERSON, "memory.copy_to")
        )


async def test_a_revision_of_a_set_that_lost_an_item_is_pending(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a revision of a version whose item set lost an item to an erasure of its
    mirror (it loads short, so it carries the retired marker) answers a 500 from the
    marker's item key, or is settled without the lost item: it is held 503
    `derivation_pending`, its dry run too, and nothing is stored or counted."""
    short = ShadowSet(7, (), item_set_id=70, item_count=2)

    async def shadow_sets(org: str, shadows: Any) -> dict[str, ShadowSets]:
        return {"team~derived": ShadowSets((short,))}

    async def item_sets(org: str, ids: Any) -> dict[int, tuple[ItemRef, ...]]:
        return {70: (_item(9),)}

    monkeypatch.setattr(labels.namespace_labels, "shadow_sets", shadow_sets)
    monkeypatch.setattr(labels.namespace_labels, "item_sets", item_sets)
    served = {"namespace": "team~derived", "label_set_id": 7, "input_namespaces": []}
    for ctx in (_ctx(PERSON), _ctx(PERSON, dry_run=True)):
        label = await labels.label_for_write(ctx, labels.Declared())
        with pytest.raises(DerivationPendingError):
            await labels.with_revised_items(ORG, label, served, ctx=ctx)
    assert world.stored_sets == [] and world.counted == []


async def test_a_set_the_loaded_sets_lack_is_read_by_its_key(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A shadow holding more label sets than one read loads is capped: the set of a revised
    row that read left out is read by its key, so the revision keeps its items, and only a
    set no live row holds refuses the write 503 `derivation_pending`. A copy of a shadow
    one read loads whole that lacks the set is stale, and is dropped."""
    shadow = "team~derived"
    held = {shadow: ShadowSets((ShadowSet(1, ()),), capped=True)}
    stored = {(shadow, 7): (70, 1)}
    asked: list[set[tuple[str, int]]] = []
    dropped: list[str] = []

    async def shadow_sets(org: str, shadows: Any) -> dict[str, ShadowSets]:
        return held

    async def items_carried(org: str, keys: Any) -> dict[tuple[str, int], tuple[int, int]]:
        asked.append(set(keys))
        return {k: stored[k] for k in keys if k in stored}

    async def item_sets(org: str, ids: Any) -> dict[int, tuple[ItemRef, ...]]:
        return {70: (_item(9),)}

    monkeypatch.setattr(labels.namespace_labels, "shadow_sets", shadow_sets)
    monkeypatch.setattr(labels.namespace_labels, "item_sets", item_sets)
    monkeypatch.setattr(labels.namespace_labels, "drop_shadow_sets", lambda o, s: dropped.append(s))
    monkeypatch.setattr(labels.label_sets, "items_carried", items_carried)
    row = {"namespace": shadow, "label_set_id": 7, "input_namespaces": []}
    got = await labels.revised_row(ORG, row)
    assert got.items == (_item(9),) and asked == [{(shadow, 7)}] and dropped == []
    with pytest.raises(DerivationPendingError):
        await labels.revised_row(ORG, {**row, "label_set_id": 8})
    held[shadow] = ShadowSets((ShadowSet(1, ()),))
    assert (await labels.revised_row(ORG, row)).items == (_item(9),)
    assert dropped == [shadow]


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


@pytest.mark.parametrize("served_as", ["kept", "disclosed", "labelled"])
async def test_a_restatement_the_label_it_stores_widens_meets_the_pins_as_a_new_text(
    world: World, revising: dict[str, Any], monkeypatch: pytest.MonkeyPatch, served_as: str
) -> None:
    """Fails when memory.set's pin guard lets a restatement of the text its served version
    holds pass another identity's pin of another text where the label `_label_over` stores
    over that version reaches readers the version does not: a labelled revision of the
    person's kept version drops its kept entry, and a disclosure drops its items. A
    labelled revision of a labelled version keeps both, so it passes."""
    kept = [label_scope.kept_entry(P1)] if served_as == "kept" else []
    served = memory_head(
        org=ORG,
        namespace="team~derived",
        memory_key="k",
        value="Ship Friday.",
        content_sha256=sha256_value("Ship Friday."),
        label_set_id=7,
        input_namespaces=kept,
    )
    ctx = _ctx(PERSON, requested="labelled") if served_as == "kept" else _ctx(PERSON)
    body = MemorySetInput(
        org=ORG,
        namespace="team",
        agent=served.agent,
        user_id=served.user_id,
        session_id=served.session_id,
        memory_key="k",
        value="Ship Friday.",
    )
    if served_as == "disclosed":
        body._disclosed = (_item(9),)
    computed = await labels.label_for_write(ctx, labels.Declared())
    stored = await write._label_over(body, ctx, computed, served)
    assert stored is not None and (stored.item_set_id != 0) == (served_as != "disclosed")
    assert not any(label_scope.is_kept_entry(e) for e in stored.entries)
    scope_id = fact_scope.scope_id(served.tags, served.session_id)
    other = sha256_value("Ship Monday.")
    holder = PinnedHolder(scope_id, "pin-1", "-", "-", other, own=False)

    async def offer(change: Any) -> tuple[str, dict[str, Any]]:
        return "", {}

    monkeypatch.setattr(pin_guard.change_requests, "offer", offer)
    if served_as == "labelled":
        assert await write._guard_existing_row(served, body, "", holder, label=stored) == (
            True,
            None,
        )
        return
    with pytest.raises(HTTPException) as refused:
        await write._guard_existing_row(served, body, "", holder, label=stored)
    assert (refused.value.status_code, refused.value.detail["pinned_blocker_id"]) == (409, "pin-1")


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
    """`derived_from` items as the writer reads them: a mirrored copy's row by its address,
    and a row of a derived shadow by its label set, whose item set carries its items."""
    found: dict[tuple[str, str, str], dict[str, Any]] = {}
    carried: dict[tuple[str, int], tuple[int, tuple[ItemRef, ...]]] = {}

    async def items(org: str, kind: str, namespace: str, keys: list[str]) -> list[Any]:
        return [found[(kind, namespace, k)] for k in keys if (kind, namespace, k) in found]

    async def items_of_sets(org: str, wanted: Any) -> dict[tuple[str, int], Any]:
        return {pair: carried[pair] for pair in wanted}

    monkeypatch.setattr(labels, "_items", items)
    monkeypatch.setattr(labels, "items_of_sets", items_of_sets)

    def add(ref: labels.EvidenceRef, namespace: str, *held: ItemRef) -> labels.EvidenceRef:
        row: dict[str, Any] = {"namespace": namespace, "input_namespaces": [], "reach_removed": []}
        if naming.is_mirror_name(namespace):
            row["source_uri"] = ref.key
        else:
            row["label_set_id"] = 70 + len(carried)
            carried[(namespace, row["label_set_id"])] = (700 + len(carried), held)
        found[(ref.kind, ref.namespace, ref.key)] = row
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


@pytest.fixture
def key_reads(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """memory.set's reads of a key faked: no head or holder, and the version each identity
    is served from `labels.split_key`, which `served` sets; the users the key was read
    under."""
    import server.memory.store as memory_repo
    from server.memory.app import conflicts, write

    read_under: list[str] = []

    async def live_heads_of_key(identity: Any, *a: Any, **kw: Any) -> list[Any]:
        read_under.append(identity.user_id)
        return []

    async def key_holder(*a: Any, **kw: Any) -> None:
        return None

    monkeypatch.setattr(conflicts, "start_write_config", lambda *a: None)
    monkeypatch.setattr(memory_repo, "live_heads_of_key", live_heads_of_key)
    monkeypatch.setattr(write, "_key_holder", key_holder)
    return read_under


def _serve(monkeypatch: pytest.MonkeyPatch, served: Any) -> None:
    from server.memory.domain.labels import Pair

    async def split_key(identity: Any, rows: Any, **kw: Any) -> Pair[Any]:
        row = served(identity.user_id) if callable(served) else served
        return Pair(served=row, hidden=(), live=(row,) if row is not None else (), shared=row)

    monkeypatch.setattr(labels, "split_key", split_key)


@pytest.mark.parametrize("dry_run", [False, True])
async def test_memory_set_stores_the_label_it_settles_over_the_served_version(
    world: World,
    person_read: Any,
    revising: dict[str, Any],
    key_reads: list[str],
    monkeypatch: pytest.MonkeyPatch,
    dry_run: bool,
) -> None:
    """memory.set stores one label, the one settled over the version it revises, with its
    item set and its outcome counted once, right before its row; a dry run stores and
    counts nothing."""
    from server.memory.api.models_crud import MemorySetInput
    from server.memory.app import set_commit, write

    stored: list[LabelSet] = []

    async def record_write(org: str, target: str, label: LabelSet, *, actor: str) -> None:
        stored.append(label)
        await labels.record_items(org, label)

    async def refuse_row(*a: Any) -> None:
        return None

    ctx = _ctx(PERSON, dry_run=dry_run)
    _serve(monkeypatch, revising)
    monkeypatch.setattr(labels, "record_write", record_write)
    monkeypatch.setattr(labels.WriteContext, "current", classmethod(lambda cls, *a, **kw: ctx))
    monkeypatch.setattr(set_commit.protection_gate, "refuse_row", refuse_row)
    person_read(1)
    world.admitted = frozenset()
    body = MemorySetInput(org=ORG, namespace="team", agent="a", memory_key="k", value="v")
    body.dry_run = dry_run
    body._label = await labels.label_for_write(ctx, labels.Declared())
    reads = await write._set_fetch_existing(body, None)
    label = reads.label
    assert label is not None and label.items == (_item(1), _item(9))
    assert world.stored_sets == [] and world.counted == []
    w = SimpleNamespace(
        input=body,
        label=label,
        pair=reads.pair,
        existing=reads.pair.served,
        head=reads.head,
        memory_row={},
    )
    await set_commit._store_label_state(w)  # type: ignore[arg-type]
    if dry_run:
        assert stored == [] and world.stored_sets == [] and world.counted == []
    else:
        assert stored == [label]
        assert world.stored_sets == [(label.item_set_id, (_item(1), _item(9)))]
        assert world.counted == [("kept", "person")]


async def test_a_write_its_own_reads_keep_reads_the_key_under_its_persons_user(
    world: World,
    person_read: Any,
    revising: dict[str, Any],
    key_reads: list[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A person's write its own reads keep is that person's from the start: it reads the
    key under the person's user, so a version held under `-` is not the one it revises and
    stays live for that version's readers beside the new kept row, which the answer names
    (`shared_unchanged`), read under the user the request asked for."""
    from server.memory.api.models_crud import MemorySetInput
    from server.memory.app import write

    _serve(monkeypatch, lambda user: revising if user == "-" else None)
    monkeypatch.setattr(
        labels.WriteContext,
        "current",
        classmethod(lambda cls, org, target, op, **kw: _ctx(PERSON, op, **kw)),
    )
    person_read(1)
    world.admitted = frozenset()
    body = MemorySetInput(org=ORG, namespace="team", agent="a", memory_key="k", value="v")
    body._label = await write._write_label(body, "memory.set")
    assert body.user_id == P1
    reads = await write._set_fetch_existing(body, None)
    assert key_reads == [P1, "-"] and reads.pair.served is None
    assert reads.label is not None and reads.label.items == (_item(1),)
    assert reads.label.resolved is not None and reads.label.resolved.kept_in == ("team", P1)
    assert reads.label.resolved.shared_unchanged == ("m-shared", "k")


async def test_every_write_filed_under_its_person_notes_the_user_the_request_named(
    world: World,
    person_read: Any,
    revising: dict[str, Any],
    key_reads: list[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A bulk or import entry written alone is filed under its person by
    `labels.file_under_person` itself, outside memory.set's own label step: the user the
    request named is noted there, once, so its kept row also names the shared version
    under that user (`shared_unchanged`)."""
    from server.memory.api.models_crud import MemorySetInput
    from server.memory.app import write

    _serve(monkeypatch, lambda user: revising if user == "-" else None)
    person_read(1)
    world.admitted = frozenset()
    ctx = _ctx(PERSON, "memory.import")
    monkeypatch.setattr(labels.WriteContext, "current", classmethod(lambda cls, *a, **kw: ctx))
    body = MemorySetInput(org=ORG, namespace="team", agent="a", memory_key="k", value="v")
    label = await labels.label_for_write(ctx, labels.Declared())
    body._label = await labels.file_under_person(ctx, label, body)
    assert (body.user_id, body._asked_user) == (P1, "-")
    await labels.file_under_person(ctx, label, body)
    assert body._asked_user == "-"
    reads = await write._set_fetch_existing(body, None)
    assert key_reads == [P1, "-"]
    assert reads.label is not None and reads.label.resolved is not None
    assert reads.label.resolved.shared_unchanged == ("m-shared", "k")


async def test_a_kept_write_filed_under_its_person_carries_the_items_of_what_it_replaces(
    world: World,
    person_read: Any,
    revising: dict[str, Any],
    key_reads: list[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A write settled kept by the items of the version under `-` is filed under its
    person's user, where it is served the person's earlier kept version, whose row key it
    lands on: its label is settled again over that version, so the row keeps that
    version's items beside the ones under `-`, as a write naming the person's user does,
    and stays kept under the person's handle."""
    from server.memory.api.models_crud import MemorySetInput
    from server.memory.app import write

    sets = (ShadowSet(7, (), 70, 1), ShadowSet(8, (label_scope.kept_entry(P1),), 80, 1))

    async def shadow_sets(org: str, shadows: Any) -> dict[str, ShadowSets]:
        return {"team~derived": ShadowSets(sets)}

    async def item_sets(org: str, ids: Any) -> dict[int, tuple[ItemRef, ...]]:
        return {70: (_item(9),), 80: (_item(5),)}

    earlier = {
        **revising,
        "label_set_id": 8,
        "input_namespaces": [label_scope.kept_entry(P1)],
        "memory_id": "m-kept",
    }
    monkeypatch.setattr(labels.namespace_labels, "shadow_sets", shadow_sets)
    monkeypatch.setattr(labels.namespace_labels, "item_sets", item_sets)
    _serve(monkeypatch, lambda user: revising if user == "-" else earlier)
    monkeypatch.setattr(
        labels.WriteContext,
        "current",
        classmethod(lambda cls, org, target, op, **kw: _ctx(PERSON, op, **kw)),
    )
    person_read()
    world.admitted = frozenset()
    body = MemorySetInput(org=ORG, namespace="team", agent="a", memory_key="k", value="v")
    body._label = await write._write_label(body, "memory.set")
    reads = await write._set_fetch_existing(body, None)
    assert key_reads == ["-", P1] and (body.user_id, body._asked_user) == (P1, "-")
    assert reads.pair.served is earlier and reads.label is not None
    assert reads.label.items == (_item(5), _item(9))
    assert reads.label.entries == (label_scope.kept_entry(P1),)
    assert reads.label.resolved is not None and reads.label.resolved.kept_in == ("team", P1)
    assert reads.label.resolved.shared_unchanged == ("m-shared", "k")


@pytest.mark.parametrize("sent", ["shared", "absent"])
async def test_a_kept_write_filed_under_its_person_checks_the_hash_it_was_served(
    world: World,
    person_read: Any,
    revising: dict[str, Any],
    key_reads: list[str],
    monkeypatch: pytest.MonkeyPatch,
    sent: str,
) -> None:
    """A compare-and-set over the version stored under `-`, settled kept by that version's
    items, is filed under its person's user: it first runs again holding that user's key
    lock too (`_FiledUnderPerson`), then reads the key there, where it is served none. Its
    hash is still matched against the version it was served under `-`, so naming that
    version passes and `absent` is refused 409."""
    from server.memory.app import write

    shared = SimpleNamespace(**revising, value="the team's plan", sensitivity="normal")
    _serve(monkeypatch, lambda user: shared if user == "-" else None)
    monkeypatch.setattr(
        labels.WriteContext,
        "current",
        classmethod(lambda cls, org, target, op, **kw: _ctx(PERSON, op, **kw)),
    )
    person_read()
    world.admitted = frozenset()
    body = _compare_and_set(write.served_sha256(shared) if sent == "shared" else "absent")
    body._label = await write._write_label(body, "memory.set")
    assert body.user_id == "-"
    with pytest.raises(write._FiledUnderPerson) as moved:
        await write._set_fetch_existing(body, None)
    assert (moved.value.user_id, body.user_id, key_reads) == (P1, "-", ["-"])
    body._locked_person = P1
    reads = await write._set_fetch_existing(body, None)
    assert key_reads == ["-", "-", P1] and body.user_id == P1 and reads.pair.served is None
    assert reads.label is not None and reads.label.items == (_item(9),)
    await _checked_against(body, reads, shared, sent)


@pytest.mark.parametrize("sent", ["shared", "absent"])
async def test_a_write_its_own_reads_file_under_its_person_checks_the_hash_it_read(
    world: World,
    person_read: Any,
    revising: dict[str, Any],
    key_reads: list[str],
    monkeypatch: pytest.MonkeyPatch,
    sent: str,
) -> None:
    """A compare-and-set its own reads keep is filed under its person's user before the
    key is read (`labels.file_under_person`), and the key there serves it none: its hash
    is matched against the version under `-`, the user its request named, so naming that
    version passes and `absent` is refused 409. Naming it revises it, so the row keeps its
    item beside the person's own, as a compare-and-set the settle filed there does."""
    from server.memory.app import write

    shared = SimpleNamespace(**revising, value="the team's plan", sensitivity="normal")
    _serve(monkeypatch, lambda user: shared if user == "-" else None)
    monkeypatch.setattr(
        labels.WriteContext,
        "current",
        classmethod(lambda cls, org, target, op, **kw: _ctx(PERSON, op, **kw)),
    )
    person_read(1)
    world.admitted = frozenset()
    body = _compare_and_set(write.served_sha256(shared) if sent == "shared" else "absent")
    body._label = await write._write_label(body, "memory.set")
    assert (body.user_id, body._asked_user) == (P1, "-")
    reads = await write._set_fetch_existing(body, None)
    assert key_reads == [P1, "-"] and reads.pair.served is None
    assert reads.label is not None and reads.label.resolved is not None
    items = (_item(1), _item(9)) if sent == "shared" else (_item(1),)
    assert reads.label.items == items and reads.label.resolved.kept_in == ("team", P1)
    await _checked_against(body, reads, shared, sent)


async def test_an_absent_compare_filed_under_its_person_holds_the_named_key_empty(
    world: World, person_read: Any, key_reads: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """`absent`, filed under its person's user by its own reads and served no version
    under `-`, the user its request named, passes there; under Postgres its commit holds
    that key's target to having no live head, beside the person's own key, so a version
    created under `-` since sends the write back."""
    from server.memory.app import set_commit, write

    _serve(monkeypatch, None)
    monkeypatch.setattr(
        labels.WriteContext,
        "current",
        classmethod(lambda cls, org, target, op, **kw: _ctx(PERSON, op, **kw)),
    )
    person_read(1)
    world.admitted = frozenset()
    body = _compare_and_set("absent")
    body._label = await write._write_label(body, "memory.set")
    reads = await write._set_fetch_existing(body, None)
    assert reads.asked is not None and reads.asked.served is None
    await write._set_check_if_match(SimpleNamespace(input=body, existing=None, asked=reads.asked))  # type: ignore[arg-type]
    row = {"org": ORG, "namespace": "team~derived", "agent": "a", "memory_key": "k"}
    w = SimpleNamespace(
        input=body,
        asked=reads.asked,
        existing=None,
        head=None,
        stored_apart=True,
        memory_row={**row, "user_id": P1, "session_id": body.session_id},
    )
    named = (ORG, "team", "a", "-", body.session_id, "k")
    own = (ORG, "team", "a", P1, body.session_id, "k")
    assert set_commit._other_name_guard(w) == {named: None, own: None}  # type: ignore[arg-type]


def _compare_and_set(sha: str) -> Any:
    from server.memory.api.models_crud import MemorySetInput

    return MemorySetInput(
        org=ORG, namespace="team", agent="a", memory_key="k", value="v", if_match_sha256=sha
    )


async def _checked_against(body: Any, reads: Any, shared: Any, sent: str) -> None:
    """The precondition of a kept write filed under its person holds to `shared`, the
    version its request read under the user it named: its hash passes, `absent` is 409."""
    from fastapi import HTTPException

    from server.memory.app import write

    assert reads.asked is not None and reads.asked.served is shared
    assert reads.label.resolved.shared_unchanged == ("m-shared", "k")
    w = SimpleNamespace(input=body, existing=reads.pair.served, asked=reads.asked)
    if sent == "shared":
        await write._set_check_if_match(w)  # type: ignore[arg-type]
        return
    with pytest.raises(HTTPException) as raised:
        await write._set_check_if_match(w)  # type: ignore[arg-type]
    assert raised.value.status_code == 409


async def test_a_kept_write_answers_the_handle_it_is_stored_under(
    world: World, person_read: Any, key_reads: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A person's kept row is filed under their login handle as the directory spells it,
    and its `kept_in` names that handle, not the lower-cased address their entry names: a
    memory.set, and a working-memory write, which must name the handle itself."""
    from server.memory.api.models_crud import MemorySetInput
    from server.memory.api.models_working_memory import WorkingMemorySetInput
    from server.memory.app import working_memory, write

    handle = "P1@Example.com"

    async def account_handle(org: str, person: str) -> str | None:
        return handle if person == P1 else None

    monkeypatch.setattr(labels.aliases, "account_handle", account_handle)
    _serve(monkeypatch, None)
    monkeypatch.setattr(
        labels.WriteContext,
        "current",
        classmethod(lambda cls, org, target, op, **kw: _ctx(PERSON, op, **kw)),
    )
    person_read(1)
    world.admitted = frozenset()
    body = MemorySetInput(org=ORG, namespace="team", agent="a", memory_key="k", value="v")
    body._label = await write._write_label(body, "memory.set")
    reads = await write._set_fetch_existing(body, None)
    assert body.user_id == handle and reads.label is not None
    assert labels.per_item_fields(reads.label)["withheld"].kept_in == KeptIn(
        namespace="team", user_id=handle
    )
    block = WorkingMemorySetInput(org=ORG, namespace="team", agent="a", user_id=handle)
    label = await working_memory._label(block, "working_memory.set")
    assert label.resolved is not None and label.resolved.kept_in == ("team", handle)


@pytest.mark.parametrize("read", [True, False], ids=["read items", "read nothing"])
async def test_a_kept_document_revision_answers_the_user_it_is_stored_under(
    world: World,
    person_read: Any,
    revising: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    read: bool,
) -> None:
    """Fails when a knowledge.upsert revision of a document whose served version carries
    items, settled kept, is stored as its person's document while its `kept_in` names the
    user its request named (`-`): a document is one row at its address whatever its user,
    whether the write's own reads or the served version's items kept it."""
    from server.knowledge.api.models_knowledge import KnowledgeUpsertInput, KnowledgeUpsertOutput
    from server.knowledge.app import writes
    from server.memory.domain.labels import Pair

    stamps: list[dict[str, str] | None] = []

    async def upsert(body: Any, *, stamp: dict[str, str] | None = None, **__: Any) -> Any:
        stamps.append(stamp)
        return KnowledgeUpsertOutput(
            doc_id="d1",
            chunks_created=1,
            chunks_superseded=0,
            embedding_model="m",
            embedding_dim=4,
            namespace=body.namespace,
            source_uri=body.source_uri,
            written=True,
            outcome="published",
            revision=2,
        )

    async def document_pair(*_: Any) -> Pair[Any]:
        return Pair(served=revising, hidden=(), live=())

    async def nothing(*_: Any, **__: Any) -> None:
        return None

    def authorship(_: Any) -> dict[str, str]:
        return {"agent": "a", "user_id": "-", "session_id": "-", "actor": P1}

    monkeypatch.setattr(writes, "handle_knowledge_upsert", upsert)
    monkeypatch.setattr(writes.source_claims, "document_pair", document_pair)
    monkeypatch.setattr(writes.audit, "emit_unawaited", nothing)
    monkeypatch.setattr(writes, "writer_actor", lambda *a: P1)
    monkeypatch.setattr(writes, "authorship", authorship)
    monkeypatch.setattr(labels, "record_write", nothing)
    monkeypatch.setattr(
        labels.WriteContext,
        "current",
        classmethod(lambda cls, org, target, op, **kw: _ctx(PERSON, op, **kw)),
    )
    if read:
        person_read(1)
    world.admitted = frozenset()
    body = KnowledgeUpsertInput(org=ORG, namespace="team", source_uri="a.md", content="text")
    out = await writes.handle_knowledge_upsert_op(body)
    assert out.withheld is not None and out.withheld.kept_in == KeptIn(namespace="team", user_id=P1)
    assert stamps == [{"agent": "a", "user_id": P1, "session_id": "-", "actor": P1}]


def _doc(namespace: str, version: int, **label: Any) -> SimpleNamespace:
    return SimpleNamespace(
        namespace=namespace,
        source_uri="a.md",
        version=version,
        tags=[],
        tombstoned_at=None,
        label_set_id=label.get("label_set_id", 0),
        input_namespaces=list(label.get("entries", ())),
    )


@pytest.mark.parametrize("later", ["its person", "another reader"])
async def test_a_kept_document_revision_stays_beside_the_shared_one(
    world: World, person_read: Any, monkeypatch: pytest.MonkeyPatch, later: str
) -> None:
    """A person's kept knowledge.upsert revision of a document the target holds for every
    reader is stored under the shadow beside it and removes nothing. A later upsert that
    read no item, stored under the target, revises the shared document there and leaves
    the kept one, whether its writer is served the kept one (its person) or not (another
    reader). A kept revision that would land on a labelled shared document under the
    shadow, one row at its address, is refused and names another source_uri."""
    from server.knowledge.api.models_knowledge import KnowledgeUpsertInput
    from server.knowledge.app import writes
    from server.memory.domain.labels import Pair

    def authorship(_: Any) -> dict[str, str]:
        return {"agent": "a", "user_id": "-", "session_id": "-", "actor": P1}

    monkeypatch.setattr(writes, "authorship", authorship)
    body = KnowledgeUpsertInput(org=ORG, namespace="team", source_uri="a.md", content="text")
    person_read(1)
    world.admitted = frozenset()
    ctx = _ctx(PERSON, "knowledge.upsert")
    label = await labels.label_for_write(ctx, labels.Declared())
    assert labels.is_kept(label)
    shared = _doc("team", 1)
    first = Pair(served=shared, hidden=(), live=(shared,), shared=shared)
    kept = await writes._labelled(ctx, body, label, first)
    removes = (kept.body._replaced, kept.body._unserved_elsewhere)
    assert (kept.stored_in, removes) == ("team~derived", ((), ()))
    assert kept.stamp is not None and kept.stamp["user_id"] == P1

    held = _doc("team~derived", 2, label_set_id=label.label_set_id, entries=label.entries)
    both = (shared, held)
    if later == "its person":
        pair = Pair(served=held, hidden=(), live=both, kept=held, shared=shared, kept_side=(held,))
    else:
        pair = Pair(served=shared, hidden=(held,), live=both, shared=shared, kept_side=(held,))
    world.records.clear()
    plain_ctx = _ctx(PERSON, "knowledge.upsert")
    plain = await labels.label_for_write(plain_ctx, labels.Declared())
    assert not labels.is_kept(plain)
    revised = await writes._labelled(plain_ctx, body, plain, pair)
    removes = (revised.body._replaced, revised.body._unserved_elsewhere)
    assert (revised.stored_in, removes) == ("team", ((), ()))

    labelled = _doc("team~derived", 1, label_set_id=7, entries=("team",))
    over = Pair(served=labelled, hidden=(), live=(labelled,), shared=labelled)
    with pytest.raises(ValidationError) as raised:
        await writes._labelled(ctx, body, label, over)
    assert raised.value.extra == {"reason": "kept_beside_shared"}
    assert str(raised.value) == labels.KEPT_DOCUMENT_BESIDE_SHARED_TEXT


@pytest.mark.parametrize("serves_kept", [True, False], ids=["served kept", "served shared"])
async def test_a_document_delete_removes_the_served_side_alone(
    monkeypatch: pytest.MonkeyPatch, serves_kept: bool
) -> None:
    """knowledge.delete served a person's kept document deletes that one alone: the
    shared document under the other name stays for every other reader. Served the shared
    one, it deletes that and leaves the kept document, which no delete removes in passing,
    served or hidden."""
    from contextlib import asynccontextmanager

    from server.knowledge.api.models_knowledge import KnowledgeDeleteInput
    from server.knowledge.app import writes
    from server.memory.domain.labels import Pair

    shared = _doc("team", 1)
    held = _doc("team~derived", 2, label_set_id=5, entries=(label_scope.kept_entry(P1),))
    both = (shared, held)
    if serves_kept:
        pair = Pair(served=held, hidden=(), live=both, kept=held, shared=shared, kept_side=(held,))
    else:
        pair = Pair(served=shared, hidden=(held,), live=both, shared=shared, kept_side=(held,))
    deleted: list[str] = []
    removed: list[Any] = []

    async def nothing(*_: Any, **__: Any) -> None:
        return None

    @asynccontextmanager
    async def holding(*_: Any) -> Any:
        yield

    async def document_pair(*_: Any) -> Pair[Any]:
        return pair

    async def delete(input: Any, route: str, namespace: str, **_: Any) -> Any:
        deleted.append(namespace)
        return SimpleNamespace(outcome="deleted")

    async def gone(org: str, docs: Sequence[Any], *_: Any) -> None:
        removed.extend(docs)

    async def plain(_: str, targets: Any) -> label_scope.LabelScope:
        return label_scope.LabelScope(targets=tuple(targets))

    monkeypatch.setattr(writes, "require_live_card_writer", lambda *_: None)
    monkeypatch.setattr(writes.label_scope, "scope", plain)
    monkeypatch.setattr(writes.legal_holds, "assert_not_held", nothing)
    monkeypatch.setattr(writes.source_claims, "holding_source", holding)
    monkeypatch.setattr(writes.source_claims, "document_pair", document_pair)
    monkeypatch.setattr(writes, "_delete", delete)
    monkeypatch.setattr(writes, "_judge_removed", gone)
    monkeypatch.setattr(writes, "_remove_unserved", gone)
    body = KnowledgeDeleteInput(org=ORG, namespace="team", source_uri="a.md")
    out = await writes.handle_knowledge_delete(body)
    assert out.outcome == "deleted" and removed == []
    assert deleted == (["team~derived"] if serves_kept else ["team"])


@pytest.mark.parametrize(
    ("refusal", "outcome"),
    [
        pytest.param(PerItemLabelOverLimitError(cause="kept_limit"), "rejected", id="kept limit"),
        pytest.param(machines.rollout_refusal(), "error", id="rollout incomplete"),
        pytest.param(KeyBusy(), "precondition_failed", id="mapped code"),
    ],
)
async def test_a_settle_inside_memory_set_counts_its_refusal_by_status(
    monkeypatch: pytest.MonkeyPatch, refusal: Exception, outcome: str
) -> None:
    """Fails when a 4xx Loom error raised inside memory.set, such as the kept limit at
    the settle over the served version, is counted as a failure of the store, or when a
    Loom error whose code is mapped, such as a busy key's 409 `PRECONDITION_FAILED`, is
    counted apart from the HTTP refusal of the same code."""
    from server.memory.api.models_crud import MemorySetInput
    from server.memory.app import write

    counted: list[str] = []

    async def refused(*_a: Any, **_k: Any) -> Any:
        raise refusal

    monkeypatch.setattr(write, "_handle_memory_set", refused)
    monkeypatch.setattr(write, "count_write", counted.append)
    with pytest.raises(type(refusal)):
        await write.handle_memory_set(
            MemorySetInput(org=ORG, namespace="team", agent="a", memory_key="k", value="v")
        )
    assert counted == [outcome]


async def test_a_decision_drawn_from_items_is_refused_and_one_from_none_passes(
    world: World, person_read: Any
) -> None:
    """Fails when a decision per-item reads attribute is recorded, which would serve every
    reader of its namespace text drawn from items their lists may refuse, or when one with
    no item read, or with no writer, is refused."""
    ctx = _ctx(PERSON, "decision.record")
    await labels.refuse_drawn_from_items(ctx)
    await labels.refuse_drawn_from_items(dataclasses.replace(ctx, auth=None, principal=None))
    assert world.counted == []
    person_read(1)
    with pytest.raises(DerivedFromMirrorError) as e:
        await labels.refuse_drawn_from_items(ctx)
    detail = e.value.to_detail()
    reason = ("derived_from_mirror", labels.DECISION_FROM_ITEMS_TEXT)
    assert (detail["reason"], detail["message"]) == reason
    assert world.counted == [("refused", "person")] and world.stored_sets == []


async def test_a_decision_whose_item_reads_were_lost_is_held(world: World) -> None:
    """Fails when a decision is recorded while the writer's item reads it may draw on
    were lost: it is held as a memory write is, for the window."""
    key = "wid:ses:sid-1"
    world.records[key] = _record(key, _entry(1, key), items_lost=frozenset({key}))
    with pytest.raises(DerivationPendingError) as e:
        await labels.refuse_drawn_from_items(_ctx(PERSON, "decision.record"))
    assert _classified(e.value)["message"] == labels.IDENTITY_ITEMS_LOST_TEXT


async def test_decision_record_refuses_before_it_records(
    world: World, person_read: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when decision.record stores a decision per-item reads attribute before it
    refuses, or refuses one recorded from a run that read no item."""
    from server.memory.api.models_decision import DecisionRecordInput
    from server.memory.app import decision

    recorded: list[str] = []

    async def record(input: DecisionRecordInput) -> Any:
        recorded.append(input.scenario)
        return "recorded"

    monkeypatch.setattr(decision, "handle_decision_record", record)
    monkeypatch.setattr(auth_context, "current_auth", lambda: PERSON)
    body = DecisionRecordInput(
        org=ORG,
        namespace="team",
        agent="a",
        category="storage",
        scenario="which store holds the cache",
        reasoning="the reads are local",
        outcome="the local store",
    )
    assert await decision.handle_decision_record_op(body) == "recorded"
    person_read(1)
    with pytest.raises(DerivedFromMirrorError) as e:
        await decision.handle_decision_record_op(body)
    assert e.value.to_detail()["message"] == labels.DECISION_FROM_ITEMS_TEXT
    assert recorded == ["which store holds the cache"]


EXTRACT = "memory.set_from_messages"


async def test_an_extraction_after_a_per_item_read_is_kept_for_its_person(
    world: World, person_read: Any
) -> None:
    """Fails when an op whose rows take no label from its writer's reads (`per_item_only`)
    stores an extracted fact for every reader of the target after its person's per-item
    read: it is kept for that person, carrying the items."""
    person_read(1)
    world.admitted = frozenset({P1})
    got = await _write(op=EXTRACT)
    assert got.entries == (label_scope.kept_entry(P1),) and got.items == (_item(1),)
    held = labels.per_item_fields(got)["withheld"]
    assert (held.reason, held.kept_in.user_id) == ("derived_from_mirror", P1)


async def test_an_extraction_takes_no_label_from_its_writers_reads(world: World) -> None:
    """Fails when an extraction is labelled with the namespaces its writer's reads name, as
    `memory.set` is, or a bot's that read nothing is refused `derivation_required`, as
    `memory.set` is: with no per-item read it carries no label."""
    with pytest.raises(DerivationRequiredError):
        await _write(BOT)
    assert not (await _write(BOT, op=EXTRACT)).stored_apart
    key = "tok:jti-b::"
    world.records[key] = _record(key, entries=("r1",))
    assert (await _write(BOT)).entries == ("r1#0",)
    got = await _write(BOT, op=EXTRACT)
    assert (got.entries, got.items, got.resolved, got.stored_apart) == ((), (), None, False)


async def test_attribution_of_attributes_a_write_by_an_entry_and_holds_it_first(
    world: World, person_read: Any
) -> None:
    """Fails when `attribution_of` misses an item entry, which a queued extraction's replay
    could not attribute, answers a key that lost item reads as anything but the write's own
    503 `derivation_pending`, which must come before the call stores anything, or reads any
    record with auth off."""
    ctx = _ctx(PERSON, op=EXTRACT)
    assert not (await labels.attribution_of(ctx)).apart
    person_read(1)
    assert (await labels.attribution_of(ctx)).apart
    key = "wid:ses:sid-1"
    world.records[key] = _record(key, items_lost=frozenset({key}))
    with pytest.raises(DerivationPendingError):
        await labels.attribution_of(ctx)
    off = labels.WriteContext(ORG, "team", OPERATIONS_BY_NAME[EXTRACT], None, None, "")
    world.records.clear()
    world.unrecorded_until = None  # any read would raise
    got = await labels.attribution_of(off)
    assert (got.apart, got.user_id) == (False, "-")


async def test_an_extraction_takes_the_item_reads_of_its_requests_run_past_the_window(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an extraction leaves out an item read of the run its request names
    (`X-Loom-Run-Id`, which the coding plugins' memory windows send, as the op reads no
    `derived_from_run`) once that read is older than `labels_token_run_window_s`: a run's
    reads attribute for as long as its record. Only the writer identity key's rows are
    bound to the window, by the statements, so its record here holds none."""
    old = SINCE - timedelta(days=1)

    async def family(org: str, run_id: str, *, fresh: bool = False) -> BeginRow:
        return BeginRow(run_reads.principal(PERSON).family, old)

    monkeypatch.setattr(run_reads, "family_of_run", family)
    key = "run:r1"
    world.records[key] = _record(key, ItemEntry(_item(1), P1, "", "", old, key))
    world.admitted = frozenset({P1})
    ctx = _ctx(PERSON, op=EXTRACT)
    assert not (await labels.attribution_of(ctx)).apart
    monkeypatch.setattr(run_context, "claimed_run", lambda: "r1")
    assert (await labels.attribution_of(ctx)).apart
    got = await _write(op=EXTRACT)
    assert got.entries == (label_scope.kept_entry(P1),) and got.items == (_item(1),)


async def test_an_attributed_extraction_waits_for_the_fleet_before_it_starts(
    world: World, person_read: Any
) -> None:
    """Fails when an extraction an item entry attributes passes `attribution_of` before
    every live replica stores rows carrying items, so it would be refused 503
    `rollout_incomplete` only at its write, after its model call and evidence rows; one no
    entry attributes is not held by the fleet."""
    world.ready = False
    ctx = _ctx(PERSON, op=EXTRACT)
    assert not (await labels.attribution_of(ctx)).apart
    person_read(1)
    with pytest.raises(OverloadedError) as e:
        await labels.attribution_of(ctx)
    assert e.value.extra["reason"] == "rollout_incomplete" and world.stored_sets == []


async def test_attribution_of_refuses_what_every_rows_write_would(
    world: World, person_read: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when `attribution_of` passes reads that refuse every row of the call, which
    would then pay for the model and store the turns' evidence only to refuse each fact:
    more item entries than one read holds answer 422 `label_too_wide` (cause `reads`), and
    more items than `kept_label_max_items` 422 `per_item_label_over_limit`, before anything
    is stored. One under the limit reuses its outcome for each row."""
    ctx = _ctx(PERSON, op=EXTRACT)
    key = "wid:ses:sid-1"
    world.records[key] = _record(key, _entry(1, key), items_truncated=True)
    with pytest.raises(LabelTooWideError) as wide:
        await labels.attribution_of(ctx)
    assert wide.value.to_detail()["cause"] == "reads"
    monkeypatch.setattr(settings, "kept_label_max_items", 1)
    person_read(1, 2)
    with pytest.raises(PerItemLabelOverLimitError) as over:
        await labels.attribution_of(ctx)
    assert over.value.to_detail()["cause"] == "kept_limit"
    assert world.stored_sets == [] and world.counted == [("refused", "person")]
    person_read(1)
    with labels.one_call():
        assert (await labels.attribution_of(ctx)).apart
        world.admitted = None  # a second read of the readers would keep the row instead
        assert (await labels.label_for_write(ctx, labels.Declared())).resolved.outcome == (
            "labelled"
        )


async def test_attribution_of_refuses_a_kept_capture_that_names_another_user(
    world: World, person_read: Any
) -> None:
    """Fails when `attribution_of` passes reads that keep every row of the call for a person
    the request's `user_id` does not name, which each row's write refuses 422
    `person_entry_user` only after the model call and the evidence write: the call is
    refused so first, and passes for the person's own handle or no user, naming the person's
    handle as the user each row is stored under and in its label's `kept_in`."""
    person_read(1)
    world.admitted = frozenset()
    with pytest.raises(ValidationError) as e:
        await labels.attribution_of(_ctx(PERSON, op=EXTRACT, user_id="someone-else"))
    assert e.value.to_detail()["reason"] == "person_entry_user" and world.stored_sets == []
    for user in ("-", P1.upper()):
        got = await labels.attribution_of(_ctx(PERSON, op=EXTRACT, user_id=user))
        assert (got.apart, got.user_id) == (True, P1)
        assert got.label.resolved is not None and got.label.resolved.kept_in == ("team", P1)


async def test_unreadable_item_reads_hold_an_extraction(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an extraction whose item reads cannot be read is answered as one no read
    attributes, which would queue it or store it for every reader."""

    async def down(*_: Any, **__: Any) -> RunReads:
        raise run_reads.RunReadsUnavailable("down")

    monkeypatch.setattr(run_reads, "marked_reads", down)
    with pytest.raises(DerivationPendingError):
        await labels.attribution_of(_ctx(PERSON, op=EXTRACT))
