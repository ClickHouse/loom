"""The revisions of one item that reads were served: which entry each pair of the read
record belongs to, the window a read covers, and the sentences that say the counts.

A revision is one content: versions that hold the same content are one revision, by the
function `run.reliance` uses (`revisions_of`). Reads whose revision the record does not
hold are one entry of their own, so every counted read is in exactly one entry.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime, timedelta
from typing import NamedTuple

from server.core.datetimes import to_naive_utc
from server.memory.domain.read_receipts import MEMORY, ServedPair
from server.tasks.domain.reliance import Revision, revisions_of

# The served pairs one read takes for an item.
# not a setting: 512 pairs of a 20-digit version and a 64-character hash fit one bound parameter
PAIR_CAP = 512
DEFAULT_WINDOW_DAYS = 30  # not a setting: the default of an input
MAX_WINDOW_DAYS = 190  # not a setting: follows the TTL of loom.read_receipts
# A memory version inside these bounds is the write time of its row in nanoseconds
# (2001 to 2096), as the curation reads a version. A document's and a skill's version is
# a revision number, far below.
WRITE_TIME_MIN_NS = 10**18  # not a setting: the nanosecond clock's range
# The first time a receipt's `ts` holds: an earlier bound cannot be bound as a DateTime.
EPOCH = datetime(1970, 1, 1)
WRITE_TIME_END_NS = 4 * 10**18  # not a setting: the nanosecond clock's range


class Entry(NamedTuple):
    """One element of the answer: a revision with the (version, content hash) pairs of
    the record that belong to it, or the unrecorded entry (`revision` None)."""

    revision: Revision | None
    pairs: tuple[tuple[int, str], ...]
    last_served: datetime


def entries_of(pairs: Iterable[ServedPair]) -> list[Entry]:
    """Each pair in exactly one entry, the entries last served first, then highest
    version first, a recorded revision before the unrecorded entry.

    A pair with a hash belongs to the revision of that hash. A pair with a version and
    no hash belongs to the one revision that lists the version, is a revision of its own
    when none does, and is unrecorded when two or more list it. A pair with neither is
    unrecorded."""
    rows = list(pairs)
    revisions = revisions_of((pair.sha256, pair.version) for pair in rows)
    by_hash = {revision.sha256: revision for revision in revisions if revision.sha256}
    # A hashless revision holds the one version no hashed revision lists.
    alone = {revision.versions[0]: revision for revision in revisions if not revision.sha256}
    listing: dict[int, list[Revision]] = {}
    for revision in by_hash.values():
        for version in revision.versions:
            listing.setdefault(version, []).append(revision)

    def owner(pair: ServedPair) -> Revision | None:
        if pair.sha256:
            return by_hash[pair.sha256]
        if not pair.version:
            return None
        if pair.version in alone:
            return alone[pair.version]
        holders = listing[pair.version]
        return holders[0] if len(holders) == 1 else None

    held: dict[Revision | None, list[ServedPair]] = {}
    for pair in rows:
        held.setdefault(owner(pair), []).append(pair)
    entries = [
        Entry(
            revision,
            tuple((pair.version, pair.sha256) for pair in group),
            max(pair.last_served for pair in group),
        )
        for revision, group in held.items()
    ]
    return sorted(
        entries,
        key=lambda e: (
            e.last_served,
            max(e.revision.versions, default=0) if e.revision else 0,
            e.revision is not None,
        ),
        reverse=True,
    )


def written_at(kind: str, revision: Revision | None) -> datetime | None:
    """When a memory revision was written: the time its lowest version encodes. None
    when that version is no write time, and for a document or a skill, whose versions
    are revision numbers."""
    if kind != MEMORY or revision is None or not revision.versions:
        return None
    lowest = revision.versions[0]
    if not WRITE_TIME_MIN_NS <= lowest < WRITE_TIME_END_NS:
        return None
    return EPOCH + timedelta(microseconds=lowest // 1000)


def window_of(
    since: datetime | None, until: datetime | None, now: datetime
) -> tuple[datetime, datetime] | str:
    """The window a read covers, as naive UTC whole seconds, or the reason it is refused.

    `until` unset or later than `now` is `now`; `since` unset is DEFAULT_WINDOW_DAYS
    before `until`. A receipt's time is a whole second: `since` starts at its second,
    and an `until` inside a second ends after it."""
    out_of_range = "since and until must be dates between 1970 and 9999"
    try:
        end = min(to_naive_utc(until) or now, now)
        start = to_naive_utc(since)
    except OverflowError:  # an offset that takes year 1 or 9999 out of range
        return out_of_range
    if start is None:
        start = end - timedelta(days=DEFAULT_WINDOW_DAYS)
    if start < EPOCH:
        return out_of_range
    if start >= end:
        return "since must be before until and before now"
    if end - start > timedelta(days=MAX_WINDOW_DAYS):
        return (
            f"the window spans at most {MAX_WINDOW_DAYS} days, as long as a read receipt is"
            " kept; shorten it"
        )
    start = start.replace(microsecond=0)
    if end.microsecond:
        end = end.replace(microsecond=0) + timedelta(seconds=1)
    return start, end


def counted(n: int, noun: str, plural: str = "") -> str:
    """`n` with its noun in the singular or the plural: "1 read", "3 reads"."""
    return f"{n} {noun}" if n == 1 else f"{n} {plural or noun + 's'}"


def revision_name(kind: str, revision: Revision | None, written: str | None) -> str:
    """The sentence that names an entry: by its write time, its lowest version, or what
    the record lacks. `written` is the entry's `written_at` as the answer prints it."""
    if revision is None:
        return "Reads whose revision was not recorded."
    if not revision.versions:
        return (
            "Held by its content alone: the record has no version for it, so it cannot be"
            " named in a comparison."
        )
    if written:
        return f"Written {written}."
    label = "Version" if kind == MEMORY else "Revision"
    return f"{label} {revision.versions[0]}."


def revision_statement(
    name: str,
    *,
    receipts: int,
    readers: int,
    first_served_at: str,
    last_served_at: str,
    runs: int,
    session_runs: int,
    unlabelled_receipts: int,
) -> str:
    """One entry's counts in sentences, after its `name` (`revision_name`)."""
    parts = [
        name,
        f"The record holds {counted(receipts, 'read')} of it by {counted(readers, 'reader')},"
        f" from {first_served_at} to {last_served_at}.",
    ]
    if runs:
        parts.append(f"{counted(runs, 'run')} read it.")
    if session_runs:
        parts.append(
            f"{counted(session_runs, 'MCP session')} read it under the session's own run,"
            " which holds no grade."
        )
    if unlabelled_receipts:
        parts.append(f"{counted(unlabelled_receipts, 'read')} named no run.")
    return " ".join(parts)


def answer_statement(
    kind: str,
    since: str,
    until: str,
    *,
    recorded: int,
    unrecorded: bool,
    cut: bool,
    more_than: int | None,
) -> str:
    """The answer's counts in sentences. `recorded` is the number of recorded revisions
    and `unrecorded` whether the unrecorded entry exists; neither means nothing was
    found. `cut` says the pairs passed PAIR_CAP; `more_than` is the answer's `limit`
    when there are more entries than it lists."""
    if not recorded and not unrecorded:
        return (
            f"No served read of this {kind} is on record from {since} to {until}. An item"
            " that was never served and one that does not exist answer alike."
        )
    if cut:
        parts = [
            f"The record holds reads of more revisions of this {kind} from {since} to"
            f" {until} than one read takes: the oldest are left out and the total is not"
            " known."
        ]
    elif recorded:
        parts = [
            f"The record holds reads of {counted(recorded, 'revision')} of this {kind}"
            f" from {since} to {until}."
        ]
    else:
        parts = [f"The record holds reads of this {kind} from {since} to {until}."]
    if unrecorded:
        parts.append("Some reads recorded no revision; they are one entry.")
    if more_than is not None:
        parts.append(f"The {more_than} served most recently are listed.")
    return " ".join(parts)
