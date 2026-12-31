"""memory.list at a past record time or about a world time.

The keys a scope held at one record time are reduced by one statement
(`server.memory.store.past_time.scope_reduction`), in key order, and each key of a page
passes the guards of a read of that key (`server.memory.app.past_time.read_scope`): the
head check, the retention window, the erasure fence and the refusal probe, so an entry
carries no text, hash or label those guards withhold. The rule is the list's own: it
serves the statuses today's list serves and, as today's list does, a head past its
`expires_at` until the sweep's version, where a read by key answers `withdrawn` or
`ended`.

A page holds the entries the list serves and nothing else. A key the guards drop takes
no place on it: the answer for a scope that holds a dropped key is the answer for the
same scope without it, page by page. A key the rule or a filter leaves out is not
listed, and a page judges a bounded number of them: it holds `limit` entries while
more follow, or the entries it found, which may be none, when it ended at that bound,
and `next_cursor` is present while a further key may be listed.

A page is paged by a cursor that holds a position and the record time of the first
page, bound to the request's scope, time fields and filters: every page of one list
reads one instant, on any server. The position is the last key the page covers, sealed
with the deployment's secret. The list writes nothing but the exposure-ledger row of
the keys it returned.
"""

from __future__ import annotations

import hashlib
import json
from contextlib import nullcontext
from dataclasses import replace
from typing import Any

from server.core import per_item_scope
from server.core.cursors import decode_bound_cursor, encode_bound_cursor
from server.core.datetimes import as_aware_utc
from server.core.errors import ValidationError
from server.core.past_time import Instants, bound_time, record_bound_ns
from server.core.secrets_at_rest import open_sealed, seal_handle
from server.core.tag_sql import TagFilter, list_tag_filter, tags_match
from server.memory.api.models_crud import MemoryListInput, MemoryListOutput, _MemoryListEntry
from server.memory.api.models_decision_filters import DECISION_FILTER_FIELDS
from server.memory.api.models_kinds import kind_state
from server.memory.app import past_time, rows_left_out
from server.memory.app.get_output import item_fields
from server.memory.app.past_time import KeyAnswer, ReadRule
from server.memory.app.read_receipts import note_served_rows
from server.memory.app.served_superseded import served_flags
from server.memory.domain import memory_stage, trust
from server.memory.domain.decision_filters import keeps_high
from server.memory.domain.decision_schema import without_people_tags
from server.memory.domain.delete_marks import trace_body
from server.memory.domain.entity_sentinels import public_entities
from server.memory.domain.past_time import list_served_statuses
from server.memory.domain.provenance import fenced_class
from server.memory.store.past_time import HeadFilters, KeyId, ScopeQuery
from server.memory.store.rows import MemoryRow

# The entry fields a projection never drops on a list at another time.
_ENTRY_ALWAYS = frozenset({"verdict", "withheld", "since"})
# What the position in a cursor is sealed for.
_POSITION = "memory.list position"


def _sent(at: Any) -> str:
    return "" if at is None else as_aware_utc(at).isoformat()


def _cursor_scope(input: MemoryListInput) -> list[str]:
    """What a cursor of this request is bound to: the op, the scope listed, the time
    fields as sent and a digest of the filters. A cursor reads back only under them. A
    filter added later is in the digest only when set, so a request without it digests
    as on a build without it, and its cursor reads back on either build."""
    filters: dict[str, Any] = {
        "prefix": input.prefix or "",
        "memory_type": input.memory_type or "",
        "tags": list(input.tags),
        "tags_every": bool(input.tags_every),
        "source_trace": input.source_trace or "",
        "pinned_only": bool(input.pinned_only),
        "conflicted_only": bool(input.conflicted_only),
        "include_duplicates": bool(input.include_duplicates),
        "include_superseded": bool(input.include_superseded),
        "include_proposed": bool(input.include_proposed),
        "stated_dates_only": bool(input.stated_dates_only),
    }
    if input.undecided_only:
        filters["undecided_only"] = True
    digest = hashlib.sha256(
        json.dumps(filters, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    return [
        "memory.list",
        input.org,
        input.namespace,
        input.agent,
        input.user_id,
        input.session_id,
        _sent(input.known_as_of),
        _sent(input.as_of),
        digest,
    ]


def _sealed(key: KeyId) -> str:
    """The position after `key`, the last key a page covers, as a cursor carries it:
    sealed, so a position is one this deployment issued and a cursor names no key."""
    return seal_handle(_POSITION, json.dumps(key))


def _position(extra: str) -> KeyId:
    """The key a cursor continues after. The cursor's MAC covers the sealed position,
    so one that does not open or parse was not issued here."""
    try:
        agent, user_id, session_id, memory_key = json.loads(open_sealed(_POSITION, extra) or "")
    except ValueError:
        raise ValidationError("cursor is not one this op issued for this request") from None
    return (str(agent), str(user_id), str(session_id), str(memory_key))


def asked(input: MemoryListInput) -> tuple[Instants, KeyId | None] | None:
    """The instants a list is asked at and the key it continues after, or None for a
    list with no time field. A cursor needs the time fields and filters of the request
    it was issued for; an argument only today's state answers is refused beside a time
    field."""
    read_at, after = None, None
    if input.cursor is not None:
        if input.known_as_of is None and input.as_of is None:
            raise ValidationError("cursor is not one this op issued for this request")
        read_at, extra = decode_bound_cursor(input.cursor, _cursor_scope(input))
        after = _position(extra)
    instants = past_time.instants_of(
        "memory.list",
        known_as_of=input.known_as_of,
        as_of=input.as_of,
        stated_dates_only=input.stated_dates_only,
        todays={
            "offset": input.offset,
            "sort_by": input.sort_by == "score",
            "quotas": input.quotas,
            "count_only": input.count_only,
            "known_version": input.known_version is not None,
            "include_tombstoned": input.include_tombstoned,
            "deleted_only": input.deleted_only,
            "contains": input.contains,
            # Today's instruction-file refs, and a marker search, which the dashboard runs on
            # today's list only.
            "instruction_state": input.instruction_state,
            "marker": input.marker,
            "private_to": input.private_to,
            # The scope filter, which the dashboard's Status select sends on today's list.
            "applies": input.applies,
            # The person's kept rows, by the label sets their scope reads today.
            "kept_only": input.kept_only,
            # The decision filters, read from today's lineage edges and rows: each one sent,
            # an empty person filter too, as `decision_filters.asked` counts them.
            **{name: getattr(input, name) is not None for name in DECISION_FILTER_FIELDS},
        },
    )
    if instants is None:
        return None
    if read_at is not None and instants.record_defaulted:
        # The request named no record time and the first page read at its own now. This
        # page resolves as the first did, so it is settled and says the record time was
        # defaulted, and reads the first page's instant in place of its own now. A cursor
        # of a request that named a record time carries that time, which is resolved
        # above against this page's now.
        instants = replace(instants, record_ns=record_bound_ns(read_at))
    return instants, after


def _matches(
    input: MemoryListInput, tag_filter: TagFilter | None, row: MemoryRow, *, high: bool
) -> bool:
    """The list's content filters on the version an entry serves, of a key that is `high`
    in some version when `high`: a tag filter that names a people tag keeps no such key,
    which is listed without its people tags (`decision_filters.keeps_high`)."""
    if high and not keeps_high(tag_filter):
        return False
    if input.memory_type and row.memory_type != input.memory_type:
        return False
    if input.source_trace and trace_body(row.source_trace) != input.source_trace:
        return False
    if input.pinned_only and not row.pinned:
        return False
    if input.conflicted_only and row.status != "conflicted":
        return False
    if input.undecided_only and memory_stage.row_stage(row) != "undecided":
        return False
    return tag_filter is None or tags_match(tag_filter, row.tags or [])


def _entry(answer: KeyAnswer, row: MemoryRow, preview_chars: int) -> _MemoryListEntry:
    """One entry. A version whose text is redacted or refused is a marker with the
    fields a read of the key gives its marker, which hold no confidence (the entry's
    is 0.0) and no tags, so no kind state; a key that is `high` in any version is listed
    as today's list lists a `high` row, with no value, hash, entities or people tags."""
    from server.memory.app.query import _preview_for_list

    marker: dict[str, Any] = {
        "memory_key": row.memory_key,
        "memory_type": row.memory_type,
        "confidence": 0.0,
        "version": row.version,
        "created_at": row.created_at,
        "agent": row.agent or "",
        "user_id": row.user_id or "",
        "session_id": row.session_id or "",
        "status": row.status or "active",
        "actor": row.actor,
        "source_class": fenced_class(row.source_class),
        "valid_to": row.valid_to,
        "sensitivity": answer.sensitivity,
        "value_truncated": True,
        **item_fields(answer),
    }
    if not answer.serves_value:
        return _MemoryListEntry(**marker)
    high = answer.sensitivity == "high"
    sha = trust.row_content_sha256(row)
    value, cut = (None, True) if high else _preview_for_list(row, preview_chars)
    return _MemoryListEntry(
        **marker
        | {
            "memory_id": str(row.memory_id),
            "confidence": row.confidence,
            "updated_at": row.updated_at or row.created_at,
            "expires_at": row.expires_at,
            "valid_at": row.valid_at,
            "pinned": row.pinned,
            "verified_by": row.verified_by,
            "verification": trust.verification_state(row.verified_by, row.verified_sha256, sha),
            "evidence_count": row.evidence_count,
            "recall_count": row.recall_count,
            "last_recalled_at": row.last_recalled_at,
            "tags": without_people_tags(row.tags) if high else list(row.tags or []),
            "kind_state": kind_state(row.memory_type, row.tags),
            "entities": [] if high else public_entities(row.entities),
            "source_trace": trace_body(row.source_trace),
            "value": value,
            "value_truncated": cut,
            "content_sha256": "" if high else sha,
            "char_limit": row.char_limit,
        }
    )


async def list_at(
    input: MemoryListInput, instants: Instants, after: KeyId | None
) -> MemoryListOutput:
    """One page of memory.list at `instants`, in key order after `after`, with what it
    covers: `limit` entries while more follow, or fewer when the page ended at the
    keys it may judge without listing, and `next_cursor` while a further key may be
    listed."""
    from server.memory.app.query import _preview_chars, _project_entries
    from server.observability.budget_shape import note_budget_shape
    from server.operations import read_projection

    note_budget_shape("past_time")
    keep = read_projection.resolve(
        _MemoryListEntry,
        list(input.fields or []),
        always=read_projection.LIST_ENTRY_ALWAYS | _ENTRY_ALWAYS,
    )
    tag_filter = list_tag_filter(input.tags, every=input.tags_every)
    served = list_served_statuses(**served_flags(input))
    head = None
    if instants.world is None:
        head = HeadFilters(
            served=served,
            memory_type=input.memory_type or None,
            tag_filter=tag_filter,
            source_trace=input.source_trace or None,
            pinned_only=input.pinned_only,
            conflicted_only=input.conflicted_only,
        )
    query = ScopeQuery(
        org=input.org,
        namespace=input.namespace,
        agent=input.agent,
        user_id=input.user_id,
        session_id=input.session_id,
        prefix=input.prefix or None,
        head=head,
    )
    # A scope that serves fewer per-item rows than the caller's check admits, of a
    # namespace that holds such rows, reads them all and leaves its own out here, by the
    # row each key is judged by: none of it lists or covers, and of those a read would
    # list it counts the ones of the keys the page covers.
    label = await rows_left_out.every_label(input.org, input.namespace)
    scope = per_item_scope.current()
    hidden: set[KeyId] = set()
    left: dict[KeyId, str] = {}

    def serves(row: object) -> bool:
        return label is None or not rows_left_out.left_out(row, label, scope)

    def lists(answer: KeyAnswer) -> bool:
        row = answer.row
        high = answer.sensitivity == "high"
        judged = row or answer.decision.withheld or answer.newest
        if judged is not None and not serves(judged):
            key = (judged.agent, judged.user_id, judged.session_id, judged.memory_key)
            hidden.add(key)
            if answer.found and _matches(input, tag_filter, judged, high=high):
                left[key] = str(judged.memory_id)
            return False
        return answer.found and row is not None and _matches(input, tag_filter, row, high=high)

    with rows_left_out.reading_every_row() if label is not None else nullcontext():
        page = await past_time.read_scope(
            query,
            instants,
            after=after,
            limit=input.limit,
            stated_dates_only=input.stated_dates_only,
            rule=ReadRule(served, served, expiry_applies=False),
            lists=lists,
            keeps=None if label is None else serves,
        )
    if label is not None:
        # The page counts the keys it covers: the next page judges those after it again.
        end = page.position
        per_item_scope.note_left_out(
            memory_id for key, memory_id in left.items() if end is None or key <= end
        )
        covered = {key: a for key, a in page.answers.items() if key not in hidden}
        page = replace(page, answers=covered)
    next_cursor = None
    if page.position is not None:
        next_cursor = encode_bound_cursor(
            _cursor_scope(input), bound_time(instants.record_ns), _sealed(page.position)
        )
    preview_chars = _preview_chars(input)
    listed = await past_time.served_answers(
        input.org, input.namespace, {key: page.answers[key] for key in page.listed}, instants
    )
    entries = [
        _entry(answer, row, preview_chars)
        for answer in listed.values()
        if (row := answer.row) is not None
    ]
    if label is not None:
        # A scope that reads every per-item row notes none of its sets that carry items on
        # the run's record (`PerItemScope.checks_rows`): each row served notes its own.
        note_served_rows(answer.row for answer in listed.values() if answer.row is not None)
    return _project_entries(
        MemoryListOutput(
            entries=entries,
            truncated=page.more,
            coverage=page.coverage(instants, input.namespace),
            next_cursor=next_cursor,
        ),
        keep,
    )
