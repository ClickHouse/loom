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
from collections.abc import AsyncIterator, Callable, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime
from html import escape
from typing import Any, Final

from fastapi import HTTPException

from server.core import governance_journal, label_scope, lease_writes, naming, pg
from server.core.ch import get_client, own_write_reads
from server.core.datetimes import naive_utc_now as _now
from server.core.errors import BackendUnavailableError, DerivationPendingError, ValidationError
from server.core.label_scope import LabelScope
from server.core.repo_base import _CHClient
from server.core.set_ids import set_id
from server.identity.app.request_scope import request_scope
from server.identity.domain.read_scope import row_in_read_scope
from server.memory.api.models_working_memory import (
    DEFAULT_CHAR_LIMIT,
    WorkingMemoryAppendInput,
    WorkingMemoryBlock,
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
from server.memory.app import labels
from server.memory.app.provenance import writer_actor
from server.memory.app.scratchpad import note_served, run_rows
from server.memory.domain import labels as label_rules
from server.memory.domain.labels import LabelSet, Pair
from server.memory.store import pg_working_memory
from server.memory.store.rows import next_version, version_over
from server.observability import degradations
from server.settings import settings

WORKING_MEMORY_SET: Final = "working_memory.set"
WORKING_MEMORY_APPEND: Final = "working_memory.append"
WORKING_MEMORY_REPLACE: Final = "working_memory.replace"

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


def _identity_where(names: str, alias: str = "") -> str:
    """The block identity's predicates, `names` the namespace's."""
    p = f"{alias}." if alias else ""
    return (
        f"{p}org = {{org:String}} AND {names} "
        f"AND {p}agent = {{agent:String}} AND {p}user_id = {{uid:String}} "
        f"AND {p}session_id = {{sid:String}} AND {p}run_id = {{run:String}}"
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
    row = _live(_pair(await _block_rows(input), await _scope(input)).served)
    if row is None:
        return WorkingMemoryGetOutput(found=False, block_key=input.block_key)
    note_served([row])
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


# A write's change: the new content and char_limit from the served head (None for a
# missing or deleted block), raising to write nothing.
_Change = Callable[[dict[str, Any] | None], tuple[str, int]]

# The answer to a write whose send or commit may have landed.
_MAY_HAVE_LANDED = "the working-memory write may have landed; read the block before resending"


def _stored_label(
    head: dict[str, Any] | None, label: LabelSet | None, *, keeps_text: bool
) -> LabelSet | None:
    """The label a write over the served `head` stores: `label` alone for a write that
    replaces the text (`set`); for one that keeps it (`append`, `replace`), and for a write
    the server makes (no `label`), the head's label added (`labels.stored_label`), so the
    block reaches no reader its earlier text did not."""
    if label is not None and not keeps_text:
        return label
    return label_rules.stored_label(label_rules.row_label(head or {}), label)


async def _stored_over(
    input: Any,
    head: dict[str, Any] | None,
    label: LabelSet | None,
    *,
    keeps_text: bool,
    ctx: labels.WriteContext | None,
) -> LabelSet | None:
    """`_stored_label`, with the items of the served `head` kept by a write that keeps its
    text and by one the server makes (`labels.with_revised_items`)."""
    stored = _stored_label(head, label, keeps_text=keeps_text)
    if head is None or (label is not None and not keeps_text):
        return stored
    return await labels.with_revised_items(input.org, stored, head, ctx=ctx)


def _carries_items(head: dict[str, Any] | None, scope: LabelScope) -> bool:
    """Whether a served head's label set carries items: a scope lets in such a set only
    once every item's list admitted the request (`LabelScope.per_item`)."""
    if head is None:
        return False
    held = scope.per_item.get(str(head.get("namespace") or ""), frozenset())
    return int(head.get("label_set_id") or 0) in held


def _unstored(
    stored: LabelSet | None, label: LabelSet | None, head: dict[str, Any] | None
) -> LabelSet | None:
    """`stored` when the label state may lack its set, else None: a set this write's
    per-item reads settled (`LabelSet.attributed`), stored with its item set once the
    write is settled over the head, or a set that is neither the write's own label's,
    which `_label` stored before the write, nor the served head's, stored with the head.
    Only a union of the two is."""
    if stored is None or not stored.stored_apart:
        return None
    if stored.attributed:
        return stored
    known = {
        set_id(label_rules.row_label(head or {})[0]),
        int((head or {}).get("label_set_id") or 0),
    }
    if label is not None:
        known.add(label.label_set_id)
    return None if stored.label_set_id in known else stored


def _version_over(rows: Sequence[dict[str, Any]]) -> int:
    """A new row's version: above every row of the block under both names."""
    return version_over(max(int(r["version"]) for r in rows)) if rows else next_version()


def _new_row(
    input: Any,
    pair: Pair[dict[str, Any]],
    change: _Change,
    stored: LabelSet | None,
    *,
    now: datetime | None,
) -> tuple[dict[str, Any], LabelSet | None]:
    """The block's next row over the served head of `pair` under the label it stores
    (`_stored_over`), under the name that label selects (`labels.store_namespace`). `now`
    is the write's time, None where the store stamps it."""
    head = _live(pair.served)
    content, char_limit = change(head)
    row = {
        **_row_identity(input),
        "namespace": labels.store_namespace(input.namespace, stored) if stored else input.namespace,
        "block_key": input.block_key,
        "content": content,
        "char_limit": char_limit,
        # The block keeps the time it was first written.
        "created_at": (head or {}).get("created_at") or now,
        "updated_at": now,
        "tombstoned_at": None,
        "version": _version_over(pair.live),
        **(labels.label_columns(stored) if stored else label_scope.head_defaults()),
    }
    return row, stored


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
    label: LabelSet | None,
    *,
    keeps_text: bool,
    ctx: labels.WriteContext | None = None,
) -> tuple[dict[str, Any], LabelSet | None]:
    """Write the block's next row over its served head, with the block's lease held from
    the read to the end of the insert, so concurrent writes to one block each build on the
    last; a live row under the other name is tombstoned at the same version in the same
    insert, so the block keeps one head. Returns the row written and the label it carries
    (`_stored_over`; `ctx`, the write's label context, None for one the server makes),
    whose set is stored first when it is new.

    A write whose send may have landed answers 503 with `outcome_unknown` and leaves the
    lease to expire, so nothing reads the block before that send has landed or stopped.
    Every earlier refusal wrote nothing. Under the Postgres authority, `_write_pg`."""
    if pg.enabled():
        return await _write_pg(input, change, label, keeps_text=keeps_text, ctx=ctx)
    scope = await _scope(input)
    async with _block_lease(input) as uncertain:
        pair = _pair(await _block_rows(input), scope)
        now = _now()
        stored = await _stored_over(
            input, _live(pair.served), label, keeps_text=keeps_text, ctx=ctx
        )
        row, stored = _new_row(input, pair, change, stored, now=now)
        if unstored := _unstored(stored, label, pair.served):
            await labels.record_write(
                input.org, input.namespace, unstored, actor=writer_actor() or ""
            )
        retired = [
            _tombstone(input, r, row["version"], now)
            for r in pair.others(row)
            if not _tombstoned(r)
        ]
        await _insert(uncertain, [row, *retired])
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


async def _insert(uncertain: Callable[[bool], None], rows: list[dict[str, Any]]) -> None:
    """Insert a write's rows, the lease uncertain from the send to its answer."""
    uncertain(True)
    try:
        # Committed, not batched: the table is partitioned by (org, namespace), so a
        # shared flush still makes a part per namespace, and a flush that spans more than
        # 100 namespaces fails for every insert in it. One write spans two at most.
        await get_client().insert("loom.working_memory", rows)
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
    label: LabelSet | None,
    *,
    keeps_text: bool,
    ctx: labels.WriteContext | None,
) -> tuple[dict[str, Any], LabelSet | None]:
    """The write under the Postgres authority: one transaction that locks the block's row
    from the read to the commit, stores the next row under the name its label selects and
    deletes the block's row under the other, with no lease and no ClickHouse statement
    (`pg_working_memory.write`). A label set the label state may lack commits with the
    row. A failure before the commit wrote nothing, so the same call can be sent again; a
    commit whose answer was lost answers 503 `outcome_unknown`, as the ClickHouse write
    does, and the block can be read at once. A write whose own per-item reads settled its
    label (`LabelSet.attributed`), and one that keeps the text of a head whose label set
    carries items (`_carries_items`), leaves the transaction at once: it settles its label
    over the head it found and stores the label's item set outside, then writes in a
    second one; a head that moved between the two refuses a write that keeps the text
    (503 `derivation_pending`), which the caller retries."""
    identity = _identity_storable(input)
    scope = await _scope(input)
    # A write that replaces the text stores its own label alone, over any head.
    revises = label is None or keeps_text
    attributed = label is not None and label.attributed
    # The label settled outside, by the place of the head it was settled over (None for a
    # write that replaces the text, which stores its own label over any head).
    settled: dict[tuple[str, int] | None, LabelSet | None] = {}

    def decide(rows: list[dict[str, Any]]) -> pg_working_memory.Decided:
        pair = _pair(rows, scope)
        head = _live(pair.served)
        place = _at(head) if revises else None
        if place in settled:
            stored = settled[place]
        elif attributed or (revises and _carries_items(head, scope)):
            raise _Unsettled(head)
        else:
            stored = _stored_label(head, label, keeps_text=keeps_text) if revises else label
        row, stored = _new_row(input, pair, change, stored, now=None)
        unstored = _unstored(stored, label, pair.served)
        out = (row, stored, unstored)
        return pg_working_memory.Decided(
            row,
            out,
            new_set=unstored is not None,
            items=(unstored.item_set_id, len(unstored.items)) if unstored else (0, 0),
        )

    try:
        row, stored, unstored = await _pg_write(identity, input, decide)
    except _Unsettled as found:
        over = await _stored_over(input, found.head, label, keeps_text=keeps_text, ctx=ctx)
        if over is not None and over.attributed:
            await labels.record_items(input.org, over)
        settled[_at(found.head) if revises else None] = over
        try:
            row, stored, unstored = await _pg_write(identity, input, decide)
        except _Unsettled as moved:
            raise DerivationPendingError(labels.DERIVATION_PENDING_TEXT) from moved
    if unstored is not None:
        labels.set_stored(input.org, input.namespace, unstored)
    return row, stored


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
    identity = _identity_storable(input)
    scope = await _scope(input)

    def decide(rows: list[dict[str, Any]]) -> pg_working_memory.Decided:
        if not rows:
            raise _NoBlock
        return pg_working_memory.Decided(None, _pair(rows, scope).served is not None)

    return bool(await _pg_write(identity, input, decide))


async def _pg_write(identity: dict[str, Any], input: Any, decide: pg_working_memory.Decide) -> Any:
    try:
        return await pg_working_memory.write(
            identity, input.block_key, decide, actor=writer_actor() or ""
        )
    except pg.PostgresUnavailableError as e:
        if pg.may_have_committed(e):
            raise pg.PostgresUnavailableError(_MAY_HAVE_LANDED, outcome_unknown=True) from e
        raise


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
    keeps one head. The label's set is stored before (`labels.record_write`). False,
    writing nothing, when the row moved since it was selected. The rows are read whole,
    whatever the caller reads: the declassifier need not read them."""
    if pg.enabled():
        identity = _identity_storable(block)

        def decide(rows: list[dict[str, Any]]) -> pg_working_memory.Decided:
            row = _relabelled(block, rows, at, label)
            if row is None:
                raise _NoBlock
            return pg_working_memory.Decided(row, True)

        try:
            return bool(await _pg_write(identity, block, decide))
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
            if not _tombstoned(r) and r["namespace"] != row["namespace"]
        ]
        await _insert(uncertain, [row, *retired])
    return True


def _mutation_output(row: dict[str, Any], label: LabelSet | None) -> WorkingMemoryMutationOutput:
    """The answer to a write: the block as written, and the label it stores when the write
    computed one (`labels.reply_fields`)."""
    content, char_limit = row["content"], row["char_limit"]
    return WorkingMemoryMutationOutput(
        block_key=row["block_key"],
        version=row["version"],
        char_limit=char_limit,
        value_length=len(content),
        fill_ratio=fill_ratio(len(content), char_limit),
        **(labels.answer_fields(label) if label is not None else {}),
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
    the block's lease, with its label set and removal entries stored first
    (`labels.record_write`). A label that holds a person's entry makes the block that
    person's (`user_id`). One its per-item reads settled is stored, item set first, once
    it is settled over the block's head (`_unstored`)."""
    ctx = _context(input, op)
    label = await labels.label_for_write(ctx, labels.Declared.of(input, ()))
    if person := await labels.person_user(input.org, label, input.user_id):
        input.user_id = person
    if not label.attributed:
        await labels.record_write(input.org, input.namespace, label, actor=writer_actor() or "")
    return label


def _set_limit(input: WorkingMemorySetInput) -> int:
    """The block's char_limit after a set. The size does not depend on the head, so it is
    checked before the label and the lease."""
    char_limit = int(input.char_limit or DEFAULT_CHAR_LIMIT)
    _trim_to_limit(input.content, char_limit)
    return char_limit


async def handle_working_memory_set_op(
    input: WorkingMemorySetInput,
) -> WorkingMemoryMutationOutput:
    """working_memory.set over the wire: the block's label is computed once, before its
    lease, and stored with it."""
    _set_limit(input)
    label = await _label(input, WORKING_MEMORY_SET)
    return await handle_working_memory_set(input, label=label)


async def handle_working_memory_set(
    input: WorkingMemorySetInput, *, label: LabelSet | None = None
) -> WorkingMemoryMutationOutput:
    """Write the block's content as given, under `label` alone (None: a write the server
    makes, which keeps the served head's label)."""
    char_limit = _set_limit(input)
    row, stored = await _write_block(
        input, lambda head: (input.content, char_limit), label, keeps_text=False
    )
    return _mutation_output(row, stored if label is not None else None)


async def handle_working_memory_append_op(
    input: WorkingMemoryAppendInput,
) -> WorkingMemoryMutationOutput:
    """working_memory.append over the wire: the evidence part of the label is computed once,
    before the lease; the served head's label joins it under the lease."""
    label = await _label(input, WORKING_MEMORY_APPEND)
    return await handle_working_memory_append(input, label=label)


async def handle_working_memory_append(
    input: WorkingMemoryAppendInput, *, label: LabelSet | None = None
) -> WorkingMemoryMutationOutput:
    """Write head + separator + addition, or the addition alone to a missing block, under
    `label` with the head's label added."""

    def change(head: dict[str, Any] | None) -> tuple[str, int]:
        if head is None:
            content, char_limit = input.addition, DEFAULT_CHAR_LIMIT
        else:
            content = str(head.get("content") or "") + input.separator + input.addition
            char_limit = _char_limit(head)
        _trim_to_limit(content, char_limit)
        return content, char_limit

    ctx = _context(input, WORKING_MEMORY_APPEND) if label is not None else None
    row, stored = await _write_block(input, change, label, keeps_text=True, ctx=ctx)
    return _mutation_output(row, stored if label is not None else None)


async def handle_working_memory_replace_op(
    input: WorkingMemoryReplaceInput,
) -> WorkingMemoryMutationOutput:
    """working_memory.replace over the wire, labelled as `append` is."""
    label = await _label(input, WORKING_MEMORY_REPLACE)
    return await handle_working_memory_replace(input, label=label)


async def handle_working_memory_replace(
    input: WorkingMemoryReplaceInput, *, label: LabelSet | None = None
) -> WorkingMemoryMutationOutput:
    """Replace `old` with `new` in the head, under `label` with the head's label added."""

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
        content = content.replace(input.old, input.new)
        char_limit = _char_limit(head)
        _trim_to_limit(content, char_limit)
        return content, char_limit

    ctx = _context(input, WORKING_MEMORY_REPLACE) if label is not None else None
    row, stored = await _write_block(input, change, label, keeps_text=True, ctx=ctx)
    return _mutation_output(row, stored if label is not None else None)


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
    when that is a tombstone. Each served block is noted for the run's record."""
    if pg.enabled():
        rows = await pg_working_memory.blocks(
            _row_identity(input), input.block_keys, int(input.limit)
        )
        note_served(rows)
        return rows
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
    note_served(rows)
    return rows


async def handle_working_memory_render(
    input: WorkingMemoryRenderInput,
) -> WorkingMemoryRenderOutput:
    if not _in_read_scope(input):
        return WorkingMemoryRenderOutput(rendered="", block_count=0, total_chars=0)
    rows = await _render_rows(input)
    blocks = [
        WorkingMemoryBlock(
            block_key=str(row["block_key"]),
            content=str(row.get("content") or ""),
            char_limit=int(row.get("char_limit") or DEFAULT_CHAR_LIMIT),
            version=int(row.get("version") or 0),
            updated_at=row.get("updated_at"),
        )
        for row in rows
    ]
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
    a refused read scope raises, as the rest of the call would."""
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
    parts = [
        f"## {row['block_key']}\n{str(row.get('content') or '').strip()}"
        for row in rows
        if str(row.get("content") or "").strip()
    ]
    text = "\n\n".join(parts)
    return text[:max_chars]
