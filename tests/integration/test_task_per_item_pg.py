"""Task lines under the Postgres authority, against Postgres, on a database of the test's own
(LOOM_PG_DSN), with ClickHouse's inbox rows in memory (tests/unit/test_task_inbox.py) and
the item checks faked: item set 1's item is admitted, item set 2's refused.

A labelled line the check refuses is in no list or pull, and a count leaves it out, while a
kept line is listed, pulled and counted with its text kept; a pull claims only the labelled
lines its check admitted, so one that reaches todo after the check is left out; past
`LINE_SETS_MAX` sets a count leaves out every labelled line of a group, admitted or
not; a count's oldest, and the triage count of an empty pull's note, take only the tasks
their caller is served; a kept line's event reaches the outbox with its holder, which the
send carries into loom.task_events (server/tasks/app/per_item.py,
server/tasks/store/pg_tasks.py)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

import pytest

from server.core import pg
from server.core.label_scope import ItemRef
from server.memory.app import labels
from server.memory.app.labels import NO_LINE, Line
from server.settings import settings
from server.tasks.api import models_task as wire
from server.tasks.app import per_item, transitions
from server.tasks.store import pg_task_outbox, pg_tasks, repo
from tests.integration.test_task_handlers_pg import (  # noqa: F401 — fixture reuse
    ORG,
    _Tasks,
    _todo,
    dsn,
    fake,
)
from tests.unit.test_task_inbox import _caller, _register

pytestmark = pytest.mark.asyncio

INBOX = "private-bot"
ADMITTED, REFUSED = ItemRef("m", "doc://admitted"), ItemRef("m", "doc://refused")
ANA = "ana@example.com"


async def _lined(task_id: str, item_set_id: int, kept_person: str = "") -> None:
    """Store the task's line, as an outcome written after a per-item read stores it."""
    await pg.execute(
        "UPDATE loom.tasks SET item_set_id = $3, kept_person = $4 WHERE org = $1 AND task_id = $2",
        ORG,
        uuid.UUID(task_id),
        item_set_id,
        kept_person,
    )


def _checked(monkeypatch: pytest.MonkeyPatch) -> None:
    """From here on the reader's check runs: set 1's item is admitted, set 2's refused."""
    sets = {1: (ADMITTED,), 2: (REFUSED,)}

    async def whole_item_sets(org: str, ids: Any) -> dict[int, tuple[ItemRef, ...]]:
        return {i: sets[i] for i in ids if i in sets}

    async def items_admitted(org: str, items: Any) -> frozenset[ItemRef]:
        return frozenset(i for i in items if i == ADMITTED)

    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)
    monkeypatch.setattr(per_item.labels, "whole_item_sets", whole_item_sets)
    monkeypatch.setattr(per_item.namespace_labels, "items_admitted", items_admitted)


def _ids(rows: Any) -> set[str]:
    return {str(r["task_id"]) for r in rows}


async def test_a_refused_labelled_line_is_in_no_list_pull_or_count(
    fake: _Tasks,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _register(fake)
    plain, admitted, refused, kept = [(await _todo(fake)).task_id for _ in range(4)]
    await _lined(admitted, 1)
    await _lined(refused, 2)
    await _lined(kept, 2, ANA)
    _checked(monkeypatch)
    served = {plain, admitted, kept}

    listed = await per_item.listed(
        ORG, lambda left: repo.list_tasks(ORG, inbox=INBOX, left_out=left)
    )
    assert _ids(listed) == served
    (kept_row,) = [r for r in listed if str(r["task_id"]) == kept]
    assert per_item.private(kept_row)  # its state shows, its text reads as the placeholder

    counts = await per_item.counts(ORG, inbox=INBOX)
    assert [(c["status"], c["n"]) for c in counts] == [("todo", 3)]

    sets = await per_item.admitted_lines(ORG, INBOX, "todo")
    assert sets == (1,)
    # A labelled line that reaches todo after the check, of a set it never saw, is not
    # claimed: the pull claims the admitted sets alone.
    late = (await _todo(fake)).task_id
    await _lined(late, 3)
    async with pg_tasks.writing() as w:
        pulled = await pg_tasks.pull(
            w,
            ORG,
            INBOX,
            limit=5,
            owner="bot",
            lease_seconds=60,
            actor="process:bot",
            admitted=sets,
            readers=None,
        )
    assert _ids(pulled) == served


async def test_past_the_bound_a_count_leaves_out_every_labelled_line(
    fake: _Tasks,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _register(fake)
    admitted, refused = [(await _todo(fake)).task_id for _ in range(2)]
    await _lined(admitted, 1)
    await _lined(refused, 2)
    _checked(monkeypatch)
    monkeypatch.setattr(per_item, "LINE_SETS_MAX", 1)
    monkeypatch.setattr(pg_tasks, "LINE_SETS_MAX", 1)
    rows = await repo.inbox_counts(ORG, inbox=INBOX)
    assert [(r["status"], r["n"]) for r in rows] == [("todo", 2)]
    # Two sets past a bound of one: the admitted line is left out with the refused one.
    assert await per_item.counts(ORG, inbox=INBOX) == []


async def test_a_counts_oldest_is_the_oldest_task_its_caller_is_served(
    fake: _Tasks,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The two oldest todo tasks are one whose readers leave the caller out and a refused
    labelled line: the count's oldest is the admitted labelled line's, as on ClickHouse
    (tests/unit/test_task_lines.py)."""
    await _register(fake)
    hidden, refused, admitted, plain = [(await _todo(fake)).task_id for _ in range(4)]
    for day, (task_id, item_set_id) in enumerate(
        [(hidden, 1), (refused, 2), (admitted, 1), (plain, 0)], start=1
    ):
        await _lined(task_id, item_set_id)
        await pg.execute(
            "UPDATE loom.tasks SET created_at = $3, readers = $4 WHERE org = $1 AND task_id = $2",
            ORG,
            uuid.UUID(task_id),
            datetime(2026, 1, day, tzinfo=UTC),
            ["sub:someone-else"] if task_id == hidden else [],
        )
    _checked(monkeypatch)
    monkeypatch.setattr(per_item, "identities", lambda: ("sub:caller",))
    counts = await per_item.counts(ORG, inbox=INBOX)
    assert [(c["status"], c["n"], c["oldest"]) for c in counts] == [
        ("todo", 2, datetime(2026, 1, 3))
    ]


async def test_an_empty_pull_counts_only_the_triage_tasks_its_caller_is_served(
    fake: _Tasks,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Of four tasks in triage, one's readers leave the caller out and one is a refused
    labelled line: the note counts the other two, the admitted labelled line among them,
    as on ClickHouse (tests/unit/test_task_lines.py)."""
    await _register(fake)
    tasks = [(await _todo(fake)).task_id for _ in range(4)]
    for task_id, item_set_id in zip(tasks, (0, 1, 2, 1), strict=True):
        await _lined(task_id, item_set_id)
    await pg.execute(
        "UPDATE loom.tasks SET status = 'triage', readers = "
        "CASE WHEN task_id = $2 THEN ARRAY['sub:someone-else'] ELSE readers END "
        "WHERE org = $1",
        ORG,
        uuid.UUID(tasks[3]),
    )
    _checked(monkeypatch)
    monkeypatch.setattr(per_item, "identities", lambda: ("sub:caller",))
    note = await transitions._triage_waiting_note(ORG, INBOX)
    assert note.startswith("no todo task; 2 wait in triage"), note


async def test_a_kept_lines_event_reaches_the_outbox_with_its_holder(
    fake: _Tasks,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _register(fake)
    t = await _todo(fake)
    await transitions.handle_task_pull(
        wire.TaskPullInput(**_caller("private", "bot-a"), inbox=INBOX)
    )

    def current(cls: Any, org: str, target: str, op: str, **kw: Any) -> Any:
        return op

    async def line_label(ctx: Any, *, stored: Line = NO_LINE) -> Line:
        return Line(9, ANA, None)

    monkeypatch.setattr(labels.WriteContext, "current", classmethod(current))
    monkeypatch.setattr(labels, "line_label", line_label)
    await transitions.handle_task_progress(
        wire.TaskProgressInput(**_caller("private", "bot-a"), task_id=t.task_id, fence=1, note="n")
    )
    rows = await pg.fetch(
        "SELECT row FROM loom.task_outbox WHERE org = $1 AND task_id = $2 ORDER BY seq",
        ORG,
        uuid.UUID(t.task_id),
    )
    # The row the send inserts into loom.task_events.
    events = [pg_task_outbox.decode(r["row"]) for r in rows]
    assert [(e["event"], e.get("item_set_id", 0), e.get("kept_person", "")) for e in events] == [
        ("created", 0, ""),
        ("claimed", 0, ""),
        ("progress", 9, ANA),
    ]
