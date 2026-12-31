"""memory.set's `older`: the earlier notes near a new one, so that an agent that never searched
can put right the ones its note makes untrue. Which of them those are is the agent's to judge.

The rows are read by key with no scope of the read's own (`memory_rows_by_identity_keys`), so
the label check of `_read` and every condition of `pick` are what keeps a note the caller may
not read, or could not rightly change, out of the answer. The read is handed the scope of that
check, which decides the request's store figures (`judged_under`)."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta
from typing import Any, Final

from server.auth import reach as audience
from server.auth.context import current_auth
from server.core import label_scope
from server.core.ch import NoRoom, pool_has_room, query_step_tag, stops_when_cut
from server.core.datetimes import naive_utc_now, to_naive_utc
from server.identity.app.request_scope import request_scope
from server.identity.domain.read_scope import row_in_read_scope
from server.memory.api.models_common import OlderNote
from server.memory.api.models_crud import MemorySetInput, MemorySetOutput
from server.memory.app import read_receipts, receipt_commit
from server.memory.app.embedder_calibration import (
    effective_abstain_threshold,
    resolve_calibration,
)
from server.memory.app.provenance import others_writer
from server.memory.app.sensitivity_level import decoded_text, detect_level
from server.memory.domain import fact_scope, lock, memory_stage, protection
from server.memory.domain.conflicts import conflict_date
from server.memory.domain.provenance import copied_of
from server.memory.domain.sensitivity import HIGH
from server.memory.domain.session_brief_render import one_line
from server.memory.store.reads import memory_rows_by_identity_keys
from server.memory.store.rows import MemoryRow, served_now
from server.observability import degradations
from server.settings import settings

log = logging.getLogger(__name__)

# Other types have ops of their own to end them.
TYPES: Final = frozenset({"semantic", "preference"})
READ_KEYS: Final = 20  # not a setting: the nearest candidates whose rows are read
READ_S: Final = 0.3  # not a setting: what the read may add to an answer
MIN_AGE: Final = timedelta(hours=1)  # notes of the task at hand would fill the list
EXCERPT_CHARS: Final = 160

LEAD: Final = "`older`: earlier notes near this one; most still hold."
OWN: Final = (
    "Only if the user or a source you read said the change that ends one: memory.get it, then "
    "memory.update that key with its content_sha256 as `if_match_sha256` and, as `value`, the "
    "text you just saved, word for word. If the note also says something that still holds, send "
    "only that part instead; never mix the two. Tell the user which note you replaced. If the "
    "end is only your conclusion, ask the user or leave it."
)
OTHERS: Final = (
    "One with `by` is someone else's: never change it; if this note ends it, tell the user."
)


def wanted(input: MemorySetInput) -> bool:
    """Whether the call asks for the list and may be shown it; the rest `beside` decides."""
    return (
        input.wait_for_verdict
        and settings.memory_set_older_max > 0
        and not (input.private or input.dry_run or input.proposed)
        and input.memory_type in TYPES
        and isinstance(input.value, str)
        and settings.policy_mode == "off"  # history rules judge searches, and this is one
        and not audience.narrowed()
        # Such a read stores its receipts before the reply, and a write only queues them.
        and not receipt_commit.receipt_required(current_auth())
    )


def _dated(row: MemoryRow) -> datetime:
    return to_naive_utc(row.valid_at or row.updated_at or row.created_at)


async def pick(
    rows: Sequence[MemoryRow], new: Mapping[str, Any], *, now: datetime, limit: int
) -> list[MemoryRow]:
    """Those of `rows`, nearest first, that the writer of `new` could rightly change, at most
    `limit`."""
    scope = request_scope()
    key = fact_scope.scope_key(new["tags"], new["session_id"])
    dated = to_naive_utc(conflict_date(new["valid_at"], new["valid_to"]) or now)
    fit = (
        row
        for row in rows
        if row.namespace == new["namespace"]
        and row.user_id == new["user_id"]
        and row_in_read_scope(scope, row.user_id, row.session_id)
        and fact_scope.scope_key(row.tags, row.session_id) == key
        and fact_scope.covers_repositories(new["tags"], row.tags)
        and fact_scope.covers_repositories(row.tags, new["tags"])
        and row.memory_type == new["memory_type"]
        and isinstance(row.value, str)
        and row.sensitivity != HIGH
        and served_now(row)
        and row.valid_to is None  # a planned end too: each save would ask again
        and memory_stage.row_stage(row) != "undecided"
        and not (row.pinned or protection.is_protected(row) or lock.effective_mode(row))
        and to_naive_utc(row.updated_at or row.created_at) <= now - MIN_AGE
        and _dated(row) <= dated
    )
    kept: list[MemoryRow] = []
    chars = 0  # read so far, so that long values give the loop its turns
    for row in fit:
        if len(kept) >= limit:
            break
        # Last, as its cost grows with the text; a row stored unlabelled can hold a secret.
        text = await decoded_text(row.value)
        if await detect_level(text, read_before=chars) != HIGH:
            kept.append(row)
        chars += len(text)
    return kept


async def _read(input: MemorySetInput, new: Mapping[str, Any], near: list[Any]) -> list[MemoryRow]:
    if not pool_has_room(1):
        raise NoRoom("no free ClickHouse pool slot")
    calibration = await resolve_calibration(input.org, input.namespace)
    floor = effective_abstain_threshold(settings.memory_search_abstain_threshold, calibration)
    keys = [(input.org, *ident) for ident, similarity in near[:READ_KEYS] if similarity >= floor]
    if not keys:
        return []
    label = await label_scope.scope(input.org, [input.namespace])
    with query_step_tag("older_notes"):
        held = await memory_rows_by_identity_keys(keys, judged_under=label)
    rows = [held[k] for k in keys if k in held and label_scope.admits(held[k], label)]
    return await pick(rows, new, now=naive_utc_now(), limit=settings.memory_set_older_max)


async def beside(input: MemorySetInput, out: MemorySetOutput, near: list[Any]) -> MemorySetOutput:
    """`out` with the notes among `near`, the candidates its verdict read, and what to do."""
    new = out._row
    if (
        not new
        or out.next
        or out.conflict_verdict != "clear"
        or out.status != "active"
        or new["namespace"] != input.namespace
        or new["memory_type"] not in TYPES  # a classifier may have changed it
        or new["source_class"] != "asserted"
        or memory_stage.row_ended(new)
        or memory_stage.row_stage(new) == "undecided"
    ):
        return out
    try:
        with stops_when_cut():
            rows = await asyncio.wait_for(_read(input, new, near), READ_S)
    except Exception as e:  # noqa: BLE001 — the save stands without the list
        log.warning("memory.set: the earlier notes were not read: %s", type(e).__name__)
        degradations.partial("memory.set", "older_unread", e)
        out.degraded = degradations.current()
        return out
    if not rows:
        return out
    for row in rows:
        read_receipts.note_row(row)
    out.older = [
        OlderNote(
            memory_key=row.memory_key,
            excerpt=one_line(row.value, EXCERPT_CHARS),
            stated=_dated(row).date().isoformat(),
            by=others_writer(row.actor),
            source_class=copied_of(row.source_class),
        )
        for row in rows
    ]
    theirs = [note for note in out.older if note.by]
    own = len(theirs) < len(out.older)
    out.next = " ".join([LEAD, *([OWN] if own else []), *([OTHERS] if theirs else [])])
    return out
