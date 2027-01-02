"""Read-side memory query handlers — list / aggregate / bulk_get."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import re
import uuid
from collections.abc import Awaitable, Callable, Coroutine, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime
from functools import partial
from typing import Any, Final, Literal, NamedTuple, TypedDict

from fastapi import HTTPException

from server.auth.context import caller_in, current_auth
from server.core import (
    audit_label,
    label_scope,
    per_item_scope,
    pg,
    request_work,
    usage_counters,
)
from server.core.background import gather_or_cancel
from server.core.ch import caller_shaped, get_client
from server.core.cursor_envelope import filters_digest
from server.core.cursors import decode_bound_key, encode_bound_key
from server.core.datetimes import naive_utc_now
from server.core.error_summary import error_summary
from server.core.errors import ValidationError
from server.core.logging_config import log_value
from server.core.past_time import Instants
from server.core.per_item_scope import OwnKept
from server.core.read_envelope import Applied, Coverage, continues
from server.core.secrets_at_rest import open_sealed, seal_handle
from server.core.tag_sql import TagFilter, list_tag_filter, tag_where
from server.core.ttl_cache import TtlCache
from server.identity.app.request_scope import request_scope
from server.identity.domain.read_scope import ReadFilters, scope_where, session_where, user_where
from server.memory.api.models_bulk import MemoryBulkGetInput, MemoryBulkGetOutput
from server.memory.api.models_crud import (
    MemoryGetOutput,
    MemoryKeyRef,
    MemoryKeysInput,
    MemoryKeysOutput,
    MemoryListInput,
    MemoryListOutput,
    MemoryStatus,
    MemoryStatusesInput,
    MemoryStatusesOutput,
    _MemoryListEntry,
)
from server.memory.api.models_declassify import LabelView
from server.memory.api.models_instructions import InstructionRef
from server.memory.api.models_kinds import kind_state
from server.memory.api.models_search import (
    MemoryAggregateInput,
    MemoryAggregateOutput,
    _AggregateRow,
)
from server.memory.app import (
    decision_filters,
    decision_mirror,
    decision_review_rights,
    disclosure,
    labels,
    per_item_marks,
    private_notes,
    rows_left_out,
    scope_ended,
    serve_line,
)
from server.memory.app.code_state import read_states, set_states, wants_states
from server.memory.app.decision_trust import PEOPLE_WIRE, apply_page_trust, wanted_trust_fields
from server.memory.app.expiry import awaits_delete
from server.memory.app.get_output import duplicate_of_shown, reads_usage_totals, row_output
from server.memory.app.protected_marks import mark_protected
from server.memory.app.provenance import writer_actor
from server.memory.app.read_coverage import present_read_coverage
from server.memory.app.read_receipts import note_row, note_served_rows
from server.memory.app.restore_marks import mark_restore_refused
from server.memory.app.serve_line import person_label
from server.memory.app.served_superseded import ServedFlags, shown_successors
from server.memory.domain import memory_stage, provenance, usage_score
from server.memory.domain import trust as _trust
from server.memory.domain.decision_filters import (
    DecisionFilter,
    filter_sql,
    keeps_high,
    people_tag_where,
)
from server.memory.domain.decision_schema import without_people_tags
from server.memory.domain.delete_marks import trace_body
from server.memory.domain.entity_sentinels import public_entities
from server.memory.domain.identity_columns import IdentityColumn
from server.memory.domain.instruction_lines import parse_marker, uuid_prefix
from server.memory.domain.labels import column
from server.memory.domain.provenance import fenced_class
from server.memory.store.rows import MemoryRow as MemoryRow
from server.memory.store.sql import own_kept_read, user_sql
from server.observability import audit as _audit
from server.observability import degradations
from server.observability.budget_shape import note_budget_shape, note_costlier_budget_shape

log = logging.getLogger(__name__)


def _wants_usage(keep: frozenset[str] | None) -> bool:
    """Whether a projection serves a usage counter, which costs one more statement."""
    return keep is None or bool(keep & {"evidence_count", "recall_count", "last_recalled_at"})


# The length of the preview the store keeps of a value.
VALUE_PREVIEW_BYTES = 2048


def _preview_chars(input: MemoryListInput) -> int:
    """The caller's preview length, at most the stored one."""
    return min(VALUE_PREVIEW_BYTES, int(input.preview_chars or VALUE_PREVIEW_BYTES))


def _preview_for_list(row: MemoryRow, max_chars: int) -> tuple[Any, bool]:
    """`(value, value_truncated)` for one list row —
    the value cut to `max_chars`, and whether the row holds more than was
    sent (the stored preview was already cut at 2,048, or this cut did it). A 'high'
    row's value is readable by key only, through an audited read: none is sent."""
    if row.sensitivity == "high":
        return None, True
    raw = row.value
    value = _truncate_value_for_list(raw, max_chars)
    stored_cut = row.value_truncated
    decoded = _decode_value(raw)
    if isinstance(decoded, str):
        text = decoded
    else:
        text = raw if isinstance(raw, str) else json.dumps(decoded, default=str)
    return value, stored_cut or len(text) > max_chars


def _truncate_value_for_list(raw: Any, max_bytes: int) -> Any:
    """JSON-decoded `value` capped at `max_bytes` to bound memory.list payloads.

    The cap applies to every shape: an object or list whose JSON text exceeds it comes back as
    that text cut to `max_bytes` — the list shows a preview and the card round-trips
    `memory.get` for the whole value. Capping only string values would let a namespace of
    JSON-object memories (alerts, reports) ship every value whole (100 such rows can be several
    MB per page, refetched by a polling view)."""
    decoded = _decode_value(raw)
    if isinstance(decoded, str):
        return decoded[:max_bytes] + "…" if len(decoded) > max_bytes else decoded
    if isinstance(decoded, (dict, list)):
        text = raw if isinstance(raw, str) else json.dumps(decoded, default=str)
        if len(text) > max_bytes:
            return text[:max_bytes] + "…"
    return decoded


def _decode_value(raw: Any) -> Any:
    """Best-effort JSON decode of the stored `value`; accepts already-parsed
    objects and falls back to the raw scalar on parse failure."""
    if raw is None:
        return None
    if not isinstance(raw, str):
        return raw
    if not raw:
        return None
    try:
        return json.loads(raw)
    except ValueError:
        return raw


async def handle_memory_list(
    input: MemoryListInput, *, code_states: bool = False
) -> MemoryListOutput:
    """memory.list, then one exposure-ledger row for the keys it returned but its per-item
    decisions (`_ledger_keys`): the list op is the widest read a token can make. With
    `code_states` each entry of today's list carries the state of the code it is linked
    to. Under Postgres it reads once ClickHouse holds every memory row the namespace
    committed that the caller's label scope admits, and every one the caller committed in
    its derived shadow where it reads a label set (503 PROJECTION_BEHIND past the wait;
    `pg_validation.admit`'s `scope`): a write answers at its commit, and the caller's own
    write is listed, a labelled one too. With a time field the list is read from the
    version history (`past_time_list`), which waits there as every read of another time
    does (`past_time.read_scope`). A decision filter lists decisions only
    (`decision_filters.decisions_only`), and is refused at another time. A list that names
    a person, by a person filter or by a tag filter that names a people tag, withholds its
    store parts (`request_work.withhold_store_parts`), today and at another time."""
    from server.core.ch import own_write_reads
    from server.memory.app import kept_count, past_time_list
    from server.memory.app.search import pg_validation
    from server.memory.store import pg_memory

    input = _cap_viewer_list_limit(input)
    narrowed = decision_filters.decisions_only(input, input.memory_type)
    if narrowed is not None:
        input = input.model_copy(update={"memory_type": "decision"})
    if decision_filters.names_person(input) or not keeps_high(
        list_tag_filter(input.tags, every=input.tags_every)
    ):
        # A read that names a person reports no store figures.
        request_work.withhold_store_parts()
    at = past_time_list.asked(input)
    if at is not None:
        out = await past_time_list.list_at(input, *at)
    else:
        decision_filter = await decision_filters.resolve_filters(input.org, input)
        await pg_validation.admit(
            input.org,
            [input.namespace],
            owed=pg_memory.MEMORY_ROW,
            scope=await pg_validation.caller_scope(input.org, [input.namespace]),
        )
        # A kept list's reads check the items of the person's kept sets alone.
        kept = frozenset[int]()
        if input.kept_only:
            kept = await kept_count.kept_ids(input.org, input.namespace)
        with own_write_reads(), kept_count.checking_only(input.namespace, kept):
            out = await _handle_memory_list(input, decision_filter, code_states=code_states)
    if narrowed is not None:
        out.applied.append(narrowed)
    _record_read_exposure("memory.list", input, _ledger_keys(out.entries))
    return out


def _ledger_keys(entries: Sequence[_MemoryListEntry]) -> list[str]:
    """The keys of `entries` an exposure row records: none of a per-item decision, since the
    namespace's admins read the ledger's counts, and its item's list may leave them out."""
    return [e.memory_key for e in entries if e.access != decision_mirror.PER_ITEM]


def _caller_is_below_writer(org: str, namespace: str) -> bool:
    """True when the verified token's role on (org, namespace) is below
    writer. Scoped tokens answer from ns_roles; unscoped tokens from their flat
    roles (a grant that elevates a viewer is not consulted here — the cap is
    a page size, not an authorization decision, and a page is still
    readable)."""
    from server.operations.base import Role

    auth = current_auth()
    if auth is None:
        return False
    if auth.has_ns_roles():
        eff = auth.effective_role(org, namespace)
        return eff is None or eff.value < Role.WRITER.value
    return not auth.has_role(Role.WRITER)


def _cap_viewer_list_limit(input: Any) -> Any:
    """memory.list is the widest read a token can make; for a below-writer token one call
    returns at most LOOM_MEMORY_LIST_VIEWER_LIMIT rows. The caller pages with `offset`."""
    from server.settings import settings

    cap = int(settings.memory_list_viewer_limit)
    if cap <= 0 or int(getattr(input, "limit", 0) or 0) <= cap:
        return input
    if not _caller_is_below_writer(input.org, input.namespace):
        return input
    return input.model_copy(update={"limit": cap})


def _record_read_exposure(operation: str, input: Any, keys: list[str]) -> None:
    try:
        from server.memory.app.exposure_ledger import record_exposure

        record_exposure(
            operation=operation,
            org=input.org,
            namespace=input.namespace,
            agent=getattr(input, "agent", "") or "",
            user_id=getattr(input, "user_id", None),
            session_id=getattr(input, "session_id", None),
            run_id=getattr(input, "run_id", None),
            top_k=int(getattr(input, "limit", 0) or 0),
            keys=keys,
        )
    except Exception as e:  # noqa: BLE001 — telemetry never fails a read
        log.warning("exposure-ledger schedule failed (non-fatal): %s", e)


# A listing's (total, today) counts, keyed by its read scope, its label scope, its filters
# and the two versions its change watermark is the later of (`_Watermark`: the newest among
# the namespace's rows and among the shadow rows the request reads), so no write to a row
# hidden from the request moves the key. A write the request reads moves a version, and a
# grant change the label scope. A change that moves none of them leaves an entry served
# for the rest of its UTC day, the key's last part, or until the bound drops it: a write
# stored under a version below the one it would move (a write draws its version before its
# insert), a delete that writes no version (an erasure, the retention window), and a
# revision that adds an entry the request does not hold, which takes the row out of the
# listing and stores a version the request does not read. The last leaves the total and,
# for a row created that UTC day, today one high for each such row until a write the
# request reads moves a version, ClickHouse's merge of the row moves one (when the row's
# earlier version was the newest the request read), the label scope changes or the UTC day
# ends.
# The total a list counts again under a scope serving every per-item row its caller's check
# admits (`_counts_noting_left_out`) is an entry too, under that scope's label scope and
# the request's own two versions: a per-item row the request leaves out is a shadow row it
# does not read, so a write to one moves no part of that key, and the count of the rows
# left out stays off until a write the request reads, or for the rest of the day.
# The scopes and the filters are one digest in the key, so a key does not follow the filters
# and arguments a request sent; the org and the namespace stay as text.
_list_counts_cache: TtlCache[tuple[Any, ...], tuple[int, int]] = TtlCache(
    math.inf, name="memory.list_counts", maxsize=2048
)


def reset_list_counts_cache() -> None:
    """Tests."""
    _list_counts_cache.clear()


# Each status a listing hides unless the request asks for it, and the flag that asks.
_STATUS_FLAGS: tuple[
    tuple[str, Literal["include_duplicates", "include_superseded", "include_proposed"]], ...
] = (
    ("duplicate", "include_duplicates"),
    ("superseded", "include_superseded"),
    ("proposed", "include_proposed"),
)


class MemoryIdFilter(TypedDict):
    """The id filters of a list, as the store's list and count reads take them: the ref
    states an `instruction_state` matches (None = no such filter), the id prefix a
    `marker` names ('' = none), the scope `applies` asks for ('' = any) and, for
    `applies="ended"`, the session lineages that ended and the merged branches as (repo
    tag, branch tag, merged at); the tag of the private notes listed (None = every row);
    and the ids of the label sets of the namespace's derived shadow whose rows `kept_only`
    lists, the person's kept rows (none = every row)."""

    ref_states: list[str] | None
    id_prefix: str
    applies: str
    ended_lineages: list[str]
    merged: list[tuple[str, str, datetime]]
    private_tag: str | None
    kept_sets: tuple[int, ...]


# The ref states each `instruction_state` lists: a line a reviewer kept is still in the file.
_INSTRUCTION_STATES: dict[str, tuple[str, ...]] = {
    "present": ("present", "kept"),
    "declined": ("declined",),
}


async def _memory_id_filter(input: MemoryListInput) -> MemoryIdFilter | None:
    """The id filters `instruction_state`, `marker`, `applies` and `kept_only` ask for, or
    None when no memory is in the asked state, so the list reads nothing in loom.memory. The
    state read covers the namespace and its derived shadow, never the org: a memory it finds
    marks the org as holding refs in the per-replica cache the entries' refs read behind
    (`instruction_hide.note_org_has_refs`), so the two agree at once. It reads refs whatever
    the request's label scope serves, so it does not gate a list whose reads note in its
    answer what the request's scope leaves out or asks for (`_notes_left_out`): an empty
    full read answers it, the same with or without a ref of a row the scope hides. The
    marker and a scope need no read: a marker in an open rules PR has no ref yet, so the
    list matches it against loom.memory itself. Under `instruction_state` the answer
    withholds its store parts (`request_work.withhold_store_parts`): whether the list reads
    loom.memory, and what its subquery reads, depend on refs of rows it does not serve.
    `applies="ended"` reads which sessions and branches of the namespace ended first, and
    `kept_only` the person's kept label sets the request reads
    (`kept_count.kept_list_sets`), raising where the list would be short."""
    from server.memory.app import instruction_hide, kept_count
    from server.memory.store import instructions as refs_store

    ref_states = None
    if input.instruction_state:
        # The rows the state matches, and whether the state read below spares the list's
        # read, depend on refs of rows the caller is not served.
        request_work.withhold_store_parts()
        ref_states = list(_INSTRUCTION_STATES[input.instruction_state])
        if not _notes_left_out(input):
            if not await refs_store.any_memory_in_state(input.org, input.namespace, ref_states):
                return None
            # The entries' refs read behind this cache: they agree with the state read.
            instruction_hide.note_org_has_refs(input.org)
    id_prefix = uuid_prefix(parse_marker(input.marker)[0]) if input.marker else ""
    ended_lineages: list[str] = []
    merged: list[tuple[str, str, datetime]] = []
    if input.applies == "ended":
        ended_lineages, merged = await scope_ended.ended_filter(input.org, input.namespace)
        if not (ended_lineages or merged):
            return None
    kept_sets: tuple[int, ...] = ()
    if input.kept_only:
        kept_sets = await kept_count.kept_list_sets(input.org, input.namespace)
        if not kept_sets:
            return None
    return {
        "ref_states": ref_states,
        "id_prefix": id_prefix,
        "applies": input.applies,
        "ended_lineages": ended_lineages,
        "merged": merged,
        "private_tag": private_notes.tag(input.private_to) if input.private_to else None,
        "kept_sets": kept_sets,
    }


async def _instruction_refs(
    input: MemoryListInput, sha256_by_key: dict[tuple[str, str], str]
) -> dict[tuple[str, str], list[InstructionRef]]:
    """The listed memories' instruction-file refs, keyed by the name each row is stored
    under, a derived shadow's included, and its memory id (`_row_ref`), each read under
    the name it is stored under and the other name of the namespace when a move left its
    version there (`instruction_refs_by_key`): one read per page, and none in an org that
    never synced an instruction file."""
    from server.memory.app.instructions import instruction_refs_by_key

    return await instruction_refs_by_key(input.org, sha256_by_key, op="memory.list")


async def _hidden_under_prefix(
    input: MemoryListInput,
    identity: Any,
    tag_filter: TagFilter | None,
    served: ServedFlags,
    total: int,
    ids: MemoryIdFilter,
    *,
    decision_filter: DecisionFilter | None,
) -> dict[str, Any]:
    """How many rows under the asked prefix the status filter hid, when the answer is otherwise
    empty — a prefix listing is a lookup by name, and "0 keys" while the keys exist misleads a
    caller (a cleanup would conclude there is nothing to delete). A listing that shows keys
    pays no extra count."""
    import server.memory.store as memory_repo

    hides = [(s, f) for s, f in _STATUS_FLAGS if not served[f]]
    if total or not input.prefix or not hides or input.count_only:
        return {}
    every = await memory_repo.count_by_namespace(
        identity,
        memory_type=input.memory_type or None,
        key_prefix=input.prefix,
        source_trace=input.source_trace or None,
        # The same tag match as `total`, so only the status filter makes the difference.
        tag_filter=tag_filter,
        contains=input.contains or None,
        decision_filter=decision_filter,
        pinned_only=input.pinned_only,
        conflicted_only=input.conflicted_only,
        undecided_only=input.undecided_only,
        deleted_only=input.deleted_only,
        include_tombstoned=input.include_tombstoned,
        include_duplicates=True,
        include_superseded=True,
        include_proposed=True,
        scope=request_scope(),
        own_kept=per_item_scope.current().own_kept,
        **ids,
    )
    if every <= total:
        return {}
    flags = " / ".join(f"{f}=true" for _, f in hides)
    return {
        "hidden": every - total,
        "hidden_hint": (
            f"{every - total} more key(s) under this prefix are {' or '.join(s for s, _ in hides)}"
            f" (merged into or replaced by another row); {flags} lists them."
        ),
    }


def _moves_with_no_write(input: MemoryListInput, decision_filter: DecisionFilter | None) -> bool:
    """Whether the rows a list matches change with no write to the namespace: a session or
    branch ends, a row expires, a lineage edge an origin filter reads changes state, or a
    sync, which writes the refs and no version of the namespace, changes the ids an
    `instruction_state` filter matches. The namespace version then says nothing about the
    answer: a `known_version` poll reads the page (`_version_misses`) and no count is
    remembered (`_list_counts`)."""
    return (
        input.applies == "ended"
        or input.deleted_only
        or bool(input.instruction_state)
        or (decision_filter is not None and bool(decision_filter.origin))
    )


def _version_misses(input: MemoryListInput, decision_filter: DecisionFilter | None) -> bool:
    """Whether a list's answer can change while the namespace version stands still, so a
    `known_version` poll reads the page: its rows move with no write to the namespace
    (`_moves_with_no_write`), or a person filter's keys do, which the person's records and
    grants in other namespaces and their account give. The counts stay cached under a
    person filter: their key holds the keys the person resolved to."""
    return _moves_with_no_write(input, decision_filter) or (
        decision_filter is not None and bool(decision_filter.tag_groups)
    )


class _Watermark(NamedTuple):
    """The two versions a list's change watermark is the later of: the newest among the
    namespace's rows the request reads (`own`, 0 for a kept list, which lists no row of the
    namespace itself; `reads.namespace_version`) and the newest among the shadow rows the
    request reads (`readable_shadow`, 0 for a request that reads none;
    `reads.readable_shadow_version`). The watermark hides the earlier of the two, so the
    check after a list's rows and the key of its counts (`_list_counts_cache`) take the
    pair."""

    own: int
    readable_shadow: int

    @property
    def served(self) -> int:
        """The watermark the answer names: the later of the two, 0 for none."""
        return max(self.own, self.readable_shadow)


async def _change_watermark(input: MemoryListInput, scope: ReadFilters) -> _Watermark:
    """The two versions a list's change watermark is the later of, inside the request's
    read scope `scope`. The watermark is the newest version among the namespace's rows the
    request reads (`reads.namespace_version`) or, when that is later, the newest among the
    rows of its derived shadow the request reads (`reads.readable_shadow_version`): a write
    stored in the shadow alone, a labelled or kept row of a key the namespace does not hold
    or a disclosure in place, moves it for the readers of that write and for no one else,
    and a write to a row the request's removals hide, or to another user's or session's
    row its read scope leaves out, moves it for no reader the row is hidden from. A kept
    list's rows are the person's kept rows of the shadow, so its watermark is the newest
    version among those (`kept_count.kept_list_sets`, raising as it does). For a request
    that reads no row of the shadow it is the namespace's newest version it reads, one
    read. 0 with no version to name."""
    import server.memory.store as memory_repo
    from server.memory.app import kept_count

    own = 0
    kept: tuple[int, ...] = ()
    if input.kept_only:
        kept = await kept_count.kept_list_sets(input.org, input.namespace)
        if not kept:
            return _Watermark(0, 0)
    label = await label_scope.scope(input.org, [input.namespace])
    # Both statements read the rows at the names, hidden ones among them, and judge each after.
    await request_work.withhold_store_parts_under(input.org, label)
    if not input.kept_only:
        own = await memory_repo.namespace_version(
            input.org, input.namespace, label=label, scope=scope
        )
    if not label_scope.reads_shadows(label, [input.namespace], table="loom.memory"):
        return _Watermark(own, 0)
    return _Watermark(
        own,
        await memory_repo.readable_shadow_version(input.org, label, kept_sets=kept, scope=scope),
    )


async def _label_views(org: str, rows: Sequence[MemoryRow]) -> dict[str, LabelView | None]:
    """Each row's label view by memory id, the page's disclosure facts read together first
    (`disclosure.prime_row_facts`)."""
    lapses: labels.Lapses = {}
    await disclosure.prime_row_facts(org, rows)
    return {str(r.memory_id): await labels.view_of(org, r, lapses, disclosable=True) for r in rows}


async def _handle_memory_list(
    input: MemoryListInput,
    decision_filter: DecisionFilter | None,
    *,
    code_states: bool = False,
) -> MemoryListOutput:
    """List entries under an identity tuple, of the rows that pass `decision_filter`
    (None = every row).

    sort_by="score" orders by how much each memory helped (`usage_score`), most first, with
    an optional per-memory_type `quotas` cap; otherwise newest-first. Both filter
    tombstoned rows. `truncated` flags that more rows would have returned. An automatic
    read, or an earlier store read (`per_item_scope._reads_back_own_saves`), lists the
    caller's own kept rows beside a user it names (`PerItemScope.own_kept`).
    """
    import server.memory.store as memory_repo
    from server.operations import read_projection

    if input.deleted_only:
        input = input.model_copy(update={"include_tombstoned": True, "sort_by": "recency"})
    # The entry field whitelist (None = every field) and the hard tag filter, in any case
    # (memory.search matches tags exactly).
    keep = read_projection.resolve(
        _MemoryListEntry,
        list(input.fields or []),
        always=read_projection.LIST_ENTRY_ALWAYS,
    )
    tag_filter = list_tag_filter(input.tags, every=input.tags_every)

    identity = memory_repo.Identity(
        org=input.org,
        namespace=input.namespace,
        agent=input.agent,
        user_id=input.user_id,
        session_id=input.session_id,
    )
    scope = request_scope()
    from server.memory.app.served_superseded import served_flags

    _served = served_flags(input)  # duplicates and superseded rows

    if input.sort_by == "score":
        ids = await _memory_id_filter(input)
        if ids is None:
            return _project_entries(MemoryListOutput(entries=[], truncated=False), keep)
        out = await _list_by_score(
            input, tag_filter, _served, ids, decision_filter, code_states=code_states
        )
        return _project_entries(out, keep)

    # A poller that sends the change watermark it has learns "nothing moved" from the reads
    # behind it (`_change_watermark`), the label scope's load among them, instead of the
    # page, the total and the today-count under FINAL. As a decimal string: the value is
    # above 2^53 and a JavaScript client rounds a number that large (the watermark would
    # never match).
    mark = await _change_watermark(input, scope)
    namespace_version = str(mark.served) if mark.served else ""
    known = input.known_version
    if (
        known is not None
        and not _version_misses(input, decision_filter)
        # A per-item decision's write moves its mirror's version, not the namespace's.
        and input.mirror_cursor is None
        and namespace_version
        and str(known) == namespace_version
    ):
        return MemoryListOutput(
            entries=[],
            truncated=False,
            namespace_version=namespace_version,
            unchanged=True,
        )
    # After the watermark, so a poll that learns "nothing moved" builds no id filter.
    ids = await _memory_id_filter(input)
    if ids is None:
        return _project_entries(
            MemoryListOutput(entries=[], truncated=False, namespace_version=namespace_version),
            keep,
        )

    # A caller that wants the number and not the page gets the two counts and no rows (asking
    # for `limit 1` instead would cost the whole page statement — ~4 MB for one integer).
    count_only = bool(input.count_only)
    mode = _per_item_mode(input)
    rows, leg = await _list_legs(
        input,
        identity,
        mode,
        _list_filters(input, tag_filter, decision_filter, _served, ids, scope),
    )
    # Sampled before the rows and again after them: the answer names a version only when
    # neither of the two it is the later of (`_Watermark`) moved in between. A write that
    # moves either, the earlier one too (a shadow row stored below the namespace's newest
    # version, or a namespace row below the readable shadow's), may be in the page or not,
    # so no version is served then (a pager reads it as moved).
    if namespace_version and not count_only and await _change_watermark(input, scope) != mark:
        mark, namespace_version = _Watermark(0, 0), ""
    rows, truncated, rows_read, per_item, mirror_cursor = await _list_page(input, rows, leg)
    # A row whose located version was gone before its preview was read is left out, after
    # the page's own figures are taken: the next read lists it at its head.
    rows = [r for r in rows if not r.value_unread]
    # Another principal's per-item rows among those served mark the answer.
    rows = await per_item_marks.served(
        input.org, input.namespace, await _served_by_authority(input, rows, _served)
    )
    note_served_rows(rows)
    if _wants_usage(keep):
        rows = await memory_repo.overlay_usage_totals_many(rows)
    refs = await _instruction_refs(input, {_row_ref(r): _trust.row_content_sha256(r) for r in rows})
    total, today = await _counts_noting_left_out(
        input, identity, tag_filter, _served, scope, mark, ids, decision_filter
    )
    preview_chars = _preview_chars(input)
    # A per-item decision's label view would name the mirror.
    label_views = await _label_views(input.org, [r for r in rows if _row_ref(r) not in per_item])
    out = MemoryListOutput(
        total=total,
        today=today,
        namespace_version=namespace_version,
        **await _hidden_under_prefix(
            input, identity, tag_filter, _served, total, ids, decision_filter=decision_filter
        ),
        entries=[
            _MemoryListEntry(
                memory_key=r.memory_key,
                access=decision_mirror.PER_ITEM if mirrored else "",
                memory_id=str(r.memory_id),
                label=None if mirrored else label_views.get(str(r.memory_id)),
                memory_type=r.memory_type,
                confidence=r.confidence,
                version=r.version,
                created_at=r.created_at,
                updated_at=r.updated_at or r.created_at,
                expires_at=r.expires_at,
                expired=awaits_delete(r),
                valid_at=r.valid_at,
                tombstoned_at=r.tombstoned_at,
                status=r.status or "active",
                pinned=r.pinned,
                verified_by=r.verified_by,
                verification=_trust.verification_state(
                    r.verified_by,
                    r.verified_sha256,
                    _trust.row_content_sha256(r),
                ),
                evidence_count=r.evidence_count,
                recall_count=r.recall_count,
                last_recalled_at=r.last_recalled_at,
                sensitivity=r.sensitivity,
                # A people tag names a decision's owner or decision maker, and a list
                # serves a `high` row without its value.
                tags=without_people_tags(r.tags) if r.sensitivity == "high" else list(r.tags or []),
                kind_state=kind_state(r.memory_type, r.tags),
                # A row labelled high after the extractor ran keeps entities mined from
                # its value.
                entities=[] if r.sensitivity == "high" else public_entities(r.entities),
                agent=r.agent or "",
                user_id=r.user_id or "",
                session_id=r.session_id or "",
                source_trace=trace_body(r.source_trace),
                source_class=fenced_class(r.source_class),
                value=pv,
                value_truncated=pcut,
                # A short secret's hash can be guessed; a high row's comes with the value.
                content_sha256="" if r.sensitivity == "high" else _trust.row_content_sha256(r),
                char_limit=r.char_limit,
                instruction_refs=refs.get(_row_ref(r), []),
                fact_scope_label=person_label(input.org, r.tags, r.actor),
            )
            for r, mirrored, (pv, pcut) in (
                (r, _row_ref(r) in per_item, _preview_for_list(r, preview_chars)) for r in rows
            )
        ],
        truncated=truncated,
        rows_read=rows_read,
        next_mirror_cursor=mirror_cursor,
    )
    if mode == "ask" and leg is not None:
        out.applied.append(_not_folded())
    pairs = list(zip(out.entries, rows, strict=True))
    await _page_trust(input, pairs)
    await mark_protected(input.org, pairs)
    if code_states:
        set_states(pairs, await read_states("memory.list", input.org, rows))
    if input.deleted_only:  # after the link read, whose shape this one's budget covers
        await mark_restore_refused(
            input.org, input.namespace, pairs, narrowed=scope.narrowed, by=input._marks_by
        )
    return _project_entries(out, keep)


async def _page_trust(input: MemoryListInput, pairs: list[tuple[_MemoryListEntry, Any]]) -> None:
    """Set the trust fields of a page's entries (`apply_page_trust`), with no check flags
    on a per-item decision: a list reads no quoted document, so none of its words is known
    said in the item it governs from (`decision_mirror.withhold_words`). A 'high' decision,
    listed without its value, takes no people and no check flag there."""
    await apply_page_trust(input.org, pairs, want=wanted_trust_fields(input.fields))
    for entry, _row in pairs:
        if entry.access:
            decision_mirror.withhold_words(entry)


# The private notes the first page of a team's list carries; `private_to` reads the rest.
PRIVATE_ENTRIES = 50  # not a setting: an answer's bound, as the output model states it
# not a setting: the seconds the private list keeps, after its restore marks, to answer
# inside its own cut
_AFTER_MARKS_S = 0.05


async def handle_memory_list_op(input: MemoryListInput) -> MemoryListOutput:
    """The memory.list op: `_list_op`, with what a list of the present covered
    (`present_read_coverage`), the same on the team's part. Its answer counts the per-item
    rows its label scopes leave out (`per_item_scope.counting_rows`): under `own` and
    `none` the rows themselves (`rows_left_out`), not the documents they carry
    (`per_item_scope.counting_listed_rows`)."""
    from server.memory.app.memory_readers import reset_withheld, stamp_coverage, withheld_in_scope

    reset_withheld()
    with per_item_scope.counting_rows(), per_item_scope.counting_listed_rows():
        out = await _list_op(input)
    if out.coverage is None:
        out.coverage = _list_coverage(out)
        if (team := private_notes.team_part(out)) is not out:
            team.coverage = _list_coverage(team)
    held = await withheld_in_scope(
        input.org, input.namespace, input.agent, input.user_id, input.session_id
    )
    out.coverage = stamp_coverage(out.coverage, held)
    return out


def _list_coverage(out: MemoryListOutput) -> Coverage:
    """The coverage of `out`, a list of the present: the entries it holds, an answer
    that counts rows or tells a poller nothing moved holding something."""
    held = len(out.entries) + len(out.private_entries)
    return present_read_coverage(held, empty=not held and not out.total and not out.unchanged)


async def _list_op(input: MemoryListInput) -> MemoryListOutput:
    """`_listed`, and on the first page of today's list the caller's own private notes
    about the namespace, listed beside it from their own under the same filters. The
    team's part is the one every other caller gets, `unchanged` included."""
    today = input.as_of is None and input.known_as_of is None and input.cursor is None
    if input.offset or input.private_to or not today or continues(input):
        return await _listed(input)
    unread = "", MemoryListOutput(entries=[], truncated=False)
    reading = asyncio.create_task(
        private_notes.beside("memory.list", partial(_own_notes, input), unread),
        name="memory.list.private",
    )
    try:
        out = await _listed(input)
        notes = await reading
    finally:
        reading.cancel()
    if notes is None:
        return out
    # For a person who has none too: the team's ledger shows the budget of each call. A
    # page that read the refusal policy for its marks keeps that shape's larger budget.
    note_costlier_budget_shape("memory.list", "private")
    home, page = notes
    if page.total:
        out._team_part = out.model_copy()
        out.private_entries, out.private_total = page.entries, page.total
        out.private_namespace = home if page.entries else ""
    return out


async def _own_notes(input: MemoryListInput) -> tuple[str, MemoryListOutput] | None:
    """The caller's own namespace and its list of their private notes about
    `input.namespace`; None for a caller the notes are not for."""
    # This read is cut at `private_notes.READ_S`. The marks of its deleted rows stop
    # `_AFTER_MARKS_S` short of that, so a cut policy read leaves the marks out and the
    # notes answer; under Postgres they do when the cut read's connection is given back
    # in that time.
    marks_by = asyncio.get_running_loop().time() + private_notes.READ_S - _AFTER_MARKS_S
    to = await private_notes.reach(input.org, input.namespace, if_room=True)
    if to is None:
        return None
    if not await private_notes.holds(to):
        return to.home, MemoryListOutput(entries=[], truncated=False)
    # A note is the person's own, whichever of their agents saved it.
    asked = {"namespace": to.home, "private_to": to.team, "agent": "*", "known_version": None}
    own = input.model_copy(update={**asked, "limit": PRIVATE_ENTRIES})
    own._count_today = False  # the answer has no field for it
    own._marks_by = marks_by
    return to.home, await _listed(own)


async def _listed(input: MemoryListInput) -> MemoryListOutput:
    """`handle_memory_list`, with the code state of today's entries
    (unless only their count is asked), and its session and branch entries off the
    request's line marked as ended when they are (`scope_ended.mark_ended`). Under
    `applies="ended"` every entry is: the filter listed only those. Only the op does both:
    procedure.list lists through `handle_memory_list` and serves neither. An entry of a
    list at another time keeps the state it had then."""
    out = await handle_memory_list(input, code_states=not input.count_only)
    today = [e for e in out.entries if e.verdict is None]
    if input.applies == "ended":
        for e in today:
            e.fact_scope_ended = True
    else:
        await serve_line.mark_ended(input.org, input.namespace, today, op="memory.list")
    return out


async def _counts_noting_left_out(
    input: MemoryListInput,
    identity: Any,
    tag_filter: Any,
    served: ServedFlags,
    scope: ReadFilters,
    mark: _Watermark,
    ids: MemoryIdFilter,
    decision_filter: DecisionFilter | None,
) -> tuple[int, int]:
    """Today's list's total and today counts (`_list_counts`), counting what it leaves out
    of the per-item rows its caller's check admits (`rows_left_out.note_total_left_out`):
    its total counted again under a scope serving every such row, without the today
    count."""
    counts_of = partial(
        _list_counts,
        identity=identity,
        tag_filter=tag_filter,
        _served=served,
        scope=scope,
        mark=mark,
        ids=ids,
        decision_filter=decision_filter,
    )
    counts = await counts_of(input)

    async def every_total() -> int:
        every = input.model_copy()
        every._count_today = False
        counted, _today = await counts_of(every)
        return counted

    await rows_left_out.note_total_left_out(input.org, input.namespace, counts[0], every_total)
    return counts


async def _list_counts(
    input: MemoryListInput,
    identity: Any,
    tag_filter: Any,
    _served: ServedFlags,
    scope: ReadFilters,
    mark: _Watermark,
    ids: MemoryIdFilter,
    decision_filter: DecisionFilter | None,
) -> tuple[int, int]:
    """The total and today counts, the second 0 for a list that skips it (`_count_today`).
    A list that names a watermark remembers them under the key the comment of
    `_list_counts_cache` lists, so a changed page counts under FINAL once and not on every
    poll that saw the change; a list that names none counts on every call. So does one
    whose matched rows move with no write to the namespace (`_moves_with_no_write`), the
    ids an `instruction_state` filter matches and an origin filter's lineage edges among
    them: such a change leaves the watermark as it was."""
    import server.memory.store as memory_repo

    _today_start = naive_utc_now().replace(hour=0, minute=0, second=0, microsecond=0)
    # The rows the request may read (the counts' own load answers from the request's memo):
    # two readers of one namespace and filters count different rows once removals lapse.
    label = await label_scope.scope(input.org, [input.namespace])
    own_kept = per_item_scope.current().own_kept
    filters = (
        scope,  # a frozen dataclass: its repr is its scope, user and session
        label.cache_key,
        own_kept,  # the caller's own kept rows counted beside the user
        input.agent,
        input.user_id,
        input.session_id,
        input.memory_type or "",
        input.prefix or "",
        input.source_trace or "",
        tag_filter,
        input.contains or "",
        bool(input.pinned_only),
        bool(input.conflicted_only),
        bool(input.undecided_only),
        bool(input.deleted_only),
        bool(input.include_tombstoned),
        tuple(sorted(_served.items())),
        ids["id_prefix"],
        ids["applies"],
        ids["private_tag"],
        ids["kept_sets"],
        input._count_today,
        decision_filter,
    )
    remembered = bool(mark.served) and not _moves_with_no_write(input, decision_filter)
    count_key = (
        input.org,
        input.namespace,
        hashlib.blake2b(repr(filters).encode(), digest_size=16).hexdigest(),
        mark.own,
        mark.readable_shadow,
        _today_start.date().isoformat(),
    )
    cached = _list_counts_cache.get(count_key) if remembered else None
    if cached is not None:
        total, today = cached
    else:
        count = partial(
            memory_repo.count_by_namespace,
            identity,
            memory_type=input.memory_type or None,
            key_prefix=input.prefix or None,
            source_trace=input.source_trace or None,
            tag_filter=tag_filter,
            contains=input.contains or None,
            decision_filter=decision_filter,
            pinned_only=input.pinned_only,
            conflicted_only=input.conflicted_only,
            undecided_only=input.undecided_only,
            deleted_only=input.deleted_only,
            include_tombstoned=input.include_tombstoned,
            **_served,
            **ids,
            scope=scope,
            own_kept=own_kept,
        )
        total = await count()
        # "Today" = created since UTC midnight. CH stores naive-UTC DateTimes, so
        # pass a naive UTC boundary to match.
        today = await count(created_since=_today_start) if input._count_today else 0
        if remembered:
            _list_counts_cache.put(count_key, (total, today))
    return total, today


def _list_filters(
    input: MemoryListInput,
    tag_filter: TagFilter | None,
    decision_filter: DecisionFilter | None,
    served: ServedFlags,
    ids: MemoryIdFilter,
    scope: ReadFilters,
) -> dict[str, Any]:
    """The filters both legs of a recency list read with: the namespace's rows and, folded
    in, its per-item decisions (`_per_item_leg`)."""
    return {
        "memory_type": input.memory_type or None,
        "key_prefix": input.prefix or None,
        "source_trace": input.source_trace or None,
        "tag_filter": tag_filter,
        "contains": input.contains or None,
        "decision_filter": decision_filter,
        "pinned_only": input.pinned_only,
        "conflicted_only": input.conflicted_only,
        "undecided_only": input.undecided_only,
        "deleted_only": input.deleted_only,
        "order_by": "created_at_desc",
        "include_tombstoned": input.include_tombstoned,
        "preview": True,  # The stored 2 KB preview, not the value
        **served,
        **ids,
        "scope": scope,
        "own_kept": per_item_scope.current().own_kept,
    }


async def _list_legs(
    input: MemoryListInput,
    identity: Any,
    mode: _PerItemMode | None,
    filters: Mapping[str, Any],
) -> tuple[list[Any], _Leg | None]:
    """The namespace's `limit + 1` rows, the one past the page telling it truncated, read
    beside the leg of its per-item decisions (`_per_item_leg`) from the position its
    `mirror_cursor` carries, the first to fail cancelling the other; neither for a list
    that asks for the counts alone. A cursor not issued for the request is refused before
    either read."""
    import server.memory.store as memory_repo

    if input.count_only:
        return [], None
    start = _mirror_position(input) if mode is not None else 0
    # `gather_or_cancel` takes awaitables of one type: the results are typed apart.
    reads: tuple[Coroutine[Any, Any, Any], ...] = (
        memory_repo.list_by_namespace(
            identity, limit=input.limit + 1, offset=input.offset, **filters
        ),
        _per_item_leg(input, mode, filters, start),
    )
    rows: list[Any]
    leg: _Leg | None
    rows, leg = await gather_or_cancel(*reads)
    return rows, leg


class _ListPage(NamedTuple):
    """A recency list's page: its rows, whether more follow, the namespace's rows it read,
    the per-item decisions among them (`_row_ref`) and the cursor the next page reads them
    on from (None when it folds none in)."""

    rows: list[Any]
    truncated: bool
    rows_read: int
    per_item: frozenset[tuple[str, str]] = frozenset()
    mirror_cursor: str | None = None


def _row_ref(row: Any) -> tuple[str, str]:
    """A listed row's store and id, a recency row's or a score row's (which selects the
    name it is stored under): a kept per-item decision a widening moved into the namespace
    keeps its id there while its copy in the mirror waits for its purge, and a key moved
    between the namespace and its derived shadow keeps its id under both."""
    return str(column(row, "namespace")), str(column(row, "memory_id"))


async def _list_page(input: MemoryListInput, rows: list[Any], leg: _Leg | None) -> _ListPage:
    """The page of the namespace's `limit + 1` rows `rows`, with the per-item decisions of
    `leg` folded in by the list's order (`decision_mirror.fold`) when it read some, the
    mirror read on past a full leg the page reached past or that it ends the list short of
    (`decision_mirror.reads_on`), so no refused decision changes the page."""
    if leg is None or not leg.folds:
        return _ListPage(rows[: input.limit], len(rows) > input.limit, min(len(rows), input.limit))
    mirror_leg = leg.mirror
    folded = _fold(input, rows, mirror_leg)
    while leg.read_on is not None and decision_mirror.reads_on(mirror_leg, folded):
        mirror_leg = await leg.read_on(mirror_leg)
        folded = _fold(input, rows, mirror_leg)
    return _ListPage(
        folded.rows,
        folded.more,
        folded.collection_read,
        frozenset(_row_ref(folded.rows[i]) for i in folded.per_item),
        _mirror_cursor(input, leg.start + folded.mirror_read),
    )


def _fold(
    input: MemoryListInput, rows: list[Any], mirror_leg: decision_mirror.Leg[Any]
) -> decision_mirror.Folded[Any]:
    """The namespace's rows `rows` and the mirror's `mirror_leg` merged into a page by the
    list's order (`decision_mirror.fold`)."""
    return decision_mirror.fold(
        rows,
        mirror_leg.rows,
        lambda r: str(r.memory_key) in mirror_leg.admitted,
        input.limit,
        lambda r: r.created_at,
    )


# How a recency list of the present takes its namespace's per-item decisions
# (`_per_item_mode`).
_PerItemMode = Literal["fold", "ask", "count"]


def _notes_left_out(input: MemoryListInput) -> bool:
    """Whether a list's reads note in its answer what the request's scope leaves out or asks
    for (`applied`, its left-out count): under a scope that counts, or for a recency list
    that folds in or asks for the per-item decisions (`_per_item_mode`)."""
    if per_item_scope.current().counts:
        return True
    return input.sort_by != "score" and _per_item_mode(input) is not None


def _per_item_mode(input: MemoryListInput) -> _PerItemMode | None:
    """How a recency list of the present takes the per-item decisions of its namespace's
    mirror: `fold` with `include_per_item: true` and a `mirror_cursor`; `ask` with the
    option and no `mirror_cursor`, which folds none in and names the field in `applied`;
    `count` under a scope that counts what it leaves out. None for any other list: kept,
    deleted, tombstoned, private, of another type, or one that neither asks nor counts."""
    if input.kept_only or input.deleted_only or input.include_tombstoned or input.private_to:
        return None
    if input.memory_type not in (None, "decision"):
        return None
    scope = per_item_scope.current()
    if scope.items is per_item_scope.Items.ADMITTED:
        return "fold" if input.mirror_cursor is not None else "ask"
    return "count" if scope.counts else None


@dataclass(frozen=True)
class _Leg:
    """A recency list's read of its namespace's mirror, which holds the per-item decisions:
    with `folds`, the bounded read of them (`mirror`, `decision_mirror.read_leg`) from the
    position `start` in the list's order, and how to read on past it
    (`decision_mirror.read_on`); otherwise none, the list having counted them or folded
    none in."""

    folds: bool
    mirror: decision_mirror.Leg[Any] = decision_mirror.Leg()
    start: int = 0
    read_on: Callable[[decision_mirror.Leg[Any]], Awaitable[decision_mirror.Leg[Any]]] | None = (
        field(default=None, compare=False)
    )


async def _per_item_leg(
    input: MemoryListInput, mode: _PerItemMode | None, filters: Mapping[str, Any], start: int
) -> _Leg | None:
    """The leg of a recency list of the present (`mode`) over its namespace's per-item
    decisions, read with the list's `filters` from the position `start` and admitted in
    one check (`decision_mirror.read_leg`): at most `leg_size(limit)` of them for a list
    that folds, every matching one up to `decision_mirror.MIRROR_FETCH_MAX` for one that
    counts. Under a scope that counts, the decisions of the leg the caller is admitted to
    are counted as left out (`per_item_scope.note_left_out`), so the count depends on no
    decision the caller is refused below that many, and a caller admitted to none
    answers as for a namespace without them. None for a list of no mode, and for one that
    does not fold in a namespace with no live mirror read through its items. A list that
    folds none in never fails on the leg: a failed read leaves its count unstated
    (`per_item_scope.note_uncounted`), as does a copy its check could not confirm now
    (`decision_mirror.read_leg`)."""
    if mode is None:
        return None
    if mode == "fold":
        return await _read_leg(input, mode, filters, start)
    try:
        return await _read_leg(input, mode, filters, start)
    except Exception as e:  # noqa: BLE001 — a list serves its rows whatever it left out
        log.warning(
            "per-item decisions of %s/%s left out uncounted: %s",
            log_value(input.org),
            log_value(input.namespace),
            error_summary(e),
        )
        per_item_scope.note_uncounted()
        return None


async def _read_leg(
    input: MemoryListInput, mode: _PerItemMode, filters: Mapping[str, Any], start: int
) -> _Leg | None:
    """`_per_item_leg`'s read, which raises what a read of the mirror raises. A list that
    folds always answers a leg, an empty one where there is no mirror or its caller's plan
    binds no source, so its cursor does not tell a namespace with per-item decisions apart
    from one without. Under the `owner` filter, a decision whose owner a read serves as a
    name alone is not admitted (`_owner_served`)."""
    import server.memory.store as memory_repo

    folds = mode == "fold"
    counts = not folds and per_item_scope.current().counts
    if counts:
        # Counted whatever matched, so the answer's entry says nothing of the mirror.
        per_item_scope.note_left_out()
    mirror = await decision_mirror.item_mirror(input.org, input.namespace)
    if not mirror:
        return _Leg(True, start=start) if folds else None
    if mode == "ask" and not counts:
        return _Leg(folds=False)
    identity = memory_repo.Identity(
        org=input.org,
        namespace=mirror,
        agent=input.agent,
        user_id=input.user_id,
        session_id=input.session_id,
    )

    # Only decisions are folded in, so no other row of the mirror takes a place in the read.
    # A count reads their keys alone: the locate, with no preview fetch.
    decisions = {**filters, "memory_type": "decision", "located_only": not folds}

    async def read(skip: int, n: int) -> Sequence[Any]:
        """`n` decisions past the first `skip` from `start`."""
        return await memory_repo.list_by_namespace(
            identity, limit=n, offset=start + skip, **decisions
        )

    def key_of(row: Any) -> str:
        return str(row.memory_key)

    # A list that counts reads every matching decision up to the cap, whatever its limit,
    # so no refused decision takes an admitted one's place.
    leg = await decision_mirror.read_leg(
        input.org,
        input.namespace,
        mirror,
        partial(read, 0),
        key_of,
        size=decision_mirror.leg_size(input.limit) if folds else decision_mirror.MIRROR_FETCH_MAX,
        counting=not folds,
    )
    leg = await _owner_served(input, mirror, leg)
    if not folds:
        per_item_scope.note_left_out(rows=len(leg.admitted))
        return _Leg(folds=False)

    async def read_on(past: decision_mirror.Leg[Any]) -> decision_mirror.Leg[Any]:
        return await _owner_served(
            input,
            mirror,
            await decision_mirror.read_on(
                input.org, input.namespace, mirror, partial(read, len(past.rows)), key_of, past
            ),
            past,
        )

    return _Leg(True, leg, start, read_on)


# The leg a first read of the mirror reads on from: nothing read, nothing judged.
_NO_LEG: Final[decision_mirror.Leg[Any]] = decision_mirror.Leg()


async def _owner_served(
    input: MemoryListInput,
    mirror: str,
    leg: decision_mirror.Leg[Any],
    past: decision_mirror.Leg[Any] = _NO_LEG,
) -> decision_mirror.Leg[Any]:
    """`leg`, with no decision admitted under the `owner` filter whose owner a read serves
    as a name alone (`decision_review_rights.owners_unserved`): its item's list refuses
    them, so the filter does not find them, though the row's tags still name them. A leg
    read on past `past` judges only the decisions it added and keeps what `past` kept:
    `past.records` holds every decision judged before, refused ones included."""
    if input.owner is None:
        return leg
    fresh = {key: leg.records[key] for key in leg.admitted if key not in past.records}
    refused = (
        await decision_review_rights.owners_unserved(input.org, mirror, fresh)
        if fresh
        else frozenset()
    )
    admitted = past.admitted | (fresh.keys() - refused)
    return leg if admitted == leg.admitted else replace(leg, admitted=admitted)


def _not_folded() -> Applied:
    """The `applied` entry of a list that asked for its namespace's per-item decisions with
    no `mirror_cursor`: none was folded in, and a pager that sends `mirror_cursor` gets
    them."""
    return Applied(field="mirror_cursor", requested=None, served=None, reason="per_item_not_folded")


# What a list's position in its namespace's per-item decisions is sealed for.
_MIRROR_POSITION: Final = "memory.list mirror position"
# The fields of a list that choose none of its rows (its page, its reply's shape, the
# per-item option, the run): a mirror cursor reads back whatever they are.
_UNBOUND_FIELDS: Final = frozenset(
    {
        "limit",
        "offset",
        "mirror_cursor",
        "count_only",
        "preview_chars",
        "fields",
        "known_version",
        "include_per_item",
        "run_id",
        "reply_chars",
        "reply_offset",
        "reply_item_offset",
        "reply_set",
    }
)


def _mirror_scope(input: MemoryListInput) -> tuple[str, str, str]:
    """What a list's mirror cursor is bound to: the op, the caller and a digest of every
    other field of the request that is not at its default, so it reads back only for the
    caller and the filters it was issued for. A position read under other filters would
    tell how many rows they matched, refused ones included. A field at its default
    chooses as an unsent one does, so a build that adds a field with a default reads the
    cursors of the build before it, and they read its own."""
    chosen = input.model_dump(mode="json", exclude=set(_UNBOUND_FIELDS), exclude_defaults=True)
    return ("memory.list mirror", caller_in(input.org), filters_digest(chosen))


def _mirror_cursor(input: MemoryListInput, position: int) -> str:
    """The cursor a list's next page reads its namespace's per-item decisions on from:
    `position`, the mirror rows read so far, refused ones included, sealed at a fixed
    width, so neither its text nor its length tells the position."""
    return encode_bound_key(_mirror_scope(input), seal_handle(_MIRROR_POSITION, f"{position:012d}"))


def _mirror_position(input: MemoryListInput) -> int:
    """The position a list reads its namespace's per-item decisions from: 0 for a first
    page (`mirror_cursor` '' or unset), else the one its cursor carries. A cursor issued
    for another caller or other filters, or not issued here, is the caller's error (422)."""
    if not input.mirror_cursor:
        return 0
    try:
        position = open_sealed(
            _MIRROR_POSITION, decode_bound_key(input.mirror_cursor, _mirror_scope(input))
        )
    except ValidationError:
        position = None
    if position is None or not position.isdigit():
        raise ValidationError(
            "mirror_cursor is not one memory.list answered for this request; read the first "
            "page with mirror_cursor ''",
            reason="bad_cursor",
        )
    return int(position)


async def _served_by_authority(
    input: MemoryListInput, rows: list[Any], served: ServedFlags
) -> list[Any]:
    """Under Postgres, only what the authority still serves at this version: a delete, a
    rewrite or a redaction not yet published leaves the page. A recovery listing shows a
    head the authority has since only deleted as that deleted head, within the listing's
    own filters."""
    import server.memory.store as memory_repo

    if not input.include_tombstoned:
        return await memory_repo.served_rows(rows)
    hidden = frozenset(status for status, flag in _STATUS_FLAGS if not served[flag]) | {"rejected"}
    return await memory_repo.recovered_rows(
        rows, source_trace=input.source_trace or None, hidden_statuses=hidden
    )


def _score_filters(
    where: list[str],
    params: dict[str, Any],
    input: MemoryListInput,
    tag_filter: TagFilter | None,
    served: ServedFlags,
    ids: MemoryIdFilter,
    decision_filter: DecisionFilter | None,
    label: label_scope.LabelScope,
) -> None:
    """Adds to `where` the predicates of a score-sorted list past its scope and writer,
    their values bound in `params`: the statuses `served` leaves out, the input's filters,
    and `decision_filter` over the names of `label`. A person filter, and a tag filter that
    names a people tag, keep no 'high' row, as by recency (`reads._content_where`)."""
    import server.memory.store as memory_repo

    if not served["include_duplicates"]:
        where.append("status != 'duplicate'")
    if not served["include_superseded"]:
        where.append("status != 'superseded'")
    if not served["include_proposed"]:
        where.append("status != 'proposed'")
    if input.memory_type:
        where.append("memory_type = {mt:String}")
        params["mt"] = input.memory_type
    if input.prefix:
        where.append("startsWith(memory_key, {p:String})")
        params["p"] = input.prefix
    if tag_filter is not None:
        where.append(tag_where(tag_filter, params))
        where.extend(people_tag_where(tag_filter))
    if input.contains:
        where.append(memory_repo.CONTAINS_PREDICATE)
        params["contains"] = input.contains
    if input.pinned_only:
        where.append("pinned = 1")
    if input.conflicted_only:
        where.append("status = 'conflicted'")
    if input.undecided_only:
        # Unaliased: the usage fold's join adds only `usage_*` columns.
        where.append(memory_stage.UNDECIDED_SQL)
    memory_repo.memory_id_where(where, params, **ids)
    if decision_filter is not None:
        where.extend(filter_sql(decision_filter, label, params))


async def _list_by_score(
    input: MemoryListInput,
    tag_filter: TagFilter | None,
    served: ServedFlags,
    ids: MemoryIdFilter,
    decision_filter: DecisionFilter | None,
    *,
    code_states: bool = False,
) -> MemoryListOutput:
    """sort_by="score": the most helpful first (`usage_score.helped_sql`), then the newest,
    with the optional per-memory_type `quotas` cap, of the rows that pass `decision_filter`;
    tags match in any case. A user it names takes the caller's own kept rows beside it, as
    the recency path reads them."""
    import server.memory.store as memory_repo

    params: dict[str, Any] = {
        "org": input.org,
        "ns": input.namespace,
        "lim": input.limit + 1,
    }
    # The writer columns are selected so a wildcard read can tell whose row each entry is,
    # as the recency entries do, and the label columns whose per-item row it is.
    label = await label_scope.scope(input.org, [input.namespace])
    # The page and its total read the namespace by its names and judge each row after.
    await request_work.withhold_store_parts_under(input.org, label)
    writer, statement, sessions, own_kept = _score_identity(input, params, label)
    terms = ["tombstoned_at IS NULL", "status != 'rejected'", *statement, *sessions]

    def where_under(label: label_scope.LabelScope, names: str, bound: dict[str, Any]) -> list[str]:
        """The list's terms under `label`, whose namespace condition is `names`, their
        values bound in `bound`: the count of what it leaves out reads them again under a
        scope serving every per-item row (`_note_score_left_out`), the filters with them,
        since a decision filter reads the names that scope reads."""
        where = ["org = {org:String}", names, *terms]
        _score_filters(where, bound, input, tag_filter, served, ids, decision_filter, label)
        return where

    # `ns` stays bound for the usage fold's join, whose table holds no label column and
    # joins each listed row by its name, identity and memory id. The caller's own per-item
    # rows, under own or of a set a collection limit refuses, are listed, as by recency.
    names = label_scope.namespaces_sql(label, params, table="loom.memory")
    where = where_under(label, names, params)
    # Wider pool so per-type quota trimming has rows to choose from.
    if input.quotas:
        params["lim"] = sum(input.quotas.values()) * 4 + 1
    # Cap value preview at 2 KB so long documents-as-memories don't bloat
    # the response; callers needing full value round-trip via memory.get.
    # The ORDER BY reads the score as last folded, from the writer's rows of the fold's
    # table; the rows served are raised to their usage totals, or under Postgres take
    # their heads' counter rows.
    rows_sql = f"""
        SELECT
            memory_id, memory_key, memory_type, confidence, version,
            created_at, expires_at, on_expire, tombstoned_at, valid_at, pinned, pinned_by,
            status, evidence_count, recall_count, last_recalled_at,
            tags, entities, files, source_trace, sensitivity,
            verified_by, verified_sha256, verified_at, verified_via, confirmed_at,
            content_sha256, agent, user_id, session_id, actor, source_class, redacted_at,
            namespace, label_set_id, input_namespaces, reach_removed,
            value_preview AS value,
            value_len > 2048 AS value_truncated,
            {usage_score.helped_sql()} AS helped
        FROM loom.memory FINAL
        {usage_counters.folded_join(" AND ".join(writer))}
        WHERE {" AND ".join(where)}
    """
    if own_kept is not None:
        rows_sql = memory_repo.one_per_key(rows_sql)
    rows_dict = await get_client().query_all(
        f"{rows_sql} ORDER BY helped DESC, created_at DESC LIMIT {{lim:UInt64}}", params=params
    )
    if input.quotas:
        rows_dict = _within_quotas(rows_dict, input.quotas, input.limit + 1)
    truncated = len(rows_dict) > input.limit
    rows_read = min(len(rows_dict), input.limit)
    # Each row keeps the namespace it is stored under, a shadow's included, which the
    # authority's head of it is keyed by.
    page = await _counted_page(input, [{**r, "org": input.org} for r in rows_dict[: input.limit]])
    # Marked once the authority's check has dropped the rows it no longer serves, as the
    # recency path marks its page.
    rows_dict = await per_item_marks.served(input.org, input.namespace, page)
    note_served_rows(rows_dict)
    # Total in scope (pre-limit, pre-quota) so callers can show "N of TOTAL".
    counted = "count()" if own_kept is None else memory_repo.KEYS_COUNTED
    _total_row = await get_client().query_one(
        f"SELECT {counted} AS n FROM loom.memory FINAL WHERE {' AND '.join(where)}",
        params=params,
    )
    score_total = int(_total_row["n"]) if _total_row else 0
    await _note_score_left_out(input, params, score_total, where_under)
    refs = await _instruction_refs(
        input, {_row_ref(r): _trust.selected_row_sha256(r) for r in rows_dict}
    )
    return MemoryListOutput(
        total=score_total,
        entries=await _score_entries(input, rows_dict, refs, code_states=code_states),
        truncated=truncated,
        rows_read=rows_read,
    )


def _score_identity(
    input: MemoryListInput, params: dict[str, Any], label: label_scope.LabelScope
) -> tuple[list[str], list[str], list[str], OwnKept | None]:
    """The score list's identity predicates, their values bound in `params`: the writer's,
    which narrow the usage fold's join; the statement's, the same with the caller's own
    kept rows beside a user it names (`PerItemScope.own_kept`) where the read reads them
    (`own_kept_read`); the session's; and those kept rows, None when none are read.

    `*` on an identity axis drops that axis from WHERE, the rule the recency path
    (`memory_repo.list_by_namespace`) applies; comparing `agent = '*'` literally would return
    0 rows for every namespace-wide caller. The fold's table has no session column, so its
    join is narrowed by the writer's predicates alone. The kept rows sit in the derived
    shadow, and each is ordered by its own memory's folded score there
    (`usage_counters.folded_join`), never by the shared row's."""
    scope = request_scope()
    writer = user_where(scope, params)
    statement = list(writer)
    sessions = session_where(scope, params)
    own_kept = None
    if input.agent != "*":
        writer.append("agent = {agent:String}")
        statement.append("agent = {agent:String}")
        params["agent"] = input.agent
    if input.user_id != "*":
        own_kept = own_kept_read(per_item_scope.current().own_kept, label, input.namespace)
        writer.append("user_id = {uid:String}")
        from server.memory.domain.memory_readers import caller_principals, reach_sql

        statement.append(
            reach_sql(
                user_sql(input.user_id, input.namespace, own_kept, params),
                params,
                caller_principals(input.user_id),
            )
        )
    else:
        from server.memory.domain.memory_readers import caller_principals, reach_sql

        statement.append(reach_sql(None, params, caller_principals(input.user_id)))
    if input.session_id != "*":
        sessions.append("session_id = {sid:String}")
        params["sid"] = input.session_id
    return writer, statement, sessions, own_kept


async def _note_score_left_out(
    input: MemoryListInput,
    params: Mapping[str, Any],
    total: int,
    where_under: Callable[[label_scope.LabelScope, str, dict[str, Any]], list[str]],
) -> None:
    """Count what today's list by score, whose total is `total`, leaves out of the
    per-item rows its caller's check admits (`rows_left_out.note_total_left_out`): the
    rows of the list's terms (`where_under`) under the namespace's label scope loaded
    under a scope serving every such row, their values bound beside the list's `params`."""

    async def every_total() -> int:
        every = await label_scope.scope(input.org, [input.namespace])
        await request_work.withhold_store_parts_under(input.org, every)
        bound = dict(params)
        names = label_scope.namespaces_sql(every, bound, prefix="le", table="loom.memory")
        where = where_under(every, names, bound)
        row = await get_client().query_one(
            f"SELECT count() AS n FROM loom.memory FINAL WHERE {' AND '.join(where)}",
            params=bound,
        )
        return int(row["n"]) if row else 0

    await rows_left_out.note_total_left_out(input.org, input.namespace, total, every_total)


async def _score_entries(
    input: MemoryListInput,
    rows: list[dict[str, Any]],
    refs: dict[tuple[str, str], list[InstructionRef]],
    *,
    code_states: bool,
) -> list[_MemoryListEntry]:
    """The score list's entries, each with its label (`labels.view_of`), a decision's with
    its trust fields, without its people and check flags when it is 'high'
    (`apply_page_trust`), and, with `code_states`, each with the state of the code it is
    linked to."""
    lapses: labels.Lapses = {}
    entries = [
        _score_entry(r, refs.get(_row_ref(r), []), await labels.view_of(input.org, r, lapses))
        for r in rows
    ]
    pairs = list(zip(entries, rows, strict=True))
    await apply_page_trust(input.org, pairs, want=wanted_trust_fields(input.fields))
    await mark_protected(input.org, pairs)
    if code_states:
        set_states(pairs, await read_states("memory.list", input.org, rows))
    return entries


async def _counted_page(input: MemoryListInput, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The score list's page, in its statement's order, with the usage counters it serves:
    under Postgres those of the head read that checks each row is still served, on
    ClickHouse the row's raised to its usage totals."""
    import server.memory.store as memory_repo

    if pg.enabled():
        return await memory_repo.served_rows_counted(rows)
    totals = await memory_repo.usage_totals_of_rows(
        input.org, [(str(r["namespace"]), str(r["memory_id"])) for r in rows], ch=get_client()
    )
    return [
        {**r, **usage_counters.raised(r, totals.get((str(r["namespace"]), str(r["memory_id"]))))}
        for r in rows
    ]


def _within_quotas(
    rows: list[dict[str, Any]], quotas: dict[str, int], keep: int
) -> list[dict[str, Any]]:
    """The rows in order, at most `quotas[type]` of each memory type (a type not named, or
    at 0, is uncapped), stopping at `keep` rows."""
    per_type_counts: dict[str, int] = {}
    kept: list[dict[str, Any]] = []
    for r in rows:
        t = r.get("memory_type", "")
        cap = int(quotas.get(t, 0))
        used = per_type_counts.get(t, 0)
        if cap > 0 and used >= cap:
            continue
        kept.append(r)
        per_type_counts[t] = used + 1
        if len(kept) >= keep:
            break
    return kept


def _score_entry(
    r: dict[str, Any], refs: list[InstructionRef], label: LabelView | None
) -> _MemoryListEntry:
    """One score-ordered list row, its instruction-file refs and its label. A 'high' row's
    value, hash, entities and people tags are readable by key only, through an audited
    read."""
    high = r.get("sensitivity") == "high"
    return _MemoryListEntry(
        memory_key=r["memory_key"],
        memory_id=str(r.get("memory_id") or ""),
        label=label,
        memory_type=r["memory_type"],
        confidence=float(r.get("confidence") or 0.0),
        version=int(r.get("version") or 0),
        created_at=r["created_at"],
        updated_at=r["created_at"],
        expires_at=r.get("expires_at"),
        expired=awaits_delete(r),
        valid_at=r.get("valid_at"),
        status=str(r.get("status") or "active"),
        pinned=bool(r.get("pinned") or False),
        evidence_count=int(r.get("evidence_count") or 1),
        recall_count=int(r.get("recall_count") or 0),
        last_recalled_at=r.get("last_recalled_at"),
        tags=without_people_tags(r.get("tags")) if high else list(r.get("tags") or []),
        kind_state=kind_state(r["memory_type"], r.get("tags") or ()),
        entities=[] if high else public_entities(r.get("entities")),
        agent=r.get("agent") or "",
        user_id=r.get("user_id") or "",
        session_id=r.get("session_id") or "",
        source_trace=trace_body(r.get("source_trace")),
        source_class=fenced_class(str(r["source_class"])),
        value=None if high else _decode_value(r.get("value")),
        value_truncated=high or bool(r.get("value_truncated")),
        verified_by=r.get("verified_by") or "",
        verification=_trust.row_verification(r),
        sensitivity=r.get("sensitivity") or "",
        instruction_refs=refs,
        fact_scope_label=person_label(r["org"], r.get("tags") or [], r.get("actor") or ""),
    )


def _project_entries(out: MemoryListOutput, keep: frozenset[str] | None) -> MemoryListOutput:
    """Stamp the resolved field whitelist on every entry so
    the wire carries only those keys (plus `LIST_ENTRY_ALWAYS`). None = untouched."""
    if keep is not None:
        for e in out.entries:
            e._projection = keep
    return out


# JSON field names are concatenated into SQL, so they must be safe identifiers.
_SAFE_IDENT_RE = re.compile(r"[a-zA-Z][a-zA-Z0-9_]*")
_AGGREGATE_FUNCS = frozenset({"count", "sum", "avg", "min", "max"})


def _assert_safe_ident(name: str, label: str) -> None:
    if not _SAFE_IDENT_RE.fullmatch(name or ""):
        raise HTTPException(
            status_code=400,
            detail={
                "code": "INVALID_IDENTIFIER",
                "message": f"{label}={name!r} is not a valid field name",
            },
        )


async def handle_memory_aggregate(
    input: MemoryAggregateInput,
) -> MemoryAggregateOutput:
    """Deterministic SQL count/sum/avg/min/max over loom.memory.value JSON
    fields — the predicate queries ranking-based memory.search can't answer.

    Safety: agg_func whitelist; field names pass a strict identifier regex;
    filter values bind as CH parameters; identity tuple ANDed into the query.
    Free-text rows fall out (JSONExtract returns 0/'') rather than erroring.
    """
    if input.agg_func not in _AGGREGATE_FUNCS:
        raise HTTPException(
            status_code=400,
            detail={
                "code": "INVALID_AGG",
                "message": f"unsupported agg_func: {input.agg_func}",
            },
        )
    if input.agg_func != "count":
        _assert_safe_ident(input.agg_field, "agg_field")
    for gf in input.group_by:
        _assert_safe_ident(gf, "group_by")
    for k in input.filter:
        _assert_safe_ident(k, "filter key")

    # A group or filter field is read from the stored text, a string as written: the
    # value_json path of a row stored with date inference on holds a string that reads as a
    # date as a Date. The path serves a field of the object an import keeps beside a string
    # value. `agg_field` is read from the path, and from the text where the column has none.
    select_parts: list[str] = []
    group_aliases: list[str] = []

    def _json_string(field: str) -> str:
        return (
            f"coalesce("
            f"  nullIf(JSONExtractString(value, '{field}'), ''), "
            f"  nullIf(toString(value_json.{field}), ''), "
            f"  ''"
            f")"
        )

    def _json_float(field: str) -> str:
        return (
            f"if(isNull(value_json.{field}), "
            f"  JSONExtractFloat(value, '{field}'), "
            f"  toFloat64(value_json.{field}))"
        )

    for gf in input.group_by:
        select_parts.append(f"{_json_string(gf)} AS {gf}_g")
        group_aliases.append(f"{gf}_g")

    if input.agg_func == "count":
        select_parts.append("count() AS metric")
    else:
        select_parts.append(f"{input.agg_func}({_json_float(input.agg_field)})::Float64 AS metric")
    # The classes of a group's rows, for the class its values are served under.
    select_parts.append("groupUniqArray(source_class) AS source_classes")

    select_clause = ", ".join(select_parts)
    group_clause = "GROUP BY " + ", ".join(group_aliases) if group_aliases else ""

    params: dict[str, Any] = {
        "org": input.org,
        "agent": input.agent,
        "uid": input.user_id,
    }
    where = [
        "org = {org:String}",
        await label_scope.where(
            params, org=input.org, targets=[input.namespace], table="loom.memory", requested=False
        ),
        "agent = {agent:String}",
        "user_id = {uid:String}",
        "tombstoned_at IS NULL",
        # A high value is readable by key only: never a group key, and never a filter that
        # would let a caller test guesses against it by count.
        "sensitivity != 'high'",
    ]
    where.extend(scope_where(request_scope(), params))
    for i, (k, v) in enumerate(input.filter.items()):
        ph = f"f{i}"
        where.append(f"{_json_string(k)} = {{{ph}:String}}")
        params[ph] = v

    where_clause = " AND ".join(where)

    sql = (
        f"SELECT {select_clause} "
        f"FROM loom.memory FINAL "
        f"WHERE {where_clause} "
        f"{group_clause} "
        f"ORDER BY metric DESC "
        f"LIMIT {int(input.limit)}"
    )

    ch = get_client()
    # the caller picks the fields, groups and filters: the caller-shaped ceilings apply
    with caller_shaped():
        rows = await ch.query_all(sql, params=params)

    out_rows: list[_AggregateRow] = []
    for r in rows:
        group = {gf: str(r.get(f"{gf}_g", "")) for gf in input.group_by}
        metric_raw = r.get("metric", 0)
        out_rows.append(
            _AggregateRow(
                group=group,
                metric=float(metric_raw),
                source_class=provenance.copied_of(*(r.get("source_classes") or ())),
            )
        )

    return MemoryAggregateOutput(rows=out_rows, sql_executed=sql)


async def follow_duplicate(input: Any, row: Any) -> tuple[Any, str | None]:
    """`memory.get(follow=true)`: the live canonical a `status='duplicate'` row points to, read
    by `duplicate_of` in this org and namespace — search's substitution rule on a point read —
    following a chain up to three hops. Returns `(row, resolved_from)`: the canonical and the
    key asked for, or the exact row and None when the row is not a duplicate or its canonical
    is gone, tombstoned, expired, in another namespace or not live (the orphan case
    `memory.resolve_orphan_duplicates` repairs)."""

    import server.memory.store as memory_repo

    cur = row
    for _ in range(3):
        if str(getattr(cur, "status", "") or "") != "duplicate":
            break
        target = str(getattr(cur, "duplicate_of", "") or "")
        if not target:
            break
        canon = await memory_repo.get_by_id(
            target,
            org=input.org,
            namespace=input.namespace,
            include_usage_totals=reads_usage_totals(),
            fresh=True,
            scope=request_scope(),
        )
        if canon is None or getattr(canon, "tombstoned_at", None) is not None:
            break
        exp = getattr(canon, "expires_at", None)
        if exp is not None and exp.replace(tzinfo=None) <= naive_utc_now():
            break
        cur = canon
    if cur is row or str(getattr(cur, "status", "") or "") not in ("active", "conflicted"):
        return row, None
    return cur, str(input.memory_key)


async def _canonical_keys_for_rows(org: str, namespace: str, rows: list[Any]) -> dict[str, str]:
    """Memory_key → canonical key for the `duplicate` rows of a read ("" when the canonical is
    gone); one keyed read, only when a duplicate is among them. Fail-open: the rows still
    return."""
    dups = {
        r.memory_key: str(getattr(r, "duplicate_of", "") or "")
        for r in rows
        if str(getattr(r, "status", "") or "") == "duplicate"
    }
    if not dups:
        return {}
    from server.memory.app.served_duplicates import canonical_keys_for

    try:
        by_id = await canonical_keys_for(org, namespace, list(dups.values()))
    except Exception as e:  # noqa: BLE001 — rows return without canonicals
        degradations.partial("memory.get", "canonical_unread", e)
        log.warning("memory.get: canonical lookup failed: %s", e)
        by_id = {}
    return {k: by_id.get(cid, "") for k, cid in dups.items()}


async def _bulk_get_at(
    input: MemoryBulkGetInput, instants: Instants, keep: frozenset[str] | None
) -> MemoryBulkGetOutput:
    """memory.bulk_get for another time: every key asked gets an entry with its verdict,
    under one coverage block; `missing` lists the keys whose entry has `found: false`.
    A key is read literally: a chunk id has no version history of its own."""
    from server.memory.app import past_time
    from server.memory.app.get_output import past_output

    read = await past_time.read_keys(
        input.org,
        input.namespace,
        (input.agent, input.user_id, input.session_id),
        input.memory_keys,
        instants,
        stated_dates_only=input.stated_dates_only,
        widen=False,
    )
    answers = await past_time.served_answers(input.org, input.namespace, read.answers, instants)
    results: dict[str, MemoryGetOutput] = {}
    served: list[tuple[str, MemoryRow]] = []
    for key, answer in answers.items():
        out = past_output(answer, None)
        out._projection = keep
        results[key] = out
        if answer.serves_value and answer.row is not None:
            served.append((key, answer.row))
    await past_time.audit_high_reads(
        input.org,
        input.namespace,
        input.agent,
        [(key, row) for key, row in served if answers[key].high],
    )
    if served:
        _record_read_exposure("memory.bulk_get", input, [key for key, _ in served])
    for key, row in served:
        note_row(row, high=answers[key].high)
    missing = [k for k in input.memory_keys if not results[k].found]
    return MemoryBulkGetOutput(results=results, missing=missing, coverage=read.coverage)


async def shared_rows(
    org: str, namespace: str, keys: Sequence[str], *, scope: ReadFilters | None = None
) -> list[MemoryRow]:
    """The namespace-wide rows (agent, user and session `-`) at `keys`, as the request is
    served them under either authority, or as `scope` reads them when given, tombstoned
    ones and those classed `high` left out: another plane's read of the records it keeps
    as memory, which audits no read of a `high` row."""
    import server.memory.store as memory_repo

    identity = memory_repo.Identity(
        org=org, namespace=namespace, agent="-", user_id="-", session_id="-"
    )
    return await memory_repo.get_many_by_keys(
        identity, list(keys), scope=scope or request_scope(), exclude_high_sensitivity=True
    )


def note_shared_served(operation: str, org: str, namespace: str, rows: Sequence[MemoryRow]) -> None:
    """Note the rows of `shared_rows` that another plane's `operation` served, as
    `memory.bulk_get` notes its own: their keys in the exposure ledger, and each row at its
    version for the request's read receipts (`note_row`). Never raises."""
    import server.memory.store as memory_repo

    if not rows:
        return
    identity = memory_repo.Identity(
        org=org, namespace=namespace, agent="-", user_id="-", session_id="-"
    )
    _record_read_exposure(operation, identity, [str(r.memory_key) for r in rows])
    for row in rows:
        note_row(row)


async def handle_memory_bulk_get(input: MemoryBulkGetInput) -> MemoryBulkGetOutput:
    """The memory.bulk_get op: `_bulk_get`, whose answer counts the per-item rows its label
    scopes leave out (`per_item_scope.counting_rows`). A key whose row they leave out is
    answered as a key no row holds, in `missing`."""
    with per_item_scope.counting_rows():
        return await _bulk_get(input)


async def _bulk_get(input: MemoryBulkGetInput) -> MemoryBulkGetOutput:
    """Fetch many memory rows by key, each answered as memory.get answers it, except that a
    row past `expires_at` is served until the expiry sweep, as memory.list serves it (a
    'high' one is not).

    Excludes tombstoned rows from `found`. Missing keys land in `missing`."""
    import server.memory.store as memory_repo
    from server.memory.app import past_time
    from server.operations import read_projection

    # One whitelist for every entry; an unknown name is a 422
    # before the read. None = every field. A decision's people fields are served on a read
    # of one row alone, so a whitelist cannot name them here.
    instants = past_time.instants_of(
        "memory.bulk_get",
        known_as_of=input.known_as_of,
        as_of=input.as_of,
        stated_dates_only=input.stated_dates_only,
    )
    keep = read_projection.resolve_names(
        read_projection.wire_names(MemoryGetOutput) - PEOPLE_WIRE,
        list(input.fields or []),
        always=read_projection.GET_ALWAYS if instants is None else read_projection.GET_AT_ALWAYS,
    )
    if instants is not None:
        # Before the empty-keys answer: an answer for another time always carries coverage.
        return await _bulk_get_at(input, instants, keep)
    if not input.memory_keys:
        return MemoryBulkGetOutput(results={}, missing=[])

    identity = memory_repo.Identity(
        org=input.org,
        namespace=input.namespace,
        agent=input.agent,
        user_id=input.user_id,
        session_id=input.session_id,
    )
    # A `chunk:memory.set:<key>:<n>` id (a memory.search chunk hit) names its parent fact in
    # the id; a bulk reader that got chunk ids back from a search reads the parent rows here
    # instead of a miss, when no row is stored under the id itself. The parent's row answers
    # under every id that asked for it, with `canonical_key` naming the parent (so the caller
    # can fold) and `resolved_from` the id.
    from server.memory.app.handlers import chunk_parent_key

    parent_of: dict[str, str] = {}
    for k in input.memory_keys:
        parent = chunk_parent_key(k)
        if parent:
            parent_of[k] = parent
    # The literal keys too: `memory.set` takes a key shaped like a chunk id, and its own row
    # answers before the parent (the alias below fills only a real miss).
    wanted = list(dict.fromkeys([*input.memory_keys, *parent_of.values()]))
    # Like memory.list, a bulk read serves a row past `expires_at` until the expiry sweep
    # tombstones it (memory.get does not), so the export lists and reads the same rows. The
    # read leaves out a 'high' row past its retention window: the window is why it has one.
    rows = await per_item_marks.served(
        input.org,
        input.namespace,
        await memory_repo.get_many_by_keys(
            identity, wanted, scope=request_scope(), own_kept=per_item_scope.current().own_kept
        ),
    )
    if _wants_usage(keep) and reads_usage_totals():
        rows = await memory_repo.overlay_usage_totals_many(rows)
    canonical = await _canonical_keys_for_rows(input.org, input.namespace, rows)
    successors = await shown_successors(input.org, input.namespace, rows)
    rows, held_readers = _without_other_readers(rows, input.user_id)
    return await _bulk_answers(input, rows, keep, canonical, successors, parent_of, held_readers)


def _without_other_readers(
    rows: list[MemoryRow], user_id: str | None
) -> tuple[list[MemoryRow], int]:
    """The rows `user_id` may read, and how many a reader list held back."""
    from server.memory.domain.memory_readers import blocks, caller_principals, readers_of

    principals = caller_principals(user_id)
    admitted: list[MemoryRow] = []
    held = 0
    for row in rows:
        if blocks(readers_of(row), principals):
            held += 1
            continue
        admitted.append(row)
    return admitted, held


async def _bulk_answers(
    input: MemoryBulkGetInput,
    rows: list[MemoryRow],
    keep: Any,
    canonical: dict[str, str],
    successors: dict[str, str],
    parent_of: dict[str, str],
    held_readers: int,
) -> MemoryBulkGetOutput:
    """The bulk answer for rows the caller may read. A key a reader list held back is missing."""
    # Same answer as memory.get, so a bulk reader (the OKF exporter, the dashboard preload)
    # sees identity, lifecycle, sensitivity, attestation and code links without N gets. The
    # conflict verdict is left to memory.get.
    fetched: dict[str, tuple[MemoryRow, MemoryGetOutput]] = {}
    label_views = await _label_views(input.org, rows)
    for r in rows:
        canonical_key = canonical.get(r.memory_key)
        out = row_output(
            r,
            sha=_trust.row_content_sha256(r),
            canonical_key=canonical_key,
            duplicate_of=duplicate_of_shown(r, canonical_key),
            superseded_by=successors.get(str(r.memory_id), ""),
            label=label_views[str(r.memory_id)],
        )
        out._projection = keep
        fetched[r.memory_key] = (r, out)
    await mark_protected(input.org, [(out, r) for r, out in fetched.values()])
    # Only the keys asked are served (and audited): a parent read to fill a chunk-id alias
    # answers under that alias, never under its own key unless that was asked too.
    results: dict[str, MemoryGetOutput] = {}
    answered: dict[str, MemoryRow] = {}
    for k in input.memory_keys:
        if k in fetched:
            row, served = fetched[k]
            results[k] = served
        elif parent_of.get(k) in fetched:
            row, parent_out = fetched[parent_of[k]]
            # `resolved_from` marks an answer given by another row, as memory.get marks one
            alias = parent_out.model_copy(
                update={
                    "canonical_key": parent_out.canonical_key or parent_of[k],
                    "resolved_from": k,
                }
            )
            results[k] = alias
        else:
            continue
        answered[str(row.memory_id)] = row
    high = [
        {"memory_key": r.memory_key, "memory_id": mid, **audit_label.subject_field(r)}
        for mid, r in answered.items()
        if r.sensitivity == "high"
    ]
    # A key read of a 'high' row is audited, as memory.get audits it.
    if high:
        note_budget_shape("audited")
    await _audit.emit_many(
        "memory.sensitive_read",
        org=input.org,
        namespace=input.namespace,
        actor=writer_actor(input.agent),
        subjects=high,
    )
    # the rows served, by their own keys: a chunk id answers with its parent's row
    _record_read_exposure(
        "memory.bulk_get", input, list(dict.fromkeys(r.memory_key for r in answered.values()))
    )

    for r in answered.values():
        note_row(r)
    if wants_states(input.fields):
        states = await read_states("memory.bulk_get", input.org, list(answered.values()))
        # each answer takes the state of the row it serves, its own or its parent's
        served_by = {k: fetched[k if k in fetched else parent_of[k]][0] for k in results}
        set_states([(out, served_by[k]) for k, out in results.items()], states)
    missing = [k for k in input.memory_keys if k not in results]
    coverage = None
    if held_readers:
        from server.memory.app.memory_readers import stamp_coverage

        coverage = stamp_coverage(None, held_readers)
    return MemoryBulkGetOutput(results=results, missing=missing, coverage=coverage)


async def handle_memory_statuses(input: MemoryStatusesInput) -> MemoryStatusesOutput:
    """memory.statuses: each id's current status in the namespace, inside the request's
    read scope. An id that is not a UUID, or that the namespace does not hold, is left
    out, as one the caller may not read is. A superseded row names its successor's id only
    while the caller reads that row (`shown_successors`), as memory.get does."""
    import server.memory.store as memory_repo

    ids: list[str] = []
    for raw in input.memory_ids:
        try:
            ids.append(str(uuid.UUID(raw)))
        except ValueError:
            continue
    ids = list(dict.fromkeys(ids))  # an id asked twice is read once
    if not ids:
        return MemoryStatusesOutput()
    rows = [
        MemoryStatus(**r)
        for r in await memory_repo.statuses_by_ids(
            input.org, input.namespace, ids, scope=request_scope(), ch=get_client()
        )
    ]
    shown = await shown_successors(input.org, input.namespace, rows)
    for r in rows:
        r.superseded_by = shown[r.memory_id]
    return MemoryStatusesOutput(rows=rows)


async def handle_memory_keys(input: MemoryKeysInput) -> MemoryKeysOutput:
    """The identity and key of every row memory.list serves with `include_superseded` and
    `include_duplicates`, in one read: a set an exporter can check its paged listing
    against. A row that moves while pages are read can be skipped. It leaves out the rows
    memory.list leaves out, and its answer counts the documents of those its label scope
    leaves out (`per_item_scope.counting_rows`)."""
    import server.memory.store as memory_repo

    with per_item_scope.counting_rows():
        rows = await memory_repo.live_keys(
            input.org, input.namespace, scope=request_scope(), limit=input.limit
        )
    keys = [MemoryKeyRef(**r) for r in rows[: input.limit]]
    _record_read_exposure("memory.keys", input, list(dict.fromkeys(k.memory_key for k in keys)))
    return MemoryKeysOutput(keys=keys, truncated=len(rows) > input.limit)


async def live_row_count(org: str, namespace: str, *, ch: Any | None = None) -> int:
    """How many memory rows of the namespace are not tombstoned, served or not, ignoring
    the caller's read scope."""
    import server.memory.store as memory_repo

    return await memory_repo.live_row_count(org, namespace, ch=ch)


async def live_row_counts_by_writer(
    org: str, namespace: str, *, not_by: Sequence[str]
) -> tuple[int, int]:
    """`live_row_count`, and how many of those rows no actor in `not_by` wrote."""
    import server.memory.store as memory_repo

    return await memory_repo.live_row_counts_by_writer(org, namespace, not_by=not_by)


async def shared_memory_count(org: str, namespace: str) -> int:
    """How many live memory rows of the namespace are written for no one user (`user_id`
    '-'): what every reader of the namespace reads, whoever asks."""
    import server.memory.store as memory_repo

    shared = ReadFilters(scope="own_user", user_id="-", session_id=None)
    return (await memory_repo.live_tally(org, namespace, scope=shared))[0]


async def memory_tally(
    org: str, namespace: str, *, stored_only: bool = False
) -> tuple[int, datetime | None]:
    """How many live memory rows the namespace holds inside the request's read scope,
    and the newest write; `stored_only`, of its own rows, without its shadow's."""
    import server.memory.store as memory_repo

    return await memory_repo.live_tally(
        org, namespace, scope=request_scope(), stored_only=stored_only
    )


async def document_decision_tally(
    org: str, namespace: str, source_uris: list[str]
) -> list[dict[str, Any]]:
    """The live decision rows citing a document of the namespace, inside the request's
    read scope, per document of `source_uris` and '' for the rest."""
    from server.memory.store import document_decisions

    return await document_decisions.decisions_by_document(
        org, namespace, source_uris, scope=request_scope()
    )


async def identity_tally(
    org: str, namespace: str, column: IdentityColumn, *, limit: int
) -> tuple[int, list[tuple[str, int]]]:
    """Distinct agents, actors or users on live rows inside the request's read scope,
    and the `limit` with the most rows."""
    import server.memory.store as memory_repo

    return await memory_repo.identity_tally(
        org, namespace, column, scope=request_scope(), limit=limit
    )
