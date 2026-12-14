"""The audit log's record of its own retention changes, which `loom restore-carry export`
reads to tell from when the log holds every row.

A merge drops an audit row past the delete retention its table's TTL carries then, so
after a longer one is installed the log still lacks what the shorter one dropped. The
store keeps no history of its TTL, so the retention reconcile pass writes one: before an
ALTER that changes the audit log's delete retention, an `issued` row of
`retention.audit_log_ttl` with the days it carried and the days it gets, and once a pass
sees the TTL carry them, a `landed` row. An `issued` row that cannot be written holds
the ALTER to the next pass; a `landed` row that cannot be written is written by a later
pass. Both are written at the server's time, with org and namespace `-`.

From a longer retention's `landed` row on, the log holds every row from that time less
the shorter retention: until then its merges deleted only rows older than that. Until a
`landed` row follows, the ALTER may land at any time, so an export counts the bound from
its own time. A row outlives every bound it sets: a merge that dropped it deleted past a
time no earlier than the bound. An older build changes the TTL with no row while it
runs, before `receipts_from`; a change made by hand is not one this record holds.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from server.core.datetimes import UNIX_EPOCH

log = logging.getLogger(__name__)

TABLE = "loom.audit_log"
EVENT = "retention.audit_log_ttl"
ACTOR = "retention-reconcile"
ISSUED = "issued"
LANDED = "landed"

# The record's rows, oldest first: one or two a change, and each one leaves once the
# retention passes it.
_ROWS = (
    "SELECT toUnixTimestamp64Milli(ts) AS ms, subject FROM loom.audit_log "
    "WHERE org = '-' AND namespace = '-' AND event_type = {event:String} ORDER BY ts"
)


@dataclass(frozen=True)
class Note:
    """One row of the record: its time, its step, the days the TTL carried (None when
    they could not be read; `issued` only) and the days it gets, 0 for none."""

    at: datetime
    step: str
    before: int | None
    after: int


async def installed_days(ch: Any) -> int | None:
    """The days the audit log's installed TTL deletes a row after (0 for none), or None
    when the clause cannot be read or is not one the reconcile pass composes."""
    from server.storage.retention_overrides import current_ttl

    try:
        return delete_days(await current_ttl(ch, TABLE))
    except Exception as e:  # noqa: BLE001 — the caller reads None as not known
        log.warning("audit retention: the audit log's TTL could not be read (%s)", e)
        return None


def delete_days(clause: str) -> int | None:
    """`installed_days` of a TTL clause as `system.tables` formats it: a global delete
    (`ts + toIntervalDay(N)`, since no namespace's retention reaches the audit log) and
    any moves to a volume or disk."""
    elements = _top_level(clause) if clause else []
    deletes = [e for e in elements if not re.fullmatch(r".+ TO (VOLUME|DISK) '[^']*'", e)]
    if not deletes:
        return 0
    if len(deletes) > 1 or not (m := re.fullmatch(r"ts \+ toIntervalDay\((\d+)\)", deletes[0])):
        return None
    return int(m.group(1))


def _top_level(clause: str) -> list[str]:
    """The comma-separated elements of `clause` outside parentheses and quotes."""
    out, depth, quoted, start = [], 0, False, 0
    for i, c in enumerate(clause):
        if c == "'":
            quoted = not quoted
        elif not quoted and c in "()":
            depth += 1 if c == "(" else -1
        elif not quoted and not depth and c == ",":
            out.append(clause[start:i].strip())
            start = i + 1
    return [*out, clause[start:].strip()]


async def notes(ch: Any) -> list[Note]:
    """The record's rows, oldest first."""
    out = []
    for r in await ch.query_all(_ROWS, {"event": EVENT}):
        subject = json.loads(str(r["subject"]))
        before = subject.get("before_days")
        out.append(
            Note(
                UNIX_EPOCH + timedelta(milliseconds=int(r["ms"])),
                str(subject["step"]),
                None if before is None else int(before),
                int(subject["after_days"]),
            )
        )
    return out


async def note_issued(ch: Any, days: int) -> None:
    """Before an ALTER that gives the audit log a delete retention of `days` (0 for none):
    an `issued` row when that differs from the one its TTL carries; raises when it is not
    written."""
    before = await installed_days(ch)
    if before != days:
        await _write(ch, {"step": ISSUED, "before_days": before, "after_days": days})


async def note_landed(ch: Any) -> None:
    """After a pass's ALTERs: a `landed` row when the TTL carries the days the newest
    `issued` row gave it and no `landed` row of them follows it."""
    rows = await notes(ch)
    issued = [n for n in rows if n.step == ISSUED]
    if not issued or _landed(rows, issued[-1]) is not None:
        return
    if await installed_days(ch) == issued[-1].after:
        await _write(ch, {"step": LANDED, "after_days": issued[-1].after})


def kept_from(rows: list[Note], installed: int, at: datetime) -> datetime:
    """From when the audit log holds every row, by the server's clock at `at`, with
    `installed` days on its TTL (0 for none): its retention's bound, or a longer
    retention's `landed` time less the shorter one it replaced when that is later, from
    `at` while no `landed` row of it follows. A shorter one keeps what the longer kept."""
    kept = at - timedelta(days=installed) if installed else UNIX_EPOCH
    for n in rows:
        if n.step != ISSUED or not _longer(n.after, n.before):
            continue
        landed = _landed(rows, n) or at
        kept = max(kept, landed - timedelta(days=n.before or 0))
    return kept


def _longer(after: int, before: int | None) -> bool:
    """Whether `after` days keep rows longer than `before` (0 for none; None not known)."""
    return before is None or (before != 0 and (after == 0 or after > before))


def _landed(rows: list[Note], issued: Note) -> datetime | None:
    """The first `landed` row of `issued`'s days after it."""
    return next(
        (n.at for n in rows if n.step == LANDED and n.at >= issued.at and n.after == issued.after),
        None,
    )


async def _write(ch: Any, subject: dict[str, Any]) -> None:
    from server.observability import audit

    row = await ch.query_one("SELECT toUnixTimestamp64Milli(now64(3)) AS ms")
    if row is None:
        raise ValueError("the server's clock returned no row")
    at = UNIX_EPOCH + timedelta(milliseconds=int(row["ms"]))
    subject = {"table": TABLE, **subject}
    await audit.emit_strict(
        EVENT, org="-", namespace="-", actor=ACTOR, subject=subject, ts=at, ch=ch
    )


__all__ = [
    "ACTOR",
    "EVENT",
    "ISSUED",
    "LANDED",
    "TABLE",
    "Note",
    "delete_days",
    "installed_days",
    "kept_from",
    "note_issued",
    "note_landed",
    "notes",
]
