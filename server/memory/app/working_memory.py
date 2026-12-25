"""working_memory.* handlers.

Working memory is a small agent-editable scratchpad loaded into context,
not a retrieval corpus. It is scoped to (org, namespace, agent, user_id,
session_id) and kept in its own table so it cannot pollute memory.search.

A block written from restricted reads carries the label a memory write would
(`labels.label_for_write`) and is stored in its namespace's derived shadow. A
block has one head across the two names: the newest row the request's label
scope admits (docs/architecture/labels.md, "Working memory").
"""

from __future__ import annotations

import hashlib
import json
import logging
import uuid
from collections.abc import AsyncIterator, Callable, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from html import escape
from typing import Any, Final

from fastapi import HTTPException

from server.auth import machines
from server.core import governance_journal, label_scope, lease_writes, naming, pg, request_work
from server.core.ch import get_client, own_write_reads
from server.core.datetimes import naive_utc_now as _now
from server.core.datetimes import to_naive_utc
from server.core.errors import BackendUnavailableError, ValidationError
from server.core.label_scope import LabelScope
from server.core.repo_base import _CHClient
from server.core.set_ids import set_id
from server.identity.app.request_scope import request_scope
from server.identity.domain.read_scope import row_in_read_scope
from server.memory.api.models_context_offload import ContextFetchInput, ContextOffloadInput
from server.memory.api.models_working_memory import (
    DEFAULT_CHAR_LIMIT,
    WorkingMemoryAppendInput,
    WorkingMemoryBlock,
    WorkingMemoryCompactInput,
    WorkingMemoryCompactOutput,
    WorkingMemoryDeleteInput,
    WorkingMemoryDeleteOutput,
    WorkingMemoryGetInput,
    WorkingMemoryGetOutput,
    WorkingMemoryMutationOutput,
    WorkingMemoryRenderInput,
    WorkingMemoryRenderOutput,
    WorkingMemoryReplaceInput,
    WorkingMemorySetInput,
)
from server.memory.app import context_offload, labels, offload_heads, private_echo
from server.memory.app.provenance import writer_actor
from server.memory.app.scratchpad import carried, note_served_blocks, run_rows
from server.memory.domain import labels as label_rules
from server.memory.domain.labels import LabelSet, Pair
from server.memory.store import pg_working_memory
from server.memory.store.rows import next_version, version_over
from server.observability import degradations
from server.observability.otel import traced
from server.settings import settings

WORKING_MEMORY_SET: Final = "working_memory.set"
WORKING_MEMORY_APPEND: Final = "working_memory.append"
WORKING_MEMORY_REPLACE: Final = "working_memory.replace"
WORKING_MEMORY_COMPACT: Final = "working_memory.compact"

# A block is read by its exact identity, so a write whose label names a person names that
# person's login handle as its user_id itself: under another, the writer would not read back
# what it wrote.
_PERSON_BLOCK_TEXT: Final = (
    "this block's label names a person whose login handle is {user!r}, and a block is read "
    "by its exact identity: write it with user_id {user!r}"
)

log = logging.getLogger(__name__)


def _trim_to_limit(content: str, char_limit: int) -> None:
    if len(content) > char_limit:
        raise HTTPException(
            status_code=422,
            detail={
                "code": "WORKING_MEMORY_LIMIT_EXCEEDED",
                "message": (
                    f"working-memory content length {len(content)} exceeds char_limit {char_limit}"
                ),
                "value_length": len(content),
                "char_limit": char_limit,
            },
        )


def fill_ratio(value_length: int, char_limit: int) -> float:
    """len/limit rounded to three places; 0.0 for a degenerate limit."""
    if char_limit <= 0:
        return 0.0
    return round(value_length / char_limit, 3)


def _identity_where(names: str) -> str:
    """The block identity's predicates, `names` the namespace's."""
    return (
        f"org = {{org:String}} AND {names} "
        "AND agent = {agent:String} AND user_id = {uid:String} "
        "AND session_id = {sid:String} AND run_id = {run:String}"
    )


def _identity_params(input: Any) -> dict[str, Any]:
    """`_identity_where`'s values but the namespace's, which its `names` binds."""
    return {
        "org": input.org,
        "agent": input.agent,
        "uid": input.user_id,
        "sid": input.session_id,
        "run": input.run_id,
    }


def _row_identity(input: Any) -> dict[str, Any]:
    return {
        "org": input.org,
        "namespace": input.namespace,
        "agent": input.agent,
        "user_id": input.user_id,
        "session_id": input.session_id,
        "run_id": input.run_id,
    }


def _in_read_scope(input: Any) -> bool:
    """Blocks are read by their exact identity, so the request's own user and
    session decide whether the read scope admits them."""
    scope = request_scope()
    return row_in_read_scope(scope, input.user_id, input.session_id)


async def _block_rows(input: Any) -> list[dict[str, Any]]:
    """The block's newest row under its namespace and under the namespace's derived
    shadow, a tombstone included: a write stamps its version above each, so a tombstone
    from a writer whose clock runs ahead cannot hide the write. The read sees the caller's
    own last write. Under the Postgres authority, the block's rows, which no tombstone
    replaces (`pg_working_memory.heads`)."""
    if pg.enabled():
        return await pg_working_memory.heads(_row_identity(input), input.block_key)
    with own_write_reads():
        return await get_client().query_all(
            f"""
            SELECT namespace, block_key, content, char_limit, version, created_at,
                   updated_at, tombstoned_at, input_namespaces, label_set_id,
                   reach_removed, derived_from_run
            FROM loom.working_memory FINAL
            WHERE {_identity_where("namespace IN {names:Array(String)}")}
              AND block_key = {{key:String}}
            LIMIT 2
            """,
            params={
                **_identity_params(input),
                "names": [input.namespace, naming.shadow_of(input.namespace)],
                "key": input.block_key,
            },
        )


async def _scope(input: Any) -> LabelScope:
    """The request's label scope of the block's namespace: loaded before a write's lease or
    transaction, so neither waits on it."""
    return await label_scope.scope(input.org, [input.namespace])


def _tombstoned(row: dict[str, Any]) -> bool:
    return row.get("tombstoned_at") is not None


def _pair(rows: Sequence[dict[str, Any]], scope: LabelScope) -> Pair[dict[str, Any]]:
    """The block's rows split by `scope` (`labels.pair_of`): the served one is the newest
    row it admits, a live row before a tombstone of the same version (`max` keeps the
    first), as a write stamps the row it stores and the tombstone of the other name's."""
    return label_rules.pair_of(sorted(rows, key=_tombstoned), scope)


def _live(top: dict[str, Any] | None) -> dict[str, Any] | None:
    """The block's live head: its top row unless that is a tombstone."""
    return top if top is not None and not _tombstoned(top) else None


async def handle_working_memory_get(
    input: WorkingMemoryGetInput,
) -> WorkingMemoryGetOutput:
    """The block's served head; a block whose every row the request's label scope leaves
    out reads as missing."""
    if not _in_read_scope(input):
        return WorkingMemoryGetOutput(found=False, block_key=input.block_key)
    rows = await _block_rows(input)
    row = _live(_pair(rows, await _scope(input)).served) if rows else None
    if row is None:
        return WorkingMemoryGetOutput(found=False, block_key=input.block_key)
    note_served_blocks([row])
    content = str(row.get("content") or "")
    char_limit = int(row.get("char_limit") or DEFAULT_CHAR_LIMIT)
    return WorkingMemoryGetOutput(
        found=True,
        block_key=str(row["block_key"]),
        content=content,
        char_limit=char_limit,
        version=int(row.get("version") or 0),
        updated_at=row.get("updated_at"),
        fill_ratio=fill_ratio(len(content), char_limit),
    )


def _lease_client(ch: _CHClient) -> _CHClient:
    return ch


def _admission_wait_s() -> float:
    return settings.working_memory_lease_wait_s


def _lease_name(input: Any) -> str:
    """The block's lease, one for both its names. The name holds a digest, so no org or
    user reaches Keeper or the logs, and a stripe that is always 0, so
    `lease_writes.fence_id` can name it."""
    key = [
        input.org,
        input.namespace,
        input.agent,
        input.user_id,
        input.session_id,
        input.run_id,
        input.block_key,
    ]
    encoded = json.dumps(key, separators=(",", ":")).encode()
    return "working_memory/" + hashlib.sha256(encoded).hexdigest() + "/0"


class _NoBlock(Exception):
    """Raised by a delete when the block has no live row under either name."""


class _NoOpCompact(Exception):
    """Raised by compact when the block already satisfies `keep_tail_chars`."""

    def __init__(self, head: dict[str, Any], stored: LabelSet) -> None:
        self.head = head
        self.stored = stored


@dataclass(frozen=True)
class _CompactionRecord:
    blob_key: str
    archived_chars: int
    block_pointer: str
    response_pointer: str
    created_new: bool = False
    write_id: uuid.UUID | None = None


@dataclass(frozen=True)
class _OffloadPlan:
    archived_slice: str
    summary: str
    ttl_seconds: int
    rebuild: Callable[[str], str]
    char_limit: int


class _NeedsOffload(Exception):
    """Raised from a synchronous write decision when a slice must be offloaded outside
    the Postgres transaction / block lease before committing."""

    def __init__(self, plan: _OffloadPlan) -> None:
        self.plan = plan


_COMPACT_MAX_ATTEMPTS: Final = 5

# A write's change: the new content and char_limit from the served head (None for a
# missing or deleted block), raising to write nothing.
_Change = Callable[[dict[str, Any] | None], tuple[str, int]]
_OffloadAwareChange = Callable[[dict[str, Any] | None], tuple[str, int] | _OffloadPlan]

# The answer to a write whose send or commit may have landed.
_MAY_HAVE_LANDED = "the working-memory write may have landed; read the block before resending"


def _stored_label(head: dict[str, Any] | None, label: LabelSet, *, keeps_text: bool) -> LabelSet:
    """The label a write over the served `head` stores: `label` alone for a write that
    replaces the text (`set`); for one that keeps it (`append`, `replace`), the head's label
    added (`labels.union`), so the block reaches no reader its earlier text did not, refused
    422 `label_too_wide` where the union widens past the limit (`labels.held_to_width`)."""
    if not keeps_text:
        return label
    replaced = label_rules.row_label(head or {})
    return labels.held_to_width(label_rules.union(replaced, label), replaced)


def _new_set(stored: LabelSet, label: LabelSet, head: dict[str, Any] | None) -> bool:
    """Whether the label state may lack `stored`'s set: a set that is neither the write's
    own label's, which `labels.record_write` stored before the write, nor the served
    head's, stored with the head. Only a union of the two is."""
    if not stored.entries:
        return False
    known = (label.label_set_id, set_id(label_rules.row_label(head or {})[0]))
    return stored.label_set_id not in known


def _version_over(rows: Sequence[dict[str, Any]]) -> int:
    """A new row's version: above every row of the block under both names."""
    return version_over(max(int(r["version"]) for r in rows)) if rows else next_version()


def _new_row(
    input: Any,
    pair: Pair[dict[str, Any]],
    change: _Change,
    label: LabelSet,
    *,
    keeps_text: bool,
    now: datetime | None,
) -> tuple[dict[str, Any], LabelSet, bool]:
    """The block's next row over the served head of `pair`, the label it stores, under the
    name that label selects (`labels.store_namespace`), and whether the label state may
    lack that label's set (`_new_set`, over the same head). `now` is the write's time, None
    where the store stamps it."""
    head = _live(pair.served)
    stored = _stored_label(head, label, keeps_text=keeps_text)
    content, char_limit = change(head)
    row = {
        **_row_identity(input),
        "namespace": labels.store_namespace(input.namespace, stored),
        "block_key": input.block_key,
        "content": content,
        "char_limit": char_limit,
        # The block keeps the time it was first written.
        "created_at": (head or {}).get("created_at") or now,
        "updated_at": now,
        "tombstoned_at": None,
        "version": _version_over(pair.live),
        **labels.label_columns(stored),
    }
    return row, stored, _new_set(stored, label, head)


def _tombstone(input: Any, row: dict[str, Any], version: int, now: datetime) -> dict[str, Any]:
    """`row` retired at `version`, under its own name with its label columns."""
    return {
        **_row_identity(input),
        **row,
        "updated_at": now,
        "tombstoned_at": now,
        "version": version,
    }


async def _write_block(
    input: Any,
    change: _Change,
    label: LabelSet,
    *,
    keeps_text: bool,
) -> tuple[dict[str, Any], LabelSet]:
    """Write the block's next row over its served head, with the block's lease held from
    the read to the end of the inserts, so concurrent writes to one block each build on the
    last; once the row is stored, a live row under the other name is tombstoned at the same
    version in a second insert, so the block keeps one head. The row goes first: ClickHouse
    commits each partition of an insert on its own, so a send that fails between them
    leaves two live rows, the newer served, and never a block with neither. Returns the row
    written and the label it carries (`_stored_label`), whose set is stored first when it
    is new.

    A write whose send may have landed answers 503 with `outcome_unknown` and leaves the
    lease to expire, so nothing reads the block before that send has landed or stopped.
    Every earlier refusal wrote nothing. Under the Postgres authority, `_write_pg`."""
    if pg.enabled():
        return await _write_pg(input, change, label, keeps_text=keeps_text)
    scope = await _scope(input)
    async with _block_lease(input) as uncertain:
        with traced("working_memory.head"):
            rows = await _block_rows(input)
        pair = _pair(rows, scope)
        now = _now()
        row, stored, new_set = _new_row(
            input, pair, change, label, keeps_text=keeps_text, now=now
        )
        if new_set:
            await labels.record_write(
                input.org, input.namespace, stored, actor=writer_actor() or ""
            )
        retired = [
            _tombstone(input, r, row["version"], now)
            for r in pair.others(row["namespace"])
            if not _tombstoned(r)
        ]
        await _insert(uncertain, [row], retired)
        return row, stored


async def _delete_block(input: Any) -> bool:
    """Tombstone the block's live rows under both names, each at one version above them
    all, with the lease held as a write holds it; whether a head was served to the caller.
    A hidden row is removed too: the writer of the namespace asked for the block gone.
    Raises `_NoBlock`, writing nothing, when no row is live. Under the Postgres authority,
    the rows are deleted in one transaction."""
    if pg.enabled():
        return await _delete_pg(input)
    scope = await _scope(input)
    async with _block_lease(input) as uncertain:
        with traced("working_memory.head"):
            rows = await _block_rows(input)
        live = [r for r in rows if not _tombstoned(r)]
        if not live:
            raise _NoBlock
        version, now = _version_over(rows), _now()
        await _insert(uncertain, [_tombstone(input, r, version, now) for r in live])
        return _live(_pair(rows, scope).served) is not None


@asynccontextmanager
async def _block_lease(input: Any) -> AsyncIterator[Callable[[bool], None]]:
    """The block's lease, held over a ClickHouse write; yields the lease's `uncertain`. A
    lease refused before the read is retryable, append included."""
    try:
        async with lease_writes.fenced_many(
            [_lease_name(input)], ch=_lease_client(get_client()), wait_s=_admission_wait_s()
        ) as uncertain:
            yield uncertain
    except lease_writes.FenceUnavailableError as e:
        e.extra["retryable"] = True
        raise


async def _insert(uncertain: Callable[[bool], None], *inserts: list[dict[str, Any]]) -> None:
    """Send a write's non-empty inserts in order, the lease uncertain from the first send
    to the last answer; the write is accepted once its first insert returns."""
    uncertain(True)
    try:
        # Committed, not batched: the table is partitioned by (org, namespace), so a
        # shared flush still makes a part per namespace, and a flush that spans more than
        # 100 namespaces fails for every insert in it. One write spans two at most.
        with traced("working_memory.insert"):
            for rows in inserts:
                if rows:
                    await get_client().insert("loom.working_memory", rows)
                    request_work.note_accepted()
    except Exception as e:  # any failure after the send may have landed
        raise BackendUnavailableError(
            _MAY_HAVE_LANDED, operation="working_memory", outcome_unknown=True
        ) from e
    uncertain(False)


def _identity_storable(input: Any) -> dict[str, Any]:
    """The block's identity for a Postgres write, refused 422 when Postgres cannot hold
    its key."""
    identity = _row_identity(input)
    if pg_working_memory.unstorable_key(identity, input.block_key):
        raise ValidationError(
            "the block's key holds a NUL character or a lone surrogate, or is longer than "
            "Postgres can index"
        )
    return identity


async def _write_pg(
    input: Any,
    change: _Change,
    label: LabelSet,
    *,
    keeps_text: bool,
) -> tuple[dict[str, Any], LabelSet]:
    """The write under the Postgres authority: one transaction that locks the block's row
    from the read to the commit, stores the next row under the name its label selects and
    deletes the block's row under the other, with no lease and no ClickHouse statement
    (`pg_working_memory.write`). A label set the label state may lack commits with the
    row, and is announced once stored or made live again, or when the commit's answer was
    lost (`labels.set_stored`). A failure before the commit wrote nothing, so the same call
    can be sent again; a commit whose answer was lost answers 503 `outcome_unknown`, as the
    ClickHouse write does, and the block can be read at once."""
    identity = _identity_storable(input)
    scope = await _scope(input)
    new_sets: list[bool] = []

    def decide(rows: list[dict[str, Any]]) -> pg_working_memory.Decided[LabelSet]:
        pair = _pair(rows, scope)
        row, stored, new_set = _new_row(
            input, pair, change, label, keeps_text=keeps_text, now=None
        )
        new_sets.append(new_set)
        return pg_working_memory.Decided(row, stored, new_set)

    try:
        row, stored, new_set = await _pg_write(identity, input, decide)
    except pg.PostgresUnavailableError as e:
        if pg.may_have_committed(e) and any(new_sets):
            await labels.set_stored(input.org, input.namespace)
        raise
    assert row is not None  # `decide` always stores a row
    if new_set:
        await labels.set_stored(input.org, input.namespace)
    return row, stored


async def _delete_pg(input: Any) -> bool:
    identity = _identity_storable(input)
    scope = await _scope(input)

    def decide(rows: list[dict[str, Any]]) -> pg_working_memory.Decided[bool]:
        if not rows:
            raise _NoBlock
        return pg_working_memory.Decided(None, _pair(rows, scope).served is not None)

    return (await _pg_write(identity, input, decide)).out


async def _pg_write[T](
    identity: dict[str, Any], input: Any, decide: pg_working_memory.Decide[T]
) -> pg_working_memory.Decided[T]:
    try:
        with traced("working_memory.commit"):
            decided = await pg_working_memory.write(
                identity, input.block_key, decide, actor=writer_actor() or ""
            )
    except pg.PostgresUnavailableError as e:
        if pg.may_have_committed(e):
            raise pg.PostgresUnavailableError(_MAY_HAVE_LANDED, outcome_unknown=True) from e
        raise
    request_work.note_accepted()
    return decided


def _mutation_output(
    row: dict[str, Any],
    label: LabelSet,
    *,
    compaction: _CompactionRecord | None = None,
) -> WorkingMemoryMutationOutput:
    """The answer to a write: the block as written, and the label it stores
    (`labels.reply_fields`)."""
    content, char_limit = row["content"], row["char_limit"]
    extra: dict[str, Any] = {}
    if compaction is not None:
        extra = {
            "archived_blob_key": compaction.blob_key,
            "archived_chars": compaction.archived_chars,
            "pointer": compaction.response_pointer,
        }
    return WorkingMemoryMutationOutput(
        block_key=row["block_key"],
        version=row["version"],
        char_limit=char_limit,
        value_length=len(content),
        fill_ratio=fill_ratio(len(content), char_limit),
        **extra,
        **labels.reply_fields(label, stored=True),
    )


def _choose_prefix_cut(content: str, min_cut: int) -> int:
    """Choose a prefix cut >= `min_cut` (<= len(content)), snapping forward to the next
    newline boundary when one exists so lines are not split mid-line."""
    if min_cut <= 0:
        return 0
    if min_cut >= len(content):
        return len(content)
    if content[min_cut - 1] == "\n":
        return min_cut
    nl = content.find("\n", min_cut)
    if nl != -1:
        return nl + 1
    return min_cut


def _join_pointer_and_tail(pointer: str, tail: str) -> str:
    if not tail:
        return pointer
    if tail.startswith("\n"):
        return pointer + tail
    return f"{pointer}\n{tail}"


def _effective_summary(
    archived_slice: str,
    caller_summary: str,
    *,
    max_summary_chars: int | None = None,
) -> str:
    clean = caller_summary.strip()
    if clean:
        return clean
    limit = context_offload._SUMMARY_CHARS
    if max_summary_chars is not None:
        limit = min(limit, max(1, max_summary_chars))
    return context_offload.default_summary(archived_slice, chars=limit)


def _preview_pointer(archived_slice: str, summary: str) -> str:
    """Compute the deterministic pointer line `context.offload` will produce."""
    raw = archived_slice.encode("utf-8")
    _, blob_key = context_offload.content_key(archived_slice)
    lines = archived_slice.count("\n") + (0 if archived_slice.endswith("\n") else 1)
    return context_offload.render_pointer(blob_key, len(raw), lines, summary)


def _plan_overflow_compaction(
    existing: str,
    kept: str,
    separator: str,
    char_limit: int,
    caller_summary: str,
) -> tuple[str, str, str]:
    """Plan prefix compaction for `working_memory.append(..., on_overflow='compact')`.

    Returns `(archived_slice, tail, effective_summary)` such that the resulting block
    length fits within `char_limit`. Raises 422 `WORKING_MEMORY_LIMIT_EXCEEDED` when even
    archiving all of `existing` cannot fit the pointer + `kept`.
    """
    if not existing:
        _trim_to_limit(kept, char_limit)

    sep_kept = f"{separator}{kept}" if kept else ""
    base_ptr_len = len(_preview_pointer(existing, "x")) - 1

    min_summary = _effective_summary(
        existing,
        caller_summary,
        max_summary_chars=max(1, char_limit - len(sep_kept) - base_ptr_len - 2),
    )
    full_ptr = _preview_pointer(existing, min_summary)
    full_content = separator.join(p for p in (full_ptr, kept) if p)
    if len(full_content) > char_limit:
        _trim_to_limit(full_content, char_limit)

    summary_budget = max(
        1, min(context_offload._SUMMARY_CHARS, char_limit - len(sep_kept) - base_ptr_len - 2)
    )
    est_summary_len = (
        len(caller_summary.strip()) if caller_summary.strip() else min(summary_budget, 80)
    )
    est_ptr_len = base_ptr_len + 1 + est_summary_len
    max_tail = char_limit - est_ptr_len - 1 - len(sep_kept)
    min_cut = len(existing) if max_tail <= 0 else max(1, len(existing) - max_tail)

    for _ in range(8):
        cut = _choose_prefix_cut(existing, min_cut)
        archived_slice = existing[:cut]
        tail = existing[cut:]
        tail_overhead = len(tail) + (0 if not tail or tail.startswith("\n") else 1)
        avail_for_summary = char_limit - len(sep_kept) - tail_overhead - base_ptr_len - 2
        eff_summary = _effective_summary(
            archived_slice,
            caller_summary,
            max_summary_chars=avail_for_summary if avail_for_summary > 0 else 1,
        )
        pointer = _preview_pointer(archived_slice, eff_summary)
        prefix_block = _join_pointer_and_tail(pointer, tail)
        candidate = separator.join(p for p in (prefix_block, kept) if p)
        if len(candidate) <= char_limit:
            return archived_slice, tail, eff_summary
        if cut >= len(existing):
            break
        overflow = len(candidate) - char_limit
        min_cut = min(len(existing), cut + overflow)

    return existing, "", min_summary


def _refuse_labelled_compaction(stored: LabelSet) -> None:
    """Refuse archiving labelled content to `context.offload`, which is an unlabelled
    table and would strip block labels and audience restrictions on recovery."""
    if stored.entries:
        raise HTTPException(
            status_code=422,
            detail={
                "code": "LABELLED_COMPACTION_UNSUPPORTED",
                "message": (
                    "working-memory compaction cannot archive labelled content because "
                    "context.offload does not carry block labels"
                ),
            },
        )


def _metadata_pointer(archived_slice: str, blob_key: str) -> str:
    """Server-generated offload bookmark carrying only key and byte/line counts (no user
    text or summary), safe to return on non-content write responses."""
    raw = archived_slice.encode("utf-8")
    lines = archived_slice.count("\n") + (0 if archived_slice.endswith("\n") else 1)
    return context_offload.render_pointer(blob_key, len(raw), lines, "")


async def _offload_slice(
    input: Any,
    archived_slice: str,
    summary: str,
    ttl_seconds: int,
) -> _CompactionRecord:
    """Archive `archived_slice` via `context.offload` without shortening any existing live
    bookmark's lifetime, and record whether this call created a new blob."""
    _, blob_key = context_offload.content_key(archived_slice)
    raw = archived_slice.encode("utf-8")
    lines = archived_slice.count("\n") + (0 if archived_slice.endswith("\n") else 1)
    block_pointer = context_offload.render_pointer(blob_key, len(raw), lines, summary)
    response_pointer = context_offload.render_pointer(blob_key, len(raw), lines, "")
    desired_expires = _now() + timedelta(seconds=int(ttl_seconds))

    existing = await context_offload._stored(
        ContextFetchInput(
            org=input.org,
            namespace=input.namespace,
            agent=input.agent,
            user_id=input.user_id,
            session_id=input.session_id,
            run_id=input.run_id,
            blob_key=blob_key,
        )
    )
    if existing is not None:
        existing_content, _, _, existing_expires = existing
        if (
            existing_expires is not None
            and to_naive_utc(existing_expires) >= desired_expires
            and existing_content == archived_slice
        ):
            return _CompactionRecord(
                blob_key=blob_key,
                archived_chars=len(archived_slice),
                block_pointer=block_pointer,
                response_pointer=response_pointer,
                created_new=False,
                write_id=None,
            )

    offload_out = await context_offload.handle_context_offload(
        ContextOffloadInput(
            org=input.org,
            namespace=input.namespace,
            agent=input.agent,
            user_id=input.user_id,
            session_id=input.session_id,
            run_id=input.run_id,
            content=archived_slice,
            summary=summary,
            ttl_seconds=ttl_seconds,
        )
    )
    created_new = existing is None
    write_id: uuid.UUID | None = None
    if created_new and pg.enabled():
        write_id = await offload_heads.current_write_id(
            input.org, input.namespace, offload_out.blob_key
        )
    return _CompactionRecord(
        blob_key=offload_out.blob_key,
        archived_chars=len(archived_slice),
        block_pointer=offload_out.pointer,
        response_pointer=_metadata_pointer(archived_slice, offload_out.blob_key),
        created_new=created_new,
        write_id=write_id,
    )


async def _reclaim_offload(input: Any, rec: _CompactionRecord) -> None:
    """Reclaim an uncommitted archive created by this compaction call without touching
    any blob that already existed for another bookmark."""
    if not rec.created_new:
        return
    if pg.enabled():
        if rec.write_id is not None:
            await offload_heads.reclaim(input.org, input.namespace, rec.blob_key, rec.write_id)
        return
    now = _now()
    await get_client().insert(
        "loom.context_blobs",
        [
            {
                **_row_identity(input),
                "blob_key": rec.blob_key,
                "content": "",
                "content_bytes": 0,
                "content_type": "text/plain",
                "summary": "",
                "sha256": "",
                "created_at": now,
                "expires_at": now,
                "tombstoned_at": now,
                "version": next_version(),
            }
        ],
    )


async def _write_block_with_offload(
    input: Any,
    plan_fn: _OffloadAwareChange,
    label: LabelSet,
    *,
    keeps_text: bool,
) -> tuple[dict[str, Any], LabelSet, _CompactionRecord | None]:
    """Run a working-memory mutation that may archive a slice via `context.offload`.

    `context.offload` is never invoked while holding the Postgres `FOR UPDATE` transaction
    or ClickHouse block lease, avoiding nested connection-pool acquisition and long-held
    locks across external I/O. Any newly created archive that is not committed (due to a
    failed second pass or a superseded retry) is reclaimed in `finally` without touching
    archives that already existed for another bookmark."""
    offloaded: dict[tuple[str, str], _CompactionRecord] = {}
    used: list[_CompactionRecord] = []
    committed: _CompactionRecord | None = None

    def change(head: dict[str, Any] | None) -> tuple[str, int]:
        result = plan_fn(head)
        if not isinstance(result, _OffloadPlan):
            return result
        key = (result.archived_slice, result.summary)
        rec = offloaded.get(key)
        if rec is None:
            raise _NeedsOffload(result)
        compacted = result.rebuild(rec.block_pointer)
        _trim_to_limit(compacted, result.char_limit)
        used.append(rec)
        return compacted, result.char_limit

    try:
        for _ in range(_COMPACT_MAX_ATTEMPTS):
            used.clear()
            try:
                row, stored = await _write_block(input, change, label, keeps_text=keeps_text)
                committed = used[-1] if used else None
                return row, stored, committed
            except _NeedsOffload as need:
                plan = need.plan
                rec = await _offload_slice(
                    input, plan.archived_slice, plan.summary, plan.ttl_seconds
                )
                offloaded[(plan.archived_slice, plan.summary)] = rec

        raise BackendUnavailableError(
            "working-memory block changed concurrently during compaction; retry",
            operation="working_memory",
            retryable=True,
        )
    finally:
        for rec in offloaded.values():
            if rec is not committed and rec.created_new:
                try:
                    await _reclaim_offload(input, rec)
                except Exception:
                    log.warning(
                        "working_memory: failed to reclaim uncommitted offload %s",
                        rec.blob_key,
                        exc_info=True,
                    )


def _char_limit(head: dict[str, Any]) -> int:
    return int(head.get("char_limit") or DEFAULT_CHAR_LIMIT)


async def _label(input: Any, op: str) -> LabelSet:
    """The label of a working-memory write (`labels.label_for_write`), computed once before
    the block's lease. A label that holds a person's entry is refused 422
    `person_entry_user` unless `user_id` is the person's login handle as the directory
    spells it (`labels.person_user`), which a user erasure under that handle matches: a
    block is read by its exact identity, so the person's block is the one the write names.
    A label that names a namespace waits for every live build to read a block under both
    its names (`label_scope.LABELLED_BLOCKS_MIGRATION`): 503 `rollout_incomplete` until
    then. Only then are the label's set and removal entries stored (`labels.record_write`);
    a write refused after that (its size, its width, a missing block or substring) leaves
    them stored with no row, as `record_write` allows."""
    ctx = labels.WriteContext.current(input.org, input.namespace, op)
    label = await labels.label_for_write(ctx, labels.Declared())
    # Asked for no user, `person_user` answers the handle rather than refusing another.
    if (user := await labels.person_user(ctx, label, "")) and input.user_id != user:
        raise ValidationError(_PERSON_BLOCK_TEXT.format(user=user), reason="person_entry_user")
    if label.entries and not await machines.fleet_at_cached(label_scope.LABELLED_BLOCKS_MIGRATION):
        raise machines.rollout_refusal()
    await labels.record_write(input.org, input.namespace, label, actor=writer_actor() or "")
    return label


def _set_limit(input: WorkingMemorySetInput) -> int:
    """The block's char_limit after a set."""
    return int(input.char_limit or DEFAULT_CHAR_LIMIT)


async def handle_working_memory_set_op(
    input: WorkingMemorySetInput,
) -> WorkingMemoryMutationOutput:
    """working_memory.set over the wire: the content is first cut of what repeats a private
    note of the caller's, since the team reads the block, and what is left is checked for
    size, as it does not depend on the head, so a refused set stores no label set; then the
    block's label is computed once, before its lease, and stored with it. A stored write is
    counted by what its label rests on (`labels.count_stored`), as a memory write is."""
    kept = await private_echo.unechoed(input.org, input.namespace, input.content)
    _trim_to_limit(kept, _set_limit(input))
    label = await _label(input, WORKING_MEMORY_SET)
    out = await handle_working_memory_set(input.model_copy(update={"content": kept}), label=label)
    labels.count_stored(WORKING_MEMORY_SET, label)
    return out


async def handle_working_memory_set(
    input: WorkingMemorySetInput, *, label: LabelSet
) -> WorkingMemoryMutationOutput:
    """Write the block's content as given, under `label` alone. The op cut what repeats a
    private note, checked the size and stored `label`'s set (`_label`)."""
    char_limit = _set_limit(input)
    row, stored = await _write_block(
        input, lambda head: (input.content, char_limit), label, keeps_text=False
    )
    return _mutation_output(row, stored)


async def handle_working_memory_append_op(
    input: WorkingMemoryAppendInput,
) -> WorkingMemoryMutationOutput:
    """working_memory.append over the wire: the evidence part of the label is computed once,
    before the lease; the served head's label joins it under the lease. A stored write is
    counted as `set`'s is."""
    label = await _label(input, WORKING_MEMORY_APPEND)
    out = await handle_working_memory_append(input, label=label)
    labels.count_stored(WORKING_MEMORY_APPEND, label)
    return out


async def handle_working_memory_append(
    input: WorkingMemoryAppendInput, *, label: LabelSet
) -> WorkingMemoryMutationOutput:
    """Write head + separator + addition, or the addition alone to a missing block, less what
    the addition repeats of a private note of the caller's, under `label` with the head's
    label added: the separator stands between two texts only, and nothing may be left of
    one. When `on_overflow="compact"` and appending would exceed `char_limit`, archives the
    oldest prefix via `context.offload` under the block's lease, prepends the deterministic
    pointer bookmark, and appends atomically. `label`'s set is already stored (`_label`)."""
    kept = await private_echo.unechoed(input.org, input.namespace, input.addition)
    kept_summary = (
        await private_echo.unechoed(input.org, input.namespace, input.compact_summary)
        if input.compact_summary
        else ""
    )
    def plan(head: dict[str, Any] | None) -> tuple[str, int] | _OffloadPlan:
        if head is None:
            content, char_limit = kept, DEFAULT_CHAR_LIMIT
            _trim_to_limit(content, char_limit)
            return content, char_limit
        existing = str(head.get("content") or "")
        char_limit = _char_limit(head)
        content = input.separator.join(t for t in (existing, kept) if t)
        if len(content) <= char_limit:
            return content, char_limit
        if input.on_overflow != "compact":
            _trim_to_limit(content, char_limit)
            return content, char_limit
        _refuse_labelled_compaction(_stored_label(head, label, keeps_text=True))
        archived_slice, tail, eff_summary = _plan_overflow_compaction(
            existing, kept, input.separator, char_limit, kept_summary
        )

        def rebuild(ptr: str) -> str:
            prefix_block = _join_pointer_and_tail(ptr, tail)
            return input.separator.join(p for p in (prefix_block, kept) if p)

        return _OffloadPlan(
            archived_slice=archived_slice,
            summary=eff_summary,
            ttl_seconds=input.ttl_seconds,
            rebuild=rebuild,
            char_limit=char_limit,
        )

    row, stored, rec = await _write_block_with_offload(input, plan, label, keeps_text=True)
    return _mutation_output(row, stored, compaction=rec)


async def handle_working_memory_replace_op(
    input: WorkingMemoryReplaceInput,
) -> WorkingMemoryMutationOutput:
    """working_memory.replace over the wire, labelled and counted as `append` is."""
    label = await _label(input, WORKING_MEMORY_REPLACE)
    out = await handle_working_memory_replace(input, label=label)
    labels.count_stored(WORKING_MEMORY_REPLACE, label)
    return out


async def handle_working_memory_replace(
    input: WorkingMemoryReplaceInput, *, label: LabelSet
) -> WorkingMemoryMutationOutput:
    """Replace `old` with `new` in the head, less what `new` repeats of a private note of the
    caller's, under `label` with the head's label added. `label`'s set is already stored
    (`_label`)."""
    kept = await private_echo.unechoed(input.org, input.namespace, input.new)

    def change(head: dict[str, Any] | None) -> tuple[str, int]:
        if head is None:
            raise HTTPException(
                status_code=404,
                detail={
                    "code": "WORKING_MEMORY_BLOCK_NOT_FOUND",
                    "message": f"working-memory block {input.block_key!r} does not exist",
                },
            )
        content = str(head.get("content") or "")
        if input.old not in content:
            raise HTTPException(
                status_code=422,
                detail={
                    "code": "SUBSTRING_NOT_FOUND",
                    "message": f"substring {input.old!r} not found in {input.block_key!r}",
                },
            )
        content = content.replace(input.old, kept)
        char_limit = _char_limit(head)
        _trim_to_limit(content, char_limit)
        return content, char_limit

    row, stored = await _write_block(input, change, label, keeps_text=True)
    return _mutation_output(row, stored)


async def handle_working_memory_compact_op(
    input: WorkingMemoryCompactInput,
) -> WorkingMemoryCompactOutput:
    """working_memory.compact over the wire; refuses labelled content before writing a blob."""
    ctx = labels.WriteContext.current(input.org, input.namespace, WORKING_MEMORY_COMPACT)
    label = await labels.label_for_write(ctx, labels.Declared.of(input, ()))
    _refuse_labelled_compaction(label)
    out = await handle_working_memory_compact(input, label=label)
    if out.archived_chars > 0:
        labels.count_stored(WORKING_MEMORY_COMPACT, label)
    return out


async def handle_working_memory_compact(
    input: WorkingMemoryCompactInput, *, label: LabelSet
) -> WorkingMemoryCompactOutput:
    """Archive a slice of the block via `context.offload` and replace it with a
    deterministic pointer bookmark under the block's lease, under `label` with the head's
    label added. `label`'s set is already stored (`_label`)."""
    kept_summary = (
        await private_echo.unechoed(input.org, input.namespace, input.summary)
        if input.summary
        else ""
    )
    def plan(head: dict[str, Any] | None) -> tuple[str, int] | _OffloadPlan:
        if head is None:
            raise HTTPException(
                status_code=404,
                detail={
                    "code": "WORKING_MEMORY_BLOCK_NOT_FOUND",
                    "message": f"working-memory block {input.block_key!r} does not exist",
                },
            )
        _refuse_labelled_compaction(_stored_label(head, label, keeps_text=True))
        content = str(head.get("content") or "")
        char_limit = _char_limit(head)

        if input.target_text is not None:
            idx = content.find(input.target_text)
            if idx == -1:
                raise HTTPException(
                    status_code=422,
                    detail={
                        "code": "SUBSTRING_NOT_FOUND",
                        "message": (
                            f"substring {input.target_text!r} not found in {input.block_key!r}"
                        ),
                    },
                )
            archived_slice = input.target_text
            before = content[:idx]
            after = content[idx + len(archived_slice) :]

            def rebuild(ptr: str) -> str:
                return f"{before}{ptr}{after}"

            fixed_overhead = len(before) + len(after)
        elif input.replace_prefix_chars is not None:
            if not content:
                raise HTTPException(
                    status_code=422,
                    detail={
                        "code": "WORKING_MEMORY_EMPTY",
                        "message": (
                            f"working-memory block {input.block_key!r} is empty; "
                            "nothing to compact"
                        ),
                    },
                )
            cut = min(input.replace_prefix_chars, len(content))
            archived_slice = content[:cut]
            tail = content[cut:]

            def rebuild(ptr: str) -> str:
                return _join_pointer_and_tail(ptr, tail)

            fixed_overhead = len(tail) + (0 if not tail or tail.startswith("\n") else 1)
        else:
            assert input.keep_tail_chars is not None
            if len(content) <= input.keep_tail_chars:
                stored_noop = _stored_label(head, label, keeps_text=True)
                raise _NoOpCompact(head, stored_noop)
            min_cut = len(content) - input.keep_tail_chars
            cut = _choose_prefix_cut(content, min_cut)
            archived_slice = content[:cut]
            tail = content[cut:]

            def rebuild(ptr: str) -> str:
                return _join_pointer_and_tail(ptr, tail)

            fixed_overhead = len(tail) + (0 if not tail or tail.startswith("\n") else 1)

        base_ptr_len = len(_preview_pointer(archived_slice, "x")) - 1
        avail_for_summary = char_limit - fixed_overhead - base_ptr_len - 2
        eff_summary = _effective_summary(
            archived_slice,
            kept_summary,
            max_summary_chars=avail_for_summary if avail_for_summary > 0 else 1,
        )
        preview = rebuild(_preview_pointer(archived_slice, eff_summary))
        _trim_to_limit(preview, char_limit)

        return _OffloadPlan(
            archived_slice=archived_slice,
            summary=eff_summary,
            ttl_seconds=input.ttl_seconds,
            rebuild=rebuild,
            char_limit=char_limit,
        )

    try:
        row, stored, rec = await _write_block_with_offload(input, plan, label, keeps_text=True)
    except _NoOpCompact as noop:
        content = str(noop.head.get("content") or "")
        char_limit = _char_limit(noop.head)
        return WorkingMemoryCompactOutput(
            block_key=input.block_key,
            version=int(noop.head.get("version") or 0),
            char_limit=char_limit,
            value_length=len(content),
            fill_ratio=fill_ratio(len(content), char_limit),
            archived_blob_key="",
            archived_chars=0,
            pointer="",
        )

    assert rec is not None
    content, char_limit = row["content"], row["char_limit"]
    return WorkingMemoryCompactOutput(
        block_key=row["block_key"],
        version=row["version"],
        char_limit=char_limit,
        value_length=len(content),
        fill_ratio=fill_ratio(len(content), char_limit),
        archived_blob_key=rec.blob_key,
        archived_chars=rec.archived_chars,
        pointer=rec.response_pointer,
    )


async def handle_working_memory_delete(
    input: WorkingMemoryDeleteInput,
) -> WorkingMemoryDeleteOutput:
    """Remove the block under both names. `deleted` is false when no head was served to
    the caller, the answer for a missing block, a hidden head removed or not."""
    try:
        async with governance_journal.removal(
            "working_memory.delete",
            org=input.org,
            namespace=input.namespace,
            body={"block_keys": [input.block_key]},
            actor=writer_actor(),
            agent=input.agent,
            user_id=input.user_id,
            session_id=input.session_id,
        ):
            deleted = await _delete_block(input)
    except _NoBlock:
        deleted = False
    return WorkingMemoryDeleteOutput(deleted=deleted, block_key=input.block_key)


async def _render_rows(input: WorkingMemoryRenderInput) -> list[dict[str, Any]]:
    """The identity's live blocks in `block_key` order, only `block_keys` when given: per
    key the newest row the request's label scope admits (after FINAL, so each name's
    newest version decides; a live row before a tombstone of the same version), dropped
    when that is a tombstone."""
    if pg.enabled():
        return await pg_working_memory.blocks(
            _row_identity(input), input.block_keys, int(input.limit)
        )
    params = _identity_params(input)
    names = await label_scope.where(params, org=input.org, targets=[input.namespace])
    where = [_identity_where(names)]
    if input.block_keys:
        where.append("block_key IN {keys:Array(String)}")
        params["keys"] = list(input.block_keys)
    with own_write_reads():  # must see the note written a call ago
        rows = await get_client().query_all(
            f"""
            SELECT block_key, content, char_limit, version, updated_at, namespace,
                   label_set_id, reach_removed
            FROM (
                SELECT block_key, content, char_limit, version, updated_at, tombstoned_at,
                       namespace, label_set_id, reach_removed
                FROM loom.working_memory FINAL
                WHERE {" AND ".join(where)}
                ORDER BY block_key, version DESC, isNull(tombstoned_at) DESC
                LIMIT 1 BY block_key
            )
            WHERE tombstoned_at IS NULL
            ORDER BY block_key
            LIMIT {{lim:UInt32}}
            """,
            params={**params, "lim": int(input.limit)},
        )
    return rows


def _block(row: dict[str, Any]) -> WorkingMemoryBlock:
    """A served row as the block a render answers, the row kept for the run's record."""
    block = WorkingMemoryBlock(
        block_key=str(row["block_key"]),
        content=str(row.get("content") or ""),
        char_limit=int(row.get("char_limit") or DEFAULT_CHAR_LIMIT),
        version=int(row.get("version") or 0),
        updated_at=row.get("updated_at"),
    )
    block._row = row
    return block


async def handle_working_memory_render_op(
    input: WorkingMemoryRenderInput,
) -> WorkingMemoryRenderOutput:
    """working_memory.render over the wire: each block it answers is noted for the run's
    record."""
    out = await handle_working_memory_render(input)
    note_served_blocks(b._row for b in out.blocks)
    return out


async def handle_working_memory_render(
    input: WorkingMemoryRenderInput,
) -> WorkingMemoryRenderOutput:
    """The identity's blocks (`_render_rows`) rendered in `format`. None is noted for the
    run's record: a caller notes the blocks its own answer carries, each by the row it
    keeps (`WorkingMemoryBlock._row`), as the op and `context.pack` do."""
    if not _in_read_scope(input):
        return WorkingMemoryRenderOutput(rendered="", block_count=0, total_chars=0)
    blocks = [_block(row) for row in await _render_rows(input)]
    if input.format == "markdown":
        rendered = "\n\n".join(f"## {b.block_key}\n{b.content}" for b in blocks)
    else:
        rendered = "\n".join(
            (
                f'<working-memory block="{escape(b.block_key, quote=True)}">'
                f"{escape(b.content)}"
                "</working-memory>"
            )
            for b in blocks
        )
    return WorkingMemoryRenderOutput(
        rendered=rendered,
        blocks=blocks,
        block_count=len(blocks),
        total_chars=sum(len(b.content) for b in blocks),
    )


async def render_run_blocks(
    org: str,
    namespace: str,
    run_id: str,
    *,
    limit: int = 5,
    max_chars: int = 4000,
    ch: Any | None = None,
) -> str:
    """The run's working-memory blocks as markdown, newest first, for a reader that has
    the run_id but not the writer's full identity: memory.ask is asked with agent="*",
    while the run scope wrote its notes as the agent it runs as. The run_id is unique to
    one execution, so (org, namespace, run_id) is the scope, narrowed by the request's
    read scope (`scratchpad.run_rows`). '' when the run has no blocks or the read fails;
    a refused read scope raises, as the rest of the call would. Each block the text
    carries, in part or whole, is noted for the run's record."""
    if not run_id or run_id == "-":
        return ""
    request_scope()  # a refusal is the caller's error, not a failed read
    ch = ch or get_client()
    try:
        rows = await run_rows(ch, org, namespace, run_id, limit=limit)
    except Exception as e:  # noqa: BLE001 — a scratchpad read never blocks an answer
        degradations.partial("memory.ask", "run_scratchpad_unread", e)
        log.warning("working_memory: run block read failed (open): %s", e)
        return ""
    kept = [row for row in rows if str(row.get("content") or "").strip()]
    parts = [f"## {row['block_key']}\n{str(row['content']).strip()}" for row in kept]
    note_served_blocks(carried(kept, parts, max_chars))
    return "\n\n".join(parts)[:max_chars]
