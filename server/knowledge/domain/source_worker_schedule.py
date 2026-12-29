"""When a source assigned to a worker subject is due, whether its turn lists everything,
and what a turn's outcome leaves in the source's sync state. Pure: no I/O.

A worker beside an account host asks for work (`knowledge.source.worker.claim`) and closes
each turn itself (`knowledge.source.worker.commit`). The state row those two ops read and
write is the source's sync state (`server/knowledge/store/sources.py`: a
`knowledge_source:<name>` row on ClickHouse, a `loom.cursors` row in Postgres mode), under
the keys of `TurnState`; a request (`knowledge.source.sync_now`) sets `requested_at` beside
them. Every key `TurnState` reads is in the row's `detail`, so the claims' offers read no
map entry.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import Any

from server.core.datetimes import as_aware_utc
from server.knowledge.domain import source_worker_held as holds
from server.knowledge.domain.mcp_worker_source import copied_at
from server.knowledge.domain.source_worker_observations import PARTITIONS_MAX
from server.knowledge.domain.sources import (
    CUT_ABSENCE_CHECK,
    CUT_RATE_LIMITED,
    CUT_READER_BOUND,
    FIRST_FULL_KEY,
    UPSTREAM_DISABLED,
    disabled_record,
)

OK = "ok"
IMPORTING = "importing"
NEEDS_RECONNECT = "needs_reconnect"
BLOCKED = "blocked"
FAILED = "failed"
REVOKED = "revoked"
# A status only a person ends: by changing the assignment, or for the first two and an
# API the upstream's admin turned off by asking for a sync.
NEEDS_PERSON = frozenset({NEEDS_RECONNECT, BLOCKED, REVOKED, UPSTREAM_DISABLED})
# What a turn that ended without an error leaves.
HEALTHY = frozenset({OK, IMPORTING})
# The code of a turn its upstream rate-limited, kept as the reason of its `failed` status.
RATE_LIMITED = "rate_limited"

# What a turn's error code leaves: the status, and whether the code is its reason.
_ERRORS: dict[str, tuple[str, bool]] = {
    "reconnect_required": (NEEDS_RECONNECT, False),
    "tool_not_allowed": (BLOCKED, True),
    "server_off": (BLOCKED, True),
    "mapping_changed": (BLOCKED, True),
    # The upstream reports another API version than the profile's mapping was reviewed
    # against: a person assigns the source a profile whose mapping names it.
    "api_version_changed": (BLOCKED, True),
    RATE_LIMITED: (FAILED, True),
    "upstream_unavailable": (FAILED, True),
    "timeout": (FAILED, True),
    "protocol": (FAILED, True),
    "internal": (FAILED, True),
    "access_revoked": (REVOKED, False),
    "upstream_disabled": (UPSTREAM_DISABLED, True),
}
ERROR_CODES = tuple(sorted(_ERRORS))
MAX_BACKOFF_SECONDS = 6 * 3600  # not a setting: the longest a failing source waits
MAX_CHECKPOINT_BYTES = 4096  # not a setting: the commit op's wire contract
SILENT_SECONDS = 86_400  # not a setting: a day, past which a healthy source counts as silent
# The digest of the field profile the source's reader last read through, as a commit
# names it: '' for a reader without one.
_FIELDS_DIGEST = "fields_digest"
# What a changed field profile leaves in the sync state, `{"from": <digest>, "at": <time>}`,
# until a full listing claimed after it completes with every document it listed sent
# again or held current and every copy it did not name judged (`ended`). `"unsent": true`
# on it says a turn of the listing under way, which may span turns, sent no put for a
# document that may hold a copy (`_UNSENT`).
_PROFILE_CHANGED = "profile_changed"
# The put statuses and counts of a document withheld for a reason of its own, not a
# failure, whose stored copy stays as it was; a turn's record counts them withheld
# (`source_passes.worker_counts`).
WITHHELD_PUTS = (
    "access_missing",
    "acl_stale",
    "withheld_n1",
    "mailbox_refused",
    "access_mismatch",
    "mailbox_members_unknown",
    "acl_too_large",
)
# The counts of a turn's documents it sent no put for that may hold a copy, which stays
# as it was made: `over_cap` stops only a put to an id with no copy, and `over_cap_moved`
# counts those of a document that moved whose copy stays, at the id listed or at the id
# it moved to.
_UNSENT = (
    "too_large",
    "failed",
    "over_cap_moved",
    "over_budget",
    *WITHHELD_PUTS,
    "profile_refused",
)
# The counts a reader's field profile adds to a turn's, as the sync block names them.
_FIELD_COUNTS = {
    "redactions_domain": "domain",
    "redactions_mask": "mask",
    "redactions_drop": "drop",
}
EXPIRED_WEEK_SECONDS = 7 * 86_400  # not a setting: the week the source list counts expiries in
# When a namespace admin asked for a qualification (`knowledge.source.sync_now` with
# `qualify`): it waits until a turn claimed after it reports on the assigned digest
# (`server.knowledge.app.conformance.requested`).
QUALIFY_REQUESTED_KEY = "qualify_requested_at"
# The kinds of element a worker's HTML conversion leaves out and counts, which a commit's
# `dropped_elements` names; a commit that names another is refused. A new kind joins this
# set a release before the worker's converter counts it, so a server one release behind
# a worker never refuses its commits, and leaves it a release after the converter stops.
DROPPED_KINDS = frozenset(
    {
        "script",
        "style",
        "nav",
        "header",
        "footer",
        "aside",
        "form",
        "img",
        "iframe",
        "video",
        "audio",
        "svg",
        "canvas",
        "object",
        "embed",
        # A table inside a table cell, read as the cell's text.
        "table_in_cell",
    }
)
# The turns that may keep the cursor on a page where a document failed for a reason the
# next pass may not meet (`upstream_unavailable`, `timeout`), counted until a commit moves
# it; the turn after them moves on, the document counted failed.
CURSOR_HOLD_PASSES = 3  # not a setting: the claim op's wire contract
# not a setting: how long after a turn that kept its cursor the next one starts, so an
# upstream that failed for a moment can recover before the page is listed again.
CURSOR_HOLD_WAIT_SECONDS = 60
# The turns that kept the stored cursor since a commit last moved it.
_CURSOR_HELD = "cursor_held"
# Why a turn counted a document `failed`: its fetch's code, a follow-up of its fetch that
# failed, a text that is not UTF-8, or the server's refusal of its upload. A commit that
# names another reason is refused whole, so a worker sends a reason added here only to a
# server that lists a `server_features` word for it, as a new `error` code is sent
# (`upstream_disabled`): an issue thread's three, a record the reader could not build
# from its paths or columns and one the server's format refused, under `issue_thread_put`.
FAILED_REASONS = (
    "checks_required",
    "denied",
    "follow_up_failed",
    "invalid_format",
    "invalid_text",
    "not_found",
    "protocol",
    "shape_column_invalid",
    "shape_record_incomplete",
    "source_address_taken",
    "timeout",
    "upstream_unavailable",
    "validation_failed",
)
# What a turn that ended `api_version_changed` leaves in the sync state,
# `{"digest", "approved", "reported", "at"}`: the profile digest it ran under, the version
# that profile's stored report named ('' for none), the version the upstream reported and
# when. A turn that ends otherwise drops it, and it is shown only while the source is
# assigned that digest and its last turn's reason is still `api_version_changed`
# (`api_version_held`).
_API_VERSION_HELD = "api_version_held"


def _text(value: Any) -> str:
    return value if isinstance(value, str) else ""


def _number(value: Any) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def _bounded(value: Any) -> dict[str, Any]:
    """A map of the sync state keyed by partition group; {} for one that is no object or
    holds more groups than a commit writes."""
    if not isinstance(value, dict) or len(value) > PARTITIONS_MAX + 1:
        return {}
    return {k: v for k, v in value.items() if isinstance(k, str)}


def group_counts(value: Any) -> dict[str, int]:
    """A count by partition group as the sync state keeps it (`absent_groups`,
    `absent_seen_by`); a count that is no whole number of 0 or more is left out."""
    return {
        k: v
        for k, v in _bounded(value).items()
        if isinstance(v, int) and not isinstance(v, bool) and v >= 0
    }


def held_partitions(value: Any) -> dict[str, tuple[int, int]]:
    """The held groups as the sync state keeps them (`held_partitions`, each group's
    `{absent, copies}`), as (absent, copies); an entry of another shape is left out."""
    held: dict[str, tuple[int, int]] = {}
    for group, entry in _bounded(value).items():
        if isinstance(entry, dict):
            absent, copies = _number(entry.get("absent")), _number(entry.get("copies"))
            if absent > 0 and copies > 0:
                held[group] = (absent, copies)
    return held


def held_shown(detail: dict[str, Any]) -> dict[str, tuple[int, int]]:
    """The partition groups a source's sync state shows as held: those the share guard
    holds while it holds a retirement (`absent_held`)."""
    if _number(detail.get("absent_held")) <= 0:
        return {}
    return held_partitions(detail.get("held_partitions"))


def held_records(held: dict[str, tuple[int, int]]) -> list[dict[str, Any]]:
    """The held groups `held` ((absent, copies) by group) as the answers name them,
    {partition, absent, copies} by partition name."""
    return [
        {"partition": group, "absent": absent, "copies": copies}
        for group, (absent, copies) in sorted(held.items())
    ]


def parsed_time(value: object) -> datetime | None:
    """A time a sync state stores, as ISO 8601 text, in aware UTC; None for an empty or
    unreadable value, or one that is no text."""
    if not isinstance(value, str) or not value:
        return None
    try:
        return as_aware_utc(datetime.fromisoformat(value))
    except ValueError:
        return None


@dataclass(frozen=True)
class TurnState:
    """The part of a stored sync state the turn ops read; a key of another type reads
    as unset."""

    requested_at: str = ""
    # Whether the waiting request asked for a full listing.
    request_full: bool = False
    # Whether the waiting request accepts a retirement the share guard held: the stored
    # `accept_absent` is that request's own stamp, so one left by a request that ended,
    # or was stamped again, accepts nothing.
    request_accept_absent: bool = False
    # Whether a full request was made while a turn that started with the waiting one
    # ran: that turn's end makes it the waiting request.
    full_again: bool = False
    # The worker's own cursor, at most MAX_CHECKPOINT_BYTES; returned by claim only.
    checkpoint: str = ""
    # The turn whose commit wrote last (the row version it ran on and the digest of its
    # claim), and that turn's highest `seq`.
    turn: str = ""
    turn_seq: int = 0
    # Whether that turn's last commit landed: its retry is answered without its lease.
    turn_done: bool = False
    turn_ended_at: str = ""
    # The registry row's version the last ended turn ran on.
    turn_version: int = 0
    turn_partial: bool = False
    # Whether the last ended turn's time cut the absence check of its complete listing:
    # the stored `absence_cut_at` is that turn's end stamp, so a stamp an earlier turn
    # left, which a build without the key did not clear, says nothing.
    turn_absence_cut: bool = False
    last_full_at: str = ""
    verified_at: str = ""
    # Whole seconds between the last two turns that ended without an error; 0 until the
    # first turn of the source's second pass.
    verified_gap_s: int = 0
    # When the source's copies were last queued for retirement because nobody had
    # verified it within the copy age bound.
    copies_expired_at: str = ""
    failures: int = 0
    not_before: str = ""
    status: str = ""
    reason: str = ""
    # The row version a status that needs a person was decided on.
    decided_version: int = 0
    counts: dict[str, int] = field(default_factory=dict)
    # Copies the commits of that turn retired; with revoked access, every copy the
    # source held when its retirement was queued.
    retired: int = 0
    # `absent` observations the commits of that turn carried, applied or held; 0 for a
    # count stored for another turn (`absent_turn`).
    absent_seen: int = 0
    # The absent total of the last turn that measured its share while its retirement is
    # held, 0 when it was applied; and the copies that share was measured against.
    absent_held: int = 0
    copies: int = 0
    # The copies of each partition group that turn measured, the `absent` observations
    # of each group its commits carried, and those of a copy the partition read found
    # none of, counted in no group; {} and 0 for counts stored for another turn
    # (`absent_turn`, `absent_groups_turn`).
    absent_groups: dict[str, int] = field(default_factory=dict)
    absent_seen_by: dict[str, int] = field(default_factory=dict)
    absent_unfound: int = 0
    # The partition groups whose absences the last turn that measured its share holds,
    # as (absent, copies); {} when none is.
    held_partitions: dict[str, tuple[int, int]] = field(default_factory=dict)


def turn_state(detail: dict[str, Any]) -> TurnState:
    counts = detail.get("counts")
    requested_at = _text(detail.get("requested_at"))
    turn = _text(detail.get("turn"))
    turn_ended_at = _text(detail.get("turn_ended_at"))
    # Whether the share guard's counts are of the turn that wrote last, and its partition
    # groups too: a commit of a build without partitions writes the counts alone and
    # leaves the groups as it read them, another turn's when it answered the turn's first
    # `absent` commit and this turn's when it answered a later one.
    this_turn = detail.get("absent_turn") == turn
    groups = this_turn and detail.get("absent_groups_turn") == turn
    return TurnState(
        requested_at=requested_at,
        request_full=detail.get("full") is True,
        request_accept_absent=bool(requested_at) and detail.get("accept_absent") == requested_at,
        full_again=detail.get("full_again") is True,
        checkpoint=_text(detail.get("checkpoint")),
        turn=turn,
        turn_seq=_number(detail.get("turn_seq")),
        turn_done=detail.get("turn_done") is True,
        turn_ended_at=turn_ended_at,
        turn_version=_number(detail.get("turn_version")),
        turn_partial=detail.get("turn_partial") is True,
        turn_absence_cut=bool(turn_ended_at) and detail.get("absence_cut_at") == turn_ended_at,
        last_full_at=_text(detail.get("last_full_at")),
        verified_at=_text(detail.get("verified_at")),
        verified_gap_s=_number(detail.get("verified_gap_s")),
        copies_expired_at=_text(detail.get("copies_expired_at")),
        failures=_number(detail.get("failures")),
        not_before=_text(detail.get("not_before")),
        status=_text(detail.get("status")),
        reason=_text(detail.get("reason")),
        decided_version=_number(detail.get("decided_version")),
        counts={k: _number(v) for k, v in counts.items()} if isinstance(counts, dict) else {},
        retired=_number(detail.get("retired")),
        absent_seen=_number(detail.get("absent_seen")) if this_turn else 0,
        absent_held=_number(detail.get("absent_held")),
        copies=_number(detail.get("copies")),
        absent_groups=group_counts(detail.get("absent_groups")) if groups else {},
        absent_seen_by=group_counts(detail.get("absent_seen_by")) if groups else {},
        absent_unfound=_number(detail.get("absent_unfound")) if groups else 0,
        held_partitions=held_partitions(detail.get("held_partitions")),
    )


def interval_seconds(
    *, selection: str, changed_since: bool, sync_interval: int, full_interval: int
) -> int:
    """Seconds between a source's turns: the sync interval for named documents and for a
    container asked only for what changed, the full interval for a container listed
    whole each time."""
    return sync_interval if selection == "selected" or changed_since else full_interval


def gap_seconds(state: TurnState, *, interval: int) -> int:
    """Seconds between the source's verified turns: the gap its last two left, and
    until the first turn of its second pass `interval`, what its schedule gives
    (`interval_seconds`)."""
    return state.verified_gap_s if state.verified_gap_s > 0 else interval


def needs_person(state: TurnState, version: int) -> bool:
    """Whether no turn starts until a person acts: the status was decided on this row
    version and nothing has asked since. A request ends the wait of `needs_reconnect`,
    `blocked` and `upstream_disabled`; only a new row version ends `revoked`."""
    if state.status not in NEEDS_PERSON or state.decided_version != version:
        return False
    return state.status == REVOKED or not state.requested_at


def due_at(state: TurnState, *, version: int, interval: int, now: datetime) -> datetime:
    """When the source's next turn may start, `now` or earlier when it is due: at once
    for a request, after a partial turn and for a registration changed since the last
    turn, else an interval after that turn ended; and never before `not_before` unless a
    request is set."""
    if state.requested_at:
        return now
    ended = parsed_time(state.turn_ended_at)
    at_once = state.turn_partial or ended is None or version != state.turn_version
    at = now if at_once or ended is None else ended + timedelta(seconds=interval)
    held = parsed_time(state.not_before)
    return at if held is None else max(at, held)


def due(state: TurnState, *, version: int, interval: int, now: datetime) -> bool:
    return due_at(state, version=version, interval=interval, now=now) <= now


def full(
    state: TurnState, *, version: int, full_interval: int, now: datetime, periodic: bool = True
) -> bool:
    """Whether the turn lists everything: the request asks for it, no full listing has
    completed within the full interval, or the registration changed since the last
    turn. Without `periodic`, for a source only its owner lists (a push source), only a
    request that asks for it: a turn made full by age would read the owner's incremental
    load as a whole listing."""
    asked = bool(state.requested_at) and state.request_full
    if not periodic:
        return asked
    listed = parsed_time(state.last_full_at)
    return (
        asked
        or listed is None
        or now - listed >= timedelta(seconds=full_interval)
        or version != state.turn_version
    )


def full_listing_owed(state: TurnState) -> bool:
    """Whether the source owes a complete full listing: a request for one waits, beside a
    running turn's own request too (`full_again`), or none has completed since the last
    one ended short, since its copies expired, or ever (`last_full_at` is ''). Until one
    completes, a document the source holds may have no copy stored yet."""
    asked = bool(state.requested_at) and state.request_full
    return asked or state.full_again or not state.last_full_at


def verified_stamp(state: TurnState, *, created_at: datetime) -> datetime:
    """When the source's connection was last verified: when its worker last ended a turn
    without an error, or the source's creation when that never happened or its time does
    not parse. A paused source has the stamp any other has."""
    return parsed_time(state.verified_at) or created_at


def unverified_seconds(state: TurnState, *, created_at: datetime, now: datetime) -> float:
    """Seconds since the source's connection was last verified (`verified_stamp`). The
    worker's own statement, which bounds how long a silent worker's copies are served;
    it is no evidence of a reader's permission."""
    return (now - verified_stamp(state, created_at=created_at)).total_seconds()


def silent(
    state: TurnState, *, created_at: datetime, paused: bool, now: datetime, max_age: int
) -> bool:
    """Whether the source is silent: it is not paused, its last turn ended ok or
    importing, and nobody has verified it for more than SILENT_SECONDS and at most
    `max_age`, the copy age bound, so its copies are still stored."""
    if paused or state.status not in HEALTHY:
        return False
    return SILENT_SECONDS < unverified_seconds(state, created_at=created_at, now=now) <= max_age


def source_freshness(
    detail: dict[str, Any] | None, *, worker_copy_digest: str | None, now: datetime
) -> str:
    """Whether the source of a worker's copy is syncing, from the source's sync state
    `detail` (None when it has no row or was not read): `unchanged`, `not_syncing` or
    `unknown`. An MCP worker source's copy (`worker_copy_digest`, the resource digest
    its address names) is judged by its own copied stamp alone: the state keeps one
    per resource. An assigned source's copy is `not_syncing` when the source needs a
    person, its last turn failed or nobody verified it for more than SILENT_SECONDS,
    and `unchanged` only when a verified turn was read and the status is in HEALTHY.
    A state with no stamp, or a status this build does not know, is `unknown`."""
    if detail is None:
        return "unknown"
    if worker_copy_digest is not None:
        status, stamp = OK, parsed_time(copied_at(detail, worker_copy_digest))
    else:
        state = turn_state(detail)
        if state.status in NEEDS_PERSON or state.status == FAILED:
            return "not_syncing"
        status, stamp = state.status, parsed_time(state.verified_at)
    if stamp is None:
        return "unknown"
    if (now - stamp).total_seconds() > SILENT_SECONDS:
        return "not_syncing"
    return "unchanged" if status in HEALTHY else "unknown"


def expired_within(copies_expired_at: str, *, now: datetime) -> bool:
    """Whether a source's copies were retired for their age (`copies_expired_at`, as the
    state holds it) within the last EXPIRED_WEEK_SECONDS; False for an empty or unreadable time."""
    at = parsed_time(copies_expired_at)
    return at is not None and (now - at).total_seconds() <= EXPIRED_WEEK_SECONDS


def outcome(error: str, listing: str) -> tuple[str, str]:
    """(status, reason) a turn that ended with `error` leaves; KeyError for an error code
    the table does not hold."""
    if not error:
        return (OK if listing == "complete" else IMPORTING), ""
    status, named = _ERRORS[error]
    return status, error if named else ""


def backoff_seconds(interval: int, failures: int) -> int:
    """Seconds a source that failed `failures` turns in a row waits: the interval
    doubled for each, MAX_BACKOFF_SECONDS at most."""
    return int(min(interval * 2 ** min(failures, 32), MAX_BACKOFF_SECONDS))


def own_request(state: TurnState, claimed_at: datetime) -> bool:
    """Whether the waiting request is the one the turn claimed at `claimed_at` started
    with: it was set by then. A later one waits for the next turn."""
    asked = parsed_time(state.requested_at)
    return asked is not None and asked <= claimed_at


def accepts_absent(state: TurnState, claimed_at: datetime) -> bool:
    """Whether the turn claimed at `claimed_at` started with a request that accepts the
    retirement the share guard holds: an acceptance asked after the claim is the next
    turn's."""
    return state.request_accept_absent and own_request(state, claimed_at)


def claimed_full(
    state: TurnState,
    *,
    version: int,
    full_interval: int,
    claimed_at: datetime,
    periodic: bool = True,
) -> bool:
    """Whether the turn claimed at `claimed_at` on row version `version` was answered
    `full`: `full` on the state as that claim saw it, where a request set since is not
    its own."""
    claimed = (
        state
        if own_request(state, claimed_at)
        else replace(state, requested_at="", request_full=False)
    )
    return full(
        claimed, version=version, full_interval=full_interval, now=claimed_at, periodic=periodic
    )


def fields_read(
    detail: dict[str, Any], fields_digest: str | None, *, claimed_at: datetime
) -> dict[str, Any]:
    """The sync state `detail` once a commit of the turn claimed at `claimed_at` named
    the field profile its reader reads through: `fields_digest`, '' for a reader
    without one, or None from a turn that bound no reader or a worker that names none,
    which changes nothing. Another digest than the stored one marks the state
    (`_PROFILE_CHANGED`) at the claim, so the turn's own listing is the one the mark
    waits for, and starts it with no document unsent; a digest that stays the same, ''
    included, never marks it. A state that stores no digest reads as '' once a commit
    landed, since a worker without field profiles made its copies, and a source's first
    commit marks nothing. An earlier change still marked keeps its digest, the one the
    oldest copies may have been made under."""
    if fields_digest is None:
        return detail
    after = {**detail, _FIELDS_DIGEST: fields_digest}
    held = detail.get(_FIELDS_DIGEST)
    if isinstance(held, str):
        was = held
    elif _text(detail.get("turn")):
        was = ""
    else:
        return after
    if was != fields_digest:
        held = detail.get(_PROFILE_CHANGED)
        if isinstance(held, dict) and isinstance(held.get("from"), str):
            was = held["from"]
        after[_PROFILE_CHANGED] = {"from": was, "at": claimed_at.isoformat()}
    return after


def _held_passes(detail: Mapping[str, Any]) -> int:
    """The turns that kept the stored cursor since it last moved, CURSOR_HOLD_PASSES at
    most; a count that does not read is none."""
    return min(max(_number(detail.get(_CURSOR_HELD)), 0), CURSOR_HOLD_PASSES)


def cursor_hold_left(detail: Mapping[str, Any]) -> int:
    """The turns that may still keep the stored cursor on a page with a document that
    failed for a reason the next pass may not meet: CURSOR_HOLD_PASSES, less those that
    kept it since it last moved."""
    return CURSOR_HOLD_PASSES - _held_passes(detail)


def cursor_noted(detail: dict[str, Any], *, kept: bool, held: bool) -> dict[str, Any]:
    """The sync state `detail` once a commit landed, `kept` when it carries the cursor the
    state stored for the same registration, and `held` when the turn it ended kept that
    cursor: any other cursor drops the count of the turns that kept the stored one, and a
    turn that kept it adds one, CURSOR_HOLD_PASSES at most."""
    after = dict(detail)
    if not kept:
        after.pop(_CURSOR_HELD, None)
    if held:
        after[_CURSOR_HELD] = min(_held_passes(after) + 1, CURSOR_HOLD_PASSES)
    return after


def _whole_counts(detail: dict[str, Any], key: str) -> dict[str, int]:
    """The counts by name the state holds at `key`; one that is no whole number of 0 or
    more is left out, never shown as 0."""
    counts = detail.get(key)
    if not isinstance(counts, dict):
        return {}
    return {
        name: count
        for name, count in counts.items()
        if isinstance(name, str) and type(count) is int and count >= 0
    }


def _mark_read_under(detail: dict[str, Any], claimed_at: datetime) -> dict[str, Any] | None:
    """The profile mark of `detail` when it was set by the time a turn was claimed at
    `claimed_at`, so that turn read under the changed profile; None otherwise."""
    mark = detail.get(_PROFILE_CHANGED)
    if not isinstance(mark, dict):
        return None
    marked = parsed_time(mark.get("at"))
    return mark if marked is not None and marked <= claimed_at else None


def profile_noted(
    detail: dict[str, Any], counts: dict[str, int], *, full: bool, claimed_at: datetime
) -> dict[str, Any]:
    """The sync state `detail` once a commit of the turn claimed at `claimed_at`, `full`
    when it lists everything, carried the turn's `counts` so far. A full turn read under
    a changed profile that sent no put for a document that may hold a copy notes it on
    the mark, so the listing it is part of does not clear the mark (`ended`)."""
    after = dict(detail)
    mark = _mark_read_under(detail, claimed_at)
    if full and mark is not None and any(counts.get(k) for k in _UNSENT):
        after[_PROFILE_CHANGED] = {**mark, "unsent": True}
    return after


def ended(
    detail: dict[str, Any],
    *,
    version: int,
    listing: str,
    error: str,
    interval: int,
    full_interval: int,
    claimed_at: datetime,
    now: datetime,
    absence_cut: bool = False,
    absence_checked: bool = False,
    absent_held: bool = False,
    disabled_action: str = "",
    periodic: bool = True,
    held: bool = False,
) -> dict[str, Any]:
    """The sync state a turn's last commit leaves, from the state `detail` it read; the
    turn was claimed at `claimed_at` on row version `version` (`periodic`: whether its
    source's turns are full by age, `full`), `absence_cut` says its
    time cut the absence check of its complete listing, `absence_checked` that every
    copy the listing did not name was judged, by an absence check that ran to its end or
    for a source whose listing names each document it holds, `absent_held` that the
    share guard holds the retirement of the copies it found absent, and `held` that the
    turn kept its cursor, so the next one waits CURSOR_HOLD_WAIT_SECONDS. A source's
    first full listing records when it was claimed (`changes_from`) and its first
    complete one when it ended (`first_full_at`), each once. A full listing that
    completes sweeps the record of the puts a required suite holds, and revoked access
    clears it (`source_worker_held`). One read under a changed field profile clears the
    mark when none of its turns noted a document unsent (`profile_noted`), every copy it
    did not name was judged and its absence check retired every copy it found absent,
    and otherwise clears the note, so the next listing is judged on its own. A turn that
    ended `upstream_disabled` records what an admin does (`disabled_action`) and when,
    under the code alone: no upstream text leaves the worker; any other ending clears
    it."""
    state = turn_state(detail)
    own = own_request(state, claimed_at)
    was_full = claimed_full(
        state,
        version=version,
        full_interval=full_interval,
        claimed_at=claimed_at,
        periodic=periodic,
    )
    status, reason = outcome(error, listing)
    stamp = now.replace(microsecond=0).isoformat()
    complete = listing == "complete" and not error
    after = dict(detail)
    after.update(
        turn_ended_at=stamp,
        turn_version=version,
        turn_partial=listing == "partial" and not error,
        status=status,
        reason=reason,
        failures=state.failures + 1 if error else 0,
    )
    after.pop("not_before", None)
    after.pop("decided_version", None)
    after.pop("absence_cut_at", None)
    _record_disabled(after, status, disabled_action, stamp)
    if absence_cut:
        after["absence_cut_at"] = stamp
    if status in NEEDS_PERSON:
        after["decided_version"] = version
    if status == FAILED:
        wait = timedelta(seconds=backoff_seconds(interval, after["failures"]))
        after["not_before"] = (now + wait).replace(microsecond=0).isoformat()
    elif held:
        wait = timedelta(seconds=CURSOR_HOLD_WAIT_SECONDS)
        after["not_before"] = (now + wait).replace(microsecond=0).isoformat()
    if not error:
        after.update(_verified(state, now, stamp))
    if was_full:
        # A full listing that has not completed leaves none recorded, so every later
        # turn is full until one completes.
        after["last_full_at"] = stamp if complete else ""
        # Set once: the first full listing's claim.
        after.setdefault("changes_from", claimed_at.replace(microsecond=0).isoformat())
        if complete:
            # Set once: the end of the first full listing that completed.
            after.setdefault(FIRST_FULL_KEY, stamp)
            # The listing named every document: a held put it did not repeat is of a
            # document that left the source or whose text is the stored copy's again.
            after = holds.swept(after)
            mark = _mark_read_under(after, claimed_at)
            if mark is not None:
                # A listing that left a copy as it was made keeps the mark for the next:
                # a document it sent no put for, a copy it did not name and no absence
                # check judged, as after a listing resumed from a checkpoint or a check
                # cut short, or one its check found absent and the share guard holds.
                if mark.get("unsent") is True or not absence_checked or absent_held:
                    after[_PROFILE_CHANGED] = {k: v for k, v in mark.items() if k != "unsent"}
                else:
                    after.pop(_PROFILE_CHANGED)
    if status == REVOKED:
        # The source reads no document and every copy goes: nothing it listed is held.
        after = holds.cleared(after)
    # A turn that ended answers the request it started with, unless its listing goes on:
    # after an error the back-off, or the person the status names, decides the next turn.
    if own and (complete or error):
        after.pop("requested_at", None)
        after.pop("full", None)
        # An acceptance is the request's: it goes with it, for one turn only.
        after.pop("accept_absent", None)
        # A full request made while the turn ran waits from here on, stamped after the
        # claim as any request made during a turn is: the next turn starts with it, and
        # after an error it starts that turn as a request made then would. So does a
        # qualification asked while the turn ran, which only a turn claimed after it runs.
        after.pop("full_again", None)
        if state.full_again:
            after.update(requested_at=now.isoformat(timespec="microseconds"), full=True)
        elif _asked_since(detail, claimed_at):
            after.update(requested_at=now.isoformat(timespec="microseconds"), full=False)
    return after


def _record_disabled(after: dict[str, Any], status: str, action: str, stamp: str) -> None:
    """Record in `after` what an admin does about an upstream that turned its API off
    (`action`) and when (`stamp`), under the code alone, for a turn that ended `status`
    `upstream_disabled`; any other ending clears the record."""
    after.pop("disabled", None)
    if status == UPSTREAM_DISABLED:
        after["disabled"] = {"reason": UPSTREAM_DISABLED, "action": action, "at": stamp}


def _verified(state: TurnState, now: datetime, stamp: str) -> dict[str, Any]:
    """What a turn that ended with no error writes: `verified_at`, and the gap since the
    last verified turn. The gap is kept only between two stamps: a first verified turn
    writes no key, and a stamp ahead of `now` keeps 0."""
    keys: dict[str, Any] = {}
    verified = parsed_time(state.verified_at)
    if verified is not None:
        gap = max(0, int((now.replace(microsecond=0) - verified).total_seconds()))
        # A turn that goes on with a partial listing is the same pass over the source, due
        # at once: it keeps the gap that pass began with when that is the longer, and
        # writes none when the pass is the source's first, so the gap says how far apart
        # the passes are.
        if not state.turn_partial:
            keys["verified_gap_s"] = gap
        elif state.verified_gap_s:
            keys["verified_gap_s"] = max(gap, state.verified_gap_s)
    return keys | {"verified_at": stamp}


def _asked_since(detail: dict[str, Any], claimed_at: datetime) -> bool:
    """Whether a qualification was asked after the turn claimed at `claimed_at` started."""
    asked = parsed_time(detail.get(QUALIFY_REQUESTED_KEY))
    return asked is not None and asked > claimed_at


def api_version_noted(
    detail: dict[str, Any], *, profile_digest: str, approved: str, reported: str, now: datetime
) -> dict[str, Any]:
    """The sync state of a turn whose last commit ended it `api_version_changed` under
    `profile_digest`: the source held, `approved` against the version the upstream
    `reported`."""
    held = {
        "digest": profile_digest,
        "approved": approved,
        "reported": reported,
        "at": now.replace(microsecond=0).isoformat(),
    }
    return {**detail, _API_VERSION_HELD: held}


def api_version_dropped(detail: dict[str, Any]) -> dict[str, Any]:
    """The sync state of a turn whose last commit ended it otherwise: no hold."""
    after = dict(detail)
    after.pop(_API_VERSION_HELD, None)
    return after


def api_version_held(detail: dict[str, Any], profile_digest: str) -> dict[str, str] | None:
    """The API version hold the sync block shows, `{approved, reported, at}`; None for
    none, for one held under another profile digest than `profile_digest`, since
    assigning the source another profile ends the hold, and for one beside another
    reason, which a build that does not know the hold carried over with the rest of the
    state when it ended a turn."""
    held = detail.get(_API_VERSION_HELD)
    if not isinstance(held, dict) or not profile_digest or held.get("digest") != profile_digest:
        return None
    if detail.get("reason") != "api_version_changed":
        return None
    return {key: _text(held.get(key)) for key in ("approved", "reported", "at")}


def cut_reason_of(state: TurnState) -> str:
    """Which bound cut an assigned source's ended turn short; '' when it ran to its end.
    A partial listing is the worker's or its reader's own bound: the commit says only
    that the listing goes on."""
    if state.turn_partial:
        return CUT_READER_BOUND
    if state.turn_absence_cut:
        return CUT_ABSENCE_CHECK
    if rate_limited(state.status, state.reason):
        return CUT_RATE_LIMITED
    return ""


def rate_limited(status: str, reason: object) -> bool:
    """Whether a turn ended on its upstream's rate limit: `failed`, with the code as its
    reason. The source waits out the limit, as a native turn that reads `rate_limited`
    does."""
    return status == FAILED and reason == RATE_LIMITED


def shown(detail: dict[str, Any], *, version: int, interval: int, now: datetime) -> dict[str, Any]:
    """What every reader of the namespace sees of an assigned source's sync: the waiting
    request, the last turn's end, status and reason, which bound cut that turn short,
    when the source was last verified, the seconds between its verified turns
    (`gap_seconds`) and when its next turn is due ('' while a person must act), when its
    copies were last retired for their age, when a full listing last and first completed, the
    retirement the share guard holds with the copies it was measured against (both 0
    when none is held) and the partitions it holds, the turn's counts and the copies it
    retired as the sync block names them, why its failed documents failed, the counts its
    reader last reported, the elements the HTML conversion of the turn's documents left
    out, whether a changed profile is still to be rewritten, what the turn's field profile
    did (None for nothing), the links and facet values of its uploads not kept or not
    stored, and with `upstream_disabled` what an admin of the upstream does. A worker that
    puts originals also reports the originals its turn handed to transcription
    (`pending_transcription`, None for none) and the objects it handled by media type."""
    state = turn_state(detail)
    counts = state.counts
    refused = {k: counts[k] for k in _REFUSED_COUNTS if counts.get(k)}
    waiting = needs_person(state, version)
    return {
        "requested_at": state.requested_at,
        "last_synced_at": state.turn_ended_at,
        "status": state.status,
        "reason": state.reason,
        "cut_reason": cut_reason_of(state),
        "verified_at": state.verified_at,
        "verified_gap_seconds": gap_seconds(state, interval=interval),
        "copies_expired_at": state.copies_expired_at,
        "last_full_at": state.last_full_at,
        FIRST_FULL_KEY: _text(detail.get(FIRST_FULL_KEY)),
        "absent_held": state.absent_held,
        "copies": state.copies if state.absent_held else 0,
        "held_partitions": held_records(held_shown(detail)),
        "next_due_at": ""
        if waiting
        else due_at(state, version=version, interval=interval, now=now)
        .replace(microsecond=0)
        .isoformat(),
        "documents_seen": counts.get("listed", 0),
        "changed": counts.get("uploaded", 0),
        "removed": state.retired,
        "unconverted": sum(refused.values()),
        "unconverted_reasons": refused,
        "failed_reasons": _whole_counts(detail, "failed_reasons"),
        "reader_stats": reader_stats(detail),
        "dropped_elements": _whole_counts(detail, "dropped_elements"),
        "profile_changed": isinstance(detail.get(_PROFILE_CHANGED), dict),
        "fields": _fields(counts),
        "links_invalid": counts.get("links_invalid", 0),
        "links_capped": counts.get("links_capped", 0),
        "links_refused": links_refused(detail),
        "facets_dropped": counts.get("facets_invalid", 0) + counts.get("facets_dropped", 0),
        "disabled": disabled_record(detail) if state.status == UPSTREAM_DISABLED else None,
        "pending_transcription": counts.get("queued") or None,
        **{key: counts.get(key, 0) for key in OBJECT_COUNTS},
    }


# The turn counts of the documents a source did not import, each a reason of the sync
# block's `unconverted_reasons`.
_REFUSED_COUNTS = (
    "too_large",
    "failed",
    "over_cap",
    "over_budget",
    "profile_refused",
    "no_extractor",
    "extraction_failed",
    "object_missing",
    "object_mismatch",
    "object_refused",
    "object_outside",
)
# The turn counts of the object rows a worker handled, by media type, which the sync block
# shows as they are.
OBJECT_COUNTS = ("objects_audio", "objects_video", "objects_document")


def links_refused(detail: dict[str, Any]) -> dict[str, int]:
    """The links of the turn's copies the relation registry refused, by reason, as its
    counts hold them; a count that is no whole number above 0 is left out."""
    counts = detail.get("counts")
    if not isinstance(counts, dict):
        return {}
    return {reason: n for reason, n in _whole_counts(counts, "links_refused").items() if n}


def _fields(counts: dict[str, int]) -> dict[str, Any] | None:
    """What a turn's field profile did, as the sync block names it; None for nothing."""
    redactions = {form: counts[key] for key, form in _FIELD_COUNTS.items() if counts.get(key)}
    dropped, refused = counts.get("fields_dropped", 0), counts.get("profile_refused", 0)
    if not (dropped or redactions or refused):
        return None
    return {"dropped": dropped, "redactions": redactions, "refused": refused}


def reader_options(detail: dict[str, Any]) -> dict[str, Any] | None:
    """The reader profile's options as the source's worker last reported them; None
    before a turn reported them."""
    options = detail.get("reader_options")
    return options if isinstance(options, dict) else None


def reader_stats(detail: dict[str, Any]) -> dict[str, int]:
    """The counts the source's reader reported with the last turn that sent them."""
    return _whole_counts(detail, "reader_stats")


# The sync state's key of a source's identity stream (`IdentityState`): a document turn
# keeps it as it reads it, and an identity turn writes nothing else.
IDENTITIES_KEY = "identities"
# An identity turn's error that is no reader's: the worker runs no identity reader for
# the source.
NO_IDENTITY_READER = "no_identity_reader"
# What an identity turn's end leaves as its status.
IDENTITY_OK = "ok"
IDENTITY_PARTIAL = "partial"
IDENTITY_RATE_LIMITED = "rate_limited"


@dataclass(frozen=True)
class OrgTurn:
    """The last whole turn of a source while it was its org's identity source: when it was
    claimed, the clock of the org's memberships, and its counts (`IdentityState`). Only
    such a turn writes it and a designation clears it, so a turn the source ran under its
    own key never shows here. `designated_at`, when the source was last designated, is
    where its bound counts from until such a turn ends."""

    read_at: str = ""
    kept_out: int = 0
    depth_cut: int = 0
    cycle_cut: int = 0
    designated_at: str = ""


def _org_turn(raw: object) -> OrgTurn:
    held = raw if isinstance(raw, dict) else {}
    return OrgTurn(
        read_at=_text(held.get("read_at")),
        kept_out=_number(held.get("kept_out")),
        depth_cut=_number(held.get("depth_cut")),
        cycle_cut=_number(held.get("cycle_cut")),
        designated_at=_text(held.get("designated_at")),
    )


@dataclass(frozen=True)
class IdentityState:
    """The identity stream's part of a stored sync state; a key of another type reads as
    unset."""

    # The turn whose put wrote last (as `TurnState.turn` names one) and that put's `seq`.
    turn: str = ""
    seq: int = 0
    # Whether that turn's last put landed.
    done: bool = False
    # When the last whole identity turn was claimed, ISO 8601: the identity clock.
    read_at: str = ""
    # How the last identity turn ended: ok, partial, rate_limited, failed or
    # no_identity_reader, failed from a turn's claim until its last page lands; '' before
    # the first.
    status: str = ""
    # No identity turn starts before it: a turn that is under way or did not end ok, or
    # a budget that granted none, waits.
    not_before: str = ""
    # Identity turns in a row that did not end ok, the one under way counted until its
    # last page lands.
    failures: int = 0
    # The users and groups the turn sent so far, or the last turn sent in all.
    users: int = 0
    groups: int = 0
    # How the turn's users were recorded: ok, or the first of its pages that was not,
    # kind_unknown or records_pending (`put_identities`' `users_status`); '' before any
    # page.
    users_status: str = ""
    # Whether the turn refused a group past the bound on one source's groups, so it
    # cannot end whole.
    overflow: bool = False
    # The org identity source's turn: whether a write found its keep-out lists or its
    # source's designation unreadable and wrote nothing, so it cannot end whole.
    unread: bool = False
    # The org identity source's turn so far, or the last turn in all: the addresses of its
    # directory's people an erasure or a keep-out entry held out, and the edges between
    # its groups its flattening cut past the depth bound and back into a cycle, each once
    # (`org_identity.cut_edges`).
    kept_out: int = 0
    depth_cut: int = 0
    cycle_cut: int = 0
    # The last whole turn of the source as its org's identity source.
    org_turn: OrgTurn = field(default_factory=OrgTurn)


def identity_state(detail: dict[str, Any]) -> IdentityState:
    raw = detail.get(IDENTITIES_KEY)
    held = raw if isinstance(raw, dict) else {}
    return IdentityState(
        turn=_text(held.get("turn")),
        seq=_number(held.get("seq")),
        done=held.get("done") is True,
        read_at=_text(held.get("read_at")),
        status=_text(held.get("status")),
        not_before=_text(held.get("not_before")),
        failures=_number(held.get("failures")),
        users=_number(held.get("users")),
        groups=_number(held.get("groups")),
        users_status=_text(held.get("users_status")),
        overflow=held.get("overflow") is True,
        unread=held.get("unread") is True,
        kept_out=_number(held.get("kept_out")),
        depth_cut=_number(held.get("depth_cut")),
        cycle_cut=_number(held.get("cycle_cut")),
        org_turn=_org_turn(held.get("org_turn")),
    )


def _with_identities(detail: dict[str, Any], state: IdentityState) -> dict[str, Any]:
    after = dict(detail)
    after[IDENTITIES_KEY] = {
        "turn": state.turn,
        "seq": state.seq,
        "done": state.done,
        "read_at": state.read_at,
        "status": state.status,
        "not_before": state.not_before,
        "failures": state.failures,
        "users": state.users,
        "groups": state.groups,
        "users_status": state.users_status,
        "overflow": state.overflow,
        "unread": state.unread,
        "kept_out": state.kept_out,
        "depth_cut": state.depth_cut,
        "cycle_cut": state.cycle_cut,
        "org_turn": {
            "read_at": state.org_turn.read_at,
            "kept_out": state.org_turn.kept_out,
            "depth_cut": state.org_turn.depth_cut,
            "cycle_cut": state.org_turn.cycle_cut,
            "designated_at": state.org_turn.designated_at,
        },
    }
    return after


def org_designated(detail: dict[str, Any], at: datetime) -> dict[str, Any]:
    """The sync state of a source designated its org's identity source at `at`: no last
    whole turn as such, so the source shows none until its first turn under the org's key
    ends whole, and its bound counted from `at` until then."""
    state = identity_state(detail)
    return _with_identities(detail, replace(state, org_turn=OrgTurn(designated_at=at.isoformat())))


def identities_due_at(state: IdentityState, *, bound_s: int, now: datetime) -> datetime:
    """When the source's next identity turn may start: half its bound after the last
    whole one was claimed, so its memberships are read again before readers stop trusting
    them, `now` when none was; and never before `not_before`."""
    read = parsed_time(state.read_at)
    at = now if read is None else read + timedelta(seconds=bound_s // 2)
    held = parsed_time(state.not_before)
    return at if held is None else max(at, held)


def _identity_wait(interval: int, bound_s: int, failures: int) -> int:
    """Seconds the next identity turn waits after `failures` turns in a row that did not
    end ok, a partial one as a failed one: `min(interval, bound_s // 2)`, doubled for
    each, at most 16 times."""
    return min(interval, max(1, bound_s // 2)) << min(failures, 4)


def identities_claimed(
    detail: dict[str, Any],
    *,
    turn: str,
    now: datetime,
    lapse_s: int,
    interval: int,
    bound_s: int,
) -> dict[str, Any]:
    """The sync state once the identity turn `turn` was claimed at `now`: it has sent no
    page, and it counts as a failed turn until its last page lands, in its status too, so
    the state never shows an earlier turn's end beside this one's counts. A turn whose
    lease lapses (`lapse_s` after its claim) with no last page therefore stays failed and
    waits as one does from then, and the source's document turns run meanwhile."""
    state = identity_state(detail)
    failures = state.failures + 1
    held = now + timedelta(seconds=lapse_s + _identity_wait(interval, bound_s, failures))
    return _with_identities(
        detail,
        replace(
            state,
            turn=turn,
            seq=0,
            done=False,
            status=FAILED,
            users=0,
            groups=0,
            users_status="",
            overflow=False,
            unread=False,
            kept_out=0,
            depth_cut=0,
            cycle_cut=0,
            failures=failures,
            not_before=held.replace(microsecond=0).isoformat(),
        ),
    )


def identities_put(
    detail: dict[str, Any],
    *,
    turn: str,
    seq: int,
    done: bool,
    users: int,
    groups: int,
    users_status: str,
    overflow: bool,
    unread: bool = False,
    kept_out: int = 0,
    depth_cut: int = 0,
    cycle_cut: int = 0,
) -> dict[str, Any]:
    """The sync state once the put `seq` of the identity turn `turn` landed: its users,
    groups and the org identity source's counts added to the turn's, which a put of another
    turn starts again, and its `users_status` kept unless an earlier page of the turn was
    not ok."""
    state = identity_state(detail)
    same = state.turn == turn
    kept = same and state.users_status not in ("", IDENTITY_OK)
    return _with_identities(
        detail,
        replace(
            state,
            turn=turn,
            seq=seq,
            done=done,
            users=(state.users if same else 0) + users,
            groups=(state.groups if same else 0) + groups,
            users_status=state.users_status if kept else users_status,
            overflow=(state.overflow and same) or overflow,
            unread=(state.unread and same) or unread,
            kept_out=(state.kept_out if same else 0) + kept_out,
            depth_cut=(state.depth_cut if same else 0) + depth_cut,
            cycle_cut=(state.cycle_cut if same else 0) + cycle_cut,
        ),
    )


def identity_status(*, complete: bool, error: str) -> str:
    """What an identity turn that ended with `error`, `complete` when it sent every user
    and group, leaves as its status."""
    if error in (IDENTITY_RATE_LIMITED, NO_IDENTITY_READER):
        return error
    if error:
        return FAILED
    return IDENTITY_OK if complete else IDENTITY_PARTIAL


def identities_ended(
    detail: dict[str, Any],
    *,
    claimed_at: datetime,
    complete: bool,
    error: str,
    interval: int,
    bound_s: int,
    now: datetime,
    designated: bool = False,
) -> dict[str, Any]:
    """The sync state once the identity turn claimed at `claimed_at` ended. A whole turn
    without an error moves the identity clock to its claim and clears the wait, and, when
    the source was its org's identity source at the claim (`designated`), records itself
    as the org's last whole turn (`OrgTurn`); any other waits from `now` as its claim
    counted it (`identities_claimed`) and leaves the clocks where they were, so its
    memberships age past the bound rather than look fresher than their last whole
    read. A partial turn backs off as a failed one does: a source whose groups pass what
    one turn stores ends partial every turn, and the reads it would spend at the whole
    turn's pace move no clock."""
    state = identity_state(detail)
    status = identity_status(
        complete=complete and not state.overflow and not state.unread, error=error
    )
    if status == IDENTITY_OK:
        read = parsed_time(state.read_at)
        read_at = claimed_at if read is None else max(read, claimed_at)
        ended = replace(
            state,
            done=True,
            status=status,
            read_at=read_at.isoformat(),
            not_before="",
            failures=0,
            org_turn=OrgTurn(
                claimed_at.isoformat(),
                state.kept_out,
                state.depth_cut,
                state.cycle_cut,
                state.org_turn.designated_at,
            )
            if designated
            else state.org_turn,
        )
    else:
        wait = _identity_wait(interval, bound_s, state.failures)
        ended = replace(
            state,
            done=True,
            status=status,
            not_before=(now + timedelta(seconds=wait)).replace(microsecond=0).isoformat(),
        )
    return _with_identities(detail, ended)


def identities_held(detail: dict[str, Any], *, until: datetime) -> dict[str, Any]:
    """The sync state once a claim found no upstream budget for an identity turn: none
    starts before `until`."""
    state = identity_state(detail)
    return _with_identities(
        detail, replace(state, not_before=until.replace(microsecond=0).isoformat())
    )


__all__ = [
    "BLOCKED",
    "CURSOR_HOLD_PASSES",
    "CURSOR_HOLD_WAIT_SECONDS",
    "DROPPED_KINDS",
    "ERROR_CODES",
    "EXPIRED_WEEK_SECONDS",
    "FAILED",
    "FAILED_REASONS",
    "HEALTHY",
    "IDENTITIES_KEY",
    "IDENTITY_OK",
    "IDENTITY_PARTIAL",
    "IDENTITY_RATE_LIMITED",
    "IMPORTING",
    "MAX_BACKOFF_SECONDS",
    "MAX_CHECKPOINT_BYTES",
    "NEEDS_PERSON",
    "NEEDS_RECONNECT",
    "NO_IDENTITY_READER",
    "OK",
    "QUALIFY_REQUESTED_KEY",
    "RATE_LIMITED",
    "REVOKED",
    "SILENT_SECONDS",
    "WITHHELD_PUTS",
    "IdentityState",
    "OrgTurn",
    "TurnState",
    "accepts_absent",
    "backoff_seconds",
    "claimed_full",
    "cursor_hold_left",
    "cursor_noted",
    "cut_reason_of",
    "due",
    "due_at",
    "ended",
    "expired_within",
    "fields_read",
    "full",
    "full_listing_owed",
    "gap_seconds",
    "group_counts",
    "held_partitions",
    "held_records",
    "held_shown",
    "identities_claimed",
    "identities_due_at",
    "identities_ended",
    "identities_held",
    "identities_put",
    "identity_state",
    "identity_status",
    "interval_seconds",
    "needs_person",
    "org_designated",
    "outcome",
    "own_request",
    "parsed_time",
    "profile_noted",
    "rate_limited",
    "reader_options",
    "reader_stats",
    "shown",
    "silent",
    "source_freshness",
    "turn_state",
    "unverified_seconds",
    "verified_stamp",
]
