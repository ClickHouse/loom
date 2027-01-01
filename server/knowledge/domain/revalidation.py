"""The rotation of a source's revalidation pass (`server/knowledge/app/revalidation.py`),
kept in its sync state under `revalidate`: where the pass resumes, and an upper bound on
when the previous rotation re-read each copy. Pure: no I/O.

A rotation visits the source's copies in address order, over as many passes as it takes,
and keeps one mark per pass: the address the pass is done with and the time the pass
started. Once it reaches the last address it becomes the previous rotation. The previous
rotation re-read an address no later than the first of its marks at or past the address
plus one turn's length (`checked_by`): a mark records the pass's start, and a pass ends
within its turn. So the pass never re-reads a copy checked within the age. Each rotation
visits the addresses in the order the previous one did, so that bound grows along it: the
first copy whose bound is within the age ends the pass, since every later copy was
checked later still.

A pass the turn's bounds or the upstream's rate or budget stop hands fewer copies next
time, and one that completes hands more (`next_take`): a pass stopped every turn would
otherwise never complete, and only a complete pass retires a copy.
"""

from __future__ import annotations

import bisect
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import Any, Final, Literal, get_args

MARKS_MAX = 24  # not a setting: marks a rotation keeps, halved when over, the last kept
PAGE = 500  # not a setting: copies one page read returns
SCAN_PAGES = 40  # not a setting: pages one pass reads, so it scans 20,000 copies at most
# Not a setting: the fewest copies a pass hands after most stops (`next_take`).
TAKE_MIN = 50

STATE_KEY = "revalidate"  # the sync state's key of the rotation
# How the last pass ended, as its `last` entry says; '' before the first.
LastPass = Literal["", "complete", "partial", "error"]
LAST_PASSES: Final = get_args(LastPass)  # a tuple: `in` never hashes a malformed value

Verdict = Literal["due", "young_check", "young_write"]
# What ended a pass before it was done with every copy it handed, '' for nothing: on the
# re-reads, the turn's bounds (`deadline`) or the upstream's rate or budget
# (`rate_limited`), as its revalidator answers; while it applied them, the turn's bounds
# (`cut`) or a move's alias write that failed (`aliasing`).
Stop = Literal["", "deadline", "rate_limited", "cut", "aliasing"]

_TIMES = ("rotation_started_at", "previous_rotation_started_at", "previous_rotation_ended_at")
_MARKS = ("marks", "previous_marks")


@dataclass
class Rotation:
    """One source's rotation. Times are ISO 8601 UTC; a mark is `[address, time]`."""

    after: str = ""  # the last address the rotation is done with
    rotation_started_at: str = ""  # '' while no rotation is in progress
    marks: list[list[str]] = field(default_factory=list)
    previous_rotation_started_at: str = ""
    previous_rotation_ended_at: str = ""
    previous_marks: list[list[str]] = field(default_factory=list)
    take: int = 0  # the most copies the next pass hands; 0: the setting's count


def iso(at: datetime) -> str:
    """`at` as a rotation stores a time: ISO 8601 UTC to the second."""
    return at.astimezone(UTC).isoformat(timespec="seconds")


def _at(text: str) -> datetime:
    at = datetime.fromisoformat(text)
    return at if at.tzinfo else at.replace(tzinfo=UTC)


def _time_ok(text: Any) -> bool:
    if not isinstance(text, str):
        return False
    try:
        _at(text)
    except ValueError:
        return False
    return True


def _marks_ok(marks: Any) -> bool:
    return isinstance(marks, list) and all(
        isinstance(m, list) and len(m) == 2 and isinstance(m[0], str) and _time_ok(m[1])
        for m in marks
    )


def rotation_of(stored: Any) -> Rotation:
    """The rotation a sync state's `revalidate` entry holds. An entry that is missing or
    malformed in any field reads as a new rotation and never raises; keys this build does
    not know are left to the caller, whose write keeps them."""
    if not isinstance(stored, Mapping):
        return Rotation()
    after, take = stored.get("after", ""), stored.get("take", 0)
    times = [stored.get(name, "") for name in _TIMES]
    marks = [stored.get(name, []) for name in _MARKS]
    if not (
        isinstance(after, str)
        and type(take) is int
        and take >= 0
        and all(t == "" or _time_ok(t) for t in times)
        and all(_marks_ok(m) for m in marks)
    ):
        return Rotation()
    started, previous_started, previous_ended = times
    return Rotation(
        after=after,
        rotation_started_at=started,
        marks=[list(m) for m in marks[0]],
        previous_rotation_started_at=previous_started,
        previous_rotation_ended_at=previous_ended,
        previous_marks=[list(m) for m in marks[1]],
        take=take,
    )


def checked_by(r: Rotation, uri: str, *, slack_s: int) -> datetime | None:
    """An upper bound on when the previous rotation re-read `uri`: the time of its first
    kept mark at or past `uri`, or its end when no kept mark reaches it, plus `slack_s`
    (one turn's length); None without a previous rotation."""
    if not r.previous_rotation_ended_at:
        return None
    i = bisect.bisect_left(r.previous_marks, uri, key=lambda m: m[0])
    at = r.previous_marks[i][1] if i < len(r.previous_marks) else r.previous_rotation_ended_at
    return _at(at) + timedelta(seconds=slack_s)


def due(
    r: Rotation,
    copy_uri: str,
    written_at: datetime,
    *,
    now: datetime,
    age: timedelta,
    slack_s: int,
) -> Verdict:
    """`young_check` when the previous rotation re-read the copy within `age` (every
    later address was re-read later still: the pass stops); `young_write` when the copy
    was written within `age` (it waits for the next rotation, and this one goes on);
    else `due`. A copy exactly `age` old is due."""
    bound = checked_by(r, copy_uri, slack_s=slack_s)
    if bound is not None and now - bound < age:
        return "young_check"
    if now - written_at < age:
        return "young_write"
    return "due"


def resting(r: Rotation, *, now: datetime, age: timedelta) -> bool:
    """No rotation is in progress and the previous one started within `age`."""
    if r.after or r.rotation_started_at or not r.previous_rotation_started_at:
        return False
    return now - _at(r.previous_rotation_started_at) < age


def mark(marks: list[list[str]], cursor: str, at: str) -> None:
    """Add the mark of one pass that is done with `cursor`; none when it moved no
    further than the last mark, which already bounds every address up to it. Over
    `MARKS_MAX`, keep the last mark and every second one before it: a dropped mark's
    addresses take the next kept mark's later time, still an upper bound."""
    if not cursor or (marks and marks[-1][0] >= cursor):
        return
    marks.append([cursor, at])
    if len(marks) > MARKS_MAX:
        marks[:] = marks[::-2][::-1]


def advance(r: Rotation, cursor: str, *, ended: bool, now: datetime) -> Rotation:
    """The rotation after a pass done with `cursor`: `after` moves to it, with one mark.
    When `ended`, the rotation becomes the previous one, ending `now`, and no rotation is
    in progress."""
    at = iso(now)
    marks = [list(m) for m in r.marks]
    mark(marks, cursor, at)
    if not ended:
        return replace(r, after=cursor, marks=marks)
    return Rotation(
        previous_rotation_started_at=r.rotation_started_at or at,
        previous_rotation_ended_at=at,
        previous_marks=marks,
        take=r.take,
    )


def taken(r: Rotation, limit: int) -> int:
    """The most copies the pass hands: the rotation's `take`, never more than `limit`, the
    setting's count."""
    return min(limit, r.take or limit)


def next_take(take: int, limit: int, *, stopped: Stop, reached: int, done: int) -> int:
    """The `take` the next pass starts from, 0 once it reaches the setting's `limit`, so a
    raised setting applies at once. The pass handed at most `take` copies, its revalidator
    got through `reached` of them, the pass is done with the first `done`, and `stopped`
    names what ended it early:

    - Nothing: twice `take`, `TAKE_MIN` at the least. A pass stopped the same way every
      turn would never complete, and only a complete pass retires a copy.
    - A move's alias write that failed (`aliasing`): `take`, since a failed write says
      nothing of how many copies fit.
    - Before the revalidator's first copy (`reached` 0): `take`, `TAKE_MIN` at the most.
    - Behind the first copy it reported, done with none, which the next pass starts on and
      must leave room to apply: `reached` after the upstream's rate or budget
      (`rate_limited`), which a retirement draws nothing from, and half of it, 1 at the
      least, after the turn's bounds (`deadline`, `cut`), whose time a retirement spends
      too.
    - The turn's bounds on the alias writes and retirements (`cut`): `done`, the copies
      before the first it did not apply, `TAKE_MIN` at the least.
    - The turn's bounds or the upstream's rate or budget on the revalidator (`deadline`,
      `rate_limited`): `reached`, `TAKE_MIN` at the least.
    """
    if not stopped:
        n = max(TAKE_MIN, take * 2)
    elif stopped == "aliasing":
        n = take
    elif not reached:
        n = min(take, TAKE_MIN)
    elif not done:
        n = reached if stopped == "rate_limited" else max(1, reached // 2)
    elif stopped == "cut":
        n = max(TAKE_MIN, done)
    else:
        n = max(TAKE_MIN, reached)
    return 0 if n >= limit else n


def shown(stored: Any) -> dict[str, Any] | None:
    """What a source's status shows of its sync state's `revalidate` entry: when the
    rotation in progress started and when the previous one ended, how the last pass ended,
    the copies the upstream answered for (checked, gone or moved, never skipped), the gone
    ones it retired, the moved ones whose old address it retired and those of either kind
    whose retirement it deferred until the legal holds allow it. None without an entry,
    before the first pass; a malformed value reads as none."""
    if not isinstance(stored, Mapping):
        return None
    r = rotation_of(stored)
    last = stored.get("last")
    last = last if isinstance(last, Mapping) else {}

    def count(*keys: str) -> int:
        return sum(n for k in keys if type(n := last.get(k)) is int and n > 0)

    outcome = last.get("pass")
    return {
        "rotation_started_at": r.rotation_started_at,
        "previous_rotation_ended_at": r.previous_rotation_ended_at,
        "last_pass": outcome if outcome in LAST_PASSES else "",
        "last_checked": count("checked", "gone", "moved"),
        "last_retired": count("retired"),
        "last_moved": count("relocated"),
        "last_held": count("held"),
    }
