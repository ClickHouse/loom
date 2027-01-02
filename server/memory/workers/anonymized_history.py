"""The anonymized history scrub: the recurrent worker that removes the text below every
version an `anonymize` expiry wrote, under the ClickHouse authority.

The expiry pass writes the shell and sends no mutation. This worker pays what the shell
leaves (`server/memory/app/anonymize_scrub.py`): it deletes the operands, typed records,
`memory.set` chunks, cached `code.ask` answers and change requests that hold the text
below the shell, and redacts each version there in place, with the history reason. It is
the only sender of those mutations.

It walks in laps. A lap takes, in every namespace, the keys that hold an anonymized
version and a row stamped since the previous lap began, less the margin a write may land
late by (`pg.write_margin`) and the tolerance between two servers' clocks
(`past_time.CLOCK_MARGIN_S`): a shell an expiry wrote since, and a key the previous lap
stamped, whose deletes it repeats once, for the versions it reads. The first lap reads
from the epoch, so every key that holds an anonymized version is its candidate. A full
lap also takes every key that holds an anonymized version above a version no stamp
names, whenever it was stamped, which finds a key unlocked since, a row an import or a
restore brought below a shell, and a key an earlier lap left unstamped. It takes every
key whose anonymized version, or a copy of one, still holds a column a redaction clears
too, which finds such a row a lap went past (`redaction.anonymized_candidates`).

A pass sends one stamp: one statement a table over the versions its pages left, as many
as the statement carries. With a statement full the lap pauses, and the next pass goes
on. Once a page has left a version, the pass reads another only while it keeps room for
the stamp (`anonymize_scrub.STAMP_ROOM_S`). After a stamp no pass stamps, or reads, for
`_REST_TIMES` times as long as the stamp took, so the mutations take a tenth of the time
at most.

A namespace gives a lap one stamp at most. When the versions of a namespace fill the
statement, the lap stands past that namespace once the stamp is sent, and is behind: in
one lap a namespace waits for at most one stamp of each namespace before it, and a
namespace that owes more than a stamp carries is taken a stamp a lap. A key with more
versions than one read answers (`redaction.HISTORY_ROWS`) is read in part, lowest
versions first, and leaves the lap behind too. A lap starts `_LAP_S` after the one
before it began, and once in `_FULL_LAP_S` it is full. The lap after one that ended
behind starts at the next pass and is full: while any namespace is behind, laps follow
one another, and each reads every namespace that holds an anonymized version, at most
once for each stamp sent.

A failure of the store ends the pass where the lap stands. A failure that is a step's
own, such as a statement ClickHouse refuses, one past its memory bound or one past its
deadline twice, does not: when the read of a namespace's candidate keys fails so, the
pass notes the failure, counts the namespace in `namespaces_left` and goes on past it;
when a page fails so, its keys are taken one at a time, and a key that fails alone is
noted, counted in `keys_left` and stepped past. So one key holds neither its page nor
its namespace, and one namespace holds no other.

The cursor is on `loom.worker_status` and names the org, the namespace and the agent the
lap reached, never a user, a session or a memory key, beside the lap's times and whether
it is behind. A status row restored from before a stamp holds an older lap: the next lap
reads from that lap's start and repeats the deletes of every key stamped since, which
removes rows a restore brought back under stamped versions. Two passes at once read the
same pages: each delete is sent only when its count finds a row, and a stamp only names
versions that still owe it.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, replace
from typing import Any, Final

from server.core import pg
from server.core.ch import set_query_tag
from server.core.past_time import CLOCK_MARGIN_S
from server.memory.app import anonymize_scrub, key_walk
from server.workers.status import record_pass

WORKER: Final = "anonymized_history_scrub"
# not a setting: the deadline of one pass, as the other walks over every namespace
MAX_PASS_SECONDS: Final = 900.0
# not a setting: how long after a lap began the next one starts, unless that lap ended
# behind, which the next pass follows
_LAP_S: Final = 3600
# not a setting: how often a lap reads every version of a namespace for a key it owes
# whose stamps are old, such as one unlocked since
_FULL_LAP_S: Final = 86400
# not a setting: the rest after a stamp, in stamps: mutations take a tenth of the time
_REST_TIMES: Final = 9


@dataclass(frozen=True)
class Cursor(key_walk.Cursor):
    """Where the scrub stands. `since` is the store's clock when the lap began and
    `floor` the epoch second the lap reads stamps after, 0 for the first. `full`: the
    lap also takes every key that holds an anonymized version above an unstamped one,
    and `daily` is when the last such lap began, in epoch milliseconds. `rest`: no pass
    stamps before this time on the store's clock, in epoch milliseconds. `behind`: the
    lap stands past a version that owes a stamp (`anonymize_scrub.Lap`), so the lap
    after it starts at the next pass and is full."""

    floor: int = 0
    full: bool = False
    daily: int = 0
    rest: int = 0
    behind: bool = False

    @classmethod
    def read_more(cls, stored: dict[str, Any]) -> dict[str, Any]:
        return {
            "floor": int(stored["floor"]),
            "full": stored["full"] is True,
            "daily": int(stored["daily"]),
            "rest": int(stored["rest"]),
            "behind": stored["behind"] is True,
        }

    def more(self) -> dict[str, Any]:
        return {
            "floor": self.floor,
            "full": self.full,
            "daily": self.daily,
            "rest": self.rest,
            "behind": self.behind,
        }


# The cursor this process left last, with the key it reached.
_place: Final = key_walk.Place(Cursor)


async def run_pass() -> dict[str, Any]:
    """One pass: the lap from the cursor the last pass left (`_pass`)."""
    set_query_tag(f"worker.{WORKER}")
    with record_pass(WORKER) as rec:
        rec.outcome = await _pass(_place.resumed())
    return rec.outcome


async def _pass(cursor: Cursor | None) -> dict[str, Any]:
    """The lap from `cursor`, None with no lap begun: nothing inside the rest a stamp
    left; the first lap, or the next one once it is due, which a lap that ended behind
    makes it at once; else the pages past the cursor."""
    now = await key_walk.clock_ms()
    if cursor is None:
        cursor = _place.leave(Cursor(now, daily=now))
    elif now < cursor.rest:
        return {"resting": 1}
    elif cursor.passed:
        if not cursor.behind and now - cursor.since < _LAP_S * 1000:
            return {"keys_paid": 0, "versions_stamped": 0, "locked_skipped": 0}
        cursor = _place.leave(_following(cursor, now))
    return await _walk(cursor, now)


def _following(ended: Cursor, now: int) -> Cursor:
    """The lap after `ended`, begun at `now`: it reads the stamps from the start of
    `ended`, less the margin a write may land late by and the clocks' tolerance, and is
    full when `ended` is behind or the last full lap began `_FULL_LAP_S` ago."""
    margin_ms = int((pg.write_margin().total_seconds() + CLOCK_MARGIN_S) * 1000)
    full = ended.behind or now - ended.daily >= _FULL_LAP_S * 1000
    return Cursor(
        now,
        floor=max(0, ended.since - margin_ms) // 1000,
        full=full,
        daily=now if full else ended.daily,
        rest=ended.rest,
    )


async def _walk(cursor: Cursor, now: int) -> dict[str, Any]:
    """The pages past `cursor` and their stamp (`anonymize_scrub.Lap`), the cursor left
    at each place the lap reaches with nothing to stamp before it, behind once the lap
    is, and the rest a stamp asks for left with it, whether the stamp passed or
    failed."""
    began = time.monotonic()

    def left(after: tuple[str, ...], behind: bool) -> None:
        nonlocal cursor
        cursor = _place.leave(replace(cursor, after=after, behind=cursor.behind or behind))

    lap = anonymize_scrub.Lap(cursor.floor, cursor.full, cursor.after, left)
    try:
        await lap.run()
    finally:
        if lap.stamp_s:
            at = now + int((time.monotonic() - began) * 1000)
            cursor = _place.leave(replace(cursor, rest=at + int(_REST_TIMES * lap.stamp_s * 1000)))
    if lap.ended:
        _place.leave(replace(cursor, after=(), passed=True))
    return dict(lap.done)
