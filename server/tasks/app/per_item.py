"""Task and run lines drawn from per-item reads: the line a write stores, and the line as
each request reads it.

A task's outcome and reason, a task event's note, reason and patch, a run board row's
`doing` and `last_action`, a run's `final_response` and `summary`, a run intent's
`summary` and a run check's `command` and `summary` are each one line, stored with the
per-item outcome of the write that made it (`labels.line_label`): `item_set_id` (0 for
none) and `kept_person`. A kept line serves its text to its holder alone and
`label_scope.KEPT_PRIVATE_TEXT` to every other reader, who still sees the row's state. A
labelled line (`kept_person` '') is served only to a request every item's list admits: a
task or event whose line its check refuses is not served, listed or counted, and a run's
texts read as ''. A line whose text a request is served notes its item set, so the run's
record takes its items as reads, as a served memory row's are.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Container, Iterable, Mapping, Sequence
from types import MappingProxyType
from typing import Any, Final, cast

from server.auth import namespace_labels
from server.auth.namespace_labels import LabelStateUnavailable
from server.core import request_work
from server.core.error_summary import error_summary
from server.core.label_scope import KEPT_PRIVATE_TEXT, ItemRef
from server.core.logging_config import log_value
from server.memory.app import labels
from server.memory.app.labels import NO_LINE, Line
from server.settings import settings
from server.tasks.domain.run_summary import summary_json
from server.tasks.store import pg_tasks
from server.tasks.store import repo as repo
from server.tasks.store.rows import (
    LINE_SETS_MAX,
    NONE_LEFT_OUT,
    InboxCountRow,
    LeftOut,
    canonical_task_id,
)

log = logging.getLogger(__name__)

# How often a list is read again with the lines its last read refused left out before it
# leaves out every labelled line: each read leaves out at least one more item set.
LIST_ROUNDS: Final = 3  # not a setting: a bound on statements, not a policy

# The text fields of each kind of run line, each with what a reader of a line kept for
# another identity reads in its place.
BOARD_TEXT: Final[Mapping[str, str]] = MappingProxyType(
    {"doing": KEPT_PRIVATE_TEXT, "last_action": KEPT_PRIVATE_TEXT}
)
RUN_TEXT: Final[Mapping[str, str]] = MappingProxyType(
    {
        "final_response": KEPT_PRIVATE_TEXT,
        "summary": summary_json({"done": KEPT_PRIVATE_TEXT, "dropped": []}),
    }
)
INTENT_TEXT: Final[Mapping[str, str]] = MappingProxyType({"summary": KEPT_PRIVATE_TEXT})
CHECK_TEXT: Final[Mapping[str, str]] = MappingProxyType(
    {"command": KEPT_PRIVATE_TEXT, "summary": KEPT_PRIVATE_TEXT}
)


def _set_of(row: Mapping[str, Any]) -> int:
    return int(row.get("item_set_id") or 0)


def labelled(row: Mapping[str, Any]) -> bool:
    """Whether `row`'s line is labelled: it carries items and no holder."""
    return bool(_set_of(row)) and not row.get("kept_person")


def private(row: Mapping[str, Any]) -> bool:
    """Whether `row`'s line is kept for another identity than the request's."""
    holder = str(row.get("kept_person") or "")
    return bool(holder) and bool(_set_of(row)) and not labels.holds_line(holder)


def _labelled_sets(rows: Iterable[Mapping[str, Any]]) -> set[int]:
    return {_set_of(r) for r in rows if labelled(r)}


async def refused_sets(org: str, rows: Iterable[Mapping[str, Any]]) -> frozenset[int]:
    """The item sets of `rows`' labelled lines that the current request's check refuses:
    those with an item whose list does not admit it, those that lost an item (an erasure
    of a mirror emptied the set or cut it short, or a whole purge retired it:
    `labels.whole_item_sets`), and those that cannot be read. With auth off, none is
    refused."""
    ids = _labelled_sets(rows)
    if not ids or not settings.auth_actually_required():
        return frozenset()
    try:
        whole = await labels.whole_item_sets(org, ids)
    except Exception as e:  # noqa: BLE001 — a line whose items cannot be read is served to no one
        log.warning("task line item sets of org %s not read: %s", log_value(org), error_summary(e))
        return frozenset(ids)
    return await _refused_of(org, ids, whole)


async def _refused_of(
    org: str, ids: set[int], whole: Mapping[int, tuple[ItemRef, ...]]
) -> frozenset[int]:
    """The sets of `ids` the current request's check refuses, over those of them that are
    `whole` (`labels.whole_item_sets`): a set that is not, and one with an item whose list
    does not admit the request."""
    items = {i for found in whole.values() for i in found}
    admitted = await namespace_labels.items_admitted(org, items) if items else frozenset()
    return frozenset(i for i in ids if i not in whole or not admitted.issuperset(whole[i]))


async def served[R: Mapping[str, Any]](org: str, rows: Sequence[R]) -> list[R]:
    """`rows` without those whose labelled line the current request's check refuses: the
    events of one task, whose row's line the request was checked against already."""
    refused = await refused_sets(org, rows)
    return [r for r in rows if not (labelled(r) and _set_of(r) in refused)]


async def every_event[R: Mapping[str, Any]](events: list[R]) -> list[R]:
    """The events a read that serves none to a reader keeps (a check whether a task has its
    created event): every one."""
    return events


async def events_served[R: Mapping[str, Any]](org: str, events: Sequence[R]) -> list[R]:
    """A cursor read's `events`, of many tasks, that the current request is served:
    `served`, less those of a task whose row's labelled line its check refuses, a task
    its reads answer as missing, whatever line the event carries. A cursor moves past
    what its read leaves out and never reads it again, so item sets that cannot be read
    refuse the read, 503 `LabelStateUnavailable`, rather than their lines: the cursor stays
    where it was. With auth off, every event."""
    if not events or not settings.auth_actually_required():
        return list(events)
    tasks = await repo.task_line_sets(org, _task_keys(events))
    refused: frozenset[int] = frozenset()
    if ids := _labelled_sets(events) | set(tasks.values()):
        try:
            whole = await labels.whole_item_sets(org, ids)
        except Exception as e:  # any failure: unread sets refuse the read, not their lines
            raise LabelStateUnavailable() from e
        refused = await _refused_of(org, ids, whole)
    return [
        e
        for e in events
        if not (labelled(e) and _set_of(e) in refused)
        and tasks.get(canonical_task_id(e["task_id"])) not in refused
    ]


# What an event the `task.watch` stream frames without its line's texts carries in their
# place: each column's empty value.
_NO_EVENT_TEXT: Final[Mapping[str, str]] = MappingProxyType({"reason": "", "note": "", "patch": ""})


async def events_streamed[R: Mapping[str, Any]](org: str, events: Sequence[R]) -> list[R]:
    """`events_served` for the `task.watch` stream, which records no read: an event whose
    line's text the request would be served with items (a labelled line its check admits,
    a kept line it holds) comes with that line's texts empty, so no text drawn from an
    item leaves unrecorded, while the event still wakes the reader. `task.updates` and
    `task.history` serve the texts, and record them."""
    return [
        cast(R, {**e, **_NO_EVENT_TEXT}) if _set_of(e) and not private(e) else e
        for e in await events_served(org, events)
    ]


async def unlabelled[R: Mapping[str, Any]](org: str, events: Sequence[R]) -> list[R]:
    """`events` without the labelled lines and the events of a task whose row's line is
    labelled, for a reader no check can be run for (a webhook notice's receiver). A kept
    line stays: its state shows, and a notice holds no text."""
    if not events:
        return []
    tasks = await repo.task_line_sets(org, _task_keys(events))
    return [e for e in events if not labelled(e) and canonical_task_id(e["task_id"]) not in tasks]


def _task_keys(events: Iterable[Mapping[str, Any]]) -> list[tuple[str, str]]:
    """The (inbox, task id) of each task `events` are of, once each."""
    return sorted({(str(e["inbox"]), str(e["task_id"])) for e in events})


async def left_out(org: str, row: Mapping[str, Any]) -> bool:
    """Whether the current request is not served `row`: its line is labelled and refused."""
    return labelled(row) and bool(await refused_sets(org, (row,)))


async def listed[R: Mapping[str, Any]](
    org: str, read: Callable[[LeftOut], Awaitable[list[R]]]
) -> list[R]:
    """What `read` lists for the current request: read again, with the item sets its rows'
    refused lines carry left out, until a read holds no refused line, so a page is never
    short for a row the request is not served. Past `LIST_ROUNDS` reads, or
    `LINE_SETS_MAX` sets, every labelled line is left out."""
    left = NONE_LEFT_OUT
    for _ in range(LIST_ROUNDS):
        rows = await read(left)
        refused = await refused_sets(org, rows)
        if not refused:
            return rows
        sets = tuple(sorted({*left.sets, *refused}))
        if len(sets) > LINE_SETS_MAX:
            break
        left = LeftOut(sets)
    return await read(LeftOut(every=True))


async def pull_admitted(org: str, inbox: str) -> tuple[int, ...] | None:
    """The item sets whose labelled lines a pull under the Postgres authority may claim for
    the current request: those of the inbox's labelled todo lines its check admits, none
    past `LINE_SETS_MAX` sets, and None, every line, when no check runs (auth off).
    The claim takes no other labelled line, so one that reaches todo after this read (a
    reopen, the resume sweep) is left out, not claimed unchecked."""
    if not settings.auth_actually_required():
        return None
    sets = await pg_tasks.todo_line_sets(org, inbox)
    if len(sets) > LINE_SETS_MAX:
        return ()
    refused = await refused_sets(org, ({"item_set_id": i} for i in sets))
    return tuple(sorted(set(sets) - refused))


async def counts(
    org: str,
    *,
    namespace: str | None = None,
    inbox: str | None = None,
    me: Sequence[str] = (),
) -> list[InboxCountRow]:
    """`repo.inbox_counts` for the current request: less, per group, the labelled lines its
    check refuses, a group that holds no other row left out. The labelled lines are read
    after the count, per group and item set, or, past `LINE_SETS_MAX` pairs, by a second
    read of every labelled line of each group: a line stored between the two reads lowers
    the count, never shows in it unchecked. A kept line is counted: its state shows. With
    auth off no check runs, and the count is read alone."""
    scope: dict[str, Any] = {"namespace": namespace, "inbox": inbox, "me": me}
    rows = await repo.inbox_counts(org, **scope)
    if not rows or not settings.auth_actually_required():
        return rows
    pairs = await repo.labelled_counts(org, **scope)
    if not pairs:
        return rows
    if len(pairs) > LINE_SETS_MAX:
        refused_pairs = await repo.labelled_counts(org, **scope, per_set=False)
    else:
        refused = await refused_sets(org, pairs)
        refused_pairs = [p for p in pairs if p["item_set_id"] in refused]
    minus: dict[tuple[str, str, str, int], int] = {}
    for p in refused_pairs:
        group = (p["inbox"], p["status"], p["blocked_on"], int(p["for_me"]))
        minus[group] = minus.get(group, 0) + int(p["n"])
    out = []
    for r in rows:
        group = (r["inbox"], str(r["status"]), str(r.get("blocked_on") or ""), int(r["for_me"]))
        if (n := int(r["n"]) - minus.get(group, 0)) > 0:
            out.append(InboxCountRow(**{**r, "n": n}))
    return out


def _note_served(row: Mapping[str, Any], *texts: Any) -> None:
    """Note `row`'s item set as served when the request reads any of its line's `texts`, so
    the run's record takes the line's items as item reads, as a served memory row's are,
    and the reader's later writes carry them (`request_work.note_served_item_set`)."""
    if any(texts):
        request_work.note_served_item_set(_set_of(row))


def _hidden(text: str) -> str:
    """`text` as a reader of a line kept for another identity reads it: the placeholder,
    or '' for no text."""
    return KEPT_PRIVATE_TEXT if text else ""


def task_text(row: Mapping[str, Any], outcome: Any) -> tuple[str, Any]:
    """A task row's reason and outcome as the request reads them: for a line kept for
    another identity, the placeholder in place of each that holds text; any other line's
    item set is noted as served when either holds text (`_note_served`)."""
    reason = str(row.get("reason") or "")
    if not private(row):
        _note_served(row, reason, outcome)
        return reason, outcome
    return _hidden(reason), {"text": KEPT_PRIVATE_TEXT} if outcome else outcome


def event_text(row: Mapping[str, Any], patch: Any) -> tuple[str, str, Any]:
    """A task event's reason, note and patch as the request reads them: for a line kept
    for another identity, the placeholder in place of each text, and an empty patch; any
    other line's item set is noted as served when one of them holds text."""
    reason, note = str(row.get("reason") or ""), str(row.get("note") or "")
    if not private(row):
        _note_served(row, reason, note, patch)
        return reason, note, patch
    return _hidden(reason), _hidden(note), {}


def as_read(
    row: Mapping[str, Any],
    refused: frozenset[int],
    texts: Mapping[str, str],
    *,
    shown: Container[str] | None = None,
) -> dict[str, Any]:
    """`row` with its line's `texts` (`BOARD_TEXT`, `RUN_TEXT`, `INTENT_TEXT`,
    `CHECK_TEXT`) as the request reads them, over the item sets its check `refused`: each
    text's placeholder for a line kept for another identity, '' for a labelled line its
    check refuses. A text with nothing in it stays empty. A line whose text is served
    notes its item set (`_note_served`) for the texts the reply carries, `shown` (every
    one when None): a text the reply leaves out is no read."""
    out = dict(row)
    if private(row):
        kept = True
    elif labelled(row) and _set_of(row) in refused:
        kept = False
    else:
        _note_served(row, *(out.get(f) for f in texts if shown is None or f in shown))
        return out
    for field, placeholder in texts.items():
        if out.get(field):
            out[field] = placeholder if kept else ""
    return out


def board_row(row: Mapping[str, Any], refused: frozenset[int]) -> dict[str, Any]:
    """A run board row with `doing` and `last_action` as the request reads them."""
    return as_read(row, refused, BOARD_TEXT)


def note_read(row: Mapping[str, Any], text: Any) -> None:
    """Note the item set of `row`'s line, read by `as_read` with none of its texts
    `shown`, once the reply carries its `text`: none for a line kept for another identity,
    whose text reads as the placeholder."""
    if not private(row):
        _note_served(row, text)


async def lines_as_read[R: Mapping[str, Any]](
    org: str, rows: Sequence[R], texts: Mapping[str, str], *, shown: Container[str] | None = None
) -> list[R]:
    """`rows`, each with its line's `texts` as the request reads them (`as_read`, over the
    texts the reply carries, `shown`)."""
    refused = await refused_sets(org, rows)
    return [cast(R, as_read(r, refused, texts, shown=shown)) for r in rows]


# --- the line a write stores ----------------------------------------------------------------


def stored_line(row: Mapping[str, Any]) -> Line:
    """The line `row` stores, with no label: a write that leaves its text in place joins it."""
    return Line(_set_of(row), str(row.get("kept_person") or ""))


async def text_line(
    ctx: Callable[[], labels.WriteContext],
    row: Mapping[str, Any],
    written: Mapping[str, bool],
    *,
    left: bool,
) -> Line | None:
    """The line a write's texts are stored with over `row`, whose line covers them: None
    when it writes none of them (`written`, each with whether it holds text), and the row
    keeps its line. A text the write leaves in place (`left`) keeps the row's line, which
    joins the written texts' own (`labels.line_label` over `ctx()`); a write that clears
    every text it writes stores the line of what is left."""
    if not written:
        return None
    stored = stored_line(row) if left else NO_LINE
    if not any(written.values()):
        return stored
    return await labels.line_label(ctx(), stored=stored)


def line_answer(*lines: Line | None) -> dict[str, Any]:
    """The answer parts of a write that stored `lines`, as a memory write answers them:
    `applied`, `withheld` and `withheld_from_readers` of the first line its reads settled
    or that a write which drew on no item joined (`Line.left`, how that line stores its
    text); all null when there is none."""
    line = next((x for x in lines if x is not None and (x.label or x.left)), None)
    if line is not None and line.left is not None:
        return {"applied": None, "withheld": line.left, "withheld_from_readers": None}
    label = line.label if line is not None else None
    return {"applied": labels.per_item_applied([label]), **labels.per_item_fields(label)}
