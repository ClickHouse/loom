"""A Slack follow item's pure rules: which joined channels its patterns match, and how
each resolution of the channels the app is in moves the follow entries of the source's
sync state. No I/O.

A newly matched channel waits for its notice (`pending_notice`), and nothing of it is
read until an admin confirms the notice was posted in it (`confirm_channels`); it is then
read from the confirmation (`reading`). A channel the app left, or one gone private or
deleted, stops after ABSENT_LIMIT complete resolutions without it, its copies retired
(restorable); one the app rejoined is read again while the confirmed notice still reads as
it did, and one back from private waits for its notice again. One read that a pattern no
longer matches stops at once. A channel that waits for its notice, or that the follow
limit left out before it was read, is dropped instead, nothing of it read: when the app
left it, when a pattern no longer matches it, and a waiting one when it turned shared or
archived. Past the follow limit the channels left out are named (`follow_capped`), the
read ones keeping their places first, and a channel an older source of the workspace reads
is left to it (`overlap`). A read channel the limit left out that the listing shows
private or shared takes that status, so its copies are removed as a read one's. An entry
whose copies owe their privacy removal is kept until it is done. A resolution that failed
changes nothing, and its turn reads on only the read channels its listing showed
(`still_read`).

A propose item offers the workspace's public channels its patterns match (`propose`),
which nobody follows or reads yet: each is `proposed` until an admin confirms it, after
posting the source's notice there. Nothing of it is read, and nothing joins it: a person
adds the app. A confirmed channel waits for that, or, the app in it (`in_channel`), for a
place under the follow limit (`awaiting_member`), and is read from the confirmation once
the app's own channel listing shows it and the limit leaves it a place, while the
confirmed notice still reads as it did; one whose notice changed waits for its notice
again at once. An offer the patterns no longer match, or whose channel is gone, private,
shared, archived or held by another reader of the workspace, is dropped, nothing of it
read; a channel read from an offer that an older source takes leaves it its copies,
which are retired. A read one that turned private or shared waits for its notice again
once a listing shows it public and unshared. A lower follow limit leaves the channels
read from offers out (`follow_capped`, their copies kept) before the follow item's read
ones, and reads them again once a place is free.
"""

from __future__ import annotations

from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import timedelta
from fnmatch import fnmatchcase
from typing import Any, Final

from server.knowledge.domain.slack import (
    REMOVAL_CAUSE,
    STOPPED,
    channel_entry,
    channel_status,
    checked_entry,
)
from server.knowledge.domain.sources import follow_item, propose_item

ABSENT_LIMIT: Final = 2  # not a setting: complete resolutions without a channel before it stops
MAX_SKIPPED_NAMES: Final = 1000  # not a setting: the skipped names the sync state keeps
FOLLOW_STOPPED_KEPT: Final = 1000  # not a setting: stopped entries kept for a rejoin
# The states whose channel the follow item still follows.
FOLLOWED: Final = frozenset({"pending_notice", "reading", "follow_capped"})
# What a lookup of a channel whose copies are kept (`holds_copies`), missing from the
# listing, answered.
NOT_IN_CHANNEL: Final = "not_in_channel"  # the app left it
GONE: Final = "gone"  # private, shared or deleted: the privacy removal takes its copies
UNREAD: Final = "unread"  # nothing settled: it is not counted missing
# Who takes the follow limit's places first: the channels read, then the waiting ones, then
# the ones back after they stopped, then new ones. A lower limit leaves out a waiting
# channel, which reads nothing yet, before a read one.
_PLACE_GROUP: Final = {"reading": 0, "pending_notice": 1, "stopped": 2, "overlap": 2}
# The `origin` of an entry a propose item offered; any other entry's is ''.
PROPOSE: Final = "propose"
# The workspace's public channels are listed for a propose item at most this often, and at
# once on a turn a person asked for: the listing method's published rate is 20 calls a
# minute.
PROPOSE_LIST_EVERY: Final = timedelta(hours=1)  # not a setting: the listing method's rate
PROPOSE_CHANNEL_PAGES: Final = 20  # not a setting: 20,000 channels, a minute at that rate
# The states of an offered channel nothing reads yet: offered, confirmed and waiting for
# the app or a place under the follow limit, or back to its notice after the notice
# changed before it was read. A confirmation of the current notice decides whether one
# waits for an admin (`awaits_confirmation`) or for the app (`awaits_member`).
UNREAD_OFFER_STATES: Final = frozenset({"proposed", "awaiting_member", "pending_notice"})
# The states of an offered channel that hold a place under the follow limit.
_HOLDS_A_PLACE: Final = UNREAD_OFFER_STATES | {"reading"}
# The states whose channel a source's follow or propose item holds: a newer source of the
# workspace leaves such a channel to it, offered and not read yet included.
CLAIMED_STATES: Final = FOLLOWED | UNREAD_OFFER_STATES


@dataclass(frozen=True, slots=True)
class Candidate:
    """A public channel the app is in, as the listing answered it."""

    channel_id: str
    name: str
    private: bool
    shared: bool
    archived: bool


@dataclass(frozen=True, slots=True)
class FollowItem:
    include: tuple[str, ...] = ()
    exclude: tuple[str, ...] = ()

    @classmethod
    def of(cls, item: Mapping[str, Any]) -> FollowItem:
        return cls(tuple(item.get("include") or ()), tuple(item.get("exclude") or ()))


@dataclass(frozen=True, slots=True)
class Confirmation:
    """An admin's confirmation that a channel's notice was posted: when, and the SHA-256 of
    the notice it was given for."""

    at: str
    notice_sha256: str


@dataclass(frozen=True, slots=True)
class Resolution:
    # False: the resolution failed, and `entries` are the ones given.
    read: bool
    # Every follow entry after the resolution.
    entries: Mapping[str, Mapping[str, str]]
    # Channels that began to wait for their notice.
    pending: tuple[str, ...] = ()
    # Listed channels read this turn.
    reading: tuple[str, ...] = ()
    # Names of the channels past the follow limit, in name order, at most
    # MAX_SKIPPED_NAMES, and how many there are.
    capped: tuple[str, ...] = ()
    capped_count: int = 0
    # Names of the channels an older source reads.
    overlap: tuple[str, ...] = ()
    # Channels whose copies the follow item stopped holding, and those read again.
    retire: tuple[str, ...] = ()
    restore: tuple[str, ...] = ()
    # Channel id -> its new name.
    renamed: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class Proposal:
    # False: the app's channel listing was incomplete or the notice was not built, and
    # `entries` are the ones given.
    read: bool
    # Every entry the propose item offered, after this turn.
    entries: Mapping[str, Mapping[str, str]]
    # Channels offered this turn.
    proposed: tuple[str, ...] = ()
    # Channels the app is in that are read this turn.
    reading: tuple[str, ...] = ()
    # How many channels the follow limit left no room to offer.
    capped_count: int = 0
    # Read channels whose copies the propose item stopped holding.
    retire: tuple[str, ...] = ()
    # Channel id -> its new name.
    renamed: Mapping[str, str] = field(default_factory=dict)


def matches(name: str, follow: FollowItem) -> bool:
    """Whether a channel name is followed: an `include` pattern matches it (any name
    without one) and no `exclude` pattern does. `*` matches any run of characters, `?`
    one."""
    if follow.include and not any(fnmatchcase(name, g) for g in follow.include):
        return False
    return not any(fnmatchcase(name, g) for g in follow.exclude)


def rules_by_origin(items: Iterable[Mapping[str, Any]]) -> dict[str, FollowItem]:
    """The patterns of a Slack source's follow and propose items, by the `origin` of the
    entries each holds ('' for the follow item's); an item the source does not hold is
    left out."""
    held = {"": follow_item(items), PROPOSE: propose_item(items)}
    return {origin: FollowItem.of(item) for origin, item in held.items() if item is not None}


def confirmations(stored: Any) -> dict[str, Confirmation]:
    """The well-formed confirmations of a sync state's `follow_confirmed` map."""
    raw = stored if isinstance(stored, dict) else {}
    return {
        cid: Confirmation(c["at"], c["notice_sha256"])
        for cid, c in raw.items()
        if isinstance(c, dict)
        and isinstance(c.get("at"), str)
        and isinstance(c.get("notice_sha256"), str)
    }


def _settled(entry: Mapping[str, Any], confirmation: Confirmation | None) -> bool:
    """Whether a waiting channel was confirmed since it began to wait."""
    return confirmation is not None and confirmation.at >= str(entry.get("pending_since") or "")


def _for_notice(confirmation: Confirmation | None, notice_sha256: str) -> Confirmation | None:
    """The confirmation while it was given for the current notice (`notice_sha256`, ''
    when it was not built, which no confirmation names); else None."""
    if confirmation is not None and confirmation.notice_sha256 == notice_sha256 != "":
        return confirmation
    return None


def starting(
    entry: Mapping[str, Any], confirmation: Confirmation | None, notice_sha256: str
) -> Confirmation | None:
    """The confirmation that starts a waiting channel's reading: one given since it began
    to wait, for the current notice; None when it does not."""
    current = _for_notice(confirmation, notice_sha256)
    return current if _settled(entry, current) else None


def holds_copies(entry: Mapping[str, Any]) -> bool:
    """Whether the source keeps a followed channel's copies: it is read, or the follow
    limit left it out after it was read."""
    return entry["follow"] in ("reading", "follow_capped") and bool(entry["confirmed_at"])


def still_matches(entry: Mapping[str, Any], follow: FollowItem) -> bool:
    """Whether the `follow` patterns match a followed channel's entry by its name; one
    whose name no listing gave yet is matched until a resolution names it."""
    name = str(entry.get("name") or "")
    return not name or matches(name, follow)


def waits(
    entry: Mapping[str, Any],
    confirmation: Confirmation | None,
    follow: FollowItem,
    notice_sha256: str,
) -> bool:
    """The one rule every reader of the waiting channels applies; a channel the patterns
    no longer match waits for nothing, and a resolution that lists it drops it."""
    return (
        entry.get("follow") == "pending_notice"
        and still_matches(entry, follow)
        and starting(entry, confirmation, notice_sha256) is None
    )


def _waits_of(
    entries: Mapping[str, Any],
    confirmed: Mapping[str, Confirmation],
    follow: FollowItem,
    notice_sha256: str,
) -> list[tuple[str, str, str]]:
    """The follow item's channels of `entries` that wait for their notice (`waits`),
    each (since, id, name), in no order: an offered channel waits for a confirmation of
    the propose item (`awaits_confirmation`)."""
    return [
        (str(e.get("pending_since") or ""), cid, str(e.get("name") or ""))
        for cid, e in entries.items()
        if isinstance(e, Mapping)
        and e.get("origin") != PROPOSE
        and waits(e, confirmed.get(cid), follow, notice_sha256)
    ]


def pending_summary(
    entries: Mapping[str, Any],
    confirmed: Mapping[str, Confirmation],
    follow: FollowItem,
    notice_sha256: str,
    *,
    named: bool = True,
) -> tuple[int, dict[str, str]]:
    """The count of channels waiting for their notice (`waits`), and the one waiting
    longest as {id, name, since} ({} when none waits), or as {since} alone without
    `named`: a private channel's id and name never reach a namespace's viewers."""
    found = _waits_of(entries, confirmed, follow, notice_sha256)
    if not found:
        return 0, {}
    since, cid, name = min(found)
    return len(found), {"id": cid, "name": name, "since": since} if named else {"since": since}


def cleared_state(*, proposing: bool = False) -> dict[str, Any]:
    """A sync state's follow keys as a source that holds no follow item keeps them, built
    new on each call so a caller may change them in place. A source that holds a propose
    item (`proposing`) keeps the ones its offers read, which are left out: the
    confirmations, and where the lookups of the read channels a listing misses go on
    from."""
    cleared = {
        "follow_confirmed": {},
        "follow_resolved_at": "",
        "follow_read": "",
        "follow_skipped": [],
        "follow_skipped_count": 0,
        "follow_pending_count": 0,
        "follow_pending_oldest": {},
        "follow_lookup_cursor": "",
    }
    if proposing:
        del cleared["follow_confirmed"], cleared["follow_lookup_cursor"]
    return cleared


def clear_follow_state(detail: dict[str, Any], *, proposing: bool = False) -> None:
    """Clear the follow keys `detail` holds (`cleared_state`): a turn that resolved the
    follow item before its removal and ended after it writes them back, and no later turn
    writes them."""
    cleared = cleared_state(proposing=proposing)
    detail.update((key, value) for key, value in cleared.items() if key in detail)


def cleared_propose_state() -> dict[str, Any]:
    """A sync state's propose keys as a source that holds no propose item keeps them."""
    return {
        "propose_listed_at": "",
        "propose_tried_at": "",
        "propose_read": "",
        "propose_count": 0,
        "propose_skipped_count": 0,
    }


def clear_propose_state(detail: dict[str, Any]) -> None:
    """Clear the propose keys `detail` holds, as `clear_follow_state` clears the follow
    keys."""
    detail.update((key, value) for key, value in cleared_propose_state().items() if key in detail)


def confirmed_waiting(detail: Mapping[str, Any]) -> bool:
    """Whether a channel of a sync state's `detail` that waits for its notice was confirmed
    since it began to wait: only then does the current notice decide what `waiting`
    answers, so a reader builds the notice only then."""
    stored = detail.get("slack_channels")
    entries = stored if isinstance(stored, dict) else {}
    return any(
        isinstance(entry := entries.get(cid), dict)
        and entry.get("follow") == "pending_notice"
        and entry.get("origin") != PROPOSE
        and _settled(entry, confirmation)
        for cid, confirmation in confirmations(detail.get("follow_confirmed")).items()
    )


def waiting(
    detail: Mapping[str, Any], follow: FollowItem, notice_sha256: str
) -> list[tuple[str, str, str]]:
    """The channels of a sync state's `detail` waiting for their notice (`waits`), each
    (since, id, name), in no order: the lister orders them."""
    stored = detail.get("slack_channels")
    entries = stored if isinstance(stored, dict) else {}
    confirmed = confirmations(detail.get("follow_confirmed"))
    return _waits_of(entries, confirmed, follow, notice_sha256)


def _offer_waits_since(entry: Mapping[str, Any]) -> str:
    """Since when an offered channel waits for its confirmation: since it went back to its
    notice, else since it was offered."""
    return str(entry.get("pending_since") or entry.get("proposed_since") or "")


def _confirms_offer(entry: Mapping[str, Any], confirmation: Confirmation | None) -> bool:
    """Whether `confirmation` was given since the offered channel began to wait."""
    return confirmation is not None and confirmation.at >= _offer_waits_since(entry)


def _unread_offer(entry: Mapping[str, Any], rules: FollowItem) -> bool:
    """Whether an entry is an offer nothing reads yet that its patterns (`rules`) still
    match: one they no longer match waits for nothing, and a turn drops it."""
    return (
        entry.get("origin") == PROPOSE
        and entry.get("follow") in UNREAD_OFFER_STATES
        and still_matches(entry, rules)
    )


def awaits_confirmation(
    entry: Mapping[str, Any],
    confirmation: Confirmation | None,
    rules: FollowItem,
    notice_sha256: str,
) -> bool:
    """The one rule every reader of the offered channels applies: an offer waits for an
    admin's confirmation until one of the current notice is given since it began to wait.
    One confirmed for a notice that changed since waits again, whether or not the app is
    in it, as the next turn sends it back to its notice."""
    current = _for_notice(confirmation, notice_sha256)
    return _unread_offer(entry, rules) and not _confirms_offer(entry, current)


def awaits_member(
    entry: Mapping[str, Any],
    confirmation: Confirmation | None,
    rules: FollowItem,
    notice_sha256: str,
) -> bool:
    """Whether a confirmed offer waits to be read: for a person to add the app, for the
    next turn, or for a place under the follow limit (`waits_for_a_place`). Its
    confirmation names the current notice, whether a turn took it (`awaiting_member`) or
    not yet."""
    current = _for_notice(confirmation, notice_sha256)
    return _unread_offer(entry, rules) and _confirms_offer(entry, current)


def waits_for_a_place(entry: Mapping[str, Any]) -> bool:
    """Whether a turn left a confirmed offer the app is in (`in_channel`) waiting for a
    place under the follow limit. One whose confirmation no turn took yet is read at the
    next turn when a place is free, so it waits for no place yet."""
    return entry.get("follow") == "awaiting_member" and bool(entry.get("in_channel"))


def confirmed_offer(detail: Mapping[str, Any]) -> bool:
    """Whether an offered channel of a sync state's `detail` was confirmed since it began
    to wait: only then does the current notice decide whether it still waits, so a reader
    builds the notice only then."""
    stored = detail.get("slack_channels")
    entries = stored if isinstance(stored, dict) else {}
    return any(
        isinstance(entry := entries.get(cid), dict)
        and entry.get("origin") == PROPOSE
        and entry.get("follow") in UNREAD_OFFER_STATES
        and _confirms_offer(entry, confirmation)
        for cid, confirmation in confirmations(detail.get("follow_confirmed")).items()
    )


def awaiting_confirmation(
    detail: Mapping[str, Any], rules: FollowItem, notice_sha256: str
) -> list[tuple[str, str, str]]:
    """The channels of a sync state's `detail` waiting for an admin's confirmation
    (`awaits_confirmation`), each (since, id, name), in no order: the lister orders
    them."""
    stored = detail.get("slack_channels")
    entries = stored if isinstance(stored, dict) else {}
    confirmed = confirmations(detail.get("follow_confirmed"))
    return [
        (_offer_waits_since(e), cid, str(e.get("name") or ""))
        for cid, e in entries.items()
        if isinstance(e, Mapping)
        and awaits_confirmation(e, confirmed.get(cid), rules, notice_sha256)
    ]


def propose(
    public: Sequence[Candidate] | None,
    members: Sequence[Candidate] | None,
    entries: Mapping[str, Mapping[str, str]],
    *,
    rules: FollowItem,
    held: frozenset[str],
    room: int,
    notice_sha256: str,
    looked_up: Mapping[str, str],
    confirmed: Mapping[str, Confirmation],
    now: str,
) -> Proposal:
    """The propose item's entries after one turn. `public` is the workspace's public
    channels from a complete listing (None: not listed this turn, or the listing failed);
    `members` the channels the app is in, from a complete listing (None: it was not, or the
    notice was not built, and nothing moves); `held` the channels a channel item, a follow
    entry or an older source holds, which are never offered and whose entries are dropped
    (`_leave_held`); `room` the places the follow limit leaves the propose item, which
    bound its entries, its reads (`_bound_reads`) and the reads its confirmations start;
    `rules` its patterns; `looked_up`, `confirmed`, `notice_sha256` and `now` as
    `resolve` takes them. The patterns apply on every turn that moves anything; new
    offers wait for a listing. Only `members` starts a reading: the public listing's word
    on the app's membership is never read."""
    if members is None or not notice_sha256:
        return Proposal(read=False, entries=entries)
    out = {cid: channel_entry(e) for cid, e in entries.items()}
    joined = {c.channel_id: c for c in members}
    renamed = _seen(out, joined)
    retire = _leave_held(out, held)
    retire += _leave_unmatched_offers(out, joined, rules)
    _left_out_turned(out, joined, now)
    free = _bound_reads(out, joined, confirmed, notice_sha256, now, room)
    _confirm_offers(out, joined, confirmed, notice_sha256, now, free)
    proposed: list[str] = []
    capped = 0
    if public is not None:
        renamed |= _renamed(out, {c.channel_id: c for c in public})
        eligible = {
            c.channel_id: c
            for c in public
            if not (c.private or c.shared or c.archived)
            and c.channel_id not in held
            and matches(c.name, rules)
        }
        _leave_offers(out, eligible)
        _tell_again(out, eligible, now)
        places = sum(e["follow"] in _HOLDS_A_PLACE for e in out.values())
        fresh = sorted(
            (c for cid, c in eligible.items() if _free_to_offer(out.get(cid))),
            key=lambda c: (c.name, c.channel_id),
        )
        free = max(0, room - places)
        for c in fresh[:free]:
            out[c.channel_id] = _offer(c.name, now)
            proposed.append(c.channel_id)
        capped = len(fresh) - len(proposed)
    retire += _stop_absent(out, joined, looked_up)
    _keep_stopped(out)
    for cid, e in out.items():
        # A confirmed offer the app is in waits for a place, not for a person to add it.
        e["in_channel"] = "1" if cid in joined and e["follow"] in UNREAD_OFFER_STATES else ""
    return Proposal(
        read=True,
        entries=out,
        proposed=tuple(proposed),
        reading=tuple(cid for cid, e in out.items() if cid in joined and e["follow"] == "reading"),
        capped_count=capped,
        retire=tuple(retire),
        renamed=renamed,
    )


def _left_out_turned(
    out: dict[str, dict[str, Any]], joined: Mapping[str, Candidate], now: str
) -> None:
    """Give each channel read from an offer that the follow limit left out, and that the
    app's listing shows private, shared or archived, the listing's status (`_turned`): no
    channel check reads it, and the privacy removal takes a shared one's copies as a read
    one's."""
    for cid, entry in list(out.items()):
        c = joined.get(cid)
        if entry["follow"] == "follow_capped" and c is not None:
            if c.private or c.shared or c.archived:
                _turned(out, c, now, private_source=False)


def _bound_reads(
    out: dict[str, dict[str, Any]],
    joined: Mapping[str, Candidate],
    confirmed: Mapping[str, Confirmation],
    notice_sha256: str,
    now: str,
    room: int,
) -> int:
    """Keep the channels read from an offer within `room`, in name order, the ones read
    first; the places left. One past it is left out (`follow_capped`), its copies and walk
    kept, as a followed channel past the limit is, so a lower limit leaves read offers out
    before the follow item's read channels. One left out is read again once a place is
    free and the app's listing shows it unchanged, while its confirmation names the
    current notice, and waits for its notice again when the notice changed."""
    free = max(0, room)
    for cid in _by_name(out, "reading"):
        if free:
            free -= 1
        else:
            out[cid] = channel_entry(out[cid], follow="follow_capped")
    for cid in _by_name(out, "follow_capped"):
        entry = out[cid]
        if not free or not _back_in_reach(entry, joined.get(cid)):
            continue
        if _for_notice(confirmed.get(cid), notice_sha256) is None:
            out[cid] = _rewait(entry, now)
        else:
            out[cid] = channel_entry(entry, follow="reading")
            free -= 1
    return free


def _back_in_reach(entry: Mapping[str, Any], c: Candidate | None) -> bool:
    """Whether a channel read from an offer that the follow limit left out is read again
    when a place is free: the app's listing shows it neither private nor shared, and no
    status stopped it."""
    return c is not None and not (c.private or c.shared) and entry["status"] not in STOPPED


def read_offer_places(
    offered: Mapping[str, Mapping[str, Any]],
    members: Sequence[Candidate],
    confirmed: Mapping[str, Confirmation],
    notice_sha256: str,
) -> int:
    """The places under the follow limit that the channels read from offers take before
    the follow item's waiting channels: one for each read, and one for each a lower limit
    left out that a free place reads again (`_bound_reads`), shown in the app's listing
    (`members`) and confirmed for the current notice."""
    joined = {c.channel_id: c for c in members}
    return sum(
        e["follow"] == "reading"
        or (
            e["follow"] == "follow_capped"
            and _back_in_reach(e, joined.get(cid))
            and _for_notice(confirmed.get(cid), notice_sha256) is not None
        )
        for cid, e in offered.items()
    )


def _by_name(out: Mapping[str, Mapping[str, Any]], state: str) -> list[str]:
    """The channels of `out` in `state`, by name."""
    return sorted(
        (cid for cid, e in out.items() if e["follow"] == state),
        key=lambda cid: (out[cid]["name"], cid),
    )


def _confirm_offers(
    out: dict[str, dict[str, Any]],
    joined: Mapping[str, Candidate],
    confirmed: Mapping[str, Confirmation],
    notice_sha256: str,
    now: str,
    free: int,
) -> None:
    """Move each offered channel a confirmation settles, in name order. One confirmed since
    it began to wait, for the current notice, is read from the confirmation when the app
    is in it and a read place is `free`, and waits for the app or the place otherwise
    (`awaiting_member`). One whose confirmation no longer names the current notice waits
    for its notice again at once, a confirmed one the app is not in included, so an admin
    can confirm it again before anyone adds the app. The follow item's channels read or
    waiting keep their places: a read started past the free places would leave one of
    them out at the next turn."""
    for cid, entry in sorted(out.items(), key=lambda kv: (kv[1]["name"], kv[0])):
        state = entry["follow"]
        if state not in UNREAD_OFFER_STATES:
            continue
        conf = confirmed.get(cid)
        if state != "awaiting_member" and not _confirms_offer(entry, conf):
            continue  # it waits for a confirmation
        current = _for_notice(conf, notice_sha256)
        if current is None or not _confirms_offer(entry, current):
            out[cid] = _rewait(entry, now)  # confirmed for a notice that changed since
        elif cid in joined and free > 0:
            out[cid] = _confirmed(entry, entry["name"], current)
            free -= 1
        else:
            out[cid] = channel_entry(entry, follow="awaiting_member")


def _leave_held(out: dict[str, dict[str, Any]], held: frozenset[str]) -> list[str]:
    """Drop each entry another holder took (`_drop`); the channels among them read from an
    offer, whose copies are retired, as the follow item's are when an older source takes
    them (`_left_to_older`). An offer not read yet leaves nothing behind."""
    taken = [cid for cid in out if cid in held]
    retire = [cid for cid in taken if holds_copies(out[cid])]
    for cid in taken:
        _drop(out, cid)
    return retire


def _leave_unmatched_offers(
    out: dict[str, dict[str, Any]], joined: Mapping[str, Candidate], rules: FollowItem
) -> list[str]:
    """Each entry the patterns no longer match by its name, on every turn, so a changed
    item settles before the next listing: an offer is dropped, nothing of it read, and a
    channel read that the app's listing shows leaves as a followed one does
    (`_leave_unmatched`); the stopped, whose copies are retired."""
    unmatched = {cid for cid, e in out.items() if not matches(e["name"], rules)}
    for cid in [c for c in unmatched if out[c]["follow"] in UNREAD_OFFER_STATES]:
        _drop(out, cid)
    return _leave_unmatched(out, unmatched & joined.keys())


def _leave_offers(out: dict[str, dict[str, Any]], eligible: Mapping[str, Candidate]) -> None:
    """Drop each offer a complete public listing no longer makes: its channel is gone,
    private, shared or archived, or another holder took it. A read channel's changes are
    the channel check's."""
    for cid in [cid for cid, e in out.items() if e["follow"] in UNREAD_OFFER_STATES]:
        if cid not in eligible:
            _drop(out, cid)


def _tell_again(
    out: dict[str, dict[str, Any]], eligible: Mapping[str, Candidate], now: str
) -> None:
    """Send each read offer, or one the follow limit left out after it was read, whose
    channel turned private or shared, and that a complete public listing makes again,
    back to wait for its notice: its audience changed, so its members are told again
    before anything more of it is read, as a followed channel's are (`_placed`)."""
    for cid, entry in out.items():
        if (
            cid in eligible
            and entry["follow"] in ("reading", "follow_capped")
            and entry["status"] in REMOVAL_CAUSE
        ):
            out[cid] = _rewait(entry, now)


def holding(entries: Mapping[str, Mapping[str, Any]]) -> frozenset[str]:
    """The channels `entries` hold against another holder of the source: every one but one
    that let its channel go (`_let_go`)."""
    return frozenset(cid for cid, e in entries.items() if not _let_go(e))


def _let_go(entry: Mapping[str, Any]) -> bool:
    """Whether an entry let its channel go to another holder: it stopped, and its copies
    owe no privacy removal."""
    return entry["follow"] == "stopped" and not _owes_removal(entry)


def _free_to_offer(entry: Mapping[str, Any] | None) -> bool:
    """Whether an eligible channel is offered now: one with no entry, or one whose entry
    let it go (`_let_go`)."""
    return entry is None or _let_go(entry)


def _offer(name: str, now: str) -> dict[str, Any]:
    return channel_entry(
        name=name, follow="proposed", origin=PROPOSE, followed_since=now, proposed_since=now
    )


def _rewait(entry: dict[str, Any], now: str) -> dict[str, Any]:
    """An offered channel waiting for its notice again, since `now`."""
    return channel_entry(entry, follow="pending_notice", pending_since=now, absent_resolutions="0")


def _keep_stopped(out: dict[str, dict[str, Any]]) -> None:
    """Keep at most FOLLOW_STOPPED_KEPT stopped entries whose copies owe no privacy
    removal, the latest followed first."""
    stopped = sorted(
        (e["followed_since"], cid)
        for cid, e in out.items()
        if e["follow"] == "stopped" and not _owes_removal(e)
    )
    for _, cid in stopped[: max(0, len(stopped) - FOLLOW_STOPPED_KEPT)]:
        del out[cid]


def resolve(
    candidates: Sequence[Candidate] | None,
    entries: Mapping[str, Mapping[str, str]],
    *,
    follow: FollowItem,
    explicit: frozenset[str],
    claimed: frozenset[str],
    cap: int,
    notice_sha256: str,
    private_allowed: bool,
    looked_up: Mapping[str, str],
    confirmed: Mapping[str, Confirmation],
    now: str,
) -> Resolution:
    """The follow entries after one resolution of the listing `candidates` (None: the
    resolution failed). `explicit` are the source's channel items, which read their channels
    themselves; `claimed` the channels an older source of the workspace holds; `looked_up`
    each missing reading channel's own answer (NOT_IN_CHANNEL, GONE or UNREAD);
    `confirmed` the source's confirmations, which no turn writes, each counted only when
    it names `notice_sha256`, the current notice's; `private_allowed` whether the source
    reads private channels; `now` ISO UTC to the second."""
    if candidates is None:
        return Resolution(read=False, entries=entries)
    out = {cid: channel_entry(e) for cid, e in entries.items() if cid not in explicit}
    listed = {c.channel_id: c for c in candidates}
    renamed = _seen(out, listed)
    matched = [c for c in candidates if c.channel_id not in explicit and matches(c.name, follow)]
    retire = _leave_unmatched(out, listed.keys() - {c.channel_id for c in matched})
    eligible = []
    for c in matched:
        if (private_allowed or not c.private) and not c.shared and not c.archived:
            eligible.append(c)
        elif c.channel_id in out:
            _turned(out, c, now, private_source=private_allowed)
    overlap, handed = _left_to_older(out, [c for c in eligible if c.channel_id in claimed], now)
    retire += handed
    places = sorted((c for c in eligible if c.channel_id not in claimed), key=_rank(out))
    pending, restore, capped = _place(out, places, cap, confirmed, notice_sha256, now)
    for cid in [cid for cid, e in out.items() if e["follow"] == "overlap"]:
        if cid not in overlap:
            _drop(out, cid)  # no longer listed, matched or held by an older source
    retire += _stop_absent(out, listed, looked_up)
    _keep_stopped(out)
    return Resolution(
        read=True,
        entries=out,
        pending=tuple(pending),
        reading=tuple(cid for cid, e in out.items() if cid in listed and e["follow"] == "reading"),
        capped=tuple(capped[:MAX_SKIPPED_NAMES]),
        capped_count=len(capped),
        overlap=tuple(sorted(listed[cid].name for cid in overlap)),
        retire=tuple(retire),
        restore=tuple(restore),
        renamed=renamed,
    )


def still_read(
    entries: Mapping[str, Mapping[str, str]], listing: Sequence[Candidate], follow: FollowItem
) -> tuple[str, ...]:
    """The channels a turn whose resolution failed goes on reading: the ones read under a
    confirmation that the listing, complete or cut short, shows and the follow item still
    matches. Nothing new is read and nothing stops; an unlisted channel waits for a
    resolution that reads."""
    return tuple(
        c.channel_id
        for c in listing
        if (e := entries.get(c.channel_id)) is not None
        and e["follow"] == "reading"
        and e["status"] not in STOPPED
        and matches(c.name, follow)
    )


def _seen(out: dict[str, dict[str, Any]], listed: Mapping[str, Candidate]) -> dict[str, str]:
    """Reset the absence count of each entry the app's listing shows and take its new
    name; the renamed."""
    for cid, e in out.items():
        if cid in listed:
            e["absent_resolutions"] = "0"
    return _renamed(out, listed)


def _renamed(out: dict[str, dict[str, Any]], listed: Mapping[str, Candidate]) -> dict[str, str]:
    """Take the new name of each listed entry; the renamed."""
    renamed: dict[str, str] = {}
    for cid, e in out.items():
        if (c := listed.get(cid)) is not None and c.name and c.name != e["name"]:
            renamed[cid] = e["name"] = c.name
    return renamed


def _leave_unmatched(out: dict[str, dict[str, Any]], unmatched: Collection[str]) -> list[str]:
    """Each followed channel listed that a pattern no longer matches leaves the follow
    item at this resolution: one whose copies are kept stops, and any other is dropped
    (`_drop`); the stopped, whose copies are retired."""
    retire = []
    for cid in [cid for cid, e in out.items() if cid in unmatched and e["follow"] in FOLLOWED]:
        if holds_copies(out[cid]):
            out[cid]["follow"] = "stopped"
            retire.append(cid)
        else:
            _drop(out, cid)
    return retire


def _turned(
    out: dict[str, dict[str, Any]], c: Candidate, now: str, *, private_source: bool
) -> None:
    """A followed channel the listing shows private (on a source of public channels),
    shared or archived. A waiting one leaves the follow item, nothing of it read
    (`_drop`). A read one is left to the channel check, which reads it; one the follow
    limit left out after it was read, which no check reads, takes the listing's status
    here as the check of the source (`private_source`) would give it, so the privacy
    removal takes its copies as a read one's. A status that stopped the channel is kept,
    as the check keeps it."""
    entry = out[c.channel_id]
    if entry["follow"] == "pending_notice":
        _drop(out, c.channel_id)
    elif (
        entry["follow"] == "follow_capped"
        and holds_copies(entry)
        and entry["status"] not in STOPPED
    ):
        status = channel_status(
            private=c.private,
            external=c.shared,
            archived=c.archived,
            member=True,
            private_source=private_source,
        )
        out[c.channel_id] = checked_entry(entry, status, c.name, now)


def _left_to_older(
    out: dict[str, dict[str, Any]], claimed: Sequence[Candidate], now: str
) -> tuple[list[str], list[str]]:
    """Mark each matched channel an older source holds `overlap`; the marked, and those
    whose copies were kept, which are retired."""
    retire = []
    for c in claimed:
        prior = out.get(c.channel_id)
        if prior is not None and holds_copies(prior):
            retire.append(c.channel_id)
        since = (prior or {}).get("followed_since") or now
        out[c.channel_id] = channel_entry(
            prior, name=c.name, follow="overlap", followed_since=since
        )
    return [c.channel_id for c in claimed], retire


def _place(
    out: dict[str, dict[str, Any]],
    places: Sequence[Candidate],
    cap: int,
    confirmed: Mapping[str, Confirmation],
    notice_sha256: str,
    now: str,
) -> tuple[list[str], list[str], list[str]]:
    """Give the first `cap` of `places` their entries (`_placed`) and mark the rest
    `follow_capped`; the channels that began to wait, the ones read again, and the names
    of the capped, sorted."""
    pending: list[str] = []
    restore: list[str] = []
    capped: list[str] = []
    for n, c in enumerate(places):
        prior = out.get(c.channel_id)
        if n >= cap:
            since = (prior or {}).get("followed_since") or now
            out[c.channel_id] = channel_entry(
                prior, name=c.name, follow="follow_capped", followed_since=since
            )
            capped.append(c.name)
            continue
        entry, moved = _placed(prior, c.name, confirmed.get(c.channel_id), notice_sha256, now)
        out[c.channel_id] = entry
        if moved == "pending":
            pending.append(c.channel_id)
        elif moved == "restore":
            restore.append(c.channel_id)
    return pending, restore, sorted(capped)


def _stop_absent(
    out: dict[str, dict[str, Any]], listed: Mapping[str, Candidate], looked_up: Mapping[str, str]
) -> list[str]:
    """Count each followed channel the listing missed (`_absent`): at ABSENT_LIMIT one whose
    copies are kept stops, and any other is dropped (`_drop`); the stopped."""
    retire = []
    for cid, e in list(out.items()):
        if cid not in listed and _absent(e, looked_up.get(cid, UNREAD)):
            if holds_copies(e):
                e["follow"] = "stopped"
                retire.append(cid)
            else:
                _drop(out, cid)
    return retire


def _drop(out: dict[str, dict[str, Any]], cid: str) -> None:
    """Drop the entry of a followed channel the source holds no copies of: one waiting,
    left out before it was read, or an older source's. One whose copies, read before it
    turned private, shared or was deleted, still owe their privacy removal stops instead,
    so the removal goes on."""
    if _owes_removal(out[cid]):
        out[cid]["follow"] = "stopped"
    else:
        del out[cid]


def _owes_removal(entry: Mapping[str, Any]) -> bool:
    """Whether a channel's copies still owe the privacy removal its status calls for: its
    entry is kept until the removal is done, or the copies would be retired instead."""
    return entry["status"] in REMOVAL_CAUSE and entry["removal"] != "done"


def _rank(entries: Mapping[str, Mapping[str, str]]) -> Callable[[Candidate], tuple[int, str, str]]:
    """The order channels take the follow limit's places in (`_PLACE_GROUP`), each group
    by name."""

    def rank(c: Candidate) -> tuple[int, str, str]:
        entry = entries.get(c.channel_id)
        return _PLACE_GROUP.get(entry["follow"] if entry else "", 3), c.name, c.channel_id

    return rank


def _placed(
    prior: dict[str, Any] | None,
    name: str,
    conf: Confirmation | None,
    notice_sha256: str,
    now: str,
) -> tuple[dict[str, Any], str]:
    """A channel's entry once it holds a place, and how it moved: `pending`, `restore`,
    or '' (it stays, or a confirmation starts its reading). A confirmation counts only
    for the current notice (`notice_sha256`)."""
    if prior is None:
        return _waiting(None, name, now), "pending"
    state = prior["follow"]
    current = _for_notice(conf, notice_sha256)
    if prior["status"] in REMOVAL_CAUSE and state != "pending_notice":
        # It was private, shared or gone: its audience changed, so its members are told again.
        return _waiting(prior, name, now), "pending"
    if state == "reading":
        return prior, ""
    if state == "pending_notice":
        if not _settled(prior, conf):
            return prior, ""
        if current is not None:
            return _confirmed(prior, name, current), ""
        # Confirmed for a notice that changed since: it waits for the current one.
        return _waiting(prior, name, now), "pending"
    if state == "follow_capped" and prior["confirmed_at"] and current is not None:
        # Read before the limit left it out; its copies were kept, and so is its walk.
        return channel_entry(prior, follow="reading"), ""
    if state in ("stopped", "overlap") and current is not None:
        return _confirmed(prior, name, current), "restore"
    return _waiting(prior, name, now), "pending"


def _waiting(prior: dict[str, Any] | None, name: str, now: str) -> dict[str, Any]:
    since = (prior or {}).get("followed_since") or now
    return channel_entry(
        prior,
        name=name,
        follow="pending_notice",
        followed_since=since,
        pending_since=now,
        absent_resolutions="0",
    )


def _confirmed(prior: dict[str, Any], name: str, conf: Confirmation) -> dict[str, Any]:
    """A channel read from its confirmation: a fresh entry, its walk starting over, that
    keeps whether a propose item offered it and since when."""
    return channel_entry(
        read_from=conf.at,
        name=name,
        follow="reading",
        followed_since=prior["followed_since"],
        confirmed_at=conf.at,
        notice_sha256=conf.notice_sha256,
        origin=prior["origin"],
        proposed_since=prior["proposed_since"],
    )


def _absent(entry: dict[str, Any], answer: str) -> bool:
    """Count a resolution that missed a followed channel: one whose copies are kept only
    when its own lookup says the app left it or it is gone, any other by the listing
    alone. An offer is never counted: it waits for a person to add the app, so the app
    is not in it. True at ABSENT_LIMIT."""
    if entry["follow"] not in FOLLOWED or (holds_copies(entry) and answer == UNREAD):
        return False
    if entry["origin"] == PROPOSE and entry["follow"] in UNREAD_OFFER_STATES:
        return False
    raw = entry["absent_resolutions"]
    absent = (int(raw) if raw.isdecimal() else 0) + 1
    entry["absent_resolutions"] = str(absent)
    return absent >= ABSENT_LIMIT


__all__ = [
    "ABSENT_LIMIT",
    "CLAIMED_STATES",
    "FOLLOWED",
    "FOLLOW_STOPPED_KEPT",
    "GONE",
    "MAX_SKIPPED_NAMES",
    "NOT_IN_CHANNEL",
    "PROPOSE",
    "PROPOSE_CHANNEL_PAGES",
    "PROPOSE_LIST_EVERY",
    "UNREAD",
    "UNREAD_OFFER_STATES",
    "Candidate",
    "Confirmation",
    "FollowItem",
    "Proposal",
    "Resolution",
    "awaiting_confirmation",
    "awaits_confirmation",
    "awaits_member",
    "clear_follow_state",
    "clear_propose_state",
    "cleared_propose_state",
    "cleared_state",
    "confirmations",
    "confirmed_offer",
    "confirmed_waiting",
    "holding",
    "holds_copies",
    "matches",
    "pending_summary",
    "propose",
    "read_offer_places",
    "resolve",
    "rules_by_origin",
    "starting",
    "still_matches",
    "still_read",
    "waiting",
    "waits",
    "waits_for_a_place",
]
