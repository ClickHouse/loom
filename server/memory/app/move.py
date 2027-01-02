"""memory.move — rename a key, leaving the old key readable.

Deleting keys a running agent still reads breaks it: its exact-key `memory.get` answers
`found: false` and the agent falls back to its own storage. A move is a rename that keeps
the old key answering. It is a duplicate the caller declared: the destination is written
through the real `memory.set` path and the SOURCE row gains a version with
`status='duplicate'` and `duplicate_of` = the destination's memory_id — exactly the shape a
hash-collapsed duplicate has (search and list hide it, `memory.get(follow: true)` serves the
canonical), so every reader that already understands duplicates understands a move.

The redirect names its row as stored, and is read by no reader that row hides: where that
row's label is narrower than the source's, the redirect takes it, and a reader of the
source alone finds the old key missing, as after memory.set of the text over it; it
carries the removal entries of both rows, so a lapsed removal of either hides it. A
person's kept version of the old key is never written over: the move is refused as
memory.set of its label there is, or, where only the new key's version narrowed it, the
source is tombstoned as without a redirect.

The upstream notes (`server.memory.app.upstream`) read across a move. The watched edges
out of the old key, what the moved row rests on, are copied to the new key with their
write times and declaring authors, every author's row of an edge, and leave the old key
only with its last live row. An edge into the new key itself is not copied, since a key
never links to itself, and still leaves the old key with the others. The
edges into the old key belong to the rows resting on it and stay: the rule follows the
source's `duplicate_of` to the destination. When either kind of edge exists, or a marked
move wrote the source (a later version of it no longer carries the marker), the
destination's trace ends in the lineage marker naming the source row
(`delete_marks.move_trace`), so the rule reads the source's history as the moved row's own
and the move neither raises nor settles a note; a row with none has no note to keep. A
destination write that merged into a row the store already held stores nothing at the new
key, so it carries no edge.

A requirement, hypothesis, experiment or decision row's kind status and set-aside tags go
with it: the destination holds the source's, never the caller's nor those of a row its
writer already holds at the new key. A set-aside decision's destination trace carries
memory.set_aside's prefix (`delete_marks.SET_ASIDE_TRACE`), which marks a version where a
decision's set-aside state changes. A decision mined from a rolling source's copy (its
window tag, `decision_schema.WINDOW_TAG`) is not moved: the copy's window purges it by the
lineage edges at its key, which a new key would not carry. An experiment's live evidence
edges move as its watched edges do, unlisted in the answer, so the hypotheses it assessed
keep their status, now naming the new key: the source's retirement, written after the
copies, recomputes them (`lifecycle`'s hook). The edges into a moved hypothesis stay at
the old key.
"""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from fastapi import HTTPException

import server.memory.store as memory_repo
from server.core import governance_journal, label_scope, naming, org_quota
from server.core.background import gather_or_cancel
from server.core.ch import get_client
from server.core.datetimes import naive_utc_now
from server.core.diagnostics import private_work
from server.core.errors import ChecksRequiredError, LoomServerError, ValidationError
from server.core.hashing import served_content_sha256
from server.core.ifc import copied_class
from server.identity.app.request_scope import request_scope
from server.identity.domain.read_scope import WHOLE_NAMESPACE, row_in_read_scope
from server.memory.api.models_crud import MemorySetInput
from server.memory.api.models_move import CarriedEdge, MemoryMoveInput, MemoryMoveOutput
from server.memory.app import conflicts as _conflicts
from server.memory.app import handlers as _mem
from server.memory.app import kind_status, labels, upstream, webhooks
from server.memory.app import ops as _ops
from server.memory.app import provenance as app_provenance
from server.memory.app import set_chunks as _set_chunks
from server.memory.app import write as write_mod
from server.memory.app.kind_records import require_kinds_open
from server.memory.domain import labels as label_rules
from server.memory.domain import lock as _lock
from server.memory.domain import provenance as _prov
from server.memory.domain import review_policy
from server.memory.domain.decision_schema import windowed
from server.memory.domain.delete_marks import (
    carried_trace,
    move_trace,
    moved_from,
    set_aside_trace,
)
from server.memory.domain.memory_types import KIND_TYPES, is_searchable_type
from server.memory.domain.record_kinds import (
    CLEAN_UP,
    EVIDENCE_RELATIONS,
    PRIVATE_TO,
    RESERVED,
    SET_ASIDE,
    holds_reserved,
    is_reserved,
    state_writer,
)
from server.memory.domain.resolved_head import stale_hash_refusal
from server.memory.domain.upstream import WATCHED, counted
from server.memory.domain.webhook_events import memory_change
from server.memory.store import operator_edges, protection_gate, upstream_reads
from server.memory.store.rows import identity_of, serves_unread_text, version_over

if TYPE_CHECKING:
    from collections.abc import Iterable

    from server.memory.domain.labels import LabelSet, Pair
    from server.memory.store import MemoryRow

log = logging.getLogger(__name__)

_PREVIEW_CHARS = 200
_SECOND = timedelta(seconds=1)
MEMORY_MOVE = "memory.move"


class _VectorsNotRetired(Exception):
    """The redirect is stored, and the vectors of its narrowed row could be neither
    restamped nor retired (`_restamp_redirect`): the move writes what follows the redirect,
    then fails with the error this was raised from. It carries no text of its own."""


def _refuse(status: int, code: str, message: str, **extra: Any) -> HTTPException:
    return HTTPException(status_code=status, detail={"code": code, "message": message, **extra})


def _value_text(value: Any) -> str:
    return value if isinstance(value, str) else json.dumps(value, default=str)


async def _load_source(input: MemoryMoveInput) -> MemoryRow:
    """The live source row, or the refusal the contract names: 400 on a
    self-move, 404 when the key is missing or tombstoned, 409
    ALREADY_REDIRECTED when it is already a duplicate (a second move of the
    same key), 409 PRECONDITION_FAILED on a hash mismatch."""
    if input.from_key == input.to_key:
        raise _refuse(400, "SAME_KEY", "from_key and to_key are the same key")
    identity = memory_repo.Identity(
        org=input.org,
        namespace=input.namespace,
        agent=input.agent,
        user_id=input.user_id,
        session_id=input.session_id,
    )
    # fresh: a move right after the set that wrote the key must see it.
    source = await memory_repo.get_by_key(
        identity, input.from_key, fresh=True, strong=True, scope=WHOLE_NAMESPACE
    )
    if source is None or source.tombstoned_at is not None:
        raise _refuse(404, "NOT_FOUND", f"no live row under {input.from_key!r}")
    if str(source.status or "") == "duplicate":
        raise _refuse(
            409,
            "ALREADY_REDIRECTED",
            f"{input.from_key!r} already redirects to another row; move that row instead",
            duplicate_of=str(source.duplicate_of or ""),
        )
    if input.if_match_sha256:
        current = served_content_sha256(source.value)
        if current != input.if_match_sha256:
            raise stale_hash_refusal(source, current)
    return source


def _carries_state(source: MemoryRow) -> bool:
    """A kind row holding reserved tags (kind status, set-aside and decision people), which
    its destination keeps."""
    return source.memory_type in KIND_TYPES and holds_reserved(source.tags or ())


def _set_aside_decision(set_input: MemorySetInput) -> bool:
    """The destination is a decision that carries set-aside tags."""
    return set_input.memory_type == "decision" and any(
        t.startswith(SET_ASIDE) for t in set_input.tags
    )


def _destination_input(input: MemoryMoveInput, source: MemoryRow) -> Any:
    """The memory.set that writes the destination: the source's columns unless an override
    says otherwise, under the source row's own identity (a rename stays with the row's
    writer) in the source's target, a row of the target's derived shadow included, with
    the label `_destination_label` gives it: the source's own without a `value`
    (`_carried_label`), the mover's joined with the source's with one
    (`write.rewritten_label`). `source_class` is carried only when the source's class is
    one a caller may declare (external / imported / derived); the server stamps every
    other class from the token and the op, so an `asserted` source lands `asserted`
    again. The reserved tags (kind status, set-aside and decision people) are the
    source's own when it is a kind row (`_carries_state`), else only the team of a private
    note and the mark of the automatic clean-up; never the caller's. Raises the 422 of a
    write where the value to carry is a string the source does not hold
    (`serves_unread_text`)."""
    from server.core.errors import AuthInsufficientError
    from server.memory.domain.proposal_review import pending_review

    if pending_review(source):
        raise AuthInsufficientError("An unreviewed proposal must be reviewed before it is moved")
    if input.value is None and serves_unread_text(source):
        raise write_mod.nested_value_refusal()
    source_class = str(getattr(source, "source_class", "") or "")
    tags = list(source.tags or []) if input.tags is None else list(input.tags)
    kept = RESERVED if _carries_state(source) else (PRIVATE_TO, CLEAN_UP)
    tags = [
        *(t for t in tags if not is_reserved(t)),
        *(t for t in source.tags if t.startswith(kept)),
    ]
    return MemorySetInput(
        org=source.org,
        namespace=naming.target_of(source.namespace),
        agent=source.agent,
        user_id=source.user_id,
        session_id=source.session_id,
        run_id=input.run_id,
        memory_key=input.to_key,
        memory_type=input.memory_type or source.memory_type,
        value=source.value if input.value is None else input.value,
        tags=tags,
        applies_when=source.applies_when,
        readers=source.readers or None,
        entities=list(source.entities or []) if input.entities is None else list(input.entities),
        confidence=float(source.confidence),
        # A row an older build restored from a delete_version tombstone still holds its
        # marker, which no write may carry; the move's row drops it, as the row builder does.
        source_trace=carried_trace(source.source_trace),
        source_class=source_class if source_class in _prov.CALLER_DECLARABLE else None,
        source_resource_id=input.source_resource_id or (source.source_resource_id or ""),
        valid_at=input.valid_at if input.valid_at is not None else source.valid_at,
        valid_to=source.valid_to,
        pinned=bool(source.pinned),
        char_limit=source.char_limit,
        sensitivity=str(getattr(source, "sensitivity", "") or ""),  # type: ignore[arg-type]
        classify=False,
        wait_for_verdict=True,  # the move reads whether the row merged, and into which
    )


async def _carried_label(source: MemoryRow) -> LabelSet | None:
    """The label the destination stores: the source's own, its entries, removals, run
    (`derived_from_run`) and the items its label set carries, so the new key is served to
    the readers of the old one and to no other. memory.set stores a row of it in the
    target's derived shadow when it names an entry or carries items, joined with the label
    of a version it revises at the new key. None for a source with no label column set.
    503 `derivation_pending` when the items of its label set cannot be read
    (`labels.revised_row`)."""
    label = label_rules.stored_label(label_rules.row_label(source), None)
    if run := source.derived_from_run:
        unset = label_rules.LabelSet(
            (), (), label_rules.NOT_COMPUTED, label_rules.NOT_COMPUTED, checked=False
        )
        label = replace(label or unset, derived_from_run=run)
    return await labels.with_revised_items(source.org, label, source, ctx=None)


def _overrides_content(input: MemoryMoveInput) -> bool:
    """Whether the move writes content of the mover's in place of its source's: a `value`,
    `tags` or `entities`, any of which can hold what the mover's runs read, as memory.set
    labels a write's text, tags and entities alike. Its type, start and resource id hold
    no content."""
    return any(f is not None for f in (input.value, input.tags, input.entities))


async def _destination_label(
    input: MemoryMoveInput, set_input: MemorySetInput, source: MemoryRow
) -> tuple[LabelSet | None, bool]:
    """The label the destination's write starts from, and whether it is the source's
    carried as it is. A rename keeps who reads the row: without an override of its content
    (`_overrides_content`) the row is the source's, written with its label, never without
    it, and with its outcome over a version at the new key that carries items
    (`_carried_label`). A `value`, `tags` or `entities` override is the mover's, which can
    hold what the mover's runs read: its label is the mover's, computed as memory.set
    computes a write's, with the source's joined as a revision of the source joins it
    (`write.rewritten_label`), so the row reaches no reader of the source's label that
    what the mover read excludes. Refused as memory.set refuses that label, and, since the
    move retires the source for it, where the row would be read by other readers than the
    source (`MemorySetInput._renamed_user`): kept for one person or withheld for its writer
    where the source is not, shared where the source is kept, or filed under another user,
    422 `renamed_readers`."""
    if not _overrides_content(input):
        label = await _carried_label(source)
        return label, label is not None
    return await write_mod.rewritten_label(set_input, source), False


def _renamed(input: MemoryMoveInput, set_input: MemorySetInput, source: MemoryRow) -> None:
    """The row the destination renames, for the move and its dry run alike: the row is
    held to its width as a rename (`MemorySetInput._renamed_label`), whether it is stored
    apart is kept for the refusal of a held kind row or of a move over one
    (`MemorySetInput._renamed_apart`), an override of its content is held to its readers
    (`MemorySetInput._renamed_user`, `labels.refuse_renamed_readers`), and a kind's or a
    decision's row to its namespace (`MemorySetInput._kind_row`)."""
    set_input._renamed_label = label_rules.row_label(source)
    set_input._renamed_apart = naming.is_shadow(source.namespace)
    set_input._renamed_user = source.user_id if _overrides_content(input) else None
    # A kind's or a decision's row, one already in the shadow too, is stored apart by no
    # move: its record is kept beside a row of its namespace. Nor is its redirect, which
    # takes the destination's label where it is narrower and keeps the row's type: a
    # retype away from a kind is stored apart only with `keep_redirect: false`.
    set_input._kind_row = labels.is_kind_row(set_input.memory_type, set_input.tags) or (
        input.keep_redirect and labels.is_kind_row(source.memory_type, source.tags)
    )


async def _labelled(input: MemoryMoveInput, set_input: MemorySetInput, source: MemoryRow) -> bool:
    """The destination's write labelled (`_destination_label`), and for a move that keeps a
    redirect its refusals at the old key (`_refuse_redirect_beside`). Returns whether the
    source's lock refuses the deletion the move may make in place of the redirect, which
    the caller raises before anything is stored."""
    set_input._label, set_input._label_carried = await _destination_label(input, set_input, source)
    # A kind row whose label narrows the source's is stored apart: memory.set refuses it
    # first, 422 `record`.
    return (
        input.keep_redirect
        and not set_input._kind_row
        and await _refuse_redirect_beside(set_input, source)
    )


async def _refuse_as_moved(
    input: MemoryMoveInput, set_input: MemorySetInput, source: MemoryRow
) -> None:
    """A dry run's refusals of the destination's label, the ones the move would meet, with
    nothing stored or counted: the label computed as the move computes it (`_labelled`,
    for a dry run, which counts no refusal and stores no item set, with its redirect's
    refusals at the old key) and settled at the new key as its memory.set would settle it
    (`write.refuse_as_stored`), which reads the key's versions under both names in one
    statement and splits them by the request's label scope, so it answers what the move
    would, `row_key_held` included. A source whose lock refuses the deletion the move would
    make in place of its redirect is refused as the move refuses it, 423 `LOCKED`."""
    set_input.dry_run = True
    if await _labelled(input, set_input, source):
        _lock.assert_unlocked(source, "delete", op=MEMORY_MOVE)
    await write_mod.refuse_as_stored(set_input)


async def _labelled_for_move(
    input: MemoryMoveInput, set_input: MemorySetInput, source: MemoryRow
) -> None:
    """The destination's write labelled for the move (`_labelled`), a refused label counted
    as memory.set's."""
    with write_mod.outcome_counted(set_input):
        lock_refuses_deletion = await _labelled(input, set_input, source)
    if lock_refuses_deletion:
        # The source may be deleted with no redirect: its lock refuses that as it refuses
        # a move without one, outside the write's outcomes.
        _lock.assert_unlocked(source, "delete", op=MEMORY_MOVE)


@dataclass(frozen=True, slots=True)
class _EdgeMove:
    """What a move does with the watched edges of its keys: whether the destination
    carries the lineage marker, the edge rows written at the new key before the source is
    retired and the removals written at the old key after it, and the fields of the same
    names it answers (`MemoryMoveOutput`)."""

    marked: bool = False
    copies: tuple[dict[str, Any], ...] = ()
    removals: tuple[dict[str, Any], ...] = ()
    edges_carried: tuple[CarriedEdge, ...] = ()
    edges_refreshed: tuple[CarriedEdge, ...] = ()
    old_edges_kept: bool = False
    rows_sharing_edges: int = 0


def _trace_moved(set_input: MemorySetInput, source: MemoryRow, edges: _EdgeMove) -> None:
    """The destination's `source_trace`: the lineage marker when it carries the source's
    edges, and the set-aside prefix for a decision set aside at the new key."""
    trace = set_input.source_trace
    if edges.marked:
        trace = move_trace(trace, str(source.memory_id), source.memory_key)
    if _set_aside_decision(set_input):
        # The destination sets the decision aside at the new key, so it carries the prefix
        # that marks such a version (`SET_ASIDE_TRACE`).
        trace = set_aside_trace(trace)
    if trace != set_input.source_trace:
        set_input._trace = trace


async def _edge_move(source: MemoryRow, to_key: str, ch: Any) -> _EdgeMove:
    """The edges' part of the move, read before the destination is written: the counted
    edges out of the old key and an experiment's live evidence edges, with them the edges
    the new key stores and the rows of both keys. With no other live row left at the old
    key, the writer's own other version and one the caller cannot read included
    (`_old_key_held`), the edges it carries are removed from it. With no counted edge out
    of it, the destination is marked only to keep a chain the rule follows
    (`_keeps_chain`). The answer lists the counted edges alone. The edges are read under
    the source's target, which holds a key's edges whichever name its rows are stored
    under, and the rows under each name apart (`_live_rows`): the rows the answer counts
    by the request's label scope and read scope, a shadow row the caller reads included."""
    org, from_key = source.org, source.memory_key
    namespace = naming.target_of(source.namespace)
    relations = WATCHED | EVIDENCE_RELATIONS if source.memory_type == "experiment" else WATCHED
    out_rows = await operator_edges.watched_edge_rows(
        org, namespace, from_key, relations=relations, ch=ch
    )
    # `watched_edge_rows` reads every column `ops.edge_row` writes but these two.
    head = {"org": org, "namespace": namespace}
    rows = [{**head, **r} for r in out_rows]
    out = [r for r in rows if counted(operator_edges.as_edge(r))]
    # The hypotheses an experiment assessed keep their status under its new key.
    evidence = [
        r for r in rows if r["relation"] in EVIDENCE_RELATIONS and r["tombstoned_at"] is None
    ]
    own = _OwnRows(source, ch)
    if not out and not evidence:
        return _EdgeMove(marked=await _keeps_chain(own))
    now = datetime.now(UTC)
    # The rows of both keys the request reads, each name under its part of the scope: the
    # shadow only where the request reads a set of it.
    request = await label_scope.scope(org, [namespace])
    target, shadow = naming.key_names(namespace)
    readable = [(target, label_scope.without_shadows(request))]
    if label_scope.read_names(shadows := label_scope.shadows_alone(request)):
        readable.append((shadow, shadows))
    stored, live = await asyncio.gather(
        operator_edges.watched_edge_rows(org, namespace, to_key, relations=relations, ch=ch),
        _live_rows(org, namespace, readable, [from_key, to_key], now),
    )
    copies, carried, refreshed = _copies([*out, *evidence], stored, to_key)
    writer = (source.agent, source.user_id, source.session_id)
    scope = request_scope()
    read = [(name, i) for name, i in live if row_in_read_scope(scope, i[1], i[2])]
    # An edge belongs to the key pair, so every other live row at the old key keeps it, the
    # writer's own other version and a row the caller cannot read too; the answer names
    # only the rows the caller reads.
    mine = await own.among(live)
    kept = any(i[3] == from_key and (name, i) not in mine for name, i in read)
    held = kept or await _old_key_held(source, namespace, now, own)
    # Counted once per writer identity, as `memory.list` counts a key's rows.
    sharing = len({i for _, i in read if i[3] == to_key and i[:3] != writer})
    removed = naive_utc_now()
    removals = (
        []
        if held
        else [{**r, "created_at": removed, "tombstoned_at": removed} for r in (*out, *evidence)]
    )
    return _EdgeMove(
        marked=bool(out) or await _keeps_chain(own),
        copies=copies,
        removals=tuple(removals),
        edges_carried=carried,
        edges_refreshed=refreshed,
        old_edges_kept=kept and bool(out),
        rows_sharing_edges=sharing if out else 0,
    )


async def _old_key_held(source: MemoryRow, namespace: str, now: datetime, own: _OwnRows) -> bool:
    """Whether another live row at the old key, under either name of `namespace` (the
    source's target), rests on its edges whatever its labels: a row the caller cannot read
    keeps them too, so the move removes no edge a row it does not address rests on. Read
    with no label condition, as private work: no row of it reaches the request's answer,
    ledger or logs. The edges it keeps stay readable at the old key (`memory.backlinks`),
    so beside `old_edges_kept: false` they tell the caller that a row it cannot read rests
    there, the residual docs/architecture/labels.md names."""
    every = [(name, label_scope.every_row(name)) for name in naming.key_names(namespace)]
    with private_work():
        rows = await _live_rows(source.org, namespace, every, [source.memory_key], now)
    return bool(rows - await own.among(rows))


# A row at a key: the name it is stored under, the target or its derived shadow, and its
# writer identity and key.
_Row = tuple[str, tuple[str, str, str, str]]


def _row(source: MemoryRow) -> _Row:
    return (
        source.namespace,
        (source.agent, source.user_id, source.session_id, source.memory_key),
    )


@dataclass
class _OwnRows:
    """The source's own rows at the old key: the source, and its identity under the other
    name of its target when the write that stored the source under its name deleted the
    version there (`moved`, which reads `_moved_across` at most once a move for the edge
    check and the marker alike). A read of that name can still take that version for live,
    from a replica whose history lacks the deletion or, under the Postgres authority, from
    a head the history lacks yet; it rests on nothing beside the source."""

    source: MemoryRow
    ch: Any
    _moved: bool | None = field(default=None, init=False)

    async def moved(self) -> bool:
        """`_moved_across` of the source, read on the first call."""
        if self._moved is None:
            self._moved = await _moved_across(self.source, self.ch)
        return self._moved

    async def among(self, rows: set[_Row]) -> set[_Row]:
        """The source's own rows among `rows`."""
        own = _row(self.source)
        target, shadow = naming.key_names(self.source.namespace)
        other = (shadow if self.source.namespace == target else target, own[1])
        if other in rows and await self.moved():
            return {own, other}
        return {own}


async def _live_rows(
    org: str,
    namespace: str,
    names: list[tuple[str, label_scope.LabelScope]],
    keys: list[str],
    now: datetime,
) -> set[_Row]:
    """The rows live at `now` at `keys`, under each name of `namespace`'s target that
    `names` pairs with the label it is read by, which reads that name alone. Each name is
    read apart: a kept version and the shared one beside it can hold one identity and one
    memory id, so read together the newer of the two would stand for both
    (`upstream.live_identities`). Only the versions' liveness is read, no state; under the
    Postgres authority a head the history lacks yet counts as live
    (`upstream.read_ladder`)."""
    reads = await asyncio.gather(
        *(
            upstream.read_ladder(
                org, namespace, keys, keys, WHOLE_NAMESPACE, label=label, states=False
            )
            for _, label in names
        )
    )
    return {
        (name, i)
        for (name, _), read in zip(names, reads, strict=True)
        for key in keys
        for i in upstream.live_identities(read, key, now)
    }


async def _moved_across(source: MemoryRow, ch: Any) -> bool:
    """Whether the versions of the source's identity under the other name of its target
    are the source's own: a keyed write that stored the row under its name deleted the
    version there (`label_rules.SUPERSEDED_TRACE`), so the key lives on in the source. A live
    version there is the writer's other one (a kept version beside its shared one, or the
    shared one beside a kept version), and one deleted otherwise was deleted as itself:
    either holds the source's identity and can hold its memory id, and its versions are its
    own. Read whatever the request's label scope admits, as private work."""
    identity = memory_repo.Identity(
        org=source.org,
        namespace=source.namespace,
        agent=source.agent,
        user_id=source.user_id,
        session_id=source.session_id,
    )
    with private_work():
        heads = await memory_repo.live_heads_of_key(
            identity,
            source.memory_key,
            scope=WHOLE_NAMESPACE,
            strong=True,
            include_tombstoned=True,
            ch=ch,
        )
    other = next((h for h in heads if h.namespace != source.namespace), None)
    return other is not None and label_rules.left_by_a_move(other)


async def _keeps_chain(own: _OwnRows) -> bool:
    """Whether a row with no edge out of its key is moved with the marker: a row rests on
    the old key, or a marked move wrote the source. The marker is on that move's version
    alone (a verify or a pin since drops it), so the source's history is read for it,
    every version of it, one a reader may not see too, under either name of its target: a
    labelled revision moves a row across. A marker on a version under the other name counts
    only when that revision left it (`_OwnRows.moved`, which the edge check shares)."""
    source, ch = own.source, own.ch
    if moved_from(source.source_trace) is not None:
        return True
    org, key = source.org, source.memory_key
    namespace = naming.target_of(source.namespace)
    # Only the versions' move markers are read: no state.
    into, ladder = await asyncio.gather(
        operator_edges.edges_into(org, namespace, [key], ch=ch),
        upstream_reads.ladder_versions(
            org,
            namespace,
            [key],
            scope=WHOLE_NAMESPACE,
            label=label_scope.every_row(*naming.key_names(namespace)),
            states=False,
            ch=ch,
        ),
    )
    if any(map(counted, into)):
        return True
    mine = str(source.memory_id)
    marked = {
        v.namespace for v in ladder.versions.get(key, []) if v.memory_id == mine and v.moved_from
    }
    if source.namespace in marked:
        return True
    return bool(marked) and await own.moved()


def _copies(
    out: list[dict[str, Any]], stored: list[dict[str, Any]], to_key: str
) -> tuple[tuple[dict[str, Any], ...], tuple[CarriedEdge, ...], tuple[CarriedEdge, ...]]:
    """The old key's edge rows `out`, every author's, copied to `to_key`, each with its
    write time and author; every watched edge as the answer lists it, once; and those of
    them written later than their own write time. An edge any author holds live at the new
    key is left as it is. One into `to_key` is neither copied nor listed: a key never
    links to itself. Where the new key stores a newer row of the same author (a removal),
    the copy is written one second after it, or the removal would outrank it."""
    at_new = {(str(r["to_key"]), str(r["relation"]), str(r["author"])): r for r in stored}
    live_at_new = {(t, rel) for (t, rel, _), r in at_new.items() if r["tombstoned_at"] is None}
    copies = []
    carried: dict[tuple[str, str], CarriedEdge] = {}
    refreshed: dict[tuple[str, str], CarriedEdge] = {}
    for r in out:
        edge = (str(r["to_key"]), str(r["relation"]))
        if edge[0] == to_key:
            continue
        present = edge in live_at_new
        listed = None
        if r["relation"] in WATCHED:
            listed = carried.setdefault(
                edge,
                CarriedEdge(
                    from_key=to_key, to_key=edge[0], relation=r["relation"], already_present=present
                ),
            )
        if present:
            continue
        written = r["created_at"]
        there = at_new.get((*edge, str(r["author"])))
        if there is not None and there["created_at"] >= written:
            written = there["created_at"] + _SECOND
            if listed is not None:
                refreshed.setdefault(edge, listed)
        copies.append({**r, "from_key": to_key, "created_at": written})
    return tuple(copies), tuple(carried.values()), tuple(refreshed.values())


# The label columns that say who reads a row, which a redirect takes from the row it names.
_READ_COLUMNS = ("input_namespaces", "label_set_id", "reach_removed")


def _narrows(source: MemoryRow, entries: Iterable[str], label_set_id: int) -> bool:
    """Whether a label of `entries`, stored as `label_set_id`, is read by fewer than the
    source's: another label that keeps every entry of the source's, so it adds an entry
    or an item set. The redirect carries the source's text, so it never takes a label that
    drops one of the source's entries."""
    if label_set_id == source.label_set_id:
        return False
    return set(source.input_namespaces or ()) <= {str(e) for e in entries}


def _joined_removals(source: MemoryRow, dest: Any) -> list[str]:
    """The source's removal entries, then those of `dest` the source does not carry: a
    row is left out for a reader by any entry it carries whose rule lapsed, so the
    redirect, which states the source's text and names `dest`, is read by no reader
    either row's removals leave out."""
    own = [str(e) for e in source.reach_removed or ()]
    return [
        *own,
        *(e for e in map(str, label_rules.column(dest, "reach_removed") or ()) if e not in own),
    ]


def _narrowed_home(source: MemoryRow, dest: Any) -> tuple[str, dict[str, Any]] | None:
    """Where the redirect of `source` lives, and the read columns it takes, when `dest`,
    the row it names (a stored row, a mapping or an object), is read by fewer than the
    source: under a narrower label (`_narrows`), the name `dest` is stored under and its
    label; with a removal entry the source does not carry, the source's name and label.
    Either way the redirect carries the removals of both rows (`_joined_removals`). None
    where the redirect keeps the source's name and read columns: every reader of the
    source reads `dest`, or `dest` is unknown."""
    if dest is None:
        return None
    removed = _joined_removals(source, dest)
    entries = label_rules.column(dest, "input_namespaces") or ()
    if _narrows(source, entries, int(label_rules.column(dest, "label_set_id") or 0)):
        namespace = str(label_rules.column(dest, "namespace"))
        columns = {c: label_rules.column(dest, c) for c in _READ_COLUMNS}
        return namespace, {**columns, "reach_removed": removed}
    if len(removed) > len(source.reach_removed or ()):
        return source.namespace, {"reach_removed": removed}
    return None


async def _old_key_beside(
    source: MemoryRow, *, deleted: bool = False
) -> tuple[MemoryRow, Pair[MemoryRow]] | None:
    """The old key's version under the source's identity in the target's derived shadow,
    a deleted one with `deleted` (`memory_repo.live_heads_of_key`), and the key's live
    versions under both names split by the request's label scope (`labels.split_key`), as
    memory.set reads the key it writes. None when the shadow holds no version."""
    identity = memory_repo.Identity(
        org=source.org,
        namespace=naming.target_of(source.namespace),
        agent=source.agent,
        user_id=source.user_id,
        session_id=source.session_id,
    )
    heads = await memory_repo.live_heads_of_key(
        identity,
        source.memory_key,
        scope=request_scope(),
        strong=True,
        include_tombstoned=deleted,
    )
    shadow = naming.shadow_of(identity.namespace)
    beside = next((h for h in heads if h.namespace == shadow), None)
    if beside is None:
        return None
    return beside, await labels.split_key(identity, [h for h in heads if h.tombstoned_at is None])


async def _refuse_redirect_beside(set_input: MemorySetInput, source: MemoryRow) -> bool:
    """Before the destination is written, the refusals of a redirect that would land on
    another live version of the old key under the source's identity in the derived
    shadow, where a redirect narrower than a source under the target is stored
    (`_redirect_apart`). Where the destination's label narrows the source's (`_narrows`),
    as memory.set refuses a write of that label at the old key
    (`labels.refuse_over_other_side`): 422 `kept_beside_shared`, or `row_key_held` when
    the request does not read that version, which confirms only that a version holds the
    row key. Returns whether the source's lock refuses the deletion the move may make in
    place of a redirect, which the caller raises (423 `LOCKED`) before anything is
    stored: a kept version is there, the version of the new key the request is served,
    which memory.set joins into the destination's label, is of another label set than the
    source's (`_new_key_served`), and the lock refuses `delete`. The old key and the new
    one are read together, and only when a refusal can follow: a narrower label, or a
    lock that refuses the source's deletion."""
    if naming.is_shadow(source.namespace):
        return False
    label = set_input._label
    narrowed = label is not None and _narrows(source, label.entries, label.label_set_id)
    if not narrowed and not _lock.refuses(source, "delete"):
        return False
    found: list[Any] = await gather_or_cancel(_old_key_beside(source), _new_key_served(set_input))
    old, served = found
    if old is None:
        return False
    beside, pair = old
    if label is not None and narrowed:
        labels.refuse_over_other_side(pair, beside, label)
        return False
    return (
        pair.kept_version(beside)
        and served is not None
        and served.label_set_id != source.label_set_id
        and _lock.refuses(source, "delete")
    )


async def _new_key_served(set_input: MemorySetInput) -> MemoryRow | None:
    """The version of the new key the request is served (`labels.key_pair`), the one
    memory.set joins into the destination's label; a hidden one never narrows it."""
    pair = await labels.key_pair(
        identity_of(set_input), set_input.memory_key, scope=request_scope()
    )
    return pair.served


async def _destination_row(set_out: Any, set_input: MemorySetInput, dest_id: str) -> Any:
    """The row the redirect names, as stored: the row the write stored, or on a merge the
    row it merged into, read under the request's scope, as the merge read it. None when
    neither is known."""
    if not set_out.noop:
        return getattr(set_out, "_row", None) or None
    return await memory_repo.get_by_id(
        dest_id,
        scope=request_scope(),
        org=set_input.org,
        namespace=set_input.namespace,
        fresh=True,
    )


async def _redirect_source(source: MemoryRow, dest_id: str, ch: Any, *, dest: Any) -> bool:
    """The redirect: a new version of the SOURCE row with `status='duplicate'` and
    `duplicate_of` = the destination, every other column carried forward (the builder + the
    typed insert). The search mirror is re-emitted with the same status so the dense leg's own
    predicate hides the row before the sort (the `dedup_collapse` pattern); the source's
    verbatim chunks are tombstoned, failing open: the loom.memory version is the record of
    the move. Where `dest`, the row it names as stored, is read by fewer than the source
    (`_narrowed_home`), the redirect takes the read columns that gives, so only the
    destination's readers are sent its id: under the source's name, its vectors relabelled
    with them, or retired when that fails, and `_VectorsNotRetired` raised when that fails
    too, once the chunks are tombstoned; or under the other name, as memory.set leaves a
    key it stores there (`_redirect_apart`). Returns whether the old key redirects."""
    home = _narrowed_home(source, dest)
    columns: dict[str, Any] = {}
    if home is not None:
        stored_in, columns = home
        if stored_in != source.namespace:
            return await _redirect_apart(source, dest_id, stored_in, columns, ch)
    now = naive_utc_now()
    row = memory_repo.build_memory_version_row(
        source,
        version=version_over(source),
        status="duplicate",
        duplicate_of=dest_id,
        updated_at=now,
        **columns,
    )
    await memory_repo.insert_versions_over_heads([row], [source], ch=ch, exact=True)
    # The source key now reads as a redirect to the destination.
    await webhooks.announce([("memory.revised", row)])
    try:
        await _restamp_redirect(source, row, columns, ch)
    finally:
        # Also when the move fails retiring a narrowed redirect's vectors: its writes stand.
        if is_searchable_type(source.memory_type):
            await _set_chunks.tombstone_row_chunks_fail_open(source, ch=ch)
    return True


async def _restamp_redirect(
    source: MemoryRow, row: dict[str, Any], columns: dict[str, Any], ch: Any
) -> None:
    """The source identity's vectors restamped `duplicate` at the redirect `row`'s version,
    with the read columns `columns` it took, if any: a vector takes its head's label set
    and removals, so a redirect a search serves with `include_duplicates` reaches the
    readers memory.get serves it to. A failed restamp is logged, and the redirect stands;
    under the source's label a narrowed redirect's vector would reach readers who do not
    read the row it names, so its vectors are then retired, or `_VectorsNotRetired` is
    raised."""
    try:
        mirror = await memory_repo.embedding_mirror_for_keys(
            source.org, source.namespace, [source.memory_key], ch=ch
        )
        relabel = {c: columns[c] for c in ("label_set_id", "reach_removed") if c in columns}
        mine = [
            {**r, **relabel}
            for r in mirror
            if (str(r.get("agent")), str(r.get("user_id")), str(r.get("session_id")))
            == (source.agent, source.user_id, source.session_id)
        ]
        await memory_repo.restamp_embedding_rows(
            mine, status="duplicate", version=row["version"], ch=ch
        )
    except Exception as e:  # noqa: BLE001 — the move stands; narrowed vectors are retired
        log.warning("%s: mirror restamp failed for %s: %s", MEMORY_MOVE, source.memory_key, e)
        if not columns:
            return
        try:
            await memory_repo.tombstone_embeddings_for_key(
                source.org,
                source.namespace,
                source.agent,
                source.user_id,
                source.session_id,
                source.memory_key,
                ts=naive_utc_now(),
                version=row["version"],
                ch=ch,
            )
        except Exception as retire_error:
            raise _VectorsNotRetired from retire_error


async def _redirect_apart(
    source: MemoryRow, dest_id: str, stored_in: str, columns: dict[str, Any], ch: Any
) -> bool:
    """The redirect of `source`, a row under the target, with the read columns `columns`,
    stored in `stored_in`, the derived shadow. The source's version under the target is
    tombstoned as memory.set tombstones a key's version under the other name than the row
    it stores (`label_rules.SUPERSEDED_TRACE`, its vectors and chunks with it, no webhook), and
    the redirect is written above it in the shadow, over the identity's version of the old
    key there, a deleted one included, in one insert: a reader who does not read the
    destination finds the old key missing, as after memory.set, and its readers follow the
    redirect. No webhook names it: a derived shadow's change sends none. A kept version
    there, which memory.set never writes over, was refused before the destination was
    written (`_refuse_redirect_beside`), unless the version of the new key the request is
    served narrowed the label: that version stays, the old key holds no redirect (False),
    and the source is deleted as a move without a redirect deletes it
    (`_tombstone_source`), once its `delete` lock allows, its tombstone naming the
    destination so the upstream rule follows the row."""
    old = await _old_key_beside(source, deleted=True)
    there = None
    if old is not None:
        there, pair = old
        if there.tombstoned_at is None and pair.kept_version(there):
            _lock.assert_unlocked(source, "delete", op=MEMORY_MOVE)
            await _tombstone_source(source, dest_id)
            return False
    retired_at = version_over(source)
    tombstone = memory_repo.build_memory_version_row(
        source,
        version=retired_at,
        updated_at=memory_repo.written_now(),
        tombstoned_at=datetime.now(UTC),
        source_trace=label_rules.SUPERSEDED_TRACE,
        expires_at=None,
    )
    redirect = memory_repo.build_memory_version_row(
        source,
        namespace=stored_in,
        version=version_over(max(retired_at, there.version if there else 0)),
        status="duplicate",
        duplicate_of=dest_id,
        updated_at=naive_utc_now(),
        **columns,
    )
    read: list[MemoryRow | None] = [source, there]
    await memory_repo.insert_versions_over_heads([tombstone, redirect], read, ch=ch, exact=True)
    await _mem._retire_searched(source, version=retired_at)
    return True


async def _tombstone_source(source: MemoryRow, dest_id: str) -> None:
    """`keep_redirect: false` — the delete path, which carries the mirror and
    the chunk tombstones itself. The tombstone names the destination in
    `duplicate_of`, as the redirect does, so the upstream rule follows the row
    to its new key."""
    version = version_over(source)
    with governance_journal.not_journalled("memory.move"):
        await _mem._write_tombstone_row(source, version=version, exact=True, moved_to=dest_id)
    try:
        with governance_journal.not_journalled("memory.move"):
            await _mem._retire_derived(source, version=version, op=MEMORY_MOVE)
    finally:
        if await webhooks.announce([("memory.tombstoned", memory_change(source, version))]):
            _mem.note_webhook_shape()


async def _destination_id(set_out: Any, set_input: Any, source: MemoryRow) -> str:
    """The destination row's memory_id: memory.set's (on a `merge`, the row the write
    merged into), or the live row under the key when the merge names no row. Never the
    source's own: retired into itself, the row would be hidden from every read, or
    deleted, with nothing written in its place."""
    dest_id = str(getattr(set_out, "memory_id", "") or "")
    if not dest_id:
        identity = memory_repo.Identity(
            org=set_input.org,
            namespace=set_input.namespace,
            agent=set_input.agent,
            user_id=set_input.user_id,
            session_id=set_input.session_id,
        )
        dest = await memory_repo.get_by_key(
            identity, set_input.memory_key, fresh=True, strong=True, scope=WHOLE_NAMESPACE
        )
        if dest is None:
            raise _refuse(
                409,
                "DESTINATION_NOT_WRITTEN",
                f"memory.set left no live row under {set_input.memory_key!r}; "
                "the source is unchanged",
            )
        dest_id = str(dest.memory_id)
    if dest_id == str(source.memory_id):
        raise LoomServerError(
            f"the write of {set_input.memory_key!r} answered the row under "
            f"{source.memory_key!r} itself; the source is unchanged"
        )
    return dest_id


async def handle_memory_move(input: MemoryMoveInput) -> MemoryMoveOutput:
    if input.agent == "*":
        raise ValidationError(f"{MEMORY_MOVE} needs a concrete agent, not '*'")
    source = await _load_source(input)
    if windowed(source.tags or ()):
        raise ValidationError(
            f"{input.from_key!r} is a decision mined from a rolling source's copy: the copy's "
            "window purges it by the lineage edges at its key, so it is not moved"
        )
    # A redirect changes the source row's lifecycle, not its value; a
    # `no_delete` lock permits it, `read_only` does not. The delete path
    # asserts its own action.
    if input.keep_redirect:
        _lock.assert_unlocked(source, "value", op=MEMORY_MOVE)
    else:
        _lock.assert_unlocked(source, "delete", op=MEMORY_MOVE)
    # The new key is written first: refused at the old one's retirement, both would be live.
    await protection_gate.refuse_early([source], "move")
    set_input = _destination_input(input, source)
    _renamed(input, set_input, source)
    if input.dry_run:
        await _refuse_as_moved(input, set_input, source)
        return MemoryMoveOutput(
            from_key=input.from_key,
            to_key=input.to_key,
            redirected=False,
            dry_run=True,
            memory_type=str(set_input.memory_type),
            # a high value is read by key only, through an audited read
            value_preview=""
            if source.sensitivity == "high"
            else _value_text(set_input.value)[:_PREVIEW_CHARS],
            sensitivity=source.sensitivity,
            source_class=copied_class(_prov.fenced_class(str(source.source_class or ""))),
        )
    if _carries_state(source):
        # The destination writes reserved tags, which wait until no build that drops them
        # serves. Writing none needs no gate.
        await require_kinds_open()
    ch = get_client()
    edges = await _edge_move(source, input.to_key, ch)
    _trace_moved(set_input, source, edges)
    # The row goes on applying where it did, whatever scope the same text has at the new key.
    set_input._states_scope = True
    await _labelled_for_move(input, set_input, source)
    if served_content_sha256(set_input.value) == served_content_sha256(source.value):
        # The text keeps the pin it had, whoever renames it.
        set_input._carried_pin = await app_provenance.carried_pin(source)
    try:
        # Without a redirect the source is deleted next: the move adds no head, so it
        # is admitted whatever the org holds.
        # The destination is served or the move is refused: the source is retired for it.
        # A rename is one fact under a new key: the write is not judged against the
        # row it replaces. Its reserved tags replace those of a row the writer already
        # holds at the new key, which belong to that row's claim.
        with (
            org_quota.retiring(0 if input.keep_redirect else 1),
            review_policy.require_publication(),
            _conflicts.renaming(source.memory_key),
            state_writer(RESERVED),
            # A moved hypothesis keeps the status it carries.
            kind_status.caller_sets_status(),
        ):
            set_out = await write_mod.handle_memory_set(set_input, op=MEMORY_MOVE)
    except ChecksRequiredError as e:
        # The request named a row, not a value: the hash of a `high` row stays unserved.
        e.mark_value_carried(False)
        raise
    dest_id = await _destination_id(set_out, set_input, source)
    if set_out.noop:
        # Merged into a row the store held: the write stored no row at the new key to
        # carry the edges or the marker, so the old key keeps its edges and the source
        # reads as departed.
        edges = _EdgeMove(old_edges_kept=bool(edges.edges_carried))
    # The copies land before the source is retired and the old key's edges go after it:
    # a move that fails between them leaves the source live and resting on its edges.
    if edges.copies:
        await _ops.link_edge(*edges.copies)
    redirected = False
    unretired: _VectorsNotRetired | None = None
    if input.keep_redirect:
        dest = await _destination_row(set_out, set_input, dest_id)
        try:
            redirected = await _redirect_source(source, dest_id, ch, dest=dest)
        except _VectorsNotRetired as e:
            # The redirect is stored: the old key's edges go as after any redirect.
            unretired = e
    else:
        await _tombstone_source(source, dest_id)
    if edges.removals:
        await _ops.link_edge(*edges.removals)
    if unretired is not None:
        raise unretired.__cause__ or unretired
    return MemoryMoveOutput(
        from_key=input.from_key,
        to_key=input.to_key,
        redirected=redirected,
        memory_id=dest_id,
        version=int(getattr(set_out, "version", 0) or 0),
        content_sha256=str(getattr(set_out, "content_sha256", "") or ""),
        advisories=list(getattr(set_out, "advisories", []) or []),
        memory_type=str(set_input.memory_type),
        edges_carried=list(edges.edges_carried),
        edges_refreshed=list(edges.edges_refreshed),
        old_edges_kept=edges.old_edges_kept,
        rows_sharing_edges=edges.rows_sharing_edges,
    )
