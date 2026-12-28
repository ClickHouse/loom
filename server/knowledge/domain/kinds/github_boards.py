"""The boards a `github` source reads: the boards an admin selects on its repository items
(`boards`, numbers within the repository's owner), and those a name rule of the kind's
`board_rules` option (`kinds.github.BOARD_RULES`) proposes for approval. Pure: no I/O. The
client is `server.clients.github_issues` and the turn's step
`server.knowledge.app.github_boards`.

A board lives at `github://<owner>/projects/<number>`, the owner's login lower-cased. Each
board item the source stores gets one strong `member_of` link from the item to the board,
asserted as `board:<source>/<owner>/<number>`, an exact asserter: the source's listing of
that board owns those rows alone, never another board's nor another source's in the
namespace that lists the same board. The link carries the board's status and the values of
its other declared fields as attributes keyed by field id (`field.<id>`), so a renamed
field keeps its key. An item the installation cannot read, or one in a repository outside
it, is counted, never fetched another way.

A board's status reaches Loom only through its listing, so a board is listed at the first
turn at least its refresh time after its last listing started: the sync interval clamped
to BOARD_REFRESH_MIN_S to BOARD_REFRESH_MAX_S (`refresh_s`). Each selected board is a
container of its source (`source_containers`), `board:<owner>/<number>`, kept apart from
every repository's `owner/name`, named `<owner>/projects/<number>` (by its id until its
first listing), with the health its status maps to (`CONTAINER_HEALTH`).
"""

from __future__ import annotations

import fnmatch
import re
from collections import Counter
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final, Literal, Protocol

from server.knowledge.domain.item_links import board_asserter
from server.knowledge.domain.kinds.github import ADDRESS_ROOT, address, pull_address
from server.knowledge.domain.source_containers import ContainerHealth

# When a board is due again under a longer sync interval, so a turn between passes (a sync
# request's) lists it too.
BOARD_REFRESH_MAX_S: Final = 900  # not a setting: half the kind's freshness target
# When a board is due again under a shorter sync interval. Board listings draw on the
# installation's GraphQL budget (5,000 queries an hour) with comment pages, issue events,
# pull request reads and the existence sweep: at the 60 s least interval, 50 boards of 5
# pages would need about 15,000 queries an hour. 300 s keeps a board within a 10-minute
# freshness target.
BOARD_REFRESH_MIN_S: Final = 300  # not a setting: bounded by the installation's budget
PROPOSAL_REFRESH_S: Final = 3600  # not a setting: proposals are titles, an admin acts on them
OWNER_LIST_PAGES: Final = 10  # not a setting: 1,000 boards an owner; none past it proposed
BOARD_ITEM_PAGES: Final = 100  # not a setting: 10,000 items a board listing in one turn
# The field types whose values a link carries: declared fields, never free text.
CARRIED_TYPES: Final = frozenset({"SINGLE_SELECT", "NUMBER", "DATE", "ITERATION"})
STATUS_FIELD: Final = "status"  # the built-in field's name, matched without case
AUTHORITY_RULE: Final = "default:board_membership"
RELATION: Final = "member_of"
STATUS_ATTRIBUTE: Final = "status"
FIELD_ATTRIBUTE: Final = "field."  # a field's attribute is `field.<field id>`
# The counts a board listing keeps of its items, members included.
COUNTS: Final = ("member", "withheld", "not_indexed", "drafts", "pending")
# The kind of a board's node in a links read: no item stands for a board.
NODE_KIND: Final = "board"
# A board's container health by its status. A `pending` board (not listed yet, or listed
# while its links could not be written) has none and keeps its stored entry; a listing a
# rate limit stopped, which leaves the status as it was, is `rate_limited`.
CONTAINER_HEALTH: Final[Mapping[str, ContainerHealth]] = {
    "ok": "ok",
    "failed": "failing",
    "too_large": "failing",
    "no_access": "no_access",
    "no_permission": "no_access",
}
_CONTAINER: Final = "board:"
_ADDRESS: Final = re.compile(rf"{re.escape(ADDRESS_ROOT)}([^/]+)/projects/([0-9]+)")


@dataclass(frozen=True, slots=True, order=True)
class BoardId:
    """One board: its owner's login, lower-cased, and its number within the owner."""

    owner: str
    number: int

    def text(self) -> str:
        """`<owner>/<number>`, as a source's state and answers name the board."""
        return f"{self.owner}/{self.number}"


def board_of(text: str) -> BoardId | None:
    """The board `<owner>/<number>` names; None for any other text."""
    owner, _, number = text.rpartition("/")
    if not owner or not number.isascii() or not number.isdigit():
        return None
    return BoardId(owner, int(number))


def refresh_s(interval_s: int) -> int:
    """How long after a board's listing started it is due again, under a sync interval of
    `interval_s`: the interval clamped to BOARD_REFRESH_MIN_S to BOARD_REFRESH_MAX_S. The
    first turn after that lists it."""
    return max(BOARD_REFRESH_MIN_S, min(BOARD_REFRESH_MAX_S, interval_s))


def container_id(b: BoardId) -> str:
    """`board:<owner>/<number>`: the board's id among its source's containers."""
    return f"{_CONTAINER}{b.text()}"


def container_name(b: BoardId) -> str:
    """`<owner>/projects/<number>`: the board as its source's container is named, its
    address after the scheme (`board_address`)."""
    return board_address(b).removeprefix(ADDRESS_ROOT)


def container_ids(items: Sequence[Mapping[str, Any]]) -> frozenset[str]:
    """The container ids of the boards the source's items select (`selected`)."""
    return frozenset(container_id(b) for b in selected(items))


def board_address(b: BoardId) -> str:
    """`github://<owner>/projects/<number>`."""
    return f"{ADDRESS_ROOT}{b.owner}/projects/{b.number}"


def board_at(address: str) -> BoardId | None:
    """The board `address` names (`board_address`); None for any other address."""
    m = _ADDRESS.fullmatch(address)
    return BoardId(m[1], int(m[2])) if m else None


def asserter(source: str, b: BoardId) -> str:
    """`board:<source>/<owner>/<number>`: the rows the source's listing of the board
    writes. A source name and a number never end in `:`, `/` or `@`, so `item_links.owns`
    reads it as exactly itself."""
    return board_asserter(f"{source}/{b.text()}")


def selected(items: Sequence[Mapping[str, Any]]) -> list[BoardId]:
    """Every board the source's repository items select, each once, sorted: a board is
    its repository's owner's, so two repositories of one owner naming 7 select one."""
    return sorted(
        {
            BoardId(str(item.get("owner") or "").lower(), n)
            for item in items
            if item.get("type") == "repository"
            for n in item.get("boards") or ()
        }
    )


def owners(items: Sequence[Mapping[str, Any]]) -> list[str]:
    """The owners of the source's repository items, lower-cased, each once, sorted."""
    return sorted(
        {str(i.get("owner") or "").lower() for i in items if i.get("type") == "repository"}
    )


def open_proposals[P: Mapping[str, Any]](
    proposed: Sequence[P], chosen: Collection[BoardId]
) -> list[P]:
    """The stored proposals of boards no item selects: an approved board leaves them at
    once, before the next listing of the owners' boards."""
    taken = set(chosen)
    return [p for p in proposed if BoardId(p["owner"], p["number"]) not in taken]


def matching_rule(rules: Sequence[str], title: str) -> str:
    """The first of `rules` that matches the whole of `title`, case folded ('' for none):
    `*` any run of characters, `?` one, `[...]` one of a set. The pattern compiles to an
    expression without nested repeats, linear in these lengths."""
    folded = title.casefold()
    return next((r for r in rules if fnmatch.fnmatchcase(folded, r.casefold())), "")


class ListedItem(Protocol):
    """One item of a board listing, as the client reads it (`github_issues.BoardItem`): an
    issue, a change request, a draft, or an item whose content the installation may not
    see (`hidden`)."""

    @property
    def kind(self) -> Literal["issue", "change", "draft", "hidden"]: ...

    # `owner/name` lower-cased; '' for a draft or a hidden item
    @property
    def full_name(self) -> str: ...

    @property
    def number(self) -> int: ...

    @property
    def archived(self) -> bool: ...

    # each set value by field id: (the field's data type, its canonical text)
    @property
    def values(self) -> Mapping[str, tuple[str, str]]: ...


@dataclass(frozen=True, slots=True)
class Plan:
    """What one complete listing of a board makes of its items: each member's attributes
    by its address, the counts, the withheld items by repository, and the addresses
    counted `pending` (listed, not stored yet), whose live links stay."""

    members: dict[str, dict[str, str]]
    counts: Counter[str]
    withheld_by_repository: Counter[str]
    pending: frozenset[str]


def item_address(item: ListedItem) -> str:
    """The address of an issue or a change request of a listing; '' for any other item."""
    if item.kind == "issue":
        return address(item.full_name, item.number)
    if item.kind == "change":
        return pull_address(item.full_name, item.number)
    return ""


def readable(item: ListedItem, inside: Collection[str], indexed: Mapping[str, bool]) -> bool:
    """Whether the source writes `item` as a document: an issue of a repository it
    indexes, or a change request of one whose item sets `pulls` (`indexed` True), of a
    repository `inside` the installation, not archived."""
    if item.kind not in ("issue", "change") or item.archived or item.full_name not in inside:
        return False
    return item.full_name in indexed and (item.kind == "issue" or indexed[item.full_name])


def candidates(
    items: Sequence[ListedItem], inside: Collection[str], indexed: Mapping[str, bool]
) -> list[str]:
    """The addresses of the listed items the source writes (`readable`), each once: what
    a stored head is read for before `plan`."""
    return sorted({item_address(i) for i in items if readable(i, inside, indexed)})


def attributes(
    values: Mapping[str, tuple[str, str]],
    fields: Mapping[str, tuple[str, str]],
    *,
    cap: int,
) -> dict[str, str]:
    """A member's attributes: `status`, the value of the field named Status (without case)
    when set, then `field.<id>` for each other field's set value of a carried type, in the
    board's field order, until `cap` attributes are held. Keyed by field id, so a renamed
    field keeps its attribute; a field's name is the state's label, never a key."""
    out: dict[str, str] = {}
    status = next((fid for fid, (name, _) in fields.items() if name.casefold() == STATUS_FIELD), "")
    if status and (text := values.get(status, ("", ""))[1]):
        out[STATUS_ATTRIBUTE] = text
    for fid, (_, data_type) in fields.items():
        if len(out) >= cap:
            break
        held = values.get(fid)
        if fid != status and data_type in CARRIED_TYPES and held is not None and held[1]:
            out[f"{FIELD_ATTRIBUTE}{fid}"] = held[1]
    return out


def plan(
    items: Sequence[ListedItem],
    *,
    fields: Mapping[str, tuple[str, str]],
    inside: Collection[str],
    indexed: Mapping[str, bool],
    stored: Collection[str],
    attribute_cap: int,
    outside: Collection[str] | None = None,
) -> Plan:
    """Classify a complete listing's items. An archived item is neither member nor
    counted; a hidden one is `withheld`; a draft is counted in `drafts`. One of a
    repository not `inside` the installation is `withheld`, and counted by repository,
    when the repository is known `outside` it, else `not_indexed`; with `outside` None
    every one not `inside` is, as when `inside` holds the installation's whole list. One
    of a repository the source does not index (or a change request of one whose item does
    not set `pulls`) is `not_indexed`, one whose address is not `stored` yet is `pending`,
    and every other is a member with its attributes (`attributes`)."""
    members: dict[str, dict[str, str]] = {}
    counts: Counter[str] = Counter({c: 0 for c in COUNTS})
    withheld: Counter[str] = Counter()
    pending: set[str] = set()
    for item in items:
        if item.archived:
            continue
        if item.kind == "hidden":
            counts["withheld"] += 1
        elif item.kind == "draft":
            counts["drafts"] += 1
        elif item.full_name not in inside and (outside is None or item.full_name in outside):
            counts["withheld"] += 1
            withheld[item.full_name] += 1
        elif not readable(item, inside, indexed):
            counts["not_indexed"] += 1
        elif (uri := item_address(item)) not in stored:
            counts["pending"] += 1
            pending.add(uri)
        else:
            members[uri] = attributes(item.values, fields, cap=attribute_cap)
    counts["member"] = len(members)
    return Plan(members, counts, withheld, frozenset(pending))


__all__ = [
    "AUTHORITY_RULE",
    "BOARD_ITEM_PAGES",
    "BOARD_REFRESH_MAX_S",
    "BOARD_REFRESH_MIN_S",
    "CARRIED_TYPES",
    "CONTAINER_HEALTH",
    "COUNTS",
    "FIELD_ATTRIBUTE",
    "NODE_KIND",
    "OWNER_LIST_PAGES",
    "PROPOSAL_REFRESH_S",
    "RELATION",
    "STATUS_ATTRIBUTE",
    "STATUS_FIELD",
    "BoardId",
    "ListedItem",
    "Plan",
    "asserter",
    "attributes",
    "board_address",
    "board_at",
    "board_of",
    "candidates",
    "container_id",
    "container_ids",
    "container_name",
    "item_address",
    "matching_rule",
    "open_proposals",
    "owners",
    "plan",
    "readable",
    "refresh_s",
    "selected",
]
