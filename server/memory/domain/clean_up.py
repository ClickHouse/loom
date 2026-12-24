"""What the clean-up report (`memory.clean_up`) lists: its three groups, which memory may
stand in one, the words of each reason and the order of a group. Pure: the statements are
in `server.memory.store.clean_up`, the caching and the op in `server.memory.app.clean_up`."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date
from typing import Any, Final, Literal, get_args

from server.core.datetimes import naive_utc_now, to_naive_utc
from server.memory.domain.lock import refuses_retirement
from server.memory.domain.memory_types import NON_SEARCHABLE_TYPES
from server.memory.domain.record_kinds import CLEAN_UP_TAKEN
from server.memory.domain.temporal_sql import SERVED_STATUSES
from server.memory.domain.trust import attests

Group = Literal["misleading", "unused", "not_served"]
GROUPS: Final[tuple[Group, ...]] = get_args(Group)

# The days a memory must have gone unused or unserved, and those reads must have been kept
# for before either group is judged.
WINDOW_DAYS: Final = 90  # not a setting: the rule the report states in words
MIN_MISLED: Final = 2  # not a setting: the rule the report states in words
MIN_SERVED_DAYS: Final = 10  # not a setting: the rule the report states in words

# `memory.search` serves neither of these types, so an age or a use says nothing about one.
KEPT_TYPES: Final = tuple(sorted(NON_SEARCHABLE_TYPES))

# The source classes of what no person stated; a person's edit makes a memory `asserted`.
CAPTURED: Final = ("extracted", "observed", "derived")

WHY_NOT_EXPIRE: Final = (
    "This namespace removes memories by age, so Loom does not expire single ones here. "
    "You can lower their confidence."
)


@dataclass(frozen=True, slots=True)
class ReportRow:
    """One memory a group lists, as the statement read it. `written_on` and
    `last_served_on` are UTC days (`2026-11-03`); the second is "" for one never served."""

    memory_key: str
    memory_id: str
    agent: str
    user_id: str
    session_id: str
    sha: str
    written_on: str
    last_served_on: str = ""
    misled: int = 0
    used: int = 0
    served_days: int = 0


@dataclass(frozen=True, slots=True)
class Report:
    """The groups asked for. `totals` counts past the rows listed. `receipts_since` is None
    when 90 days of reads are kept; else *unused* and *not_served* are empty and it is the
    day reads are kept since, "" for none. `unread` names the groups that failed."""

    rows: Mapping[Group, tuple[ReportRow, ...]]
    totals: Mapping[Group, int]
    receipts_since: str | None
    unread: tuple[Group, ...]


def cleanable(head: Any) -> bool:
    """Whether the report may name `head`, a memory row: `store.clean_up.CLEANABLE` over a
    head read on its own."""
    expires_at = to_naive_utc(head.expires_at)
    return (
        head.tombstoned_at is None
        and head.status in SERVED_STATUSES
        and not head.pinned
        and not refuses_retirement(head)
        and not attests(head.verified_by, head.verified_sha256, head.content_sha256)
        and head.memory_type not in KEPT_TYPES
        and head.sensitivity != "high"
        and (expires_at is None or expires_at > naive_utc_now())
        and not head.reach_removed
    )


def takeable(head: Any) -> bool:
    """Whether the automatic clean-up may expire a memory the report lists: captured by a
    machine, with no expiry of its own, and never taken before. `store.clean_up.TAKEABLE`
    over a head read on its own."""
    return (
        head.source_class in CAPTURED
        and head.expires_at is None
        and CLEAN_UP_TAKEN not in head.tags
    )


def still_listed(group: Group, row: ReportRow, head: Any) -> bool:
    """Whether `head`, the memory's row now, is still the one the report judged: the same
    memory with the same text, nothing since protects it, and it carries no file rule where
    the group leaves those out."""
    return (
        str(head.memory_id) == row.memory_id
        and head.content_sha256 == row.sha
        and cleanable(head)
        and (group == "misleading" or not head.files)
    )


def position(group: Group, row: ReportRow) -> tuple[int, str]:
    """Where a row stands in its group, ascending as the statement orders it: the most
    misled over used first, the most days served, the longest held."""
    if group == "misleading":
        return row.used - row.misled, row.memory_id
    if group == "unused":
        return -row.served_days, row.memory_id
    return date.fromisoformat(row.written_on).toordinal(), row.memory_id


def _times(count: int) -> str:
    return {1: "once", 2: "twice"}.get(count, f"{count} times")


def _day(iso: str) -> str:
    """`12 August`, and with its year once that day has come round again."""
    day = date.fromisoformat(iso)
    year = f" {day.year}" if (naive_utc_now().date() - day).days >= 365 else ""
    return f"{day.day} {day:%B}{year}"


def reason_of(group: Group, row: ReportRow) -> str:
    """Why the group lists the row, in the words a person reads."""
    if group == "misleading":
        used = f"used {_times(row.used)}" if row.used else "never used"
        return f"Misled {_times(row.misled)}, {used}"
    if group == "unused":
        return f"Served on {row.served_days} days to agents that report use; none used it"
    return f"Not served since {_day(row.last_served_on or row.written_on)}"
