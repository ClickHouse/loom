"""working_memory.* handlers.

Working memory is a small agent-editable scratchpad loaded into context,
not a retrieval corpus. It is scoped to (org, namespace, agent, user_id,
session_id) and kept in its own table so it cannot pollute memory.search.

A block written from restricted reads carries the label a memory write would
(`labels.label_for_write`) and is stored in its namespace's derived shadow. A
block has one head across the two names: the newest live row the request's label
scope admits (docs/architecture/labels.md, "Working memory"). A person's kept
block stands beside the shared one, and no write or delete of either removes the
other.
"""

from __future__ import annotations

import hashlib
import json
import logging
from collections.abc import AsyncIterator, Callable, Sequence
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
from datetime import datetime, timedelta
from functools import partial
from html import escape
from typing import Any, Final

from fastapi import HTTPException

from server.auth import machines
from server.core import (
    audit_label,
    governance_journal,
    instances,
    label_scope,
    lease_writes,
    naming,
    pg,
    request_work,
)
from server.core.ch import get_client, own_write_reads
from server.core.datetimes import naive_utc_now as _now
from server.core.datetimes import to_naive_utc
from server.core.errors import (
    AuthInsufficientError,
    BackendUnavailableError,
    DerivationPendingError,
    ValidationError,
)
from server.core.label_scope import LabelScope
from server.core.repo_base import _CHClient
from server.identity.app.request_scope import request_narrowed, request_scope
from server.identity.domain.read_scope import row_in_read_scope
from server.memory.api.models_context_offload import ContextFetchInput, ContextOffloadInput
from server.memory.api.models_working_memory import (
    DEFAULT_CHAR_LIMIT,
    WorkingMemoryAppendInput,
    WorkingMemoryAppendOutput,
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
from server.memory.app import context_offload, labels, private_echo
from server.memory.app.provenance import writer_actor
from server.memory.app.scratchpad import note_served_blocks, run_rows
from server.memory.domain import labels as label_rules
from server.memory.domain.labels import LabelSet, Pair
from server.memory.domain.prompt_fence import fence, fence_label, new_nonce
from server.memory.store import pg_working_memory, refusals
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
    "This block's label names a person whose login handle is {user!r}, and a block is read "
    "by its exact identity: write it with user_id {user!r}"
)

# What the refusal of an append that overflows its block adds where the same append sent
# with the option archives (`_compact_remedy`): the option that archives the block's
# oldest text in place of refusing.
_COMPACT_REMEDY: Final = (
    '; send on_overflow="compact" to archive the block\'s oldest text and append'
)

log = logging.getLogger(__name__)


def _over_limit(value_length: int, char_limit: int, *, remedy: str = "") -> HTTPException:
    """The 422 `WORKING_MEMORY_LIMIT_EXCEEDED` of content of `value_length` characters in
    a block of `char_limit`; `remedy` ends the message with what the caller can send
    instead."""
    return HTTPException(
        status_code=422,
        detail={
            "code": "WORKING_MEMORY_LIMIT_EXCEEDED",
            "message": (
                f"working-memory content length {value_length} exceeds char_limit "
                f"{char_limit}{remedy}"
            ),
            "value_length": value_length,
            "char_limit": char_limit,
        },
    )


def _trim_to_limit(content: str, char_limit: int) -> None:
    """Refuse `content` longer than `char_limit` (`_over_limit`)."""
    if len(content) > char_limit:
        raise _over_limit(len(content), char_limit)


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
    replaces (`pg_working_memory.heads`). The rows are read whatever the request's label
    scope admits, so in an org that may hold one its caller is not served the request
    holds its store figures back (`request_work.withhold_store_parts_in`)."""
    await request_work.withhold_store_parts_in(input.org)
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


async def _pair(
    org: str, rows: Sequence[dict[str, Any]], scope: LabelScope
) -> Pair[dict[str, Any]]:
    """The block's live rows of `org` split by `scope` (`labels.pair_versions`): the served
    one is the newest live row it admits under either name, a person's kept row on the
    pair's kept side. A tombstone retires the row of its own name alone, as a Postgres
    delete removes it: a person whose kept block is deleted reads the shared one again,
    and one whose shared block is deleted reads their kept one."""
    return await labels.pair_versions(org, [r for r in rows if not _tombstoned(r)], scope)


def _deleted(pair: Pair[dict[str, Any]]) -> tuple[dict[str, Any], ...]:
    """The rows a delete removes: the served row alone when it is a person's kept one, so
    the shared block stays for every other reader; else every live row but the kept side,
    a row hidden from the caller included, since the namespace's writer asked the block
    gone, and a person's kept block stays theirs. With no row served, those go as private
    work (`_delete_block`)."""
    if pair.serves_kept and pair.served is not None:
        return (pair.served,)
    return tuple(r for r in pair.live if not pair.kept_version(r))


async def handle_working_memory_get(
    input: WorkingMemoryGetInput,
) -> WorkingMemoryGetOutput:
    """The block's served head; a block whose every row the request's label scope leaves
    out reads as missing."""
    if not _in_read_scope(input):
        return WorkingMemoryGetOutput(found=False, block_key=input.block_key)
    rows = await _block_rows(input)
    row = (await _pair(input.org, rows, await _scope(input))).served if rows else None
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


# not a setting: the plans of one compaction, two when no other write changes its block.
# Past them the call answers a retryable refusal, so a higher bound only holds it longer.
_COMPACT_MAX_ATTEMPTS: Final = 5

# A write's change: the new content and char_limit from the served head (None for a
# missing or deleted block), raising to write nothing.
_Change = Callable[[dict[str, Any] | None, LabelSet], tuple[str, int]]
_OffloadAwareChange = Callable[[dict[str, Any] | None, LabelSet], tuple[str, int] | _OffloadPlan]

# The answer to a write whose send or commit may have landed.
_MAY_HAVE_LANDED = "the working-memory write may have landed; read the block before resending"


def _stored_label(head: dict[str, Any] | None, label: LabelSet, *, keeps_text: bool) -> LabelSet:
    """The label a write over the served `head` stores: `label` alone for a write that
    replaces the text (`set`); for one that keeps it (`append`, `replace`), the label of a
    revision of the head (`labels.revised`), so the block reaches no reader its earlier text
    did not, refused 422 `label_too_wide` where that widens past the limit."""
    if not keeps_text:
        return label
    return labels.revised(label_rules.row_label(head or {}), label)


async def _stored_over(
    input: Any,
    head: dict[str, Any] | None,
    label: LabelSet,
    *,
    keeps_text: bool,
    ctx: labels.WriteContext,
) -> LabelSet:
    """`_stored_label`, with the items of the served `head` kept by a write that keeps its
    text (`labels.with_revised_items`)."""
    stored = _stored_label(head, label, keeps_text=keeps_text)
    if head is None or not keeps_text:
        return stored
    return await labels.with_revised_items(input.org, stored, head, ctx=ctx)


def _carries_items(head: dict[str, Any] | None, scope: LabelScope) -> bool:
    """Whether a served head's label set carries items: a scope lets in such a set only
    once every item's list admitted the request (`LabelScope.per_item`)."""
    if head is None:
        return False
    held = scope.per_item.get(str(head.get("namespace") or ""), frozenset())
    return int(head.get("label_set_id") or 0) in held


def _new_set(stored: LabelSet, label: LabelSet, head: dict[str, Any] | None) -> bool:
    """Whether the label state may lack `stored`'s set: a set this write's per-item reads
    settled (`LabelSet.attributed`), stored with its item set once the write is settled
    over the head, or a set that is neither the write's own label's, which `_label` stored
    before the write, nor the served head's, stored with the head. Only a union of the two
    is."""
    if not stored.stored_apart:
        return False
    if stored.attributed:
        return True
    known = (label.label_set_id, int((head or {}).get("label_set_id") or 0))
    return stored.label_set_id not in known


def _version_over(rows: Sequence[dict[str, Any]]) -> int:
    """A new row's version: above every row of the block under both names."""
    return version_over(max(int(r["version"]) for r in rows)) if rows else next_version()


def _note_served(head: dict[str, Any] | None) -> None:
    """Note the block's served head when it is labelled (`audit_label.note`), so the
    request's ledger row, filed under the namespace, names no block the namespace's other
    readers are not served. A hidden row is not noted: the caller is served none of it."""
    if head is not None:
        audit_label.note(head)


def _new_row(
    input: Any,
    pair: Pair[dict[str, Any]],
    change: _Change,
    label: LabelSet,
    stored: LabelSet,
    *,
    now: datetime | None,
    version: int,
) -> tuple[dict[str, Any], bool]:
    """The block's next row over the served head of `pair` under the label it stores
    (`stored`, settled over that head: `_stored_over`), under the name that label selects
    (`labels.store_namespace`), at `version` (`_version_over` the block's rows, a
    tombstone included), and whether the label state may lack that label's set
    (`_new_set`, over the same head). `now` is the write's time, None where the store
    stamps it. The caller has noted the head (`_note_served`). A row that would land on a
    block it does not revise, a person's kept one or the shared one, is refused
    (`labels.refuse_over_other_side`)."""
    head = pair.served
    namespace = labels.store_namespace(input.namespace, stored)
    under = next((r for r in pair.live if r["namespace"] == namespace), None)
    labels.refuse_over_other_side(pair, under, stored)
    content, char_limit = change(head, stored)
    row = {
        **_row_identity(input),
        "namespace": namespace,
        "block_key": input.block_key,
        "content": content,
        "char_limit": char_limit,
        # The block keeps the time it was first written.
        "created_at": (head or {}).get("created_at") or now,
        "updated_at": now,
        "tombstoned_at": None,
        "version": version,
        **labels.label_columns(stored),
    }
    # A block stored labelled makes the request one that touched a labelled row, so its
    # ledger row, filed under the namespace, names no block (`request_work.touched_labelled`).
    audit_label.note(row)
    return row, _new_set(stored, label, head)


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
    ctx: labels.WriteContext,
) -> tuple[dict[str, Any], LabelSet]:
    """Write the block's next row over its served head, with the block's lease held from
    the read to the end of the inserts, so concurrent writes to one block each build on the
    last; once the row is stored, a live row under the other name is tombstoned at the same
    version in a second insert, so the block keeps one head, but for a person's kept row,
    and for any row beside a kept one (`Pair.others`). The row goes first: ClickHouse
    commits each partition of an insert on its own, so a send that fails between them
    leaves two live rows, the newer served, and never a block with neither. A row under the
    other name the caller is not served is tombstoned next, under the same lease, as
    private work (`_tombstone_unserved`), so the write sends and counts what it does over
    no such row. Returns the row written and the label it carries (`_stored_over`; `ctx`,
    the write's label context), whose set is stored first when it is new.

    A write whose send may have landed answers 503 with `outcome_unknown` and leaves the
    lease to expire, so nothing reads the block before that send has landed or stopped.
    Every earlier refusal wrote nothing. Under the Postgres authority, `_write_pg`."""
    await labels.hold_store_figures(input.org)
    if pg.enabled():
        return await _write_pg(input, change, label, keeps_text=keeps_text, ctx=ctx)
    scope = await _scope(input)
    async with _block_lease(input) as uncertain:
        with traced("working_memory.head"):
            rows = await _block_rows(input)
        pair = await _pair(input.org, rows, scope)
        now = _now()
        head = pair.served
        # Before what may refuse over the head: the label's settle, and the change, whose
        # message names the block's key.
        _note_served(head)
        stored = await _stored_over(input, head, label, keeps_text=keeps_text, ctx=ctx)
        row, new_set = _new_row(
            input, pair, change, label, stored, now=now, version=_version_over(rows)
        )
        if new_set:
            await labels.record_write(
                input.org, input.namespace, stored, actor=writer_actor() or ""
            )
        # A kept row leaves the shared block as it was, and no row retires a kept one.
        others = pair.others(row["namespace"], kept=labels.is_kept(stored))
        retired = [_tombstone(input, r, row["version"], now) for r in pair.admitted(others)]
        await _insert(uncertain, [row], retired)
        hidden = [_tombstone(input, r, row["version"], now) for r in pair.hidden_of(others)]
        await _tombstone_unserved(ctx.op.name, hidden)
        return row, stored


async def _delete_block(input: Any) -> bool:
    """Tombstone the block's rows the delete removes (`_deleted`), each at one version
    above every row of the block, with the lease held as a write holds it; whether a head
    was served to the caller. Raises `_NoBlock`, writing nothing, when it removes none.
    With no head served, the rows it removes are tombstoned as private work
    (`_tombstone_unserved`), so the delete sends and counts what it does over a missing
    block. Under the Postgres authority, the rows are deleted in one transaction."""
    await labels.hold_store_figures(input.org)
    if pg.enabled():
        return await _delete_pg(input)
    scope = await _scope(input)
    async with _block_lease(input) as uncertain:
        with traced("working_memory.head"):
            rows = await _block_rows(input)
        pair = await _pair(input.org, rows, scope)
        gone = _deleted(pair)
        if not gone:
            raise _NoBlock
        version, now = _version_over(rows), _now()
        tombstones = [_tombstone(input, r, version, now) for r in gone]
        if pair.served is None:
            await _tombstone_unserved("working_memory.delete", tombstones)
            return False
        _note_served(pair.served)
        await _insert(uncertain, tombstones)
        return True


async def _tombstone_unserved(op: str, tombstones: list[dict[str, Any]]) -> None:
    """Insert `tombstones`, of rows of the block a write or delete by `op` removes that its
    caller is not served, under the block's lease the caller holds, as private work
    (`labels.remove_unserved`). The insert stands apart from the lease's uncertainty
    (`_insert`): a tombstone that may have landed leaves no row a reader is served."""
    await labels.remove_unserved(
        op, len(tombstones), partial(get_client().insert, "loom.working_memory", tombstones)
    )


@asynccontextmanager
async def _block_lease(input: Any) -> AsyncIterator[Callable[[bool], None]]:
    """The block's lease, held over a ClickHouse write; yields the lease's `uncertain`. A
    lease refused before the read is retryable, append included. Under the lease, before
    the read, an unfinished erasure that may reach the block refuses the write
    (`refusals.hold_stored`): its row, a tombstone's copy too, could land after the
    erasure's step."""
    try:
        async with lease_writes.fenced_many(
            [_lease_name(input)], ch=_lease_client(get_client()), wait_s=_admission_wait_s()
        ) as uncertain:
            await refusals.hold_stored(
                input.org, input.namespace, what="A working-memory write", ch=get_client()
            )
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
    ctx: labels.WriteContext,
) -> tuple[dict[str, Any], LabelSet]:
    """The write under the Postgres authority: one transaction that locks the block's row from
    the read to the commit, stores the next row under the name its label selects and deletes
    the block's row under the other but a person's kept row and, for a kept row, the shared
    one, which it spares (`Decided.spared`), with no lease and no ClickHouse statement
    (`pg_working_memory.write`). A row under the shadow the caller is not served is spared
    too when the write is stored under the namespace, and deleted next, in a transaction of
    its own, as private work (`_drop_unserved_pg`), so the write sends what it does over no
    such row; one stored under the shadow deletes the namespace's name whatever it holds
    (its lock's placeholder), a hidden row there included. A label set the label state may
    lack commits with the row, and is announced once stored or made live again, or when the
    commit's answer was lost (`labels.set_stored`). A failure before the commit wrote
    nothing, so the same call can be sent again; a commit whose answer was lost answers 503
    `outcome_unknown`, as the ClickHouse write does, and the block can be read at once. A
    label its own per-item reads settled (`LabelSet.attributed`) has its item set and
    removal entries stored outside the transaction, since the item read must not run while
    the block's row is locked, and the transaction stores its label set with the row. A
    write that replaces the text stores them before its one transaction. One that keeps the
    text, whose label then depends on the head (an attributed label, or a head whose label
    set carries items, `_carries_items`), leaves its first transaction once it finds the
    head, settles its label over that head and stores them, then writes in a second one; a
    head that moved between the two refuses it (503 `derivation_pending`), which the caller
    retries."""
    identity = _identity_storable(input)
    scope = await _scope(input)
    new_sets: list[bool] = []
    # The rows under the shadow the last decision spared, which go next as private work.
    later: list[dict[str, Any]] = []
    # The label settled outside, by the place of the head it was settled over (None for a
    # write that replaces the text, which stores its own label over any head).
    settled: dict[tuple[str, int] | None, LabelSet] = {}

    def decide(rows: list[dict[str, Any]]) -> pg_working_memory.Decided[LabelSet]:
        pair = labels.held_block_pair(rows, scope)
        head = pair.served
        # Before what may refuse over the head: the label's settle, and the change, whose
        # message names the block's key.
        _note_served(head)
        place = _at(head) if keeps_text else None
        if place in settled:
            stored = settled[place]
        elif label.attributed or (keeps_text and _carries_items(head, scope)):
            raise _Unsettled(head)
        else:
            stored = _stored_label(head, label, keeps_text=keeps_text)
        row, new_set = _new_row(
            input, pair, change, label, stored, now=None, version=_version_over(rows)
        )
        new_sets.append(new_set)
        items = (stored.item_set_id, len(stored.items)) if new_set else (0, 0)
        # A kept row leaves the shared block as it was, and no row removes a kept one.
        others = pair.others(row["namespace"], kept=labels.is_kept(stored))
        later[:] = pair.hidden_of(others) if row["namespace"] == input.namespace else ()
        retired = {r["namespace"] for r in others} - {r["namespace"] for r in later}
        spared = tuple(
            r["namespace"] for r in rows if r["namespace"] not in {row["namespace"], *retired}
        )
        return pg_working_memory.Decided(row, stored, new_set, items=items, spared=spared)

    async def settle(head: dict[str, Any] | None) -> None:
        over = await _stored_over(input, head, label, keeps_text=keeps_text, ctx=ctx)
        if over.attributed:
            # The row's own transaction stores the label set (`pg_working_memory.write`).
            await labels.record_items(input.org, over)
            await labels.record_removals(
                input.org, input.namespace, over, actor=writer_actor() or ""
            )
        settled[_at(head) if keeps_text else None] = over

    try:
        if label.attributed and not keeps_text:
            # Its label is its own over any head, so it is settled before the one
            # transaction that locks the block's row.
            await settle(None)
        try:
            decided = await _pg_write(identity, input, decide)
        except _Unsettled as found:
            await settle(found.head)
            try:
                decided = await _pg_write(identity, input, decide)
            except _Unsettled as moved:
                raise DerivationPendingError(labels.DERIVATION_PENDING_TEXT) from moved
    except pg.PostgresUnavailableError as e:
        if pg.may_have_committed(e) and any(new_sets):
            await labels.set_stored(input.org, input.namespace)
        raise
    assert decided.row is not None  # `decide` always stores a row
    if decided.set_stored:
        await labels.set_stored(input.org, input.namespace)
    await _drop_unserved_pg(input, later, ctx.op.name)
    return decided.row, decided.out


class _Unsettled(Exception):
    """Raised in a transaction whose write has not settled its label over the head it
    found: its own per-item reads settled it, or the head's label set may carry items
    (`_write_pg`)."""

    def __init__(self, head: dict[str, Any] | None) -> None:
        super().__init__()
        self.head = head


def _at(head: dict[str, Any] | None) -> tuple[str, int] | None:
    """A served head's place: its name and version; None for none."""
    return None if head is None else (str(head["namespace"]), int(head["version"]))


async def _delete_pg(input: Any) -> bool:
    """`_delete_block` under the Postgres authority: the rows it removes deleted in one
    transaction; with no head served, that transaction writes nothing, and those rows go
    next as private work (`_drop_unserved_pg`)."""
    identity = _identity_storable(input)
    scope = await _scope(input)
    unserved: list[dict[str, Any]] = []

    def decide(rows: list[dict[str, Any]]) -> pg_working_memory.Decided[bool]:
        pair = labels.held_block_pair(rows, scope)
        gone = _deleted(pair)
        if pair.served is None:
            unserved[:] = gone
            raise _NoBlock
        _note_served(pair.served)
        names = {r["namespace"] for r in gone}
        spared = tuple(r["namespace"] for r in rows if r["namespace"] not in names)
        return pg_working_memory.Decided(None, True, spared=spared)

    try:
        # A delete writes no text: an erasure deletes the same rows, so none holds it.
        return (await _pg_write(identity, input, decide, held=False)).out
    except _NoBlock:
        if not unserved:
            raise
    await _drop_unserved_pg(input, unserved, "working_memory.delete")
    return False


async def _drop_unserved_pg(input: Any, rows: Sequence[dict[str, Any]], op: str) -> None:
    """Delete `rows`, rows of the block a write or delete by `op` leaves that its caller is
    not served, in a transaction of their own, as private work (`labels.remove_unserved`):
    those still at the place they were read, one that moved since staying."""
    at = {_at(r) for r in rows}

    def decide(held: list[dict[str, Any]]) -> pg_working_memory.Decided[None]:
        gone = {r["namespace"] for r in held if _at(r) in at}
        if not gone:
            raise _NoBlock
        spared = tuple(r["namespace"] for r in held if r["namespace"] not in gone)
        return pg_working_memory.Decided(None, None, spared=spared)

    async def drop() -> None:
        with suppress(_NoBlock):
            await _pg_write(_identity_storable(input), input, decide, held=False)

    await labels.remove_unserved(op, len(rows), drop)


async def _pg_write[T](
    identity: dict[str, Any],
    input: Any,
    decide: pg_working_memory.Decide[T],
    *,
    held: bool = True,
) -> pg_working_memory.Decided[T]:
    """The block's one Postgres transaction (`pg_working_memory.write`), which reads its
    rows under both names whatever the request's label scope admits and deletes those
    `decide` does not spare: in an org that may hold one its caller is not served, the
    request holds its store figures back (`request_work.withhold_store_parts_in`)."""
    await request_work.withhold_store_parts_in(str(identity["org"]))
    try:
        with traced("working_memory.commit"):
            decided = await pg_working_memory.write(
                identity, input.block_key, decide, actor=writer_actor() or "", held=held
            )
    except pg.PostgresUnavailableError as e:
        if pg.may_have_committed(e):
            raise pg.PostgresUnavailableError(_MAY_HAVE_LANDED, outcome_unknown=True) from e
        raise
    request_work.note_accepted()
    return decided


@dataclass(frozen=True, slots=True)
class BlockAt:
    """A block's identity, as the write functions read it: `namespace` is its target."""

    org: str
    namespace: str
    agent: str
    user_id: str
    session_id: str
    run_id: str
    block_key: str


def _relabelled(
    block: BlockAt, rows: Sequence[dict[str, Any]], at: tuple[str, int], label: LabelSet
) -> dict[str, Any] | None:
    """The block's row of namespace and version `at` with `label`'s columns, under the
    name the label selects, above every row of the block; None when no live row is at `at`
    any more. The block keeps its text, its time and the run it was derived in."""
    held = next(
        (r for r in rows if (str(r["namespace"]), int(r["version"])) == at and not _tombstoned(r)),
        None,
    )
    if held is None:
        return None
    return {
        **_row_identity(block),
        "namespace": labels.store_namespace(block.namespace, label),
        "block_key": block.block_key,
        "content": held["content"],
        "char_limit": int(held["char_limit"]),
        "created_at": held.get("created_at"),
        "updated_at": None if pg.enabled() else _now(),
        "tombstoned_at": None,
        "version": _version_over(rows),
        **labels.label_columns(label),
        "derived_from_run": str(held.get("derived_from_run") or ""),
    }


async def relabel_block(block: BlockAt, *, at: tuple[str, int], label: LabelSet) -> bool:
    """Store the block's row of namespace and version `at` again with `label`'s columns, a
    declassification's rewrite, under the block's lease (its transaction, under Postgres):
    under the name the label selects, the row under the other name retired, so the block
    keeps one head, but where one of the two is a person's kept row (`_stays`). The
    label's set is stored before (`labels.record_write`). False, writing nothing, when the
    row moved since it was selected. The rows are read whole, whatever the caller reads:
    the declassifier need not read them."""
    if pg.enabled():
        identity = _identity_storable(block)

        def decide(rows: list[dict[str, Any]]) -> pg_working_memory.Decided[bool]:
            row = _relabelled(block, rows, at, label)
            if row is None:
                raise _NoBlock
            spared = tuple(
                r["namespace"]
                for r in rows
                if r["namespace"] != row["namespace"] and _stays(label, r)
            )
            return pg_working_memory.Decided(row, True, spared=spared)

        try:
            return (await _pg_write(identity, block, decide)).out
        except _NoBlock:
            return False
    async with _block_lease(block) as uncertain:
        rows = await _block_rows(block)
        row = _relabelled(block, rows, at, label)
        if row is None:
            return False
        retired = [
            _tombstone(block, r, row["version"], _now())
            for r in rows
            if not _tombstoned(r) and r["namespace"] != row["namespace"] and not _stays(label, r)
        ]
        await _insert(uncertain, [row, *retired])
    return True


def _stays(label: LabelSet, other: dict[str, Any]) -> bool:
    """Whether `other`, a block's live row under another name than its row relabelled to
    `label`, stays beside it: a person's kept row (`label_rules.holds_kept`, over the
    entries the row is read with), and any row beside a kept one."""
    return labels.is_kept(label) or label_rules.holds_kept(other)


def _mutation_fields(row: dict[str, Any], label: LabelSet) -> dict[str, Any]:
    """The written block and its label, with the per-item outcome."""
    content, char_limit = row["content"], row["char_limit"]
    return dict(
        block_key=row["block_key"],
        version=row["version"],
        char_limit=char_limit,
        value_length=len(content),
        fill_ratio=fill_ratio(len(content), char_limit),
        **labels.answer_fields(label, stored=True),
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


def _preview_pointer(archived_slice: str, summary: str, user_id: str) -> str:
    """Compute the pointer the archive writer will produce."""
    raw = archived_slice.encode("utf-8")
    _, blob_key = context_offload.content_key(archived_slice, archive_user=user_id)
    lines = archived_slice.count("\n") + (0 if archived_slice.endswith("\n") else 1)
    return context_offload.render_pointer(blob_key, len(raw), lines, summary)


def _plan_overflow_compaction(
    existing: str,
    kept: str,
    separator: str,
    char_limit: int,
    caller_summary: str,
    user_id: str,
) -> tuple[str, str, str]:
    """Plan prefix compaction for `working_memory.append(..., on_overflow='compact')`.

    Returns `(archived_slice, tail, effective_summary)` such that the resulting block
    length fits within `char_limit`. Raises 422 `WORKING_MEMORY_LIMIT_EXCEEDED` when even
    archiving all of `existing` cannot fit the pointer + `kept`.
    """
    if not existing:
        _trim_to_limit(kept, char_limit)

    sep_kept = f"{separator}{kept}" if kept else ""
    base_ptr_len = len(_preview_pointer(existing, "x", user_id)) - 1

    min_summary = _effective_summary(
        existing,
        caller_summary,
        max_summary_chars=max(1, char_limit - len(sep_kept) - base_ptr_len - 2),
    )
    full_ptr = _preview_pointer(existing, min_summary, user_id)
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
        pointer = _preview_pointer(archived_slice, eff_summary, user_id)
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
    if stored.stored_apart or stored.reach_removed:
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


def _archive_request(
    input: Any, archived_slice: str, summary: str, ttl_seconds: int
) -> tuple[ContextOffloadInput, str]:
    """The offload that archives `archived_slice` of the caller's block and the key it
    stores the slice under, decided with no I/O. Raises each refusal an archive meets
    before its lease: 403 for a token that reads below the namespace, which could not
    read the text back with `context.fetch`, and the offload's own
    (`context_offload.parked`)."""
    if request_narrowed():
        raise AuthInsufficientError(
            "Working memory compaction requires a namespace-scoped token to recover "
            "archived text with context.fetch."
        )
    offload = ContextOffloadInput(
        **_row_identity(input), content=archived_slice, summary=summary, ttl_seconds=ttl_seconds
    )
    return offload, context_offload.parked(offload, archive=True).blob_key


def _compact_remedy(input: Any, planned: Callable[[], tuple[str, str, str]]) -> str:
    """`_COMPACT_REMEDY` for an overflowing append that `on_overflow="compact"` archives,
    else ''. It reads each refusal that append meets before a write from the code that
    makes it: `planned`, the plan that append makes, raises the refusal of a labelled
    block or of an addition with no room beside the pointer, and `_archive_request`
    those of the archive the plan asks for: a token that reads below the namespace, a
    slice over `context_offload_max_bytes` and, under the Postgres authority, a summary
    Postgres cannot store."""
    try:
        archived_slice, _tail, summary = planned()
        _archive_request(input, archived_slice, summary, input.ttl_seconds)
    except (HTTPException, AuthInsufficientError, ValidationError):
        return ""
    return _COMPACT_REMEDY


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
    """Serialize the expiry decision and write across blocks sharing an archive.

    The block lease or row transaction is already released. This separate lease uses
    KeeperMap or Postgres rows and covers only the content key in this namespace. An
    archive refused before any write (`_archive_request`) takes no lease.
    """
    offload, blob_key = _archive_request(input, archived_slice, summary, ttl_seconds)
    key = json.dumps([input.org, input.namespace, blob_key], separators=(",", ":")).encode()
    name = "working_memory_archive/" + hashlib.sha256(key).hexdigest() + "/0"
    request = ContextFetchInput(**_row_identity(input), blob_key=blob_key)
    ch = None if pg.enabled() else _lease_client(get_client())
    async with lease_writes.fenced_many([name], ch=ch, wait_s=_admission_wait_s()) as uncertain:
        with own_write_reads():
            existing = await context_offload._stored(request)
        if (
            existing is not None
            and existing.content == archived_slice
            and existing.expires_at is not None
            and to_naive_utc(existing.expires_at) >= _now() + timedelta(seconds=ttl_seconds)
        ):
            return _CompactionRecord(
                blob_key=blob_key,
                archived_chars=len(archived_slice),
                block_pointer=_preview_pointer(archived_slice, summary, input.user_id),
                response_pointer=_metadata_pointer(archived_slice, blob_key),
            )

        offload_out = await context_offload._write_offload(
            offload,
            archive=True,
            uncertain=uncertain,
            previous_version=existing.version if existing is not None else None,
        )
        uncertain(False)
    return _CompactionRecord(
        blob_key=offload_out.blob_key,
        archived_chars=len(archived_slice),
        block_pointer=offload_out.pointer,
        response_pointer=_metadata_pointer(archived_slice, offload_out.blob_key),
    )


async def _write_block_with_offload(
    input: Any,
    plan_fn: _OffloadAwareChange,
    label: LabelSet,
    *,
    ctx: labels.WriteContext,
) -> tuple[dict[str, Any], LabelSet, _CompactionRecord | None]:
    """Run a working-memory mutation that may archive a slice via `context.offload`.

    `context.offload` is never invoked while holding the Postgres `FOR UPDATE` transaction
    or ClickHouse block lease, avoiding nested connection-pool acquisition and long-held
    locks across external I/O.

    A refusal or superseded plan leaves its archive to the offload TTL. Another block
    can already have adopted the same key without changing its write ID. An uncertain
    send may also have committed this very bookmark. Propagate the original outcome
    in either case: neither a prior miss nor a later head read proves sole ownership."""
    offloaded: dict[tuple[str, str], _CompactionRecord] = {}
    used: _CompactionRecord | None = None

    def change(head: dict[str, Any] | None, stored: LabelSet) -> tuple[str, int]:
        nonlocal used
        used = None
        result = plan_fn(head, stored)
        if not isinstance(result, _OffloadPlan):
            return result
        key = (result.archived_slice, result.summary)
        rec = offloaded.get(key)
        if rec is None:
            raise _NeedsOffload(result)
        compacted = result.rebuild(rec.block_pointer)
        _trim_to_limit(compacted, result.char_limit)
        used = rec
        return compacted, result.char_limit

    for _ in range(_COMPACT_MAX_ATTEMPTS):
        try:
            row, stored = await _write_block(input, change, label, keeps_text=True, ctx=ctx)
            return row, stored, used
        except _NeedsOffload as need:
            plan = need.plan
            offloaded[(plan.archived_slice, plan.summary)] = await _offload_slice(
                input, plan.archived_slice, plan.summary, plan.ttl_seconds
            )

    raise BackendUnavailableError(
        "working-memory block changed concurrently during compaction; retry",
        operation="working_memory",
        retryable=True,
    )


def _char_limit(head: dict[str, Any]) -> int:
    return int(head.get("char_limit") or DEFAULT_CHAR_LIMIT)


def _context(input: Any, op: str) -> labels.WriteContext:
    """The label context of a working-memory write of `op`: its user and the per-item
    outcome it asks for."""
    return labels.WriteContext.current(
        input.org, input.namespace, op, user_id=input.user_id, requested=input.per_item_outcome
    )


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
    them stored with no row, as `record_write` allows. One its per-item reads settled is
    stored, item set first, once it is settled over the block's head (`_new_set`,
    `_write_pg`)."""
    ctx = _context(input, op)
    label = await labels.label_for_write(ctx, labels.Declared.of(input, ()))
    # Asked for no user, `person_user` answers the handle rather than refusing another.
    if user := await labels.person_user(ctx, label, ""):
        if input.user_id != user:
            raise ValidationError(_PERSON_BLOCK_TEXT.format(user=user), reason="person_entry_user")
        label = labels.stored_under(label, user)
    if label.stored_apart and not await instances.fleet_at_cached(
        label_scope.LABELLED_BLOCKS_MIGRATION
    ):
        raise machines.rollout_refusal()
    if not label.attributed:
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
        input,
        lambda head, stored: (input.content, char_limit),
        label,
        keeps_text=False,
        ctx=_context(input, WORKING_MEMORY_SET),
    )
    return WorkingMemoryMutationOutput(**_mutation_fields(row, stored))


async def handle_working_memory_append_op(
    input: WorkingMemoryAppendInput,
) -> WorkingMemoryAppendOutput:
    """working_memory.append over the wire: the evidence part of the label is computed once,
    before the lease; the served head's label joins it under the lease. A stored write is
    counted as `set`'s is."""
    label = await _label(input, WORKING_MEMORY_APPEND)
    out = await handle_working_memory_append(input, label=label)
    labels.count_stored(WORKING_MEMORY_APPEND, label)
    return out


async def handle_working_memory_append(
    input: WorkingMemoryAppendInput, *, label: LabelSet
) -> WorkingMemoryAppendOutput:
    """Write head + separator + addition, or the addition alone to a missing block, less what
    the addition repeats of a private note of the caller's, under `label` with the head's
    label added: the separator stands between two texts only, and nothing may be left of
    one. When `on_overflow="compact"` and appending would exceed `char_limit`, archives the
    oldest prefix outside the lease, rechecks the head under the lease, prepends the
    pointer bookmark, and appends atomically. Under the Postgres authority an append past
    a stored block's `char_limit` whose text Postgres cannot store is refused as the store
    refuses its row (`pg_working_memory.refuse_unstorable_content`), whatever `on_overflow`
    holds, so it archives nothing. What is left of an addition to a missing block is checked
    against the default limit before the store sees its text, under either authority: more
    than the limit is refused for its size and, with nothing to archive, its refusal names no
    `on_overflow` option. `label`'s set is already stored (`_label`)."""
    kept = await private_echo.unechoed(input.org, input.namespace, input.addition)
    kept_summary = (
        await private_echo.unechoed(input.org, input.namespace, input.compact_summary)
        if input.compact_summary
        else ""
    )

    def plan(head: dict[str, Any] | None, stored: LabelSet) -> tuple[str, int] | _OffloadPlan:
        if head is None:
            content, char_limit = kept, DEFAULT_CHAR_LIMIT
            _trim_to_limit(content, char_limit)
            return content, char_limit
        existing = str(head.get("content") or "")
        char_limit = _char_limit(head)
        content = input.separator.join(t for t in (existing, kept) if t)
        if len(content) <= char_limit:
            return content, char_limit
        if pg.enabled():
            # The store checks a row, and past the limit an archive is written before one.
            pg_working_memory.refuse_unstorable_content(content)

        def planned() -> tuple[str, str, str]:
            _refuse_labelled_compaction(stored)
            return _plan_overflow_compaction(
                existing, kept, input.separator, char_limit, kept_summary, input.user_id
            )

        if input.on_overflow != "compact":
            raise _over_limit(len(content), char_limit, remedy=_compact_remedy(input, planned))
        archived_slice, tail, eff_summary = planned()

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

    row, stored, rec = await _write_block_with_offload(
        input, plan, label, ctx=_context(input, WORKING_MEMORY_APPEND)
    )
    return WorkingMemoryAppendOutput(
        **_mutation_fields(row, stored),
        archived_blob_key=rec.blob_key if rec else None,
        archived_chars=rec.archived_chars if rec else 0,
        pointer=rec.response_pointer if rec else None,
    )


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

    def change(head: dict[str, Any] | None, _stored: LabelSet) -> tuple[str, int]:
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

    ctx = _context(input, WORKING_MEMORY_REPLACE)
    row, stored = await _write_block(input, change, label, keeps_text=True, ctx=ctx)
    return WorkingMemoryMutationOutput(**_mutation_fields(row, stored))


async def handle_working_memory_compact_op(
    input: WorkingMemoryCompactInput,
) -> WorkingMemoryCompactOutput:
    """working_memory.compact over the wire; refuses labelled content before writing a blob."""
    ctx = labels.WriteContext.current(
        input.org, input.namespace, WORKING_MEMORY_COMPACT, user_id=input.user_id
    )
    if input.summary:
        await labels.refuse_drawn_from_items(
            ctx, "A working memory summary cannot carry restrictions from per-item reads."
        )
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
    label added. Before the lease the op refuses a `label` that holds an entry, items or a
    removal (`_refuse_labelled_compaction`), so it stores no label set."""
    kept_summary = (
        await private_echo.unechoed(input.org, input.namespace, input.summary)
        if input.summary
        else ""
    )

    def plan(head: dict[str, Any] | None, stored: LabelSet) -> tuple[str, int] | _OffloadPlan:
        if head is None:
            raise HTTPException(
                status_code=404,
                detail={
                    "code": "WORKING_MEMORY_BLOCK_NOT_FOUND",
                    "message": f"working-memory block {input.block_key!r} does not exist",
                },
            )
        _refuse_labelled_compaction(stored)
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
                            f"working-memory block {input.block_key!r} is empty; nothing to compact"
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
                raise _NoOpCompact(head, stored)
            min_cut = len(content) - input.keep_tail_chars
            cut = _choose_prefix_cut(content, min_cut)
            archived_slice = content[:cut]
            tail = content[cut:]

            def rebuild(ptr: str) -> str:
                return _join_pointer_and_tail(ptr, tail)

            fixed_overhead = len(tail) + (0 if not tail or tail.startswith("\n") else 1)

        base_ptr_len = len(_preview_pointer(archived_slice, "x", input.user_id)) - 1
        avail_for_summary = char_limit - fixed_overhead - base_ptr_len - 2
        eff_summary = _effective_summary(
            archived_slice,
            kept_summary,
            max_summary_chars=avail_for_summary if avail_for_summary > 0 else 1,
        )
        preview = rebuild(_preview_pointer(archived_slice, eff_summary, input.user_id))
        _trim_to_limit(preview, char_limit)

        return _OffloadPlan(
            archived_slice=archived_slice,
            summary=eff_summary,
            ttl_seconds=input.ttl_seconds,
            rebuild=rebuild,
            char_limit=char_limit,
        )

    ctx = labels.WriteContext.current(
        input.org, input.namespace, WORKING_MEMORY_COMPACT, user_id=input.user_id
    )
    try:
        row, stored, rec = await _write_block_with_offload(input, plan, label, ctx=ctx)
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
    """Remove the block under both names (`_deleted`), but for the shared block when the
    caller is served their own kept one, and a person's kept block, which stays theirs.
    `deleted` is false when no head was served to the caller, the answer for a missing
    block, a hidden head removed or not. On ClickHouse an unfinished erasure that may
    reach the block refuses before the removal's record, which is written before the
    tombstone (`refusals.hold_stored`; the lease reads it again). A Postgres delete writes
    no text, so no erasure holds it."""
    if not pg.enabled():
        await refusals.hold_stored(
            input.org, input.namespace, what="A working-memory delete", ch=get_client()
        )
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
    key the newest live row the request's label scope admits (after FINAL, so each name's
    newest version decides, and a tombstone retires the row of its own name alone). The
    read holds the request's store figures back by its scope
    (`request_work.withhold_store_parts_under`)."""
    label = await label_scope.scope(input.org, [input.namespace])
    await request_work.withhold_store_parts_under(input.org, label)
    if pg.enabled():
        return await pg_working_memory.blocks(
            _row_identity(input), input.block_keys, int(input.limit)
        )
    params = _identity_params(input)
    names = label_scope.namespaces_sql(label, params)
    where = [_identity_where(names)]
    if input.block_keys:
        where.append("block_key IN {keys:Array(String)}")
        params["keys"] = list(input.block_keys)
    with own_write_reads():  # must see the note written a call ago
        rows = await get_client().query_all(
            f"""
            SELECT block_key, content, char_limit, version, updated_at, namespace,
                   label_set_id, reach_removed
            FROM loom.working_memory FINAL
            WHERE {" AND ".join(where)} AND tombstoned_at IS NULL
            ORDER BY block_key, version DESC
            LIMIT 1 BY block_key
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
    """The run's working-memory blocks for memory.ask's synthesis prompt, newest first,
    for a reader that has the run_id but not the writer's full identity: memory.ask is
    asked with agent="*", while the run scope wrote its notes as the agent it runs as.
    The run_id is unique to one execution, so (org, namespace, run_id) is the scope,
    narrowed by the request's read scope (`scratchpad.run_rows`). '' when the run has no
    blocks or the read fails; a refused read scope raises, as the rest of the call would.
    Each block the text carries, in part or whole, is noted for the run's record.

    A block's key and content are its writer's text. The content is fenced, as a memory's
    text is in the window, under a heading that prints the block's label: `run:` and then
    the key, by the fence's label rule (`prompt_fence.fence_label`). The marker carries
    the same label. The label shares the key space of memory keys: a memory's key is any
    string, so a memory whose key is `run:` and then a block's key opens under the same
    label as that block. The heading the synthesis prompt prints over the blocks
    (`ask.rendering._SCRATCHPAD_HEAD`) says what they are. `max_chars` bounds the
    blocks' content, which is cut before it is fenced, so the bound cuts no marker; the
    nonce is drawn from the blocks carried, so the same blocks render the same text."""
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
    kept: list[dict[str, Any]] = []
    blocks: list[tuple[str, str]] = []
    left = max_chars
    for row in rows:
        content = str(row.get("content") or "").strip()[:left]
        if not content:
            continue
        kept.append(row)
        blocks.append((str(row["block_key"]), content))
        left -= len(content)
    note_served_blocks(kept)
    if not blocks:
        return ""
    nonce = new_nonce(*(f"{key}\x00{content}" for key, content in blocks))
    return "\n\n".join(
        f"## {fence_label(f'run:{key}')}\n{fence(f'run:{key}', content, nonce)}"
        for key, content in blocks
    )
