"""Task and run board lines drawn from per-item reads, as each request reads them.

A task's outcome and reason, a task event's note, reason and patch, and a run's `doing`
and `last_action` are one line, stored with the per-item outcome of the write that made
it (`labels.line_label`): `item_set_id` (0 for none) and `kept_person`. A kept line
serves its text to its holder alone and `label_scope.KEPT_PRIVATE_TEXT` to every other
reader, who still sees the row's state. A labelled line (`kept_person` '') is served
only to a request every item's list admits: a task or event whose line its check
refuses is not served, listed or counted, and a run board line's text reads as ''.

A question is its own line: a kept question names its `readers`, its person and its
poster, and is served, listed and counted to them alone, with every event it logs; a
labelled one is left out as a labelled line is. An answer kept for another identity than
the question's, and one whose items the request's check refuses, read as answered
privately (`question_outcome`); the question itself stays served.
"""

from __future__ import annotations

import dataclasses
import json
import logging
from collections.abc import Awaitable, Callable, Collection, Iterable, Mapping, Sequence
from typing import Any, Final

from server.auth import namespace_labels
from server.auth.context import current_auth
from server.core.error_summary import error_summary
from server.core.label_scope import KEPT_PRIVATE_TEXT
from server.core.logging_config import log_value
from server.memory.app import labels
from server.settings import settings
from server.tasks.domain.questions import ANSWER_SET, KEPT_FOR, PRIVATE_ANSWER, is_question
from server.tasks.store import pg_tasks
from server.tasks.store import repo as repo
from server.tasks.store.rows import (
    NONE_LEFT_OUT,
    TASK_COUNT_SETS_MAX,
    InboxCountRow,
    LeftOut,
    OpenCountRow,
)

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
# How a question's readers name its poster, apart from a person or writer identity.
POSTER_PREFIX: Final = "sub:"


def _set_of(row: Mapping[str, Any]) -> int:
    return int(row.get("item_set_id") or 0)


def labelled(row: Mapping[str, Any]) -> bool:
    """Whether `row`'s line is labelled: it carries items and no holder."""
    return bool(_set_of(row)) and not row.get("kept_person")


def poster_reader(subject: str) -> str:
    """How a question's readers name the token subject that asked it."""
    return f"{POSTER_PREFIX}{subject}"


def identities() -> tuple[str, ...] | None:
    """The identities a question's readers name the current request by: those it holds a
    kept line by (`labels.line_holders`) and its token subject (`poster_reader`); None with
    auth off, when every row is read."""
    held = labels.line_holders()
    if held is None:
        return None
    auth = current_auth()
    subject = str(auth.subject) if auth is not None and auth.subject else ""
    return (*held, poster_reader(subject)) if subject else held


def reading() -> LeftOut:
    """What every read of the current request leaves out by readers: the rows whose
    readers name none of its identities."""
    mine = identities()
    return NONE_LEFT_OUT if mine is None else LeftOut(readers=mine)


def reads(row: Mapping[str, Any]) -> bool:
    """Whether the current request is served `row` by its readers: a row with none is
    every reader's."""
    names = row.get("readers")
    if not names:
        return True
    mine = identities()
    return mine is None or not set(names).isdisjoint(mine)


def private(row: Mapping[str, Any]) -> bool:
    """Whether `row`'s line is kept for another identity than the request's. A row with
    readers is private to the identities it does not name, so to every request it serves
    its line's text whole."""
    holder = str(row.get("kept_person") or "")
    if not (holder and _set_of(row)):
        return False
    if row.get("readers"):
        return not reads(row)
    return not labels.holds_line(holder)


def kept_for_you(row: Mapping[str, Any]) -> bool:
    """Whether `row`'s line is kept for an identity the current request holds lines by
    (`labels.line_holders`); never with auth off, when no request has an identity."""
    holder = str(row.get("kept_person") or "")
    if not (holder and _set_of(row)):
        return False
    return holder in (labels.line_holders() or ())


def question_outcome(
    row: Mapping[str, Any], outcome: Any, admitted: Collection[int] = frozenset()
) -> Any:
    """A question's outcome as the current request reads it. An answer kept for another
    identity than the request's, and one whose item set (`ANSWER_SET`) is not in
    `admitted` (`admitted_answers`), read as answered privately, with no choice, text, note
    or time; every other outcome as stored, without the answer's item set; every other
    task's as stored."""
    if not (is_question(row) and isinstance(outcome, dict)):
        return outcome
    holder = str(outcome.get(KEPT_FOR) or "")
    answer = int(outcome.get(ANSWER_SET) or 0)
    if holder:
        served = labels.holds_line(holder)
    else:
        served = not answer or answer in admitted
    if not served:
        return dict(PRIVATE_ANSWER)
    return {k: v for k, v in outcome.items() if k != ANSWER_SET} if answer else outcome


def answer_set(row: Mapping[str, Any]) -> int:
    """The item set `row`'s answer names (`ANSWER_SET`) for a reader's check to decide: 0
    for none, for an answer kept for an identity (`KEPT_FOR`), which `question_outcome`
    serves to that identity alone, and for a task that is no question."""
    outcome = row.get("outcome")
    if not is_question(row) or not outcome:
        return 0
    if isinstance(outcome, str):
        if ANSWER_SET not in outcome:
            return 0
        outcome = json.loads(outcome)
    return 0 if outcome.get(KEPT_FOR) else int(outcome.get(ANSWER_SET) or 0)


async def admitted_answers(org: str, rows: Iterable[Mapping[str, Any]]) -> frozenset[int]:
    """The item sets of `rows`' answers (`answer_set`) the current request's check admits,
    which `question_outcome` serves: one read of the sets for every row."""
    ids = {s for r in rows if (s := answer_set(r))}
    if not ids:
        return frozenset()
    return frozenset(ids - await refused_sets(org, ({"item_set_id": i} for i in ids)))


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
    """`rows` without those whose readers leave the current request out, and those whose
    labelled line its check refuses."""
    rows = [r for r in rows if reads(r)]
    refused = await refused_sets(org, rows)
    return [r for r in rows if not (labelled(r) and _set_of(r) in refused)]


async def unlabelled[R: Mapping[str, Any]](rows: Sequence[R]) -> list[R]:
    """`rows` without the labelled lines and the rows with readers, for a reader no check
    can be run for (a webhook notice's receiver). A kept line stays: its state shows, and
    a notice holds no text."""
    return [r for r in rows if not (labelled(r) or r.get("readers"))]


async def left_out(org: str, row: Mapping[str, Any]) -> bool:
    """Whether the current request is not served `row`: its readers leave the request out,
    or its line is labelled and refused."""
    if not reads(row):
        return True
    return labelled(row) and bool(await refused_sets(org, (row,)))


async def listed[R: Mapping[str, Any]](
    org: str, read: Callable[[LeftOut], Awaitable[list[R]]]
) -> list[R]:
    """What `read` lists for the current request: read again, with the item sets its rows'
    refused lines carry left out, until a read holds no refused line, so a page is never
    short for a row the request is not served. Past `LIST_ROUNDS` reads, or
    `TASK_COUNT_SETS_MAX` sets, every labelled line is left out. Every read leaves out
    the rows whose readers leave the request out (`reading`)."""
    left = reading()
    for _ in range(LIST_ROUNDS):
        rows = await read(left)
        refused = await refused_sets(org, rows)
        if not refused:
            return rows
        sets = tuple(sorted({*left.sets, *refused}))
        if len(sets) > TASK_COUNT_SETS_MAX:
            break
        left = dataclasses.replace(left, sets=sets)
    return await read(dataclasses.replace(left, sets=(), every=True))


async def sets_left_out(org: str, line_sets: Callable[[], Awaitable[list[int]]]) -> LeftOut:
    """What a read that counts or claims rows leaves out for the current request: the
    rows whose readers leave it out, and of the item sets of the labelled lines it reaches
    (`line_sets`, at most `TASK_COUNT_SETS_MAX` + 1) those its check refuses, or every
    labelled line past `TASK_COUNT_SETS_MAX` sets. With auth off nothing is left out, and
    the sets are not read."""
    left = reading()
    if left.readers is None:
        return left
    sets = await line_sets()
    if len(sets) > TASK_COUNT_SETS_MAX:
        return dataclasses.replace(left, every=True)
    refused = await refused_sets(org, ({"item_set_id": i} for i in sets))
    return dataclasses.replace(left, sets=tuple(sorted(refused)))


async def pull_left_out(org: str, inbox: str) -> LeftOut:
    """What a pull under the Postgres authority leaves out (`sets_left_out`), of the
    inbox's labelled todo lines."""
    return await sets_left_out(org, lambda: pg_tasks.todo_line_sets(org, inbox))


async def counted(
    org: str,
    rows: list[InboxCountRow],
    *,
    namespace: str | None = None,
    inbox: str | None = None,
    me: Sequence[str] = (),
) -> list[InboxCountRow]:
    """`rows` (`repo.inbox_counts`) less, per group, the rows whose readers leave the
    current request out and the labelled lines its check refuses, a group that holds no
    other row left out: one read of those rows per group and item set, or, past
    `TASK_COUNT_SETS_MAX` pairs, of every labelled line of each group. A kept line is
    counted: its state shows."""
    mine = identities()
    if not rows or mine is None:
        return rows
    scope: dict[str, Any] = {"namespace": namespace, "inbox": inbox, "me": me, "readers": mine}
    pairs = await repo.labelled_counts(org, **scope)
    if not pairs:
        return rows
    if len(pairs) > TASK_COUNT_SETS_MAX:
        refused_pairs = await repo.labelled_counts(org, **scope, per_set=False)
    else:
        refused = await refused_sets(org, [p for p in pairs if not p["hidden"]])
        refused_pairs = [p for p in pairs if p["hidden"] or p["item_set_id"] in refused]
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


async def counted_groups(org: str, rows: Sequence[OpenCountRow]) -> list[OpenCountRow]:
    """Runs' open question counts (`questions.open_counts_by_run`), one row per run,
    namespace and `line_set` (the item set of its labelled questions; a run holds at most
    six open questions, so few sets), less the rows whose set the current request's check
    refuses, folded to one row per run and namespace: `n` summed, the other fields the
    oldest row's."""
    refused = await refused_sets(org, ({"item_set_id": _line_set(r)} for r in rows))
    out: dict[tuple[str, str, str], OpenCountRow] = {}
    for r in rows:
        if _line_set(r) in refused:
            continue
        key = (r["run_ns"], r["rid"], r["namespace"])
        held = out.get(key)
        oldest = r if held is None or _age(r) < _age(held) else held
        n = int(r["n"]) + (int(held["n"]) if held is not None else 0)
        out[key] = OpenCountRow(
            run_ns=oldest["run_ns"],
            rid=oldest["rid"],
            namespace=oldest["namespace"],
            n=n,
            oldest=oldest["oldest"],
            oldest_q=oldest["oldest_q"],
        )
    return list(out.values())


def _line_set(row: OpenCountRow) -> int:
    return int(row.get("line_set") or 0)


def _age(row: OpenCountRow) -> tuple[Any, ...]:
    return (row["oldest"], tuple(row["oldest_q"]))


def row_line(row: Mapping[str, Any]) -> labels.Line:
    """The line `row` is stored with."""
    return labels.Line(
        _set_of(row), str(row.get("kept_person") or ""), readers=tuple(row.get("readers") or ())
    )


def task_text(
    row: Mapping[str, Any], outcome: Any, admitted: Collection[int] = frozenset()
) -> tuple[str, Any]:
    """A task row's reason and outcome as the request reads them: the placeholder for a
    line kept for another identity, and a question's answer as `question_outcome` reads
    it with the answer sets `admitted`."""
    if private(row):
        return PRIVATE_FIELDS["reason"], PRIVATE_FIELDS["outcome"]
    return str(row.get("reason") or ""), question_outcome(row, outcome, admitted)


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
