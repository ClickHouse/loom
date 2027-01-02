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

A question is its own line, over its title and brief too (`QUESTION_TEXT`): a kept
question names its `readers`, its person and its poster, and is served, listed and counted
to them alone, with every event it logs; a labelled one is left out as a labelled line is.
An answer kept for another identity than the request's, and one whose items the request's
check refuses, read as answered privately (`question_outcome`); the question itself stays
served. An answer served whole notes the item set it names, or the row's, whose line it is
held under.
"""

from __future__ import annotations

import dataclasses
import json
import logging
from collections.abc import Awaitable, Callable, Collection, Container, Iterable, Mapping, Sequence
from datetime import datetime
from types import MappingProxyType
from typing import Any, Final, cast

from server.auth import namespace_labels, reach
from server.auth.context import current_auth
from server.auth.namespace_labels import LabelStateUnavailable
from server.core import request_work
from server.core.error_summary import error_summary
from server.core.label_scope import KEPT_PRIVATE_TEXT, ItemRef
from server.core.logging_config import log_value
from server.core.principals import subject_in
from server.memory.app import labels
from server.memory.app.labels import NO_LINE, Line
from server.settings import settings
from server.tasks.domain.questions import (
    ANSWER_SET,
    KEPT_FOR,
    PRIVATE_ANSWER,
    held_answer,
    is_question,
)
from server.tasks.domain.run_summary import summary_json
from server.tasks.store import repo as repo
from server.tasks.store.rows import (
    LINE_SETS_MAX,
    NONE_LEFT_OUT,
    InboxCountRow,
    LabelledCountRow,
    LeftOut,
    OpenCountRow,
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
# How a question's readers name its poster, apart from a person or writer identity.
POSTER_PREFIX: Final = "sub:"
# A question's texts beside a task's reason and outcome: a question is its own line.
QUESTION_TEXT: Final = ("title", "brief")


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
    kept line by (`labels.line_holders`) and its token subject as it is in the request's
    org (`poster_reader`, `subject_in`); None with auth off, when every row is read."""
    held = labels.line_holders()
    if held is None:
        return None
    auth = current_auth()
    if auth is None or not auth.subject:
        return held
    return (*held, poster_reader(subject_in(auth, reach.org_of(auth))))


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
    or time; every other outcome as stored, without the answer's item set, an answer kept
    on the question (`held_answer`) noting that set as served, or the row's, whose line it
    is held under; every other task's as stored."""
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
    if held_answer(outcome):
        request_work.note_served_item_set(answer or _set_of(row))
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
    """`rows` without those whose readers leave the current request out, and those whose
    labelled line its check refuses: the events of one task, whose row's line the request
    was checked against already."""
    rows = [r for r in rows if reads(r)]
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
    events = [e for e in events if reads(e)]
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
    """`events` without the labelled lines, the events with readers and the events of a
    task whose row's line is labelled, for a reader no check can be run for (a webhook
    notice's receiver). A kept line stays: its state shows, and a notice holds no text."""
    if not events:
        return []
    tasks = await repo.task_line_sets(org, _task_keys(events))
    return [
        e
        for e in events
        if not (labelled(e) or e.get("readers")) and canonical_task_id(e["task_id"]) not in tasks
    ]


def _task_keys(events: Iterable[Mapping[str, Any]]) -> list[tuple[str, str]]:
    """The (inbox, task id) of each task `events` are of, once each."""
    return sorted({(str(e["inbox"]), str(e["task_id"])) for e in events})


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
    `LINE_SETS_MAX` sets, every labelled line is left out. Every read leaves out the rows
    whose readers leave the request out (`reading`)."""
    left = reading()
    for _ in range(LIST_ROUNDS):
        rows = await read(left)
        refused = await refused_sets(org, rows)
        if not refused:
            return rows
        sets = tuple(sorted({*left.sets, *refused}))
        if len(sets) > LINE_SETS_MAX:
            break
        left = dataclasses.replace(left, sets=sets)
    return await read(dataclasses.replace(left, sets=(), every=True))


async def sets_left_out(org: str, line_sets: Callable[[], Awaitable[list[int]]]) -> LeftOut:
    """What a read that counts rows leaves out for the current request: the rows whose
    readers leave it out, and of the item sets of the labelled lines it reaches
    (`line_sets`, at most `LINE_SETS_MAX` + 1) those its check refuses, or every labelled
    line past `LINE_SETS_MAX` sets. With auth off nothing is left out, and the sets are
    not read."""
    left = reading()
    if left.readers is None:
        return left
    sets = await line_sets()
    if len(sets) > LINE_SETS_MAX:
        return dataclasses.replace(left, every=True)
    refused = await refused_sets(org, ({"item_set_id": i} for i in sets))
    return dataclasses.replace(left, sets=tuple(sorted(refused)))


async def admitted_lines(org: str, inbox: str, status: str) -> tuple[int, ...] | None:
    """The item sets whose labelled lines of the inbox's `status` tasks a read may take for
    the current request: those its check admits (`repo.line_sets`), none past
    `LINE_SETS_MAX` sets, and None, every line, when no check runs (auth off). The read
    takes no other labelled line, so one that reaches `status` after this read (a reopen,
    the resume sweep) is left out, not taken unchecked: the Postgres pull's claim of todo
    lines, and the triage count of an empty pull's note."""
    if not settings.auth_actually_required():
        return None
    sets = await repo.line_sets(org, inbox, status)
    if len(sets) > LINE_SETS_MAX:
        return ()
    refused = await refused_sets(org, ({"item_set_id": i} for i in sets))
    return tuple(sorted(set(sets) - refused))


async def triage_waiting(org: str, inbox: str) -> int:
    """How many of the inbox's tasks in triage the current request is served, for an empty
    pull's note: those whose readers admit it, less the labelled lines of every item set
    its check did not admit (`admitted_lines`)."""
    admitted = await admitted_lines(org, inbox, "triage")
    return await repo.triage_waiting(org, inbox, readers=identities(), admitted=admitted)


async def counts(
    org: str,
    *,
    namespace: str | None = None,
    inbox: str | None = None,
    me: Sequence[str] = (),
) -> list[InboxCountRow]:
    """`repo.inbox_counts` for the current request: less, per group, the rows whose readers
    leave it out and the labelled lines its check refuses, a group that holds no other row
    left out. Those rows are read after the count, per group and item set, or, past
    `LINE_SETS_MAX` pairs, by a second read of every labelled line of each group: a line
    stored between the two reads lowers the count, never shows in it unchecked. A group's
    `oldest` is the older of the count's, over its rows whose readers admit the request
    less every labelled line, and that of its labelled lines of each item set the check
    admitted (none past the bound). Neither takes a row the request is not served,
    whatever moves between the two reads. A kept line is counted: its state shows. With
    auth off no check runs, and the count is read alone."""
    scope: dict[str, Any] = {"namespace": namespace, "inbox": inbox, "me": me}
    mine = identities()
    rows = await repo.inbox_counts(org, **scope, readers=mine)
    if not rows or mine is None:
        return rows
    pairs = await repo.labelled_counts(org, **scope, readers=mine)
    if not pairs:
        return rows
    admitted: list[LabelledCountRow] = []
    if len(pairs) > LINE_SETS_MAX:
        refused_pairs = await repo.labelled_counts(org, **scope, readers=mine, per_set=False)
    else:
        refused = await refused_sets(org, [p for p in pairs if not p["hidden"]])
        refused_pairs = [p for p in pairs if p["hidden"] or p["item_set_id"] in refused]
        admitted = [p for p in pairs if not (p["hidden"] or p["item_set_id"] in refused)]
    minus: dict[tuple[str, str, str, int], int] = {}
    for p in refused_pairs:
        group = _group(p)
        minus[group] = minus.get(group, 0) + int(p["n"])
    oldest = {_group(r): r.get("oldest") for r in rows}
    for p in admitted:
        group = _group(p)
        oldest[group] = _older(oldest.get(group), p["oldest"])
    out = []
    for r in rows:
        group = _group(r)
        if (n := int(r["n"]) - minus.get(group, 0)) > 0:
            out.append(InboxCountRow(**{**r, "n": n, "oldest": oldest[group]}))
    return out


def _older(one: datetime | None, other: datetime | None) -> datetime | None:
    """The older of two times, either of which may be missing."""
    if one is None or (other is not None and other < one):
        return other
    return one


def _group(row: Mapping[str, Any]) -> tuple[str, str, str, int]:
    """The (inbox, status, blocked_on, for_me) group of a count's row."""
    return (
        str(row["inbox"]),
        str(row["status"]),
        str(row.get("blocked_on") or ""),
        int(row["for_me"]),
    )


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


def task_text(
    row: Mapping[str, Any], outcome: Any, admitted: Collection[int] = frozenset()
) -> tuple[str, Any]:
    """A task row's reason and outcome as the request reads them: for a line kept for
    another identity, the placeholder in place of each that holds text; a question's
    answer as `question_outcome` reads it with the answer sets `admitted`; any other
    line's item set is noted as served when either holds text, or, for a question, the
    row's title or brief (`QUESTION_TEXT`, those of them the row was read with)."""
    reason = str(row.get("reason") or "")
    if not private(row):
        outcome = question_outcome(row, outcome, admitted)
        asked = [row.get(f) for f in QUESTION_TEXT] if is_question(row) else []
        _note_served(row, reason, outcome, *asked)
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
