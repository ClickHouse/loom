"""The audit log's record of its own retention changes, which `loom restore-carry export`
reads to tell from when the log holds every row.

A merge drops an audit row past the delete retention its table's TTL carries then, so
after a longer one is installed the log still lacks what the shorter one dropped. The
store keeps no history of its TTL, so the retention reconcile pass writes one in
`retention.audit_log_ttl` rows at the server's time, org and namespace `-`:

- `issued`, before an ALTER that changes the audit log's delete retention, with the days
  its TTL carried and the days it gets. It is not fail-open: the ALTER waits for the next
  pass when the row cannot be written, or when the TTL cannot be read.
- `landed`, once a pass sees the TTL carry the days of an `issued` row since the last
  `landed` or `seen` row.
- `seen`, once a pass sees the TTL carry days no row since then explains: a change made
  by hand, or an ALTER of other days that landed after its row's.

A `landed` or `seen` row proves the TTL it names. Between two of them the TTL may have
carried any retention a row in between names, the one the earlier proved, and, for a
`seen` row, any at all: the log holds every row from the later one's time less the
shortest of those (`kept_from`). After the last one, the same holds from the export's
own time. A row outlives every bound it sets: a merge that dropped it deleted past a
time no earlier than the bound. An older build changes the TTL with no row, while it
runs: its ALTERs land before `receipts_from`.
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
SEEN = "seen"

# The record's rows, oldest first: one or two a change, and each one leaves once the
# retention passes it.
_ROWS = (
    "SELECT toUnixTimestamp64Milli(ts) AS ms, subject FROM loom.audit_log "
    "WHERE org = '-' AND namespace = '-' AND event_type = {event:String} ORDER BY ts"
)


@dataclass(frozen=True)
class Note:
    """One row of the record: its time, its step, the days the TTL carried (`issued`; None
    when its clause is not one the pass composes) and the days it gets or carries, 0 for
    none."""

    at: datetime
    step: str
    before: int | None
    after: int


async def installed_days(ch: Any) -> int | None:
    """The days the audit log's installed TTL deletes a row after (0 for none), or None
    when the clause cannot be read or is not one the reconcile pass composes."""
    try:
        return await _read_days(ch)
    except Exception as e:  # noqa: BLE001 — the caller reads None as not known
        log.warning("audit retention: the audit log's TTL could not be read (%s)", e)
        return None


async def _read_days(ch: Any) -> int | None:
    """`installed_days`, raising when the clause cannot be read."""
    from server.storage.retention_overrides import current_ttl

    return delete_days(await current_ttl(ch, TABLE))


def delete_days(clause: str) -> int | None:
    """`installed_days` of a TTL clause as `system.tables` formats it: a global delete
    (`ts + toIntervalDay(N)`, N above 0, since no namespace's retention reaches the audit
    log) and any moves to a volume or disk."""
    elements = _top_level(clause) if clause else []
    deletes = [e for e in elements if not re.fullmatch(r".+ TO (VOLUME|DISK) '.*'", e)]
    if not deletes:
        return 0
    if len(deletes) > 1 or not (
        m := re.fullmatch(r"ts \+ toIntervalDay\(([1-9]\d*)\)", deletes[0])
    ):
        return None
    return int(m.group(1))


def _top_level(clause: str) -> list[str]:
    """The comma-separated elements of `clause` outside parentheses and quoted strings,
    which escape a quote with a backslash."""
    out, depth, quoted, escaped, start = [], 0, False, False, 0
    for i, c in enumerate(clause):
        if escaped:
            escaped = False
        elif quoted and c == "\\":
            escaped = True
        elif c == "'":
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
    an `issued` row when that differs from the one its TTL carries. Raises when the TTL
    cannot be read or the row is not written: the ALTER waits."""
    before = await _read_days(ch)
    if before != days:
        await _write(ch, {"step": ISSUED, "before_days": before, "after_days": days})


async def note_seen(ch: Any) -> None:
    """After a pass's ALTERs: a `landed` row when the TTL carries the days of an `issued`
    row since the last proof, a `seen` row when no row explains them. None while nothing
    changed since the last proof, or with no row at all: the pass has made no change."""
    days = await installed_days(ch)
    if days is None:
        return
    rows = await notes(ch)
    proved, held = _since_proof(rows)
    if not rows or days == proved:
        return
    issued = [n.after for n in held if n.step == ISSUED]
    if days in issued:
        await _write(ch, {"step": LANDED, "after_days": days})
    elif days not in [n.before for n in held]:
        await _write(ch, {"step": SEEN, "after_days": days})


def kept_from(rows: list[Note], installed: int | None, at: datetime) -> datetime:
    """From when the audit log holds every row, by the server's clock at `at`, with
    `installed` days on its TTL (0 for none, None when not known): from each proof's
    time less the shortest retention the TTL may have carried since the one before it,
    and from `at` less the shortest since the last one, or from `at` itself when nothing
    the rows name explains `installed`. With no row, the retention's own bound."""
    kept = UNIX_EPOCH
    proved: int | None | object = _NONE
    held: list[Note] = []
    for n in rows:
        if n.step == ISSUED:
            held.append(n)
            continue
        named = [n.after, *_named(held), *([] if proved is _NONE else [proved])]
        kept = max(kept, _less(n.at, None if n.step == SEEN else _shortest(named)))
        proved, held = n.after, []
    named = [*_named(held), *([] if proved is _NONE else [proved])]
    explained = not rows or installed in named
    return max(kept, _less(at, _shortest([installed, *named]) if explained else None))


_NONE = object()  # no proof yet


def _since_proof(rows: list[Note]) -> tuple[int | None | object, list[Note]]:
    """The days the last `landed` or `seen` row proves (`_NONE` when none does) and the
    rows after it."""
    for i in range(len(rows) - 1, -1, -1):
        if rows[i].step != ISSUED:
            return rows[i].after, rows[i + 1 :]
    return _NONE, rows


def _named(held: list[Note]) -> list[int | None]:
    """The retentions `issued` rows name: the one each read and the one it gave."""
    return [d for n in held for d in (n.before, n.after)]


def _shortest(named: list[Any]) -> int | None:
    """The shortest of `named` in days, 0 for none at all (the TTL deletes nothing), None
    when one is not known, which may delete at once."""
    if any(d is None for d in named):
        return None
    finite = [d for d in named if d]
    return min(finite) if finite else 0


def _less(at: datetime, days: int | None) -> datetime:
    """`at` less a retention of `days`: the epoch for none, `at` itself when not known."""
    if days is None:
        return at
    return at - timedelta(days=days) if days else UNIX_EPOCH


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
    "SEEN",
    "TABLE",
    "Note",
    "delete_days",
    "installed_days",
    "kept_from",
    "note_issued",
    "note_seen",
    "notes",
]
