"""Task and run board lines drawn from per-item reads, as each request reads them.

A task's outcome and reason, a task event's note, reason and patch, and a run's `doing`
and `last_action` are one line, stored with the per-item outcome of the write that made
it (`labels.line_label`): `item_set_id` (0 for none) and `kept_person`. A kept line
serves its text to its holder alone and `label_scope.KEPT_PRIVATE_TEXT` to every other
reader, who still sees the row's state. A labelled line (`kept_person` '') is served
only to a request every item's list admits: a task or event whose line its check
refuses is not served, listed or counted, and a run board line's text reads as ''.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from typing import Any, Final

from server.auth import namespace_labels
from server.core.error_summary import error_summary
from server.core.label_scope import KEPT_PRIVATE_TEXT
from server.core.logging_config import log_value
from server.memory.app import labels
from server.settings import settings
from server.tasks.store import pg_tasks
from server.tasks.store import repo as repo
from server.tasks.store.rows import NONE_LEFT_OUT, TASK_COUNT_SETS_MAX, InboxCountRow, LeftOut

log = logging.getLogger(__name__)

# How often a list is read again with the lines its last read refused left out before it
# leaves out every labelled line: each read leaves out at least one more item set.
LIST_ROUNDS: Final = 3  # not a setting: a bound on statements, not a policy

# A task's text fields as a line kept for another identity reads.
PRIVATE_FIELDS: Final[dict[str, Any]] = {
    "reason": KEPT_PRIVATE_TEXT,
    "outcome": {"text": KEPT_PRIVATE_TEXT},
}
# The text fields of a run board line.
_BOARD_TEXT: Final = ("doing", "last_action")


def _set_of(row: Mapping[str, Any]) -> int:
    return int(row.get("item_set_id") or 0)


def labelled(row: Mapping[str, Any]) -> bool:
    """Whether `row`'s line is labelled: it carries items and no holder."""
    return bool(_set_of(row)) and not row.get("kept_person")


def private(row: Mapping[str, Any]) -> bool:
    """Whether `row`'s line is kept for another identity than the request's."""
    holder = str(row.get("kept_person") or "")
    return bool(holder) and bool(_set_of(row)) and not labels.holds_line(holder)


async def refused_sets(org: str, rows: Iterable[Mapping[str, Any]]) -> frozenset[int]:
    """The item sets of `rows`' labelled lines that the current request's check refuses:
    those with an item whose list does not admit it, and those whose items cannot be read
    or that hold none (a set a purge retired). Every request reads them with auth off."""
    ids = {_set_of(r) for r in rows if labelled(r)}
    if not ids or not settings.auth_actually_required():
        return frozenset()
    try:
        sets = await namespace_labels.item_sets(org, ids)
    except Exception as e:  # noqa: BLE001 — a line whose items cannot be read is served to no one
        log.warning("task line item sets of org %s not read: %s", log_value(org), error_summary(e))
        return frozenset(ids)
    items = {i for found in sets.values() for i in found}
    admitted = await namespace_labels.items_admitted(org, items) if items else frozenset()
    return frozenset(i for i in ids if not sets.get(i) or not set(sets[i]) <= admitted)


async def served[R: Mapping[str, Any]](org: str, rows: Sequence[R]) -> list[R]:
    """`rows` without those whose labelled line the current request's check refuses."""
    refused = await refused_sets(org, rows)
    return [r for r in rows if not (labelled(r) and _set_of(r) in refused)]


async def unlabelled[R: Mapping[str, Any]](rows: Sequence[R]) -> list[R]:
    """`rows` without the labelled lines, for a reader no check can be run for (a webhook
    notice's receiver). A kept line stays: its state shows, and a notice holds no text."""
    return [r for r in rows if not labelled(r)]


async def left_out(org: str, row: Mapping[str, Any]) -> bool:
    """Whether the current request is not served `row`: its line is labelled and refused."""
    return labelled(row) and bool(await refused_sets(org, (row,)))


async def listed[R: Mapping[str, Any]](
    org: str, read: Callable[[LeftOut], Awaitable[list[R]]]
) -> list[R]:
    """What `read` lists for the current request: read again, with the item sets its rows'
    refused lines carry left out, until a read holds no refused line, so a page is never
    short for a row the request is not served. Past `LIST_ROUNDS` reads, or
    `TASK_COUNT_SETS_MAX` sets, every labelled line is left out."""
    left = NONE_LEFT_OUT
    for _ in range(LIST_ROUNDS):
        rows = await read(left)
        refused = await refused_sets(org, rows)
        if not refused:
            return rows
        sets = tuple(sorted({*left.sets, *refused}))
        if len(sets) > TASK_COUNT_SETS_MAX:
            break
        left = LeftOut(sets)
    return await read(LeftOut(every=True))


async def pull_left_out(org: str, inbox: str) -> LeftOut:
    """What a pull under the Postgres authority leaves out for the current request: the
    item sets of the inbox's labelled todo lines its check refuses, or every labelled line
    past `TASK_COUNT_SETS_MAX` sets."""
    if not settings.auth_actually_required():
        return NONE_LEFT_OUT
    sets = await pg_tasks.todo_line_sets(org, inbox)
    if len(sets) > TASK_COUNT_SETS_MAX:
        return LeftOut(every=True)
    return LeftOut(tuple(sorted(await refused_sets(org, ({"item_set_id": i} for i in sets)))))


async def counted(
    org: str,
    rows: list[InboxCountRow],
    *,
    namespace: str | None = None,
    inbox: str | None = None,
    me: Sequence[str] = (),
) -> list[InboxCountRow]:
    """`rows` (`repo.inbox_counts`) less, per group, the labelled lines the current
    request's check refuses, a group that holds no other row left out: one read of the
    labelled lines per group and item set, or, past `TASK_COUNT_SETS_MAX` pairs, every
    labelled line of each group. A kept line is counted: its state shows."""
    if not rows or not settings.auth_actually_required():
        return rows
    scope: dict[str, Any] = {"namespace": namespace, "inbox": inbox, "me": me}
    pairs = await repo.labelled_counts(org, **scope)
    if not pairs:
        return rows
    if len(pairs) > TASK_COUNT_SETS_MAX:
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


def task_text(row: Mapping[str, Any], outcome: Any) -> tuple[str, Any]:
    """A task row's reason and outcome as the request reads them: the placeholder for a
    line kept for another identity."""
    if private(row):
        return PRIVATE_FIELDS["reason"], PRIVATE_FIELDS["outcome"]
    return str(row.get("reason") or ""), outcome


def event_text(row: Mapping[str, Any], patch: Any) -> tuple[str, str, Any]:
    """A task event's reason, note and patch as the request reads them: the placeholder
    for a line kept for another identity, whose patch reads as empty."""
    if private(row):
        return KEPT_PRIVATE_TEXT, KEPT_PRIVATE_TEXT, {}
    return str(row.get("reason") or ""), str(row.get("note") or ""), patch


def board_row(row: Mapping[str, Any], refused: frozenset[int]) -> dict[str, Any]:
    """A run board row with its line's text as the request reads it: the placeholder for
    a line kept for another identity, '' for a labelled line its check refuses."""
    out = dict(row)
    if private(row):
        texts = KEPT_PRIVATE_TEXT
    elif labelled(row) and _set_of(row) in refused:
        texts = ""
    else:
        return out
    for c in _BOARD_TEXT:
        if out.get(c):
            out[c] = texts
    return out
