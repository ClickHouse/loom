"""Repository groups: named sets of 2 to 16 code namespaces of one org, which the
cross-repository code ops take as `repo_group`. Pure: the record, member lists, versions
and the refusal wording. The table is written in server/code/store/repo_groups.py."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime

# Lowercase letters, digits and hyphens, starting with a letter or digit, at most 63.
GROUP_NAME_RE = r"^[a-z0-9][a-z0-9-]{0,62}$"
MIN_GROUP_MEMBERS = 2
MAX_GROUP_MEMBERS = 16  # not a setting: the op's schema, which every SDK is generated from
# not a setting: the group cache and the list read hold an org's whole list
MAX_GROUPS_PER_ORG = 200
MAX_MEMBER_CHARS = 200  # not a setting: the op's schema bounds each member with it
MAX_DESCRIPTION_CHARS = 280  # not a setting: the op's schema bounds the description with it
# The most namespaces a refusal suggests as `namespaces=[…]`: code.search and code.grep
# take at most 8 (search_fanout.MAX_NAMESPACES).
_NAMESPACES_SUGGESTED = 8
# The ops whose refusal suggests the readable members as `namespaces=[…]`.
_TAKES_NAMESPACES = frozenset({"code.search", "code.grep"})


@dataclass(frozen=True)
class GroupRecord:
    """One stored version of a group; a delete is a version with `is_deleted`."""

    org: str
    repo_group: str
    members: tuple[str, ...]  # stored order, unique, non-empty
    description: str
    created_at: datetime
    updated_at: datetime
    is_deleted: bool
    version: int


def normalise_members(raw: Sequence[str]) -> list[str]:
    """Each member stripped, empty ones dropped, the first of each kept, in order."""
    return list(dict.fromkeys(name for m in raw if (name := m.strip())))


def member_diff(old: Sequence[str], new: Sequence[str]) -> tuple[list[str], list[str]]:
    """(added, removed), each in the order of the list it came from."""
    was, now = set(old), set(new)
    return [m for m in new if m not in was], [m for m in old if m not in now]


def next_version(stored: int, now_ns: int) -> int:
    """The version of the next write: the clock, or one above the stored version when
    the clock is behind it, so a later write always wins under FINAL."""
    return max(now_ns, stored + 1)


def _repositories(n: int) -> str:
    return "1 repository" if n == 1 else f"{n} repositories"


def refusal_text(
    op: str,
    verb: str,
    group: str,
    named: Sequence[str],
    hidden: int,
    readable: Sequence[str] = (),
) -> str:
    """Why `op` refuses `group`: `verb` "read" for a read op given the group, whose caller
    cannot read some members, or "maintain" for an edit by a caller who does not
    administer some members. It names `named` in stored order and counts the `hidden`
    members, never naming them, then says what to do. For code.search and code.grep a
    read refusal also suggests the members the caller reads, `readable`, as
    `namespaces=[…]`."""
    hidden_clause = f"; and {_repositories(hidden)} you cannot see" if hidden else ""
    if verb == "maintain":
        if named:
            head = (
                f"{op}: you do not maintain these members of repository group {group!r}: "
                f"{', '.join(named)}{hidden_clause}"
            )
        else:
            head = (
                f"{op}: you do not maintain {_repositories(hidden)} of repository group "
                f"{group!r} that you cannot see"
            )
        return f"{head}; ask a maintainer of those repositories to make the change"
    if named:
        head = (
            f"{op}: repository group {group!r} has members you cannot read: "
            f"{', '.join(named)}{hidden_clause}"
        )
    else:
        head = f"{op}: repository group {group!r} has {_repositories(hidden)} you cannot see"
    text = (
        f"{head}; ask a maintainer of those repositories for access, "
        "or call again without repo_group"
    )
    if op in _TAKES_NAMESPACES and readable:
        suggested = ", ".join(readable[:_NAMESPACES_SUGGESTED])
        text += f" (namespaces=[{suggested}] searches the members you can read)"
    return text
