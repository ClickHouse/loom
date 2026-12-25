"""The group evidence a mirrored source's access lists are read with: which of a reader's
listed groups admit them, and the cap on how many groups admit one reader. Pure: no I/O.

A source's memberships (`loom.knowledge_group_members`) come from its crawl or its
worker's identity stream: one row a group, naming its members' verified emails, with
when they were read. A listed group admits its members while its row was read within the
source's bound. A reader in more of a source's groups than the deployment's
`knowledge_identity_max_groups_per_reader` is admitted there by named entries alone: the
source's over-cap row, group `CAP_GROUP`, names those readers. It is written at the end
of each crawl publication and each identity turn of the source, and read in the statement
that reads the listed groups, so the cap costs a read nothing more. No member leaves the
store: the statement answers whether a row names the reader (`holds`), and whether an
over-cap row names every reader (`everyone`), as it does before a source's first count,
after a count that failed, and when more readers are past the cap than one row names. A
group's membership is no fresher than the over-cap row it is judged with: a reader the
row does not name may have crossed the cap since it was read.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Final

from server.knowledge.domain.document_access import fresh

# The group of a source's over-cap row: never a list entry, since a list drops an empty name.
CAP_GROUP: Final = ""
# The over-cap row's member when every reader of the source is past the cap.
ALL_READERS: Final = "*"
# not a setting: one group row's members, and the readers an over-cap row names
GROUP_MEMBERS_MAX: Final = 20_000

# A source as the membership rows key it: its mirror and its id.
SourceKey = tuple[str, str]


def member(value: str) -> str:
    """A stored member as a reader's verified email is compared with it. The group read
    (`source_access.group_members`) compares in its statement, trimming spaces and
    lower-casing."""
    return value.strip().lower()


def member_counts(groups: Iterable[Iterable[str]]) -> Counter[str]:
    """How many of `groups`, each its members, name each member."""
    counts: Counter[str] = Counter()
    for members in groups:
        counts.update({member(m) for m in members} - {""})
    return counts


def cap_members(counts: Mapping[str, int], cap: int) -> list[str]:
    """The over-cap row's members: each reader in more than `cap` groups, sorted, or
    ALL_READERS alone when more than GROUP_MEMBERS_MAX readers are."""
    over = sorted(email for email, n in counts.items() if n > cap)
    return [ALL_READERS] if len(over) > GROUP_MEMBERS_MAX else over


@dataclass(frozen=True)
class Admission:
    """What one read of a source's membership rows proves for one reader."""

    # The listed groups whose membership holds one of the reader's emails, by source,
    # each with when its evidence was read: the older of its row's read and its source's
    # over-cap row's. A capped source's are included.
    groups: Mapping[SourceKey, Mapping[str, datetime]] = field(default_factory=dict)
    # The sources whose over-cap row names the reader: they are in more of its groups
    # than the cap, so its groups admit them by none.
    capped: frozenset[SourceKey] = frozenset()
    # The sources whose over-cap row names every reader, so whether this one is past the
    # cap is not known there: its groups admit them by none either.
    uncounted: frozenset[SourceKey] = frozenset()

    def admitting(self) -> dict[SourceKey, dict[str, datetime]]:
        """The groups that admit the reader: none of a capped or uncounted source's."""
        held = self.capped | self.uncounted
        return {key: dict(g) for key, g in self.groups.items() if key not in held}


def admission(
    rows: Iterable[Mapping[str, Any]],
    *,
    requested: Iterable[tuple[str, str, str]],
    bound_s: Callable[[SourceKey], int],
    now: datetime,
    keep_stale: bool = False,
) -> Admission:
    """Judge the membership rows of one statement, which reads each `requested` (mirror,
    source id, group) and each source's over-cap row. A group admits the reader when its
    row is live, names one of their emails (`holds`), and its evidence was read within
    its source's `bound_s` (at any time with `keep_stale`): the older of its row's read
    and its source's live over-cap row's, so an over-cap row past the bound leaves every
    group of its source stale. A source is capped when its live over-cap row names the
    reader, and uncounted when it names every reader (`everyone`). A source with no
    over-cap row, or a deleted one, applies no cap."""
    wanted = set(requested)
    found: dict[SourceKey, dict[str, datetime]] = {}
    cap_read: dict[SourceKey, datetime] = {}
    capped: set[SourceKey] = set()
    uncounted: set[SourceKey] = set()
    for row in rows:
        key = (row["namespace"], row["source_id"])
        if (*key, row["group"]) not in wanted or row["deleted"]:
            continue
        if row["group"] == CAP_GROUP:
            cap_read[key] = row["read_at"]
            if row["everyone"]:
                uncounted.add(key)
            elif row["holds"]:
                capped.add(key)
        elif row["holds"]:
            found.setdefault(key, {})[row["group"]] = row["read_at"]
    judged: dict[SourceKey, dict[str, datetime]] = {}
    for key, groups in found.items():
        cap_at = cap_read.get(key)
        bound = bound_s(key)
        for group, read_at in groups.items():
            at = read_at if cap_at is None else min(read_at, cap_at)
            if keep_stale or fresh(at, now, bound):
                judged.setdefault(key, {})[group] = at
    return Admission(judged, frozenset(capped), frozenset(uncounted))


__all__ = [
    "ALL_READERS",
    "CAP_GROUP",
    "GROUP_MEMBERS_MAX",
    "Admission",
    "SourceKey",
    "admission",
    "cap_members",
    "member",
    "member_counts",
]
