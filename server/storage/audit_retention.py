"""The audit log's record of its own retention changes, which `loom restore-carry export`
reads to tell from when the log holds every row.

A part keeps the expiry recorded when it was written and drops whole once that passes:
the reconcile pass's ALTER changes the clause and no part's recorded expiry, which a TTL
merge, or the `MATERIALIZE TTL` a lowered default starts, recomputes under the clause
installed then. So a row is held only while it is
younger than the shortest retention the TTL carried from its time on, and a longer
retention keeps what the shorter one would have dropped only for rows written after it.
The store keeps no history of its TTL, so the pass writes one in `retention.audit_log_ttl`
rows at the server's time, org and namespace `-`:

- `issued`, before an ALTER that changes the audit log's delete retention, with the days
  its TTL carried and the days it gets. It is not fail-open: the ALTER waits for the next
  pass when the row cannot be written, or when the TTL cannot be read.
- `landed`, once a pass sees the TTL carry the days of an `issued` row since the last
  `landed` or `seen` row, or the days that row proved again; and again `PROVE_EVERY`
  after the last proof with no change since.
- `seen`, once a pass sees the TTL carry days no row since then explains: a change made
  by hand, an ALTER of other days that landed after its row's, or any days when no row
  is left.

A `landed` or `seen` row proves the TTL it names. Between two of them the TTL may have
carried any retention a row in between names, or the one the earlier proved; the later
row carries the shortest of those (`held_days`, unknown for a `seen` row), since a row
written under a short retention leaves before the rows written under a longer one.
`kept_from` reads from them from when the log holds every row. The record's rows leave
with the log's TTL too, and its parts merge away in no fixed order, so the record is
whole only while its newest proof is younger than `FRESH`, the least time a row is kept
(`held_from`): a proof older than that may outlive the rows after it, such as the
`issued` row of a pass that stopped before its `landed` row. A pass proves the TTL again
every `PROVE_EVERY`, and one that finds no proof younger than `FRESH` writes a proof that
knows nothing before its rows. An older build changes the TTL with no row, while it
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
# The shortest retention a TTL the pass composes carries (`delete_days`): a row leaves no
# earlier than this after it was written, so the record is whole after a proof younger.
FRESH = timedelta(days=1)  # not a setting: the TTL's own unit
# How long after the last proof a pass proves the TTL again, well within `FRESH`.
PROVE_EVERY = timedelta(hours=12)  # not a setting: half of `FRESH`

# The record's rows, oldest first: one or two a change. A row leaves with the part it was
# written in: a proof row carries what an `issued` row before it named.
_ROWS = (
    "SELECT toUnixTimestamp64Milli(ts) AS ms, subject FROM loom.audit_log "
    "WHERE org = '-' AND namespace = '-' AND event_type = {event:String} ORDER BY ts"
)


@dataclass(frozen=True)
class Note:
    """One row of the record: its time, its step, the days the TTL carried (`issued`; None
    when its clause is not one the pass composes), the days it gets or carries, 0 for
    none, and for a proof the shortest retention the TTL may have carried in the stretch
    it closes (None when not known)."""

    at: datetime
    step: str
    before: int | None
    after: int
    held: int | None = None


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
        before, held = subject.get("before_days"), subject.get("held_days")
        out.append(
            Note(
                UNIX_EPOCH + timedelta(milliseconds=int(r["ms"])),
                str(subject["step"]),
                None if before is None else int(before),
                int(subject["after_days"]),
                None if held is None else int(held),
            )
        )
    return out


async def note_issued(ch: Any, days: int) -> None:
    """Before an ALTER that gives the audit log a delete retention of `days` (0 for none):
    an `issued` row when that differs from the one its TTL carries, and no row since the
    last proof names the same change, as one a failed ALTER left. Raises when the TTL or
    the record cannot be read or the row is not written: the ALTER waits."""
    before = await _read_days(ch)
    if before == days:
        return
    _, since = _since_proof(await notes(ch))
    if not any((n.before, n.after) == (before, days) for n in since):
        await _write(ch, {"step": ISSUED, "before_days": before, "after_days": days})


async def note_seen(ch: Any) -> None:
    """After a pass's ALTERs: a `landed` row when the TTL carries the days of an `issued`
    row since the last proof, or those the last proof named again, or with no proof the
    days an `issued` row read, and a `seen` row when nothing since explains them, or no
    row is left. A proof `FRESH` old or more is none: a row written after it may have
    left. While nothing changed since the last proof, none until `PROVE_EVERY` has passed
    since it, then a `landed` row, so a running pass keeps a proof the export trusts."""
    days = await installed_days(ch)
    if days is None:
        return
    rows = await notes(ch)
    proof, held = _since_proof(rows)
    now = await server_now(ch)
    proved = proof.after if proof is not None and now - proof.at < FRESH else None
    # No change since the proof: none, or `issued` rows whose ALTER has not landed.
    unchanged = days == proved and all(n.before == proved for n in held)
    if proof is not None and unchanged and now - proof.at < PROVE_EVERY:
        return
    named = _named(proved, held)
    # With no proof left, the days the rows since read are all the record knows.
    proofs = [proved] if proved is not None else _known(proved, held)
    if days in proofs or days in [n.after for n in held]:
        subject = {"step": LANDED, "after_days": days, "held_days": _shortest([days, *named])}
    else:
        subject = {"step": SEEN, "after_days": days, "held_days": None}
    await _write(ch, subject)


def whole(rows: list[Note], at: datetime) -> bool:
    """Whether the record is whole at `at`: its newest proof is younger than `FRESH`, and
    a row leaves no earlier than a day after it was written, so none written after that
    proof can have left. An older one may outlive rows written after it, whose parts
    merged away first."""
    proof, _ = _since_proof(rows)
    return proof is not None and at - proof.at < FRESH


def held_from(rows: list[Note], installed: int, at: datetime) -> datetime:
    """`kept_from` when the record is `whole` at `at`, else `at` itself."""
    return kept_from(rows, installed, at) if whole(rows, at) else at


def kept_from(rows: list[Note], installed: int, at: datetime) -> datetime:
    """From when the audit log holds every row, by the server's clock at `at`, with
    `installed` days on its TTL (0 for none). A row written before a proof stays while
    it is younger than the shortest retention named from its stretch on: the bound is
    the latest over the proofs of the proof's time, or `at` less that retention when it
    is earlier. After the last proof, `at` less the shortest of that proof's, the rows
    since and `installed`, or `at` itself when they do not explain `installed`. With no
    proof, `at` itself: the rows that held one may have left with the log's TTL."""
    stretches: list[tuple[datetime, int | None]] = []  # each proof and its stretch's shortest
    proved: int | None = None  # no proof yet
    held: list[Note] = []
    for n in rows:
        if n.step == ISSUED:
            held.append(n)
            continue
        named = [n.after, *_named(proved, held), None if n.step == SEEN else n.held]
        stretches.append((n.at, _shortest(named)))
        proved, held = n.after, []
    named = _named(proved, held)
    explained = installed in _known(proved, held)
    suffix = _shortest([installed, *named]) if explained else None
    kept = _less(at, suffix)
    for end, shortest in reversed(stretches):
        suffix = _shortest([suffix, shortest])
        kept = max(kept, min(end, _less(at, suffix)))
    return kept


def _since_proof(rows: list[Note]) -> tuple[Note | None, list[Note]]:
    """The last `landed` or `seen` row (None when there is none) and the rows after it."""
    for i in range(len(rows) - 1, -1, -1):
        if rows[i].step != ISSUED:
            return rows[i], rows[i + 1 :]
    return None, rows


def _named(proved: int | None, held: list[Note]) -> list[int | None]:
    """The retentions the TTL may have carried in a stretch: the last proof's, and those
    its `issued` rows name. A row that read days nothing before it in the stretch names
    saw a change no row records: not known. With no proof before them, nor is what the
    TTL carried before the first: the proofs that said so may have left."""
    known: list[int | None] = [] if proved is None else [proved]
    out: list[int | None] = [None] if proved is None and held else list(known)
    for n in held:
        explained = not known or n.before in known
        out += [n.before if explained else None, n.after]
        known += [n.before, n.after] if explained else [n.after]
    return out


def _known(proved: int | None, held: list[Note]) -> list[int]:
    """The retentions a stretch's rows account for: the last proof's, and the ones its
    `issued` rows read and gave, but not one read where nothing named it."""
    return [d for d in _named(proved, held) if d is not None]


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


async def server_now(ch: Any) -> datetime:
    """The server's clock, which its TTLs and `now()` windows run on."""
    row = await ch.query_one("SELECT toUnixTimestamp64Milli(now64(3)) AS ms")
    if row is None:
        raise ValueError("the server's clock returned no row")
    return UNIX_EPOCH + timedelta(milliseconds=int(row["ms"]))


async def _write(ch: Any, subject: dict[str, Any]) -> None:
    from server.observability import audit

    at = await server_now(ch)
    subject = {"table": TABLE, **subject}
    await audit.emit_strict(
        EVENT, org="-", namespace="-", actor=ACTOR, subject=subject, ts=at, ch=ch
    )


__all__ = [
    "ACTOR",
    "EVENT",
    "FRESH",
    "ISSUED",
    "LANDED",
    "PROVE_EVERY",
    "SEEN",
    "TABLE",
    "Note",
    "delete_days",
    "held_from",
    "installed_days",
    "kept_from",
    "note_issued",
    "note_seen",
    "notes",
    "server_now",
    "whole",
]
