"""Task outcomes and run board lines drawn from per-item reads: the line a write stores
(`labels.line_label`, over the faked world of `test_per_item_write`), who reads a kept
line's text (`labels.holds_line`), and how the task plane serves, lists, pulls and counts
lines for a reader (`server.tasks.app.per_item`, `rows.per_item_candidates`)."""

from __future__ import annotations

import base64
import json
from datetime import UTC, datetime
from functools import partial
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import HTTPException

from server.auth import context as auth_context
from server.auth import namespace_labels
from server.auth.namespace_labels import LabelStateUnavailable
from server.core import instances, label_scope, pg, request_work, webhooks
from server.core.errors import (
    DerivationPendingError,
    OverloadedError,
    PerItemLabelOverLimitError,
    PreconditionFailedError,
)
from server.core.label_scope import (
    KEPT_PRIVATE_TEXT,
    LINE_PER_ITEM_MIGRATION,
    QUESTION_READERS_MIGRATION,
    ItemRef,
)
from server.knowledge.app import item_check
from server.memory.api.models_labels import WITHHELD_MESSAGES, Withheld
from server.memory.app import labels
from server.memory.app.labels import NO_LINE, Line
from server.memory.domain.labels import MirrorRead
from server.memory.domain.run_reads import BeginRow
from server.settings import settings
from server.tasks.api import models_task as wire
from server.tasks.api.models_run import RunCompleteInput, RunGetInput, RunReflection, RunSummary
from server.tasks.api.models_task import SEQ_MAX
from server.tasks.app import (
    common,
    per_item,
    reads,
    run,
    run_intent,
    run_progress,
    transitions,
    watch_routes,
)
from server.tasks.domain import cursors as task_cursors
from server.tasks.domain.questions import QUESTION_KIND
from server.tasks.store import repo, rows
from server.tasks.store.rows import LeftOut
from server.tasks.workers import webhook_deliver
from tests.unit import clickhouse_local
from tests.unit import test_per_item_write as written
from tests.unit import test_run_ledger as run_ledger
from tests.unit import test_run_list_paging as run_list
from tests.unit import test_run_writers_carry_columns as run_writers
from tests.unit import test_task_inbox as inbox_tests
from tests.unit.ch_fake import RecordingCH
from tests.unit.test_per_item_write import (
    BOT,
    MIRROR,
    P1,
    PERSON,
    SINCE,
    World,
    _ctx,
    _item,
    _record,
)

# The faked world, records and readers of the write tests.
world = written.world
person_read = written.person_read
bot_read = written.bot_read
# The task plane's faked repository.
fake = inbox_tests.fake

ORG = "acme"


async def _line(auth: Any = PERSON, op: str = "task.complete", **kw: Any) -> Line:
    stored = kw.pop("stored", NO_LINE)
    return await labels.line_label(_ctx(auth, op, **kw), stored=stored)


# --- the line a write stores ----------------------------------------------------------------


async def test_a_write_that_read_no_item_stores_no_line(world: World) -> None:
    assert await _line() == NO_LINE
    assert world.stored_sets == []


async def test_a_persons_outcome_is_kept_for_its_person(world: World, person_read: Any) -> None:
    person_read(1, 2)
    world.admitted = frozenset({P1})
    got = await _line()
    assert (got.kept_person, got.item_set_id) == (P1, label_scope.item_set_id([_item(1), _item(2)]))
    assert world.stored_sets == [(got.item_set_id, (_item(1), _item(2)))]
    held = labels.per_item_fields(got.label)["withheld"]
    assert held is not None and held.kept_in is not None


async def test_a_line_every_reader_may_open_is_labelled(world: World, person_read: Any) -> None:
    person_read(1)
    got = await _line(op="run.progress")
    assert got.item_set_id and got.kept_person == ""


async def test_a_bots_line_is_labelled_for_the_items_readers(world: World, bot_read: Any) -> None:
    bot_read(1)
    got = await _line(BOT, op="task.progress")
    assert got.item_set_id and got.kept_person == ""


async def test_no_line_carries_an_item_before_every_build_serves_lines(
    world: World, person_read: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fleet_at_cached(migration: int) -> bool:
        return migration != LINE_PER_ITEM_MIGRATION

    monkeypatch.setattr(instances, "fleet_at_cached", fleet_at_cached)
    person_read(1)
    with pytest.raises(OverloadedError) as e:
        await _line()
    assert e.value.extra["reason"] == "rollout_incomplete"
    assert world.stored_sets == []


@pytest.mark.parametrize(
    ("writer", "person_writes", "refused"),
    [(BOT, False, True), (PERSON, True, True), (PERSON, False, False)],
    ids=["bot", "person_labelled", "person_unlabelled"],
)
async def test_a_line_whose_run_read_a_mirror_waits_while_items_are_not_recorded(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
    writer: Any,
    person_writes: bool,
    refused: bool,
) -> None:
    """Fails when a line whose run read a mirror is stored before every live replica
    records item entries: the read may have recorded none, so the line would carry no
    item and be served to every reader. As a memory write is, it is refused 503
    `rollout_incomplete`, storing nothing, for a bot and for a person into a namespace
    that labels people's writes; a person's line into any other namespace stores none."""

    async def family_of_run(org: str, run_id: str, **_: Any) -> BeginRow:
        return BeginRow(labels.run_reads.principal(writer).family, SINCE)

    async def label_person_writes(org: str, namespace: str) -> bool:
        return person_writes

    monkeypatch.setattr(labels.run_context, "claimed_run", lambda: "r1")
    monkeypatch.setattr(labels.run_reads, "family_of_run", family_of_run)
    monkeypatch.setattr(labels.namespace_labels, "label_person_writes", label_person_writes)
    key = "run:r1"
    read = frozenset({MirrorRead(key, MIRROR, SINCE)})
    world.records[key] = _record(key, entries=(MIRROR,), mirror_reads=read)
    world.recorded = False
    if not refused:
        assert await _line(writer) == NO_LINE
        return
    with pytest.raises(OverloadedError) as e:
        await _line(writer)
    assert e.value.extra["reason"] == "rollout_incomplete"
    assert world.stored_sets == []


def _set_id(*ns: int) -> int:
    """The id the item set of items `ns` is stored under at its first generation."""
    return label_scope.item_set_id([_item(n) for n in ns])


S5 = _set_id(5)
# A page of a second access mirror, and the set of item 4 and that page, which an erasure
# of item 4's mirror cuts short (`CUT` is the set the page alone is stored under).
WIKI = ItemRef("acl-" + "cd" * 12, "https://wiki.example.com/page")
TWO_MIRRORS = label_scope.item_set_id([_item(4), WIKI])
CUT = label_scope.item_set_id([WIKI])


async def test_a_line_waits_for_the_migration_its_write_names_before_storing_anything(
    world: World, person_read: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A question's line waits for the migration that reads a question's readers: refused
    before its item set is stored or its outcome counted."""

    async def fleet_at_cached(migration: int) -> bool:
        return migration != QUESTION_READERS_MIGRATION

    monkeypatch.setattr(instances, "fleet_at_cached", fleet_at_cached)
    person_read(1)
    with pytest.raises(OverloadedError):
        await labels.line_label(_ctx(PERSON, "question.ask"), migration=QUESTION_READERS_MIGRATION)
    assert world.stored_sets == [] and world.counted == []
    assert (await _line(op="question.ask")).item_set_id


async def test_a_line_for_a_person_refuses_a_withheld_outcome(
    world: World, bot_read: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A bot's line past the width is kept for the bot alone, which no person reads as: a
    question no person could read is refused, and nothing is stored."""
    monkeypatch.setattr(settings, "write_label_max_items", 2)
    bot_read(1, 2, 3)
    with pytest.raises(PerItemLabelOverLimitError) as refused:
        await labels.line_label(_ctx(BOT, "question.ask"), for_person=True)
    assert refused.value.to_detail()["cause"] == "label_limit"
    assert world.stored_sets == [] and world.counted == [("refused", "service_account")]
    got = await _line(BOT, op="task.progress")
    assert got.kept_person and got.label is not None
    assert got.label.resolved is not None and got.label.resolved.outcome == "withheld"


def _stored_sets(monkeypatch: pytest.MonkeyPatch, sets: dict[int, tuple[Any, ...]]) -> None:
    """The item sets the store holds: each id with its items, sorted, as a read loads
    them; an id it does not hold, with none."""

    async def item_sets(org: str, ids: Any) -> dict[int, tuple[Any, ...]]:
        return {i: tuple(sorted(sets.get(i, ()))) for i in ids if i}

    monkeypatch.setattr(labels.namespace_labels, "item_sets", item_sets)


@pytest.mark.parametrize(
    ("holder", "reason", "message", "kept_in"),
    [
        ("", "derived_from_mirror", WITHHELD_MESSAGES[("labelled", "derived_from_mirror")], None),
        (P1, "derived_from_mirror", WITHHELD_MESSAGES[("kept", "derived_from_mirror")], P1),
        (
            "ses:sid-1",
            "per_item_label_too_wide",
            WITHHELD_MESSAGES[("withheld", "per_item_label_too_wide")],
            "-",
        ),
        ("x@example.com", "derived_from_mirror", labels.LINE_HELD_MESSAGE, None),
    ],
    ids=["labelled", "kept_for_the_writer", "withheld_for_the_writer", "kept_for_another"],
)
async def test_a_write_that_read_no_item_keeps_the_stored_line_and_says_so(
    world: World, holder: str, reason: str, message: str, kept_in: str | None
) -> None:
    """Its text is stored under the line it joined, so the answer describes that line, and
    names no other holder."""
    stored = Line(S5, holder)
    got = await _line(stored=stored)
    assert (got.item_set_id, got.kept_person, got.label) == (S5, holder, None)
    answer = per_item.line_answer(got)
    held = answer["withheld"]
    assert answer["applied"] is None and answer["withheld_from_readers"] is None
    assert held is not None and (held.reason, held.message) == (reason, message)
    assert (held.kept_in and (held.kept_in.namespace, held.kept_in.user_id)) == (
        kept_in and ("team", kept_in)
    )
    assert world.stored_sets == []
    # With no line there is nothing to describe.
    assert per_item.line_answer(await _line()) == {
        "applied": None,
        "withheld": None,
        "withheld_from_readers": None,
    }


async def test_a_line_joins_the_stored_line_and_stays_kept(
    world: World, person_read: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The write alone would be labelled; joined to the person's kept line it is kept, and
    # its answer says so.
    _stored_sets(monkeypatch, {S5: (_item(5),)})
    person_read(1)
    assert (await _line(dry_run=True)).kept_person == ""
    got = await _line(stored=Line(S5, P1))
    assert got.kept_person == P1
    assert got.item_set_id == label_scope.item_set_id([_item(1), _item(5)])
    answer = labels.per_item_fields(got.label)
    held = answer["withheld"]
    assert answer["withheld_from_readers"] is None and held is not None
    assert held.kept_in is not None and (held.kept_in.namespace, held.kept_in.user_id) == (
        "team",
        P1,
    )


async def test_a_labelled_join_past_the_labelled_width_is_kept_for_its_person(
    world: World, person_read: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "write_label_max_items", 1)
    _stored_sets(monkeypatch, {S5: (_item(5),)})
    person_read(1)
    got = await _line(stored=Line(S5, ""))
    assert got.kept_person == P1
    held = labels.per_item_fields(got.label)["withheld"]
    assert held is not None and held.reason == "per_item_label_too_wide"
    assert held.kept_in is not None and held.kept_in.user_id == P1


async def test_a_bots_labelled_join_past_the_labelled_width_is_withheld(
    world: World, bot_read: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "write_label_max_items", 1)
    _stored_sets(monkeypatch, {S5: (_item(5),)})
    bot_read(1)
    got = await _line(BOT, op="task.progress", stored=Line(S5, ""))
    assert label_scope.is_writer_entry(label_scope.kept_entry(got.kept_person))
    held = labels.per_item_fields(got.label)["withheld"]
    assert held is not None and held.reason == "per_item_label_too_wide"


async def test_a_join_past_the_most_one_line_carries_is_refused(
    world: World, person_read: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "kept_label_max_items", 1)
    _stored_sets(monkeypatch, {S5: (_item(5),)})
    person_read(1)
    with pytest.raises(PerItemLabelOverLimitError):
        await _line(stored=Line(S5, P1))
    assert world.stored_sets == []


async def test_a_labelled_line_joining_a_labelled_one_carries_both_sets(
    world: World, person_read: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    _stored_sets(monkeypatch, {S5: (_item(5),)})
    person_read(1)
    got = await _line(stored=Line(S5, ""))
    assert (got.item_set_id, got.kept_person) == (
        label_scope.item_set_id([_item(1), _item(5)]),
        "",
    )


async def test_a_join_is_settled_again_over_both_item_sets(
    world: World, person_read: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The write alone is labelled, since every reader may open its item; the stored line's
    item leaves a reader out, so the joined line is kept for the person, as a memory write
    over both items would be."""
    _stored_sets(monkeypatch, {S5: (_item(5),)})

    async def check_for_readers(org: str, items: Any, people: Any, **kw: Any) -> frozenset[str]:
        return frozenset(people) - ({"p2@example.com"} if _item(5) in items else set())

    monkeypatch.setattr(item_check, "check_for_readers", check_for_readers)
    person_read(1)
    assert (await _line(dry_run=True)).kept_person == ""
    got = await _line(stored=Line(S5, ""))
    assert got.kept_person == P1
    assert got.item_set_id == label_scope.item_set_id([_item(1), _item(5)])
    held = labels.per_item_fields(got.label)["withheld"]
    assert held is not None and held.kept_in is not None and held.kept_in.user_id == P1


async def test_a_holder_that_asks_for_labelled_has_its_kept_line_labelled(
    world: World, person_read: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """As a person's labelled revision of its own kept row is."""
    _stored_sets(monkeypatch, {S5: (_item(5),)})
    person_read(1)
    assert (await _line(stored=Line(S5, P1))).kept_person == P1
    got = await _line(stored=Line(S5, P1), requested="labelled")
    assert (got.item_set_id, got.kept_person) == (
        label_scope.item_set_id([_item(1), _item(5)]),
        "",
    )


@pytest.mark.parametrize("kept", [True, False], ids=["kept", "labelled"])
async def test_a_line_kept_for_another_holder_is_not_joined(
    world: World, person_read: Any, monkeypatch: pytest.MonkeyPatch, kept: bool
) -> None:
    # Whether the write itself is kept or labelled: its writer cannot read the stored text.
    _stored_sets(monkeypatch, {S5: (_item(5),)})
    person_read(1)
    if kept:
        world.admitted = frozenset({P1})
    with pytest.raises(PreconditionFailedError) as refused:
        await _line(stored=Line(S5, "other@example.com"))
    assert refused.value.extra["reason"] == "kept_for_another"
    assert refused.value.message == labels.LINE_KEPT_FOR_ANOTHER_TEXT
    assert world.stored_sets == []


async def test_a_join_a_write_cannot_replace_answers_the_writes_own_refusal(
    world: World, person_read: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    _stored_sets(monkeypatch, {S5: (_item(5),)})
    person_read(1)
    text = transitions.OUTCOME_KEPT_FOR_ANOTHER_TEXT
    with pytest.raises(PreconditionFailedError) as refused:
        await labels.line_label(
            _ctx(PERSON, "task.wont_do"),
            stored=Line(S5, "other@example.com"),
            kept_for_another=text,
        )
    assert (refused.value.extra["reason"], refused.value.message) == ("kept_for_another", text)


@pytest.mark.parametrize(
    "items",
    [(), (WIKI,), (label_scope.RETIRED_ITEM, _item(4), WIKI)],
    ids=["erased", "one_mirror_erased", "purged"],
)
async def test_a_stored_line_whose_items_are_gone_is_not_joined(
    world: World, person_read: Any, monkeypatch: pytest.MonkeyPatch, items: tuple[Any, ...]
) -> None:
    """A line over items of two mirrors: an erasure of both mirrors, or of one, or a whole
    purge of a document took an item, and no set holds both lines' items."""
    _stored_sets(monkeypatch, {TWO_MIRRORS: items})
    person_read(1)
    with pytest.raises(PreconditionFailedError) as refused:
        await _line(stored=Line(TWO_MIRRORS, ""))
    assert refused.value.extra["reason"] == "items_gone"
    assert refused.value.message == labels.LINE_ITEMS_GONE_TEXT
    assert world.stored_sets == []


async def test_a_labelled_line_its_writer_is_not_admitted_to_is_not_joined(
    world: World, person_read: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A join kept for the writer would serve it text an item's list refuses it."""
    _stored_sets(monkeypatch, {S5: (_item(5),)})
    person_read(1)

    async def items_admitted(org: str, items: Any, *, read: bool = True) -> frozenset[Any]:
        assert not read, "a write's check of the line it joins is no read"
        return frozenset(items) - {_item(5)}

    monkeypatch.setattr(labels.namespace_labels, "items_admitted", items_admitted)
    with pytest.raises(PreconditionFailedError) as refused:
        await _line(op="run.progress", stored=Line(S5, ""))
    assert refused.value.extra["reason"] == "kept_for_another"
    assert world.stored_sets == []


async def test_a_set_is_whole_when_its_items_give_its_id_at_a_generation_past_a_purge(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A set stored again after a whole purge retired its first id is whole under its
    next generation's id; one that lost an item to an erasure of a mirror, or holds the
    retired marker, is not. A set whose items give its id at once reads nothing more."""
    items = (_item(4), WIKI)
    second = label_scope.item_set_id(items, 1)
    cut = label_scope.item_set_id([_item(6), WIKI])  # item 6's mirror erased
    asked: list[list[int]] = []

    async def item_sets(org: str, ids: Any) -> dict[int, tuple[Any, ...]]:
        wanted = sorted(ids)
        asked.append(wanted)
        held = {
            TWO_MIRRORS: (label_scope.RETIRED_ITEM, *items),
            second: items,
            S5: (_item(5),),
            cut: (WIKI,),
            CUT: (WIKI,),
        }
        return {i: tuple(sorted(held.get(i, ()))) for i in wanted}

    monkeypatch.setattr(labels.namespace_labels, "item_sets", item_sets)
    assert await labels.whole_item_sets(ORG, [S5]) == {S5: (_item(5),)}
    assert asked == [[S5]]
    got = await labels.whole_item_sets(ORG, [second, S5, cut, TWO_MIRRORS])
    assert got == {second: tuple(sorted(items)), S5: (_item(5),)}
    # One read for the sets, then one round for those whose items give another id: the
    # retired first generation of `second`, and the set the page alone is stored under.
    assert asked[1:] == [sorted([second, S5, cut, TWO_MIRRORS]), sorted([TWO_MIRRORS, CUT])]


async def test_a_stored_line_whose_items_cannot_be_read_is_not_joined(
    world: World, person_read: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def item_sets(org: str, ids: Any) -> dict[int, tuple[Any, ...]]:
        raise ConnectionError("store down")

    monkeypatch.setattr(labels.namespace_labels, "item_sets", item_sets)
    person_read(1)
    with pytest.raises(DerivationPendingError):
        await _line(stored=Line(S5, ""))
    assert world.stored_sets == []


# --- who reads a kept line ------------------------------------------------------------------


def test_a_kept_line_is_read_by_its_person_and_its_writer_identity_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)
    monkeypatch.setattr(auth_context, "current_auth", lambda: PERSON)
    assert labels.holds_line("")
    assert labels.holds_line(P1)
    assert labels.holds_line("ses:sid-1")
    assert not labels.holds_line("other@example.com")
    assert not labels.holds_line("bot:helper")
    monkeypatch.setattr(auth_context, "current_auth", lambda: None)
    assert not labels.holds_line(P1)
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: False)
    assert labels.holds_line(P1)


# --- serving, listing and counting lines ----------------------------------------------------


# The item sets the reads below check: item 1's, which the check admits; item 2's, which it
# refuses; one no row holds, an erasure having emptied it; and item 1's beside a page of a
# second mirror, whose erasure left it holding item 1 alone.
ADMITTED, REFUSED, ERASED = _set_id(1), _set_id(2), 3
SHORT = label_scope.item_set_id([_item(1), WIKI])


@pytest.fixture
def checked(monkeypatch: pytest.MonkeyPatch) -> dict[int, tuple[Any, ...]]:
    """The item sets `ADMITTED`, `REFUSED`, `ERASED` and `SHORT` as the store holds them."""
    sets: dict[int, tuple[Any, ...]] = {
        ADMITTED: (_item(1),),
        REFUSED: (_item(2),),
        SHORT: (_item(1),),
    }
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)
    _stored_sets(monkeypatch, sets)

    async def items_admitted(org: str, items: Any, *, read: bool = True) -> frozenset[Any]:
        return frozenset(i for i in items if i == _item(1))

    monkeypatch.setattr(per_item.namespace_labels, "items_admitted", items_admitted)
    return sets


def _row(set_id: int = 0, kept: str = "", **more: Any) -> dict[str, Any]:
    return {"item_set_id": set_id, "kept_person": kept, **more}


async def test_a_labelled_line_is_served_only_when_every_item_admits(checked: Any) -> None:
    """A set that lost an item is refused, even when the check admits every item left:
    the line's text drew on the item that is gone."""
    rows_in = [
        _row(),
        _row(ADMITTED),
        _row(REFUSED),
        _row(ERASED),
        _row(SHORT),
        _row(REFUSED, "x@example.com"),
    ]
    assert await per_item.refused_sets(ORG, rows_in) == {REFUSED, ERASED, SHORT}
    assert await per_item.served(ORG, rows_in) == [
        _row(),
        _row(ADMITTED),
        _row(REFUSED, "x@example.com"),
    ]
    assert await per_item.left_out(ORG, _row(SHORT))
    assert not await per_item.left_out(ORG, _row(ADMITTED))
    assert not await per_item.left_out(ORG, _row(REFUSED, "x@example.com"))


def _event(task: int, set_id: int = 0, kept: str = "", **more: Any) -> dict[str, Any]:
    return _row(set_id, kept, inbox="ops", task_id=f"00000000-0000-0000-0000-{task:012d}", **more)


@pytest.fixture
def task_lines(monkeypatch: pytest.MonkeyPatch) -> dict[str, int]:
    """The labelled line of each task row, by task id, as `repo.task_line_sets` reads it."""
    lines: dict[str, int] = {}

    async def task_line_sets(org: str, pairs: Any) -> dict[str, int]:
        return {tid: lines[tid] for _, tid in pairs if tid in lines}

    monkeypatch.setattr(repo, "task_line_sets", task_line_sets)
    return lines


async def test_a_cursor_read_drops_every_event_of_a_task_its_check_refuses(
    checked: Any, task_lines: dict[str, int]
) -> None:
    """A claim or a status move carries no line, but its task's row does: a reader whose
    check refuses the row's line is not served the event, as its reads answer the task as
    missing. A webhook receiver, which no check runs for, gets no event of a task whose
    line is labelled, nor any labelled event."""
    task_lines[_event(2)["task_id"]] = REFUSED
    task_lines[_event(3)["task_id"]] = SHORT
    task_lines[_event(4)["task_id"]] = ADMITTED
    events = [
        _event(1),
        _event(1, SHORT),
        _event(1, REFUSED, "x@example.com"),
        _event(2, event="claimed"),
        _event(3, event="claimed"),
        _event(4, event="claimed"),
        _event(4, ADMITTED),
    ]
    assert await per_item.events_served(ORG, events) == [
        _event(1),
        _event(1, REFUSED, "x@example.com"),
        _event(4, event="claimed"),
        _event(4, ADMITTED),
    ]
    assert await per_item.unlabelled(ORG, events) == [
        _event(1),
        _event(1, REFUSED, "x@example.com"),
    ]


async def test_an_unreadable_set_refuses_its_lines(
    checked: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def failing(org: str, ids: Any) -> Any:
        raise RuntimeError("store down")

    monkeypatch.setattr(per_item.namespace_labels, "item_sets", failing)
    assert await per_item.refused_sets(ORG, [_row(ADMITTED)]) == {ADMITTED}


def _cursor_event(seq: int, task: int, set_id: int = 0) -> dict[str, Any]:
    return _event(task, set_id, seq=seq, event="status", ts=datetime(2026, 1, 1))


async def test_a_cursor_read_whose_item_sets_cannot_be_read_keeps_its_cursor(
    checked: Any, task_lines: dict[str, int], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A cursor never reads again what it moved past, so `task.updates` over a page whose
    item sets cannot be read answers 503 rather than drop the events and move `next_seq`
    past them: resent from the same cursor once the sets read, it serves them. That holds
    for a labelled event and for an event with no line of a task whose row's line is
    labelled."""
    task_lines[_event(2)["task_id"]] = ADMITTED
    page: list[dict[str, Any]] = []
    _cursor_store(monkeypatch, page, [CLOCK_US])
    stored = labels.namespace_labels.item_sets

    async def down(org: str, ids: Any) -> Any:
        raise ConnectionError("store down")

    updates = wire.TaskUpdatesInput(org=ORG, namespace="team", inbox="ops", since_seq=2)
    for unread in (_cursor_event(4, 1, ADMITTED), _cursor_event(4, 2)):
        page[:] = [_cursor_event(3, 1), unread]
        monkeypatch.setattr(labels.namespace_labels, "item_sets", down)
        with pytest.raises(LabelStateUnavailable):
            await reads.handle_task_updates(updates)
        monkeypatch.setattr(labels.namespace_labels, "item_sets", stored)
        out = await reads.handle_task_updates(updates)
        assert [e.seq for e in out.events] == [3, 4] and out.next_seq == _cursor_mark()


# The ClickHouse server's clock in the cursor reads below, in seq's microseconds.
CLOCK_US = 1_800_000_000_000_000


def _cursor_mark(clock_us: int = CLOCK_US) -> int:
    """The bound a cursor read reads to at `clock_us`: the server's clock less the lag."""
    return clock_us - task_cursors.LAG_SECONDS * 1_000_000


def _cursor_store(
    monkeypatch: pytest.MonkeyPatch, events: list[dict[str, Any]], clock: list[int]
) -> None:
    """A ClickHouse-only store of `events` whose cursor read answers as the server would:
    the events after its cursor and up to its bound in seq order, at most its limit, with
    the server's clock at `clock[0]`."""

    def page(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        upto = int(params.get("upto", SEQ_MAX))
        after = [e for e in events if int(params["since"]) < e["seq"] <= upto]
        return after[: int(params["limit"])]

    ch = RecordingCH()
    ch.on("FROM loom.task_events", page)
    ch.on("now64(6)", lambda sql, params: [{"v": clock[0]}])
    monkeypatch.setattr(pg, "enabled", lambda: False)
    monkeypatch.setattr(repo, "_default_client", lambda: ch)
    inbox = {"org": ORG, "inbox": "ops", "owner_namespace": "team"}
    monkeypatch.setattr(repo, "fetch_inbox_row", AsyncMock(return_value=inbox))
    monkeypatch.setattr(common, "_in_scope", AsyncMock(return_value=True))


_UPDATES = wire.TaskUpdatesInput(org=ORG, namespace="team", inbox="ops", since_seq=2)


async def test_next_seq_tells_nothing_of_an_event_its_reader_is_not_served(
    checked: Any, task_lines: dict[str, int], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A seq is the server's clock when its event was stored, so a `next_seq` at an event
    the reader is not served would tell that it happened, and when. A read that reads to
    its bound answers the bound, whatever events it passed."""
    events = [_cursor_event(3, 1), _cursor_event(4, 1, REFUSED)]
    _cursor_store(monkeypatch, events, [CLOCK_US])
    out = await reads.handle_task_updates(_UPDATES)
    assert [e.seq for e in out.events] == [3] and out.next_seq == _cursor_mark()
    for since in (3, 4):
        out = await reads.handle_task_updates(_UPDATES.model_copy(update={"since_seq": since}))
        assert out.events == [] and out.next_seq == _cursor_mark()


def _unserved_run(first: int, n: int) -> list[dict[str, Any]]:
    """`n` events from seq `first` on whose line the check refuses."""
    return [_cursor_event(first + i, 1, REFUSED) for i in range(n)]


async def test_a_call_reads_on_past_events_its_reader_is_not_served(
    checked: Any, task_lines: dict[str, int], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Events the reader is not served past a read's pages: the call reads on past them,
    whatever its wait, and answers the event after them with the bound it read to."""
    monkeypatch.setattr(repo, "EVENT_PAGES_MAX", 2)
    monkeypatch.setattr(repo, "EVENT_PAGE_ROWS", 2)
    events = [*_unserved_run(3, 20), _cursor_event(23, 1)]
    _cursor_store(monkeypatch, events, [CLOCK_US])
    out = await reads.handle_task_updates(_UPDATES.model_copy(update={"limit": 1}))
    assert [e.seq for e in out.events] == [23] and out.next_seq == 23
    out = await reads.handle_task_updates(_UPDATES.model_copy(update={"since_seq": 23}))
    assert out.events == [] and out.next_seq == _cursor_mark()


async def test_a_call_cut_at_its_pages_reads_on_and_appends_up_to_its_limit(
    checked: Any, task_lines: dict[str, int], monkeypatch: pytest.MonkeyPatch
) -> None:
    """An answer with fewer events than its limit and a cursor at its last event would tell
    that a read stopped at its pages past events the caller is not served. The call reads
    on and appends, up to its limit or its bound."""
    monkeypatch.setattr(repo, "EVENT_PAGES_MAX", 2)
    monkeypatch.setattr(repo, "EVENT_PAGE_ROWS", 2)
    events = [_cursor_event(3, 1), *_unserved_run(4, 20), _cursor_event(24, 1)]
    _cursor_store(monkeypatch, events, [CLOCK_US])
    out = await reads.handle_task_updates(_UPDATES.model_copy(update={"limit": 2}))
    assert [e.seq for e in out.events] == [3, 24] and out.next_seq == 24
    events.pop()
    out = await reads.handle_task_updates(_UPDATES.model_copy(update={"limit": 2}))
    assert [e.seq for e in out.events] == [3] and out.next_seq == _cursor_mark()


async def test_a_call_out_of_time_past_events_it_is_not_served_keeps_its_cursor(
    checked: Any, task_lines: dict[str, int], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A call that reads past events its reader is not served for the longest wait and
    reaches neither an event it serves nor its bound answers the cursor it was sent:
    any position past it would tell of those events."""
    monkeypatch.setattr(repo, "EVENT_PAGES_MAX", 2)
    monkeypatch.setattr(repo, "EVENT_PAGE_ROWS", 2)
    _cursor_store(monkeypatch, _unserved_run(3, 200), [CLOCK_US])
    ticks = iter(range(0, 10_000, 10))
    monkeypatch.setattr(reads, "time", SimpleNamespace(monotonic=lambda: float(next(ticks))))
    out = await reads.handle_task_updates(_UPDATES.model_copy(update={"limit": 1}))
    assert out.events == [] and out.next_seq == _UPDATES.since_seq


async def test_the_watch_stream_sends_no_id_of_an_event_its_reader_is_not_served(
    checked: Any, task_lines: dict[str, int], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A frame's `id` is a seq too: the stream frames the events its reader is served, and
    a reconnect resumes past the rest at the bound a read read to, on the heartbeat."""
    events = [_cursor_event(3, 1), _cursor_event(4, 1, REFUSED)]
    _cursor_store(monkeypatch, events, [CLOCK_US])
    now = [100.0]

    async def read(cursor: int) -> rows.EventPage:
        return await repo.events_since(
            ORG,
            since_seq=cursor,
            lag_s=task_cursors.LAG_SECONDS,
            inbox="ops",
            warning_scope=None,
            keep=partial(per_item.events_streamed, ORG),
        )

    async def wait(key: str, seconds: float) -> float:
        now[0] += seconds
        return seconds

    frames = [
        frame
        async for frame in watch_routes.event_stream(
            key="inbox:acme:ops",
            since_seq=2,
            heartbeat_seconds=3,
            max_seconds=5,
            read=read,
            wait=wait,
            clock=lambda: now[0],
        )
    ]
    ids = [f.split("\n", 1)[0] for f in frames if f.startswith("id: ")]
    assert ids == ["id: 3", f"id: {_cursor_mark()}"]
    assert frames[1].startswith("id: 3\ndata: ") and frames[2] == f"id: {_cursor_mark()}\n\n"


async def test_a_webhook_notice_tells_nothing_of_an_event_no_notice_carries(
    checked: Any, task_lines: dict[str, int], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A notice's `since_seq` is where the delivery's cursor stood: after a notice whose
    read passed a labelled event, it is the bound that read read to, not that event's
    seq."""
    base = CLOCK_US - 10_000_000
    events = [_cursor_event(base + 1, 1), _cursor_event(base + 2, 1, ADMITTED)]
    clock = [CLOCK_US]
    _cursor_store(monkeypatch, events, clock)
    stored: list[dict[str, Any]] = []

    async def insert_webhook_cursor(row: dict[str, Any]) -> None:
        stored.append(dict(row))

    monkeypatch.setattr(repo, "insert_webhook_cursor", insert_webhook_cursor)
    monkeypatch.setattr(webhooks, "vet_host", AsyncMock(return_value=("", "93.184.215.14")))
    bodies: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        return httpx.Response(204)

    ref = "LOOM_WEBHOOK_SECRET_ACME__OPS"
    inbox = {
        "org": ORG,
        "inbox": "ops",
        "owner_namespace": "team",
        "webhook_url": "https://bot.example.invalid/hook",
        "webhook_secret_ref": ref,
    }
    env = {ref: "whsec_" + base64.b64encode(b"k" * 32).decode()}
    async with httpx.MockTransport(handler) as client:
        sent = datetime(2026, 1, 1, tzinfo=UTC)
        assert await webhook_deliver._deliver_inbox(
            client, inbox, None, now=sent, env=env, may_read_on=lambda: False
        ) == ("delivered")
        events.append(_cursor_event(CLOCK_US + 1, 1))
        clock[0] += 10_000_000
        cursor = cast(Any, stored[-1])
        assert await webhook_deliver._deliver_inbox(
            client, inbox, cursor, now=sent, env=env, may_read_on=lambda: False
        ) == ("delivered")
    assert [b["since_seq"] for b in bodies] == [0, _cursor_mark()]
    assert [[e["seq"] for e in b["events"]] for b in bodies] == [[base + 1], [CLOCK_US + 1]]
    assert [(c["last_seq"], c["read_seq"]) for c in stored] == [
        (_cursor_mark(), _cursor_mark()),
        (_cursor_mark(clock[0]), _cursor_mark(clock[0])),
    ]


async def test_the_watch_stream_frames_a_line_with_items_without_its_texts(
    checked: Any, task_lines: dict[str, int], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The stream records no read, so an event whose line's text it would serve with items,
    a labelled line the check admits or a kept line the reader holds, comes with the
    line's texts empty; an event with no line keeps its texts, a line kept for another
    identity keeps its own, which read as the placeholder, and a refused line is left
    out."""
    monkeypatch.setattr(labels, "holds_line", lambda kept: kept == "me@example.com")
    texts = {"reason": "r", "note": "n", "patch": '{"outcome_keys": ["pr"]}'}
    blank = {"reason": "", "note": "", "patch": ""}
    events = [
        _event(1, **texts),
        _event(1, ADMITTED, **texts),
        _event(1, REFUSED, **texts),
        _event(1, 7, "me@example.com", **texts),
        _event(1, 7, "other@example.com", **texts),
    ]
    assert await per_item.events_streamed(ORG, events) == [
        _event(1, **texts),
        _event(1, ADMITTED, **blank),
        _event(1, 7, "me@example.com", **blank),
        _event(1, 7, "other@example.com", **texts),
    ]


async def test_a_list_is_read_again_without_its_refused_lines(checked: Any) -> None:
    reads: list[LeftOut] = []
    pages = {(): [_row(ADMITTED), _row(REFUSED)], (REFUSED,): [_row(ADMITTED), _row(0)]}

    async def read(left: LeftOut) -> list[dict[str, Any]]:
        reads.append(left)
        return pages[left.sets]

    assert await per_item.listed(ORG, read) == [_row(ADMITTED), _row(0)]
    # A request with no identity reads no row that names readers.
    assert reads == [LeftOut(readers=()), LeftOut((REFUSED,), readers=())]


async def test_a_list_that_keeps_refusing_leaves_out_every_labelled_line(checked: Any) -> None:
    reads: list[LeftOut] = []

    async def read(left: LeftOut) -> list[dict[str, Any]]:
        reads.append(left)
        return [] if left.every else [_row(REFUSED)]

    assert await per_item.listed(ORG, read) == []
    last = LeftOut(every=True, readers=())
    assert reads[-1] == last and len(reads) == per_item.LIST_ROUNDS + 1


def _count(status: str, n: int, *, set_id: int = 0, for_me: int = 1) -> dict[str, Any]:
    return {
        "inbox": "ops",
        "status": status,
        "blocked_on": "",
        "for_me": for_me,
        "n": n,
        "item_set_id": set_id,
        "hidden": 0,
        "oldest": datetime(2026, 1, 1),
    }


async def test_a_count_leaves_out_the_refused_labelled_lines(
    checked: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The labelled lines are read after the count, so a line stored between the two reads
    lowers the count rather than show in it unchecked; with auth off, and for an empty
    count, the count is read alone."""
    reads: list[str] = []
    counted: list[dict[str, Any]] = [_count("done", 9), _count("failed", 1), _count("todo", 4)]

    async def inbox_counts(org: str, **kw: Any) -> list[dict[str, Any]]:
        reads.append("count")
        return counted

    async def labelled_counts(org: str, **kw: Any) -> list[dict[str, Any]]:
        reads.append("labelled")
        return [
            _count("done", 2, set_id=ADMITTED),
            _count("done", 3, set_id=REFUSED),
            _count("failed", 1, set_id=REFUSED),
        ]

    monkeypatch.setattr(repo, "inbox_counts", inbox_counts)
    monkeypatch.setattr(repo, "labelled_counts", labelled_counts)
    got = await per_item.counts(ORG, inbox="ops")
    assert [(c["status"], c["n"]) for c in got] == [("done", 6), ("todo", 4)]
    assert reads == ["count", "labelled"]
    counted.clear()
    assert await per_item.counts(ORG, inbox="ops") == []
    counted.append(_count("done", 9))
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: False)
    assert [c["n"] for c in await per_item.counts(ORG, inbox="ops")] == [9]
    assert reads == ["count", "labelled", "count", "count"]


async def test_past_the_bound_every_labelled_line_of_a_group_is_left_out(
    checked: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(per_item, "LINE_SETS_MAX", 1)
    asked: list[bool] = []

    async def labelled_counts(org: str, *, per_set: bool = True, **kw: Any) -> list[Any]:
        asked.append(per_set)
        if per_set:
            return [_count("done", 1, set_id=ADMITTED), _count("done", 1, set_id=REFUSED)]
        return [_count("done", 2)]

    async def inbox_counts(org: str, **kw: Any) -> list[dict[str, Any]]:
        return [_count("done", 5)]

    monkeypatch.setattr(repo, "inbox_counts", inbox_counts)
    monkeypatch.setattr(repo, "labelled_counts", labelled_counts)
    got = await per_item.counts(ORG)
    assert [c["n"] for c in got] == [3] and asked == [True, False]


async def test_a_postgres_pull_claims_only_the_sets_its_check_admits(
    checked: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    sets = [ADMITTED, REFUSED, ERASED]

    async def todo_line_sets(org: str, inbox: str) -> list[int]:
        return sets

    monkeypatch.setattr(per_item.pg_tasks, "todo_line_sets", todo_line_sets)
    assert await per_item.pull_admitted(ORG, "ops") == (ADMITTED,)
    # Past the bound no labelled line is claimed.
    monkeypatch.setattr(per_item, "LINE_SETS_MAX", 2)
    assert await per_item.pull_admitted(ORG, "ops") == ()
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: False)
    assert await per_item.pull_admitted(ORG, "ops") is None


def test_a_kept_line_reads_as_the_placeholder_to_every_other_reader(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(labels, "holds_line", lambda kept: kept == "me@example.com")
    task = {
        "task_id": "00000000-0000-0000-0000-000000000001",
        "org": ORG,
        "inbox": "ops",
        "namespace": "team",
        "kind": "task",
        "priority": 3,
        "disclosure": "internal",
        "status": "done",
        "reason": "drawn from a restricted page",
        "title": "Summarize",
        "from_agent": "planner",
        "outcome": '{"summary": "restricted"}',
        "created_at": datetime(2026, 1, 1),
        "updated_at": datetime(2026, 1, 1),
        "version": 1,
        "item_set_id": 5,
        "kept_person": "other@example.com",
    }
    hidden = common._payload(task)  # type: ignore[arg-type]
    assert (hidden.reason, hidden.outcome) == (KEPT_PRIVATE_TEXT, {"text": KEPT_PRIVATE_TEXT})
    assert hidden.title == "Summarize" and hidden.status == "done"
    shown = common._payload({**task, "kept_person": "me@example.com"})  # type: ignore[arg-type]
    assert shown.outcome == {"summary": "restricted"}
    # A field with nothing in it stays empty: the placeholder never adds text.
    bare = common._payload({**task, "reason": "", "outcome": "{}"})  # type: ignore[arg-type]
    assert (bare.reason, bare.outcome) == ("", {})
    event = {
        "seq": 1,
        "task_id": task["task_id"],
        "inbox": "ops",
        "event": "done",
        "reason": "r",
        "note": "n",
        "patch": '{"outcome_keys": ["summary"]}',
        "ts": datetime(2026, 1, 1),
        "item_set_id": 5,
        "kept_person": "other@example.com",
    }
    got = common._event_payload(event)  # type: ignore[arg-type]
    assert (got.reason, got.note, got.patch) == (KEPT_PRIVATE_TEXT, KEPT_PRIVATE_TEXT, {})
    bare_event = common._event_payload({**event, "reason": ""})  # type: ignore[arg-type]
    assert (bare_event.reason, bare_event.note) == ("", KEPT_PRIVATE_TEXT)
    board = {"doing": "reading", "last_action": "", "item_set_id": 5, "kept_person": "x"}
    assert per_item.board_row(board, frozenset()) == {**board, "doing": KEPT_PRIVATE_TEXT}
    labelled_board = {**board, "kept_person": ""}
    assert per_item.board_row(labelled_board, frozenset({5}))["doing"] == ""
    assert per_item.board_row(labelled_board, frozenset())["doing"] == "reading"


def test_a_served_lines_item_set_is_noted_for_the_runs_record(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A line whose text the request reads notes its item set, so the run's record takes
    its items as reads; a line read as the placeholder or as '', one whose texts hold
    nothing, one whose texts the reply leaves out (`shown`), and one with no items note
    none. A line read with none of its texts shown notes its set once the reply carries
    its text (`note_read`), unless it is kept for another identity."""
    monkeypatch.setattr(labels, "holds_line", lambda kept: kept == "me@example.com")
    with request_work.collect_served() as served:
        per_item.task_text(_row(5, "other@example.com", reason="kept"), {"pr": 7})
        per_item.task_text(_row(6, reason=""), {})
        per_item.task_text(_row(reason="plain"), {"pr": 7})
        per_item.task_text(_row(7, "me@example.com"), {"pr": 7})
        per_item.event_text(_row(8, note="admitted"), {})
        per_item.event_text(_row(9, "other@example.com", note="kept"), {})
        per_item.board_row(_row(10, doing="reading"), frozenset())
        per_item.board_row(_row(11, doing="reading"), frozenset({11}))
        per_item.as_read(_row(12, final_response="", summary=""), frozenset(), per_item.RUN_TEXT)
        answer = _row(14, final_response="the answer")
        per_item.as_read(answer, frozenset(), per_item.RUN_TEXT, shown={"run_id"})
        per_item.as_read({**answer, "item_set_id": 15}, frozenset(), per_item.RUN_TEXT, shown=())
        per_item.as_read(
            {**answer, "item_set_id": 16}, frozenset(), per_item.RUN_TEXT, shown=answer
        )
        per_item.note_read(_row(17), "plan A")
        per_item.note_read(_row(18, "other@example.com"), KEPT_PRIVATE_TEXT)
    assert served.item_sets == {7, 8, 10, 16, 17}
    # Outside a content read nothing is noted.
    per_item.task_text(_row(13, reason="r"), {})
    assert served.item_sets == {7, 8, 10, 16, 17}


def test_a_run_list_notes_a_line_only_for_a_text_its_fields_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A `run.list` row's final response is read only when the reply carries it: `fields`
    that leave it out note no read of its line."""
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: False)
    listed = [{**run_list._row("r1"), "final_response": "the answer", "item_set_id": 7}]
    for fields, noted in ((["run_id", "goal"], set()), (["final_response"], {7}), (None, {7})):
        with request_work.collect_served() as served:
            run_list._list(run_list.StubCH(rows=listed, count=1), fields=fields)
        assert served.item_sets == noted, fields


async def test_a_create_retry_answers_a_refused_labelled_line_with_its_text_blank(
    checked: Any, fake: inbox_tests.FakeRepo, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The poster's own task whose labelled line its check refuses: its state, with no
    reason or outcome, and no placeholder that says an author kept them."""
    task_id = await _posted(
        fake, monkeypatch, reason="drawn from page 2", outcome='{"pr": 7}', item_set_id=REFUSED
    )
    with request_work.collect_served() as served:
        got = await transitions._prior_task(fake.tasks[task_id], backfill=False)
    assert (got.task.reason, got.task.outcome) == ("", {})
    assert got.task.status == fake.tasks[task_id]["status"] and not got.created
    # The text was not served, so its items are no read of the poster's.
    assert served.item_sets == set()


def test_an_event_carries_its_line_only_when_it_has_items() -> None:
    task = {"org": ORG, "inbox": "ops", "namespace": "team", "task_id": "t", "status": "done"}
    plain = common._event_row(
        task, 1, from_status="in_progress", event="done", actor="a", agent="b"
    )  # type: ignore[arg-type]
    assert "item_set_id" not in plain and "kept_person" not in plain
    lined = common._event_row(  # type: ignore[arg-type]
        task, 1, from_status="in_progress", event="done", actor="a", agent="b", line=Line(9, "x")
    )
    assert (lined["item_set_id"], lined["kept_person"]) == (9, "x")


# --- the candidate filter -------------------------------------------------------------------


def test_the_candidate_filter_leaves_out_labelled_lines_only() -> None:
    params: dict[str, Any] = {}
    assert rows.per_item_candidates(LeftOut(), params) == "" and params == {}
    assert rows.per_item_candidates(LeftOut((3, 2**63)), params) == (
        "(item_set_id = 0 OR kept_person != '' "
        "OR NOT has({left_out_sets:Array(UInt64)}, item_set_id))"
    )
    assert params == {"left_out_sets": [3, 2**63]}
    assert rows.per_item_candidates(LeftOut(every=True), {}) == (
        "(item_set_id = 0 OR kept_person != '')"
    )
    args: list[Any] = ["acme"]
    assert rows.per_item_candidates_pg(LeftOut((3, 2**63)), args) == (
        "(item_set_id = 0 OR kept_person <> '' OR NOT (item_set_id = ANY($2::bigint[])))"
    )
    assert args == ["acme", [3, -(2**63)]]


@pytest.mark.skipif(clickhouse_local.CLICKHOUSE is None, reason="clickhouse not installed")
@pytest.mark.parametrize("per_set", [True, False])
async def test_the_labelled_counts_read_each_groups_labelled_lines_on_clickhouse(
    per_set: bool,
) -> None:
    """Run on clickhouse-local over the tasks DDL: per group and item set, or per group
    alone, with neither a kept line nor a line with no items counted."""
    lines = [(5, ""), (5, ""), (6, ""), (7, ANA), (0, "")]
    setup = [
        clickhouse_local.ddl("tasks"),
        "INSERT INTO loom.tasks (org, inbox, namespace, task_id, kind, status, title,"
        " from_agent, version, item_set_id, kept_person) VALUES "
        + ", ".join(
            f"('o', 'ops', 'ns', generateUUIDv4(), 'k', 'todo', 't', 'a', 1, {s}, '{k}')"
            for s, k in lines
        ),
    ]

    class _Local:
        async def query_all(self, sql: str, params: Any = None, **_: Any) -> Any:
            return clickhouse_local.run(setup, sql, params)

    got = await repo.labelled_counts("o", inbox="ops", per_set=per_set, ch=_Local())
    assert sorted((r["item_set_id"], r["n"]) for r in got) == (
        [(5, 2), (6, 1)] if per_set else [(0, 3)]
    )
    assert {(r["inbox"], r["status"], r["for_me"]) for r in got} == {("ops", "todo", 1)}


@pytest.mark.skipif(clickhouse_local.CLICKHOUSE is None, reason="clickhouse not installed")
async def test_the_task_lines_of_a_cursor_page_are_read_by_key_on_clickhouse() -> None:
    """Run on clickhouse-local over the tasks DDL: the item set of each task asked whose
    newest version's line is labelled, by its canonical id; a kept line, a line with no
    items, a task of another inbox and a task not asked answer none."""
    ids = [f"00000000-0000-4000-8000-{n:012d}" for n in range(6)]
    lines = [("ops", 5, "", 1), ("ops", 6, ANA, 1), ("ops", 0, "", 1), ("dev", 7, "", 1)]
    rows = [(inbox, ids[n], s, k, v) for n, (inbox, s, k, v) in enumerate(lines)]
    rows += [("ops", ids[4], 8, "", 1), ("ops", ids[4], 0, "", 2), ("ops", ids[5], 9, "", 1)]
    setup = [
        clickhouse_local.ddl("tasks"),
        "INSERT INTO loom.tasks (org, inbox, namespace, task_id, kind, status, title,"
        " from_agent, version, item_set_id, kept_person) VALUES "
        + ", ".join(
            f"('o', '{inbox}', 'ns', '{tid}', 'k', 'todo', 't', 'a', {v}, {s}, '{k}')"
            for inbox, tid, s, k, v in rows
        ),
    ]

    class _Local:
        async def query_all(self, sql: str, params: Any = None, **_: Any) -> Any:
            return clickhouse_local.run(setup, sql, params)

    asked = [("ops", tid.upper()) for tid in ids[:5]] + [("ops", ids[0]), ("ops", "not-a-uuid")]
    got = await repo.task_line_sets("o", asked, ch=_Local())
    assert got == {ids[0]: 5}


@pytest.mark.skipif(clickhouse_local.CLICKHOUSE is None, reason="clickhouse not installed")
async def test_past_the_bound_every_groups_labelled_lines_are_subtracted_on_clickhouse(
    checked: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Run on clickhouse-local over the tasks DDL, with the bound at 1: three groups hold a
    labelled line each, so the per-set read is cut and the per-group read, which no bound
    cuts, subtracts every one of them."""
    monkeypatch.setattr(per_item, "LINE_SETS_MAX", 1)
    monkeypatch.setattr(repo, "LINE_SETS_MAX", 1)
    setup = [
        clickhouse_local.ddl("tasks"),
        "INSERT INTO loom.tasks (org, inbox, namespace, task_id, kind, status, title,"
        " from_agent, version, item_set_id) VALUES "
        + ", ".join(
            f"('{ORG}', 'ops', 'ns', generateUUIDv4(), 'k', '{status}', 't', 'a', 1, {s})"
            for status in ("todo", "done", "failed")
            for s in (0, 1)
        ),
    ]

    class _Local:
        async def query_all(self, sql: str, params: Any = None, **_: Any) -> Any:
            return clickhouse_local.run(setup, sql, params)

    monkeypatch.setattr(repo, "_default_client", _Local)
    got = await per_item.counts(ORG, inbox="ops")
    assert sorted((c["status"], c["n"]) for c in got) == [("done", 1), ("failed", 1), ("todo", 1)]


# --- the run board line ---------------------------------------------------------------------


async def test_the_run_board_line_follows_the_text_a_report_leaves(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    joined: list[Line] = []

    async def line_label(ctx: Any, *, stored: Line = NO_LINE) -> Line:
        joined.append(stored)
        return Line(11, "", None)

    monkeypatch.setattr(labels, "line_label", line_label)
    monkeypatch.setattr(labels.WriteContext, "current", classmethod(lambda cls, *a, **k: None))
    report = run_progress.RunProgressInput(org=ORG, namespace="team", run_id="r1", doing="x")
    base = {"doing": "old", "last_action": "ran tests", "item_set_id": 7, "kept_person": ""}
    assert await run_progress._board_line(report, base, {"turn_open": True}) is None
    assert await run_progress._board_line(report, base, {"doing": "x"}) == Line(11, "", None)
    assert joined == [Line(7, "")]
    whole = {"doing": "x", "last_action": "y"}
    await run_progress._board_line(report, base, whole)
    assert joined[-1] == NO_LINE
    assert await run_progress._board_line(report, base, {"doing": "", "last_action": ""}) == NO_LINE
    assert await run_progress._board_line(report, base, {"doing": ""}) == Line(7, "")


# --- the line each task write stores --------------------------------------------------------

ANA = "ana@example.com"


@pytest.fixture
def joined(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, Line]]:
    """Each write's text is kept for Ana under item set 9; records each write's op and the
    stored line it joins."""
    seen: list[tuple[str, Line]] = []

    def current(cls: Any, org: str, target: str, op: str, **kw: Any) -> Any:
        return op

    async def line_label(ctx: Any, *, stored: Line = NO_LINE, **refusals: str) -> Line:
        seen.append((ctx, stored))
        return Line(9, ANA, None)

    monkeypatch.setattr(labels.WriteContext, "current", classmethod(current))
    monkeypatch.setattr(labels, "line_label", line_label)
    return seen


async def _claimed(fake: inbox_tests.FakeRepo) -> str:
    """A task of `private-bot` its owner posted, claimed by bot-a at fence 1."""
    owner = inbox_tests._caller("private", "private-bot")
    key = f"k{len(fake.tasks)}"
    t = (await inbox_tests._post(fake, **owner, from_subject="", idempotency_key=key)).task
    await transitions.handle_task_claim(
        wire.TaskClaimInput(**inbox_tests._caller("private", "bot-a"), task_id=t.task_id)
    )
    return str(t.task_id)


def _lines_of(fake: inbox_tests.FakeRepo, task_id: str) -> tuple[Any, Any]:
    row, event = fake.tasks[task_id], fake.events[-1]
    assert event["task_id"] == task_id
    return (row["item_set_id"], row["kept_person"]), (event["item_set_id"], event["kept_person"])


async def test_a_complete_and_a_fail_store_their_line_on_the_row_and_the_event(
    fake: inbox_tests.FakeRepo, joined: list[tuple[str, Line]]
) -> None:
    await inbox_tests._register(fake)
    bot = inbox_tests._caller("private", "bot-a")
    done = await _claimed(fake)
    out = await transitions.handle_task_complete(
        wire.TaskCompleteInput(**bot, task_id=done, fence=1, outcome={"pr": 7})
    )
    assert _lines_of(fake, done) == ((9, ANA), (9, ANA))
    assert out.withheld is None and out.applied is None  # a line with no label: no answer
    failed = await _claimed(fake)
    await transitions.handle_task_fail(
        wire.TaskFailInput(**bot, task_id=failed, fence=1, reason="no repro")
    )
    assert _lines_of(fake, failed) == ((9, ANA), (9, ANA))
    # Each replaces the row's texts, so neither joins the row's line.
    assert joined == [("task.complete", NO_LINE), ("task.fail", NO_LINE)]


async def test_a_complete_that_stores_no_text_stores_no_line(
    fake: inbox_tests.FakeRepo, joined: list[tuple[str, Line]]
) -> None:
    """Whatever its run read: a line covers text, and this write stores none."""
    await inbox_tests._register(fake)
    done = await _claimed(fake)
    out = await transitions.handle_task_complete(
        wire.TaskCompleteInput(**inbox_tests._caller("private", "bot-a"), task_id=done, fence=1)
    )
    row, event = fake.tasks[done], fake.events[-1]
    assert (row["item_set_id"], row["kept_person"]) == (0, "")
    assert event["task_id"] == done and "item_set_id" not in event
    assert joined == [] and out.withheld is None


async def test_a_completion_with_only_a_note_puts_its_line_on_the_event_alone(
    fake: inbox_tests.FakeRepo, joined: list[tuple[str, Line]]
) -> None:
    """The row's texts stay empty, so a reader the line refuses still sees the task."""
    await inbox_tests._register(fake)
    done = await _claimed(fake)
    await transitions.handle_task_complete(
        wire.TaskCompleteInput(
            **inbox_tests._caller("private", "bot-a"), task_id=done, fence=1, note="read it"
        )
    )
    assert _lines_of(fake, done) == ((0, ""), (9, ANA))


def _wont_do(task_id: str) -> wire.TaskWontDoInput:
    caller = inbox_tests._caller("private", "alice")
    return wire.TaskWontDoInput(**caller, task_id=task_id, reason="not a bug")


@pytest.mark.parametrize("outcome", ['{"pr": 7}', ""])
async def test_a_wont_do_joins_the_line_of_the_outcome_it_leaves(
    fake: inbox_tests.FakeRepo, joined: list[tuple[str, Line]], outcome: str
) -> None:
    await inbox_tests._register(fake)
    task_id = str((await inbox_tests._post(fake)).task.task_id)
    fake.tasks[task_id].update(outcome=outcome, item_set_id=7, kept_person=ANA)
    await transitions.handle_task_wont_do(_wont_do(task_id))
    assert _lines_of(fake, task_id) == ((9, ANA), (9, ANA))
    assert joined == [("task.wont_do", Line(7, ANA) if outcome else NO_LINE)]


@pytest.fixture
def person_writes(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    """Owner-side task writes whose line the real `line_label` settles over PERSON's reads,
    as a dry run when the write asks for one."""

    async def owner_side(org: str, namespace: str) -> tuple[bool, bool]:
        return True, False

    def current(cls: Any, org: str, target: str, op: str, **kw: Any) -> labels.WriteContext:
        return _ctx(PERSON, op, requested=kw["requested"], dry_run=kw.get("dry_run", False))

    monkeypatch.setattr(transitions, "_owner_check", owner_side)
    monkeypatch.setattr(labels.WriteContext, "current", classmethod(current))


async def _posted(
    fake: inbox_tests.FakeRepo, monkeypatch: pytest.MonkeyPatch, **stored: Any
) -> str:
    """A task posted with auth off, then holding `stored`; auth is on again after."""
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: False)
    await inbox_tests._register(fake)
    task_id = str((await inbox_tests._post(fake)).task.task_id)
    fake.tasks[task_id].update(stored)
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)
    return task_id


@pytest.mark.parametrize(
    ("holder", "items", "reason", "text"),
    [
        (ANA, (_item(5),), "kept_for_another", transitions.OUTCOME_KEPT_FOR_ANOTHER_TEXT),
        (
            P1,
            (label_scope.RETIRED_ITEM, _item(5)),
            "items_gone",
            transitions.OUTCOME_ITEMS_GONE_TEXT,
        ),
    ],
    ids=["kept_for_another", "purged"],
)
@pytest.mark.usefixtures("person_writes")
async def test_a_wont_do_over_an_outcome_it_cannot_join_is_refused(
    fake: inbox_tests.FakeRepo,
    world: World,
    person_read: Any,
    monkeypatch: pytest.MonkeyPatch,
    holder: str,
    items: tuple[Any, ...],
    reason: str,
    text: str,
) -> None:
    """With the real `line_label`: the person read an item, and the outcome the write
    leaves is kept for another author, or kept for the writer and drawn on a purged
    document, so nothing is stored and the refusal says who may write the reason. A kept
    line is loaded whatever its set holds: no item check reads it."""
    task_id = await _posted(
        fake, monkeypatch, outcome='{"pr": 7}', item_set_id=7, kept_person=holder
    )
    before, events = dict(fake.tasks[task_id]), len(fake.events)
    _stored_sets(monkeypatch, {7: items})
    person_read(1)
    with pytest.raises(PreconditionFailedError) as refused:
        await transitions.handle_task_wont_do(_wont_do(task_id))
    assert (refused.value.extra["reason"], refused.value.message) == (reason, text)
    assert fake.tasks[task_id] == before and len(fake.events) == events
    assert world.stored_sets == []


@pytest.mark.usefixtures("person_writes")
async def test_a_wont_do_on_a_question_whose_reason_drew_on_an_item_stores_nothing(
    fake: inbox_tests.FakeRepo,
    world: World,
    person_read: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A question's rows carry no line: the reason's line is settled as a dry run, so the
    422 leaves no item set behind either."""
    task_id = await _posted(fake, monkeypatch, kind=QUESTION_KIND, status="blocked")
    before, events = dict(fake.tasks[task_id]), len(fake.events)
    person_read(1)
    with pytest.raises(HTTPException) as refused:
        await transitions.handle_task_wont_do(_wont_do(task_id))
    assert (refused.value.status_code, refused.value.detail["message"]) == (
        422,
        transitions._QUESTION_ONLY,
    )
    assert world.stored_sets == []
    assert fake.tasks[task_id] == before and len(fake.events) == events


async def test_a_reassigned_task_is_posted_with_no_line(
    fake: inbox_tests.FakeRepo, joined: list[tuple[str, Line]]
) -> None:
    """The replacement carries none of the texts a line covers, so it carries no line."""
    await inbox_tests._register(fake)
    await inbox_tests._register(fake, inbox="public-bot", owner_ns="public")
    task_id = str((await inbox_tests._post(fake)).task.task_id)
    fake.tasks[task_id].update(item_set_id=7, kept_person=ANA)
    out = await transitions.handle_task_reassign(
        wire.TaskReassignInput(
            **inbox_tests._caller("private", "alice"),
            task_id=task_id,
            to_inbox="public-bot",
            reason="upstream",
        )
    )
    assert out.replacement is not None
    child = fake.tasks[str(out.replacement.task_id)]
    assert (child["item_set_id"], child["kept_person"]) == (0, "")


async def test_each_pass_of_a_long_pull_checks_the_items_lists_anew(
    fake: inbox_tests.FakeRepo, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A pull that waits reads again on a wake, each read with an item memo of its own, so
    a reader taken off a list meanwhile is not served a line on what an earlier read
    found."""
    await inbox_tests._register(fake)
    memos: list[Any] = []
    woken: list[str] = []

    async def listed(org: str, read: Any) -> list[Any]:
        memos.append(namespace_labels.items_memo.get())
        return []

    async def wait(key: str, seconds: float) -> float:
        woken.append(key)
        return 0.0

    monkeypatch.setattr(per_item, "listed", listed)
    monkeypatch.setattr(transitions.task_wakeups, "wait", wait)
    monkeypatch.setattr(transitions.readiness, "draining", lambda: bool(woken))
    first = (object(), namespace_labels.ItemMemo())
    bound = namespace_labels.items_memo.set(first)
    try:
        out = await transitions.handle_task_pull(
            wire.TaskPullInput(
                **inbox_tests._caller("private", "bot-a"), inbox="private-bot", wait_seconds=30
            )
        )
    finally:
        namespace_labels.items_memo.reset(bound)
    assert out.tasks == [] and len(woken) == 1 and len(memos) == 2
    # Each read keeps the principal the memo is bound to, with a memo of its own.
    assert all(m[0] is first[0] and m[1] is not first[1] for m in memos)
    assert memos[0][1] is not memos[1][1]


# --- the run's texts ------------------------------------------------------------------------


def _run(**over: Any) -> dict[str, Any]:
    return {
        "org": ORG,
        "namespace": "team",
        "run_id": "r1",
        "status": "active",
        "metadata": "{}",
        "final_response": "",
        "summary": '{"done": "read the plan", "dropped": []}',
        "item_set_id": 7,
        "kept_person": ANA,
        **over,
    }


def _close(**over: Any) -> RunCompleteInput:
    return RunCompleteInput(org=ORG, namespace="team", run_id="r1", status="completed", **over)


async def _close_line(close: RunCompleteInput, row: dict[str, Any]) -> Line | None:
    return await run._close_line(close, row, partial(run._close_ctx, close))


async def test_a_close_stores_the_line_of_the_texts_it_writes(
    joined: list[tuple[str, Line]],
) -> None:
    # A first close writes the final response; the summary it leaves keeps its line.
    assert await _close_line(_close(final_response="done"), _run()) == Line(9, ANA, None)
    assert joined == [("run.complete", Line(7, ANA))]
    # A summary sent replaces the stored one: nothing is left to join.
    summary = RunSummary(done="shipped")
    assert await _close_line(_close(final_response="x", summary=summary), _run())
    assert joined[-1] == ("run.complete", NO_LINE)
    # A later close that sends neither text leaves the row's line alone.
    assert await _close_line(_close(), _run(status="completed")) is None
    # A first close that clears the only text stores no line.
    assert await _close_line(_close(), _run(summary="")) == NO_LINE
    assert len(joined) == 2


OTHER = written._auth("p2@example.com", "jti-o", session_id="sid-2")


@pytest.mark.usefixtures("no_blacklisted_values")
async def test_a_brief_fills_a_runs_summary_under_the_line_of_its_reads(
    world: World, person_read: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A brief saved after the person read an item one of the namespace's readers may not
    open fills the run's summary kept for the person, as a close would store it, joined
    with the row's line: `run.get` then serves another reader the placeholder, and the
    person the summary."""

    def current(cls: Any, org: str, target: str, op: str, **kw: Any) -> labels.WriteContext:
        assert op == "session.brief_save"
        return _ctx(PERSON, op)

    monkeypatch.setattr(labels.WriteContext, "current", classmethod(current))
    stored = Line(_set_id(2), P1)
    _stored_sets(monkeypatch, {stored.item_set_id: (_item(2),)})
    ch = run_writers._store(
        monkeypatch, run_ledger._run_row(item_set_id=stored.item_set_id, kept_person=P1, version=7)
    )
    person_read(1)
    world.admitted = frozenset({P1})
    assert await run.fill_summary_from_brief("o", "n", "r1", ["read the plan"], [])
    (filled,) = ch.inserted("agent_runs")
    joined = label_scope.item_set_id([_item(1), _item(2)])
    assert (filled["item_set_id"], filled["kept_person"]) == (joined, stored.kept_person)
    assert world.stored_sets == [(joined, (_item(1), _item(2)))]

    run_writers._store(monkeypatch, filled)
    got: dict[Any, str] = {}
    for reader in (OTHER, PERSON):
        monkeypatch.setattr(auth_context, "current_auth", lambda reader=reader: reader)
        out = await run.handle_run_get(RunGetInput(org="o", namespace="n", run_id="r1"))
        assert out.summary is not None
        got[reader] = out.summary.done
    assert got == {OTHER: KEPT_PRIVATE_TEXT, PERSON: "read the plan"}


@pytest.mark.parametrize("asked", ["auto", "labelled"])
async def test_a_reflection_after_a_per_item_read_is_stored_with_its_label(
    world: World, person_read: Any, monkeypatch: pytest.MonkeyPatch, asked: str
) -> None:
    """A close's lesson is a memory drawn from the run's reads: after the person read an
    item one of the namespace's readers may not open, it is stored kept for the person,
    or labelled when the close asks for it, as a memory.set is."""
    from server.memory.app import write as write_mod

    def current(cls: Any, org: str, target: str, op: str, **kw: Any) -> labels.WriteContext:
        assert op == "memory.set"
        return _ctx(PERSON, op, **kw)

    stored: list[Any] = []

    async def handle_memory_set(body: Any, *, labelled: bool = False) -> None:
        # The wire's path: the label first, as `handle_memory_set` computes it.
        assert labelled
        body._label = await write_mod._write_label(body, write_mod.MEMORY_SET)
        stored.append(body)

    monkeypatch.setattr(labels.WriteContext, "current", classmethod(current))
    monkeypatch.setattr(write_mod, "handle_memory_set", handle_memory_set)
    person_read(1)
    world.admitted = frozenset({P1})
    lesson = RunReflection(what_worked=["batching"])
    close = _close(reflection=lesson, per_item_outcome=asked)
    assert await run._write_reflection(_run(), close) == "reflection:r1"
    (body,) = stored
    assert body._label is not None and body._label.items == (_item(1),)
    if asked == "auto":
        assert (body._label.resolved.outcome, body.user_id) == ("kept", P1)
    else:
        assert (body._label.resolved.outcome, body.user_id) == ("labelled", "-")


@pytest.mark.parametrize(
    ("writer", "person_writes", "own", "cited"),
    [
        (BOT, False, True, True),
        (BOT, False, False, False),
        (PERSON, True, True, True),
        (PERSON, False, True, False),
    ],
    ids=["bot", "bot_on_another_familys_run", "person_labelled", "person_unlabelled"],
)
async def test_a_reflection_cites_the_run_it_reflects_on(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
    writer: Any,
    person_writes: bool,
    own: bool,
    cited: bool,
) -> None:
    """A bot's write that declares nothing is refused when neither its run nor its token
    recorded a read, so the lesson cites the run it reflects on, and a bot's run that read
    nothing declares no Loom source. A person's lesson cites it only into a namespace that
    labels people's writes from their runs; elsewhere no run labels a person's write, and
    a run of another family is not cited: the request's own reads label the lesson, as a
    memory.set's do, which refuses the bot's."""
    from server.memory.app import run_feedback, run_reads
    from server.memory.app import write as write_mod

    def current(cls: Any, org: str, target: str, op: str, **kw: Any) -> labels.WriteContext:
        return _ctx(writer, op, **kw)

    family = cast(Any, run_reads.principal(writer)).family if own else "bot:another"

    async def family_of_run(org: str, run_id: str, **_: Any) -> BeginRow | None:
        return BeginRow(family, datetime.now(UTC).replace(tzinfo=None))

    async def label_person_writes(org: str, namespace: str) -> bool:
        assert namespace == "team"
        return person_writes

    stored: list[Any] = []

    async def handle_memory_set(body: Any, *, labelled: bool = False) -> None:
        body._label = await write_mod._write_label(body, write_mod.MEMORY_SET)
        stored.append(body)

    world.person_writes = person_writes
    monkeypatch.setattr(labels.WriteContext, "current", classmethod(current))
    monkeypatch.setattr(run_feedback, "current_auth", lambda: writer)
    monkeypatch.setattr(run_feedback.namespace_labels, "label_person_writes", label_person_writes)
    monkeypatch.setattr(run_reads, "family_of_run", family_of_run)
    monkeypatch.setattr(write_mod, "handle_memory_set", handle_memory_set)
    close = _close(reflection=RunReflection(what_worked=["retrying the flaky step"]))
    got = await run._write_reflection(_run(), close)
    if writer is BOT and not cited:
        assert got == "" and stored == []
        return
    assert got == "reflection:r1"
    (body,) = stored
    assert body.derived_from_run == ("r1" if cited else "")
    if writer is BOT:
        assert body._label.declaration == "external"


async def test_a_runs_texts_read_as_its_line_allows(checked: Any) -> None:
    kept = _run(final_response="the answer", kept_person="other@example.com")
    refused_row = _run(final_response="the answer", item_set_id=REFUSED, kept_person="")
    short_row = _run(final_response="the answer", item_set_id=SHORT, kept_person="")
    admitted = _run(final_response="the answer", item_set_id=ADMITTED, kept_person="")
    hidden, refused, short, shown = await per_item.lines_as_read(
        ORG, [kept, refused_row, short_row, admitted], per_item.RUN_TEXT
    )
    assert hidden["final_response"] == KEPT_PRIVATE_TEXT
    assert json.loads(hidden["summary"])["done"] == KEPT_PRIVATE_TEXT
    assert (refused["final_response"], refused["summary"]) == ("", "")
    # A set that lost an item to an erasure of its mirror reads as one the check refuses.
    assert (short["final_response"], short["summary"]) == ("", "")
    assert shown == admitted
    # A text with nothing in it stays empty.
    (empty,) = await per_item.lines_as_read(
        ORG, [{**kept, "final_response": ""}], per_item.RUN_TEXT
    )
    assert empty["final_response"] == ""


async def test_a_runs_checks_read_as_their_line_allows(
    checked: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`run.get` serves each check's command and summary as its line allows: the
    placeholder for a line kept for another identity, '' for a labelled line the check
    refuses; its name and result stay."""

    def check(check_id: str, set_id: int = 0, kept: str = "") -> dict[str, Any]:
        texts = {"command": "pytest -q", "summary": "1 failed"}
        return {
            "check_id": check_id,
            "name": "pytest",
            "result": "fail",
            **texts,
            **_row(set_id, kept),
        }

    stored = [
        check("a"),
        check("b", 7, "other@example.com"),
        check("c", REFUSED),
        check("d", ADMITTED),
    ]

    async def recent(ch: Any, org: str, ns: str, run_id: str, *, limit: int) -> Any:
        return stored

    async def summaries(ch: Any, org: str, pairs: Any, **kw: Any) -> Any:
        return []

    monkeypatch.setattr(run_progress.checks_store, "recent", recent)
    monkeypatch.setattr(run_progress.checks_store, "summaries", summaries)
    found = await run_progress._checks(None, _run())
    assert [(r["command"], r["summary"], r["result"]) for r in found.rows] == [
        ("pytest -q", "1 failed", "fail"),
        (KEPT_PRIVATE_TEXT, KEPT_PRIVATE_TEXT, "fail"),
        ("", "", "fail"),
        ("pytest -q", "1 failed", "fail"),
    ]


async def test_a_writes_answer_describes_the_first_line_it_settled(
    world: World, person_read: Any
) -> None:
    """A write that stores several lines (a run report's board line and its checks')
    answers the first that its reads settled, or that it joined having drawn on no item."""
    person_read(1, 2)
    world.admitted = frozenset({P1})
    kept = await _line(op="run.progress")
    for answer in (per_item.line_answer(None, kept), per_item.line_answer(NO_LINE, kept)):
        held = answer["withheld"]
        assert held is not None and held.kept_in is not None
    left = Line(7, "", None, left=Withheld(reason="derived_from_mirror", message="m"))
    assert per_item.line_answer(left, kept)["withheld"] is left.left
    assert per_item.line_answer(None, NO_LINE) == {
        "applied": None,
        "withheld": None,
        "withheld_from_readers": None,
    }


async def test_an_intents_declared_summary_reads_as_its_line_allows(checked: Any) -> None:
    seen = datetime(2026, 1, 1)
    rows = [
        {"namespace": "team", "run_id": "a", "seen_last": seen, "o_summary": "plan A"},
        {
            "namespace": "team",
            "run_id": "b",
            "seen_last": seen,
            "o_summary": "plan B",
            "o_item_set_id": REFUSED,
            "o_kept_person": "",
        },
        {
            "namespace": "team",
            "run_id": "c",
            "seen_last": seen,
            "o_summary": "plan C",
            "o_item_set_id": 7,
            "o_kept_person": "other@example.com",
        },
    ]
    with request_work.collect_served() as served:
        got = await run_intent._summaries_as_read(ORG, rows)
    assert [r["summary"] for r in got] == ["plan A", "", KEPT_PRIVATE_TEXT]
    newest = run_intent._summaries(got)
    assert {run: line["summary"] for run, line in newest.items()} == {
        ("team", "a"): "plan A",
        ("team", "c"): KEPT_PRIVATE_TEXT,
    }
    # No summary is read until an overlap shows it (`per_item.note_read`).
    assert served.item_sets == set()
