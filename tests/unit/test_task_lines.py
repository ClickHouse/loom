"""Task outcomes and run board lines drawn from per-item reads: the line a write stores
(`labels.line_label`, over the faked world of `test_per_item_write`), who reads a kept
line's text (`labels.holds_line`), and how the task plane serves, lists, pulls and counts
lines for a reader (`server.tasks.app.per_item`, `rows.per_item_candidates`)."""

from __future__ import annotations

from datetime import datetime
from typing import Any

import pytest

from server.auth import context as auth_context
from server.auth import machines
from server.core import label_scope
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
)
from server.memory.app import labels
from server.memory.app.labels import NO_LINE, Line
from server.settings import settings
from server.tasks.app import common, per_item, run_progress
from server.tasks.store import repo, rows
from server.tasks.store.rows import LeftOut
from tests.unit import test_per_item_write as written
from tests.unit.test_per_item_write import BOT, P1, PERSON, World, _ctx, _item

# The faked world, records and readers of the write tests.
world = written.world
person_read = written.person_read
bot_read = written.bot_read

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

    monkeypatch.setattr(machines, "fleet_at_cached", fleet_at_cached)
    person_read(1)
    with pytest.raises(OverloadedError):
        await _line()
    assert world.stored_sets == []


async def test_a_line_waits_for_the_migration_its_write_names_before_storing_anything(
    world: World, person_read: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A question's line waits for the migration that reads a question's readers: refused
    before its item set is stored or its outcome counted."""

    async def fleet_at_cached(migration: int) -> bool:
        return migration != QUESTION_READERS_MIGRATION

    monkeypatch.setattr(machines, "fleet_at_cached", fleet_at_cached)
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
    async def item_sets(org: str, ids: Any) -> dict[int, tuple[Any, ...]]:
        return {i: sets.get(i, ()) for i in ids}

    monkeypatch.setattr(labels.namespace_labels, "item_sets", item_sets)


async def test_a_write_that_read_no_item_keeps_the_stored_line(world: World) -> None:
    stored = Line(7, "x@example.com")
    assert await _line(stored=stored) == stored


async def test_a_line_joins_the_stored_line_and_stays_kept(
    world: World, person_read: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    _stored_sets(monkeypatch, {7: (_item(5),)})
    person_read(1)
    got = await _line(stored=Line(7, P1))
    assert got.kept_person == P1
    assert got.item_set_id == label_scope.item_set_id([_item(1), _item(5)])


async def test_a_labelled_line_joining_a_labelled_one_carries_both_sets(
    world: World, person_read: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    _stored_sets(monkeypatch, {7: (_item(5),)})
    person_read(1)
    got = await _line(stored=Line(7, ""))
    assert (got.item_set_id, got.kept_person) == (
        label_scope.item_set_id([_item(1), _item(5)]),
        "",
    )


async def test_a_line_kept_for_another_holder_is_not_joined(
    world: World, person_read: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    _stored_sets(monkeypatch, {7: (_item(5),)})
    person_read(1)
    world.admitted = frozenset({P1})
    with pytest.raises(PreconditionFailedError):
        await _line(stored=Line(7, "other@example.com"))


async def test_a_stored_line_whose_items_are_gone_is_not_joined(
    world: World, person_read: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    _stored_sets(monkeypatch, {})
    person_read(1)
    with pytest.raises(DerivationPendingError):
        await _line(stored=Line(7, ""))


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


@pytest.fixture
def checked(monkeypatch: pytest.MonkeyPatch) -> dict[int, tuple[Any, ...]]:
    """Item sets 1 (admitted), 2 (refused) and 3 (retired: no item)."""
    sets: dict[int, tuple[Any, ...]] = {1: (_item(1),), 2: (_item(2),), 3: ()}
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)
    _stored_sets(monkeypatch, sets)

    async def items_admitted(org: str, items: Any) -> frozenset[Any]:
        return frozenset(i for i in items if i == _item(1))

    monkeypatch.setattr(per_item.namespace_labels, "items_admitted", items_admitted)
    return sets


def _row(set_id: int = 0, kept: str = "", **more: Any) -> dict[str, Any]:
    return {"item_set_id": set_id, "kept_person": kept, **more}


async def test_a_labelled_line_is_served_only_when_every_item_admits(checked: Any) -> None:
    rows_in = [_row(), _row(1), _row(2), _row(3), _row(2, "x@example.com")]
    assert await per_item.refused_sets(ORG, rows_in) == {2, 3}
    assert await per_item.served(ORG, rows_in) == [_row(), _row(1), _row(2, "x@example.com")]
    assert await per_item.left_out(ORG, _row(2))
    assert not await per_item.left_out(ORG, _row(2, "x@example.com"))
    assert await per_item.unlabelled(rows_in) == [_row(), _row(2, "x@example.com")]


async def test_an_unreadable_set_refuses_its_lines(
    checked: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def failing(org: str, ids: Any) -> Any:
        raise RuntimeError("store down")

    monkeypatch.setattr(per_item.namespace_labels, "item_sets", failing)
    assert await per_item.refused_sets(ORG, [_row(1)]) == {1}


async def test_a_list_is_read_again_without_its_refused_lines(checked: Any) -> None:
    reads: list[LeftOut] = []
    pages = {(): [_row(1), _row(2)], (2,): [_row(1), _row(0)]}

    async def read(left: LeftOut) -> list[dict[str, Any]]:
        reads.append(left)
        return pages[left.sets]

    assert await per_item.listed(ORG, read) == [_row(1), _row(0)]
    # A request with no identity reads no row that names readers.
    assert reads == [LeftOut(readers=()), LeftOut((2,), readers=())]


async def test_a_list_that_keeps_refusing_leaves_out_every_labelled_line(checked: Any) -> None:
    reads: list[LeftOut] = []

    async def read(left: LeftOut) -> list[dict[str, Any]]:
        reads.append(left)
        return [] if left.every else [_row(2)]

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
    async def labelled_counts(org: str, **kw: Any) -> list[dict[str, Any]]:
        return [
            _count("done", 2, set_id=1),
            _count("done", 3, set_id=2),
            _count("failed", 1, set_id=2),
        ]

    monkeypatch.setattr(repo, "labelled_counts", labelled_counts)
    counts = [_count("done", 9), _count("failed", 1), _count("todo", 4)]
    got = await per_item.counted(ORG, counts, inbox="ops")  # type: ignore[arg-type]
    assert [(c["status"], c["n"]) for c in got] == [("done", 6), ("todo", 4)]


async def test_past_the_bound_every_labelled_line_of_a_group_is_left_out(
    checked: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(per_item, "TASK_COUNT_SETS_MAX", 1)
    asked: list[bool] = []

    async def labelled_counts(org: str, *, per_set: bool = True, **kw: Any) -> list[Any]:
        asked.append(per_set)
        if per_set:
            return [_count("done", 1, set_id=1), _count("done", 1, set_id=2)]
        return [_count("done", 2)]

    monkeypatch.setattr(repo, "labelled_counts", labelled_counts)
    got = await per_item.counted(ORG, [_count("done", 5)])  # type: ignore[list-item]
    assert [c["n"] for c in got] == [3] and asked == [True, False]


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
    board = {"doing": "reading", "last_action": "", "item_set_id": 5, "kept_person": "x"}
    assert per_item.board_row(board, frozenset()) == {**board, "doing": KEPT_PRIVATE_TEXT}
    labelled_board = {**board, "kept_person": ""}
    assert per_item.board_row(labelled_board, frozenset({5}))["doing"] == ""
    assert per_item.board_row(labelled_board, frozenset())["doing"] == "reading"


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
    assert rows.per_item_candidates(LeftOut((3, 2**63)), params, alias="t") == (
        "(t.item_set_id = 0 OR t.kept_person != '' "
        "OR NOT has({left_out_sets:Array(UInt64)}, t.item_set_id))"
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
