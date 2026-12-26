"""What a document source's full listing saw and did not read, and why. Pure: no I/O.

A full listing notes each item it saw and did not read, with its reason (`Entry`), into
two parts that share no field (`Tally`, then `Part`): `private` holds every entry of a
source whose every item is private, such as a mirrored source's or one that reads private
chat channels, and is served to platform admins alone; `shared` holds every entry of any
other source and is served to every namespace admin. So nothing an admin below platform
admin is shown is computed from a private entry, and that admin's answer is the same with
or without one. The source's sync state keeps the listing's exact counts per reason
(`Summary`, under `SUMMARY_KEY`); the store keeps a sample of the addresses, at most
`UNREAD_SAMPLE_MAX` a part, drawn round robin across the reasons (`sample`), each part
apart, and how many rows it kept (`Part.stored_rows`).

A document a person erasure's keep-out entry kept out whole is counted per entry
(`PersonLine`): the entry's id, its date and how many documents, never an address, a
title or the person (docs/architecture/document-sources.md, What Loom has not read)."""

from __future__ import annotations

import itertools
from collections import Counter
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from typing import Any, Final, Literal, TypeGuard, get_args

Reason = Literal[
    "excluded",
    "not_member",
    "pending_notice",
    "acl_stale",
    "ignored_label",
    "creator_excluded",
    "shared_channel",
    "over_cap",
    "too_large",
    "over_budget",
]
# Every reason, in the order a sample draws them and an answer lists them.
REASONS: Final[tuple[Reason, ...]] = get_args(Reason)
# The sync state's key that holds a source's last recorded summary.
SUMMARY_KEY: Final = "unread"
# not a setting: bounds the addresses one listing stores per part
UNREAD_SAMPLE_MAX: Final = 500
# not a setting: bounds the keep-out lines of one part
PERSON_LINES_MAX: Final = 200
# not a setting: the (reason, address) pairs a part remembers to count a repeat once
SEEN_MAX: Final = 4 * UNREAD_SAMPLE_MAX
# The reason and rule id a keep-out line is answered under.
PERSON_REASON: Final[Reason] = "excluded"
PERSON_RULE: Final = "person"

_ORDER: Final[dict[str, int]] = {reason: n for n, reason in enumerate(REASONS)}


def ordered(reasons: Iterable[str]) -> list[str]:
    """`reasons` in `REASONS` order, any other id after them by name."""
    return sorted(set(reasons), key=lambda r: (_ORDER.get(r, len(_ORDER)), r))


@dataclass(frozen=True, slots=True)
class Entry:
    """One item a listing saw and did not read. `rule_id`: an exclusion rule's id,
    `retention`, `follow_exclude`, `label:<name>` for an ignored label, or
    `creator:<index>` for the source item at that index that excludes a creator; never a
    person or the value an exclusion rule matches. `item_private`: the entry is the private
    part's."""

    reason: Reason
    address: str
    item_key: str = ""
    rule_id: str = ""
    item_private: bool = False


@dataclass(frozen=True, slots=True)
class PersonLine:
    """The documents one keep-out entry kept out whole in a listing: never an address, a
    title or the person. `created_at`: the entry's date, ISO UTC; '' when it could not be
    read."""

    entry_id: str
    created_at: str
    count: int


@dataclass(frozen=True, slots=True)
class Part:
    """One audience's share of a listing. `counts`: exact, of the counted reasons only, so
    their sum is a total; `uncounted`: the reasons whose count could not be read, never in
    `counts`; `truncated`: the sample left out an address the listing noted; `person`: one
    line per keep-out entry, oldest first, each line's documents counted under
    `excluded`; `stored_rows`: how many sampled rows the store kept, so a read that finds
    fewer (they expired) answers truncated."""

    counts: Mapping[str, int] = field(default_factory=dict)
    uncounted: tuple[str, ...] = ()
    truncated: bool = False
    person: tuple[PersonLine, ...] = ()
    stored_rows: int = 0

    @classmethod
    def of(cls, raw: Any) -> Part:
        """A stored part; whatever is not its stored shape reads as nothing."""
        if not isinstance(raw, Mapping):
            return cls()
        counts = raw.get("counts")
        uncounted = raw.get("uncounted")
        person = raw.get("person")
        stored_rows = raw.get("stored_rows")
        return cls(
            counts={
                r: n
                for r, n in (counts.items() if isinstance(counts, Mapping) else ())
                if isinstance(r, str) and _count(n)
            },
            uncounted=tuple(r for r in uncounted or () if isinstance(r, str))
            if isinstance(uncounted, list | tuple)
            else (),
            truncated=raw.get("truncated") is True,
            person=tuple(line for p in person or () if (line := _line(p)) is not None)
            if isinstance(person, list | tuple)
            else (),
            stored_rows=stored_rows if _count(stored_rows) else 0,
        )


@dataclass(frozen=True, slots=True)
class Summary:
    """A full listing's record in its source's sync state: the listing's id and when it
    was recorded (ISO UTC), and its two parts."""

    listing_id: str
    at: str
    shared: Part
    private: Part

    def stored(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def of(cls, raw: Any) -> Summary | None:
        """A stored summary; None for anything else, as before a listing was recorded."""
        if not isinstance(raw, Mapping) or not isinstance(listing := raw.get("listing_id"), str):
            return None
        at = raw.get("at")
        return cls(
            listing_id=listing,
            at=at if isinstance(at, str) else "",
            shared=Part.of(raw.get("shared")),
            private=Part.of(raw.get("private")),
        )


def _count(value: Any) -> TypeGuard[int]:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def _line(raw: Any) -> PersonLine | None:
    if not isinstance(raw, Mapping):
        return None
    entry_id, created_at, count = raw.get("entry_id"), raw.get("created_at"), raw.get("count")
    if not (isinstance(entry_id, str) and isinstance(created_at, str)):
        return None
    return PersonLine(entry_id, created_at, count) if _count(count) else None


def _line_order(line: PersonLine) -> tuple[bool, str, str]:
    """Oldest first, a line whose date is unknown last."""
    return (not line.created_at, line.created_at, line.entry_id)


@dataclass(slots=True)
class Tally:
    """One part while its listing runs: exact counts per reason; each reason's first
    `UNREAD_SAMPLE_MAX` entries; whether a noted address missed them (`cut`); and the
    documents each keep-out entry held, by entry id. A repeated (reason, address) counts
    once while the part remembers fewer than `SEEN_MAX` of them."""

    counts: Counter[str] = field(default_factory=Counter)
    per_reason: dict[str, list[Entry]] = field(default_factory=dict)
    cut: bool = False
    held: Counter[str] = field(default_factory=Counter)
    _seen: set[tuple[str, ...]] = field(default_factory=set)

    def _first(self, key: tuple[str, ...]) -> bool:
        if key in self._seen:
            return False
        if len(self._seen) < SEEN_MAX:
            self._seen.add(key)
        return True

    def note(self, entry: Entry) -> None:
        """Count `entry`, and keep it in the sample while its reason has room. An entry
        with no address is counted and never sampled."""
        if entry.address and not self._first((entry.reason, entry.address)):
            return
        self.counts[entry.reason] += 1
        if not entry.address:
            return
        kept = self.per_reason.setdefault(entry.reason, [])
        if len(kept) < UNREAD_SAMPLE_MAX:
            kept.append(entry)
        else:
            self.cut = True

    def add(self, counts: Mapping[str, int]) -> None:
        """Counts that carry no address (a worker's commit): counted, never sampled, so
        they never set `cut`."""
        for reason, n in counts.items():
            if n > 0:
                self.counts[reason] += n

    def hold(self, entry_id: str, address: str) -> None:
        """One document the keep-out entry `entry_id` kept out whole at `address`: once on
        the entry's line, and once under `excluded` however many entries hold it. The
        address is only remembered, never kept."""
        if self._first(("held", entry_id, address)):
            self.held[entry_id] += 1
        if self._first((PERSON_REASON, address)):
            self.counts[PERSON_REASON] += 1

    def part(
        self,
        *,
        stored: int = 0,
        uncounted: Collection[str] = (),
        person: Sequence[PersonLine] = (),
    ) -> Part:
        """The part this tally records once the store kept `stored` of its sampled
        addresses: `uncounted` reasons left out of its counts, and truncated when an
        address it noted is not stored."""
        sampled = sum(map(len, self.per_reason.values()))
        return Part(
            counts={r: self.counts[r] for r in ordered(self.counts) if r not in uncounted},
            uncounted=tuple(ordered(uncounted)),
            truncated=self.cut or sampled > stored,
            person=tuple(sorted(person, key=_line_order)),
            stored_rows=stored,
        )


def sample(
    per_reason: Mapping[str, Sequence[Entry]], limit: int = UNREAD_SAMPLE_MAX
) -> list[Entry]:
    """Round robin across the reasons in `REASONS` order until `limit`, so no reason
    crowds out another. Drawn for each part apart, so a private entry never takes a
    shared one's place."""
    lanes = [per_reason[r] for r in ordered(per_reason)]
    drawn = (e for row in itertools.zip_longest(*lanes) for e in row if e is not None)
    return list(itertools.islice(drawn, limit))


def lined_entries(held: Mapping[str, int]) -> list[str]:
    """The ids of the keep-out entries a part gives a line: the `PERSON_LINES_MAX` that
    held the most documents."""
    return sorted(held, key=lambda entry_id: (-held[entry_id], entry_id))[:PERSON_LINES_MAX]


def person_lines(held: Mapping[str, int], dated: Mapping[str, str]) -> list[PersonLine]:
    """One line per entry `dated` names, by id, with its date ('' for one that could not
    be read) and the documents it held: an entry it does not name (removed since its
    holds, or past the line bound) has no line, though its documents stay counted under
    `excluded`."""
    return [
        PersonLine(entry_id, dated[entry_id], n)
        for entry_id, n in held.items()
        if entry_id in dated
    ]


def merged(a: Part, b: Part) -> Part:
    """`a` and `b` as a platform admin is shown them: a reason uncounted in either is
    uncounted and left out of the counts, every other reason's counts summed, truncated
    when either is, the lines of both, oldest first, and the rows both stored."""
    uncounted = set(a.uncounted) | set(b.uncounted)
    counts = {
        r: a.counts.get(r, 0) + b.counts.get(r, 0)
        for r in ordered([*a.counts, *b.counts])
        if r not in uncounted
    }
    return Part(
        counts=counts,
        uncounted=tuple(ordered(uncounted)),
        truncated=a.truncated or b.truncated,
        person=tuple(sorted((*a.person, *b.person), key=_line_order)),
        stored_rows=a.stored_rows + b.stored_rows,
    )


def channel_reason(entry: Mapping[str, Any]) -> Reason | None:
    """A chat channel entry's reason, its status first: the app is not in it ->
    `not_member`, shared with another organisation -> `shared_channel`, a followed one
    waiting for its notice -> `pending_notice`, past the follow limit -> `over_cap`;
    None for any other channel."""
    match entry.get("status"), entry.get("follow"):
        case "not_in_channel", _:
            return "not_member"
        case "channel_external", _:
            return "shared_channel"
        case _, "pending_notice":
            return "pending_notice"
        case _, "follow_capped":
            return "over_cap"
    return None
