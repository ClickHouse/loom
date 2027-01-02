"""The anonymized history scrub: the recurrent worker that removes the text below every
version an `anonymize` expiry wrote, under the ClickHouse authority.

The expiry pass writes the shell and sends no mutation. This worker pays what the shell
leaves (`server/memory/app/anonymize_scrub.py`): it deletes the rows derived from the
text below the shell and redacts each version there in place, with the history reason.
It is the only sender of those mutations.

It walks in laps. A lap takes, in every namespace, the keys that hold an anonymized
version and a row stamped since the previous lap began, less the margin a write may land
late by (`pg.write_margin`) and the tolerance between two servers' clocks
(`past_time.CLOCK_MARGIN_S`): a shell an expiry wrote since, and a key the previous lap
stamped, whose deletes it repeats once. The first lap starts from the epoch and so takes
every such key. A lap starts `_LAP_S` after the one before it began. Once in
`_FULL_LAP_S` a lap is full: it also takes every key that holds an anonymized version
above a version no stamp names, whenever it was stamped, which finds a key unlocked
since, a row an import or a restore brought below a shell, and a key left unstamped in
a namespace an earlier lap passed by. A shell that still holds a column a redaction
clears is cleared when its key is taken, and makes its key no candidate by itself
(`redaction.anonymized_candidates`).

A pass sends one stamp: one statement a table over the versions its pages left, as many
as the statement carries. With a statement full the lap pauses where it stands and the
next pass goes on. Once a page has left a version, the pass reads another only while it
keeps room for the stamp (`anonymize_scrub.STAMP_ROOM_S`). After a stamp no pass stamps,
or reads, for `_REST_TIMES` times as long as the stamp took, so the mutations take a
tenth of the time at most.

A page that fails for a reason of its own, such as a statement ClickHouse refuses or one
past its deadline twice, leaves its namespace: the pass notes the failure, counts the
namespace in `namespaces_left` and goes on, so one namespace holds no other. A failure
of the store, a cell gate that shut or an org that began to move ends the pass where the
lap stands.

The cursor is on `loom.worker_status` and names the org, the namespace and the agent the
lap reached, never a user, a session or a memory key, beside the lap's times. A status
row restored from before a stamp holds an older lap: the next lap reads from that lap's
start and repeats the deletes of every key stamped since, which removes derived rows a
restore brought back under stamped versions. Two passes at once read the same pages:
each delete is sent only when its count finds a row, and a stamp only names versions
that still owe it.

On a cell the lap holds where it is while the cell gate is shut or the org it reached is
moving, and passes by the namespaces of an org that moved away.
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
# not a setting: how long after a lap began the next one starts, so how long the text
# below a shell written in between waits for a lap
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
    stamps before this time on the store's clock, in epoch milliseconds."""

    floor: int = 0
    full: bool = False
    daily: int = 0
    rest: int = 0

    @classmethod
    def read_more(cls, stored: dict[str, Any]) -> dict[str, Any]:
        return {
            "floor": int(stored["floor"]),
            "full": stored["full"] is True,
            "daily": int(stored["daily"]),
            "rest": int(stored["rest"]),
        }

    def more(self) -> dict[str, Any]:
        return {"floor": self.floor, "full": self.full, "daily": self.daily, "rest": self.rest}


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
    left; the first lap, or the next one once it is due; else the pages past the
    cursor."""
    now = await key_walk.clock_ms()
    if cursor is None:
        cursor = _place.leave(Cursor(now, daily=now))
    elif now < cursor.rest:
        return {"resting": 1}
    elif cursor.passed:
        if now - cursor.since < _LAP_S * 1000:
            return {"keys_paid": 0, "versions_stamped": 0, "locked_skipped": 0}
        cursor = _place.leave(_following(cursor, now))
    return await _walk(cursor, now)


def _following(ended: Cursor, now: int) -> Cursor:
    """The lap after `ended`, begun at `now`: it reads the stamps from the start of
    `ended`, less the margin a write may land late by and the clocks' tolerance, and is
    full once the last full lap began `_FULL_LAP_S` ago."""
    margin_ms = int((pg.write_margin().total_seconds() + CLOCK_MARGIN_S) * 1000)
    full = now - ended.daily >= _FULL_LAP_S * 1000
    return Cursor(
        now,
        floor=max(0, ended.since - margin_ms) // 1000,
        full=full,
        daily=now if full else ended.daily,
        rest=ended.rest,
    )


async def _walk(cursor: Cursor, now: int) -> dict[str, Any]:
    """The pages past `cursor` and their stamp (`anonymize_scrub.Lap`), the cursor left
    at each place the lap reaches with nothing to stamp behind it, and the rest a stamp
    asks for left with it, whether the stamp passed or failed."""
    began = time.monotonic()

    def left(after: tuple[str, ...]) -> None:
        nonlocal cursor
        cursor = _place.leave(replace(cursor, after=after))

    lap = anonymize_scrub.Lap(cursor.floor, cursor.full, True, cursor.after, left)
    try:
        await lap.run()
    finally:
        if lap.stamp_s:
            at = now + int((time.monotonic() - began) * 1000)
            cursor = _place.leave(replace(cursor, rest=at + int(_REST_TIMES * lap.stamp_s * 1000)))
    if lap.ended:
        _place.leave(replace(cursor, after=(), passed=True))
    return {**lap.done, **({"waiting": lap.waiting} if lap.waiting else {})}
