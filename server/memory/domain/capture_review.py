"""Which proposals are session memories waiting for their writer's review (captures), and
which of a writer's waiting captures a capture batch rejects.

A capture is a proposal the session capture extracted: `source_class` `extracted` and a
session id. Rule (c) of `memory.proposal_decide` (a writer keeps or drops the session
memories it wrote, in a namespace that is its own) and the `mine` listing reach captures
only, never the namespace-wide proposals another rule holds for a person. `source_class`
is server-stamped and both terms are columns, so the SQL twin scans no array.

A capture waits until its writer decides it, with two limits (`to_reject`). One that was
offered to its writer for review and then left `memory_capture_proposal_ttl_days` is
dropped (`expired`), and the oldest offered past the writer's
`memory_capture_proposal_cap` are dropped too (`backlog`). The clock is `updated_at`,
which every content write and a reopen move to now, so a reopened capture waits a whole
TTL again. A capture that was never offered never expires; past `CEILING_FACTOR` times
the cap the oldest of all go, offered or not, so a writer who is never offered a review
still has a bounded queue."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from server.memory.domain.proposal_review import row_field

# Holds no `{` or `}`: concatenate it into a statement, never bind it as a parameter.
CAPTURE_SQL = "(source_class = 'extracted' AND session_id != '-')"

# The rejection reasons the expiry rule writes on a capture left waiting: past its time
# (`expired`) or past the writer's cap (`backlog`). Neither is the writer's decision, so
# a text dropped for either is proposed again when a later session says it.
EXPIRED = "expired"
BACKLOG = "backlog"
NOT_DECIDED_REASONS = (EXPIRED, BACKLOG)

# Past this many times the cap, the oldest of a writer's waiting captures go, offered or not.
CEILING_FACTOR = 3
# Who an expiry's audit row names: the server's pass, never the writer's own drop.
PROCESS_ACTOR = "process:capture_review"
# How far ahead `expiring` looks: a waiting capture the expiry rule drops within this many
# days.
EXPIRING_WITHIN_DAYS = 3
DAY_SECONDS = 86_400


def is_capture(row: Any) -> bool:
    """The Python twin of `CAPTURE_SQL`, for a row object or a mapping."""
    session = str(row_field(row, "session_id") or "-")
    return row_field(row, "source_class") == "extracted" and session != "-"


def epoch_seconds(at: datetime | None) -> int:
    """`at` in epoch seconds, a naive time read as UTC (ClickHouse's convention); 0 for
    None, a time before every row."""
    if at is None:
        return 0
    if at.tzinfo is None:
        at = at.replace(tzinfo=UTC)
    return int(at.timestamp())


@dataclass(frozen=True, slots=True)
class Queued:
    """One waiting capture of a writer: its key, its stored content hash, and its
    `updated_at` in epoch seconds (the expiry clock)."""

    key: str
    sha: str
    at: int


def to_reject(
    queue: Sequence[Queued],
    total: int,
    *,
    now: int,
    offered_before: int,
    ttl_days: int,
    cap: int,
    n_new: int,
) -> list[tuple[Queued, str]]:
    """Which of a writer's waiting captures a capture batch rejects, and why, oldest
    first.

    `queue` is the oldest-written part of all `total` of them, sorted by `at`. A capture
    was offered when it was last written before `offered_before`, the latest offer made
    in an earlier session (0 for none; a later instant counts as now). Offered captures
    older than the TTL go first (`expired`), then the oldest offered ones past `cap`
    (`backlog`). Then, if the queue would still pass `CEILING_FACTOR` x `cap` once the
    batch's `n_new` facts land, the oldest of all go (`backlog`), offered or not.

    Because `queue` is sorted by `at`, each step takes a prefix of what is left, so the
    answer is always a prefix of `queue`."""
    offered_before = min(offered_before, now)
    offered = [q for q in queue if q.at < offered_before]
    too_old = now - ttl_days * DAY_SECONDS
    expired = [q for q in offered if q.at < too_old]
    picks = [(q, EXPIRED) for q in expired]

    still_offered = offered[len(expired) :]
    over_cap = max(0, len(still_offered) - cap)
    picks += [(q, BACKLOG) for q in still_offered[:over_cap]]

    # `n_new` counts the batch's facts, an upper bound on the rows it adds (a repeat or a
    # revision adds none), so at the ceiling a batch may reject a few more than needed.
    over_ceiling = max(0, total - len(picks) + n_new - CEILING_FACTOR * cap)
    oldest_left = queue[len(picks) : len(picks) + over_ceiling]
    picks += [(q, BACKLOG) for q in oldest_left]
    return picks


def one_key_each(rows: Sequence[Queued]) -> list[list[Queued]]:
    """`rows` cut into consecutive groups in which no key repeats, so one decision call
    names each key once: two sessions may each hold a capture under the same key."""
    groups: list[list[Queued]] = []
    keys_in_group: set[str] = set()
    for row in rows:
        if not groups or row.key in keys_in_group:
            groups.append([])
            keys_in_group = set()
        groups[-1].append(row)
        keys_in_group.add(row.key)
    return groups


def expiring_before(offered_before: int, *, now: int, ttl_days: int) -> int:
    """The epoch second before which a waiting capture last written is dropped by the
    expiry rule within `EXPIRING_WITHIN_DAYS`: it was offered (written before
    `offered_before`, a later instant counting as now) and reaches the TTL within those
    days. 0 when nothing was offered. `memory.proposals` counts (`expiring_3d`) and marks
    (`expiring`) the captures written before it."""
    reaches_ttl_soon = now - (ttl_days - EXPIRING_WITHIN_DAYS) * DAY_SECONDS
    return max(0, min(offered_before, now, reaches_ttl_soon))
