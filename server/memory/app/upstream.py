"""Upstream notes for the rows a read serves (`server.memory.domain.upstream`).

`notes_for_rows` works per namespace of the rows, and reads each namespace only for its
own rows: the watched edges out of the rows' keys (one statement; with none the read
ends there), the versions of the rows' keys and of the upstream keys (one statement, and
one more for the state of the requirement, hypothesis, experiment and set-aside decision
versions among them), under the Postgres authority the heads those versions must hold
(one statement beside the versions and, for a request that reads a set of the shadow,
one for each 512 keys before them that reads the shadow's kept heads and the revisions
their history lacks), and, rarely, the keys moved rows came from or went to, the values
of versions whose hashes differ and the successors of rows that left. Every statement
reads plainly, inside a caller's sequential scope too: a note can show for the replica
lag after a settle, where sequential statements would make every read that serves a row
wait. Only a namespace read again once its writes are published reads sequentially, to
see what the wait published. The reader's read scope bounds every row counted or named.

`notes_for_rows` never raises: a read that fails or outruns its slice (`SLICE_S` times
`latency_budget_multiplier`, which leaves out the kept heads' statements, bounded by
`KEPT_HEADS_S` instead), a history cut below the reference time, or a Postgres head the
history still lacks after that wait answers `unknown`, never `changed`, and names
`upstream_unavailable` in `degraded`.

`edge_notes`, the worklist's read of many rows at once, `key_notes`, what
`memory.set_aside` settles, and `still_changed`, which judges a row against a decision it
declared no edge to, read as their caller reads and raise a failed read.
"""

from __future__ import annotations

import asyncio
import itertools
import logging
from collections import Counter
from collections.abc import AsyncIterator, Collection, Iterable, Iterator, Mapping, Sequence
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import Any, Final, Literal, NamedTuple, cast

import server.memory.store as memory_repo
from server.core import label_scope, naming, pg
from server.core.ch import plain_reads, sequential_reads, statement_timeout
from server.core.datetimes import as_aware_utc
from server.core.label_scope import LabelScope
from server.identity.app.request_scope import request_scope
from server.identity.domain.read_scope import ReadFilters, row_in_read_scope
from server.memory.api.models_upstream import (
    KeepCall,
    KeepCallArguments,
    Relation,
    SuccessorRef,
    UpstreamCause,
    UpstreamChange,
    UpstreamFlag,
)
from server.memory.app.provenance import others_writer
from server.memory.domain.upstream import (
    EPOCH,
    LINEAGE_HOPS,
    Change,
    Edge,
    KeepArgs,
    Note,
    SameClaims,
    Successor,
    Version,
    VersionRef,
    alive,
    changes,
    content_run,
    counted,
    event_times,
    keep_args,
    lineage,
    moved_out,
    reference_time,
    reinstated_changes,
    rows_at,
    standing_lines,
    state_changes,
    state_reference,
    state_run_start,
    stood_since,
    text_source,
    version_ref,
)
from server.memory.store import operator_edges, upstream_reads
from server.memory.store.past_time import KeyId, version_rows
from server.memory.store.rows import MemoryRow
from server.observability import degradations
from server.settings import settings

log = logging.getLogger(__name__)

# A row whose upstream changed takes three statements one after another (edges, versions,
# the values whose hashes differ), about 18 ms on a local ClickHouse, four when the
# versions hold a kind row's state (`version_states`); a page with no watched edge pays
# one, about 3 ms. `latency_budget_multiplier` scales the slice, as it scales op budgets:
# a ClickHouse across a WAN needs more than a local round trip. A write that answers the
# notes it settles reads them without it (`key_notes`).
# Under the Postgres authority a request that reads a set of the shadow also sends one
# Postgres statement (`pg_memory.kept_heads_at_keys`) for each 512 asked keys before the
# versions: for each namespace of the read, for each hop of `_read_moves` that finds a key
# a row moved to, and again when the read is made once more after the writes are
# published. Each plans and locks every journal partition, about 100 at the defaults and
# about 390 with weekly backups, since no constant bound on the commit time keeps every
# owed or parked revision. The slice, sized for the ClickHouse statements above, leaves
# them out: while one runs, the clock of the whole read's slice stops, for every namespace
# of the read (`_outside_slice`). They share a budget of their own instead, `KEPT_HEADS_S`
# for one read of the notes, each statement's wait for a pooled connection included.
# `latency_budget_multiplier` does not scale it: it bounds Postgres's own planning and
# locking, not a ClickHouse round trip, and a WAN's multiplier would take it past the
# statement timeout. 300 ms is chosen to cover planning and locking about 390 partitions
# with room to spare: `tests/integration/test_past_time_heads_pg.py` checks one
# statement's planning and execution against it at about 100 partitions, and about 390 is
# not measured. A statement cut at the budget gives its connection back within the pool's
# release bound (`pg._RELEASE_TIMEOUT_S`, 1 s), past the budget. A statement past the
# budget, one that fails, and one past the statement timeout every pooled connection pins
# (`pg_statement_timeout_ms`) answer unknown, as a failed read inside the slice does. A
# statement is not sent beside the versions: a revision delivered between the two reads
# would then be in neither (`read_ladder`).
# not a setting: the most each pass of a read of the notes over its rows takes
# (`_read_notes`, made once more after the writes are published), its kept heads'
# statements apart (`KEPT_HEADS_S`); `latency_budget_multiplier` scales it
SLICE_S: Final = 0.05
# not a setting: the most the kept heads' statements of one read of the notes take in all;
# no multiplier scales it, and a cut statement's connection is given back within the
# pool's release bound past it
KEPT_HEADS_S: Final = 0.3
# not a setting: the changes memory.get lists, newest first
GET_CHANGES: Final = 10
# not a setting: rounds of value reads for versions whose hashes differ
_TEXT_ROUNDS: Final = 3
# not a setting: the supersessions a successor is followed through
_SUCCESSOR_HOPS: Final = 5

UpstreamState = Literal["changed", "unchanged", "unknown"]
# key -> memory id -> the row's states in version order
_States = dict[str, dict[str, list[Version]]]


class RowRef(NamedTuple):
    """A served row: its namespace, writer identity and key."""

    namespace: str
    agent: str
    user_id: str
    session_id: str
    memory_key: str

    def under_target(self) -> RowRef:
        """The row under its namespace's target, as the upstream rule and the marks of a
        replaced decision read it. A labelled row is stored in its target's derived shadow:
        a read of the target reads a key under both names and judges each version by the
        request's label scope and each name's list of an identity apart. The row's edges are
        stored under the target."""
        return self._replace(namespace=naming.target_of(self.namespace))


@dataclass(frozen=True, slots=True)
class RowNotes:
    """A row's upstream state and its notes. `held`: a person holds the row, so search
    leaves it in place. `others` counts, per edge `(to_key, relation)`, the other writers'
    live rows at the key with an open note on that edge (only `with_others`)."""

    state: UpstreamState
    notes: tuple[Note, ...] = ()
    held: bool = False
    others: Mapping[tuple[str, str], int] = field(default_factory=dict)


_UNKNOWN: Final = RowNotes("unknown")


@dataclass
class Progress:
    """What one namespace's read learned before it ended: the row keys with a watched
    edge, once read, and why a row answered unknown."""

    edge_keys: set[str] | None = None
    unknown_reason: str = ""


async def notes_for_rows(
    org: str,
    rows: Sequence[RowRef],
    *,
    scope: ReadFilters,
    slice_s: float = SLICE_S,
    with_others: bool = False,
    op: str = "memory.search",
) -> dict[RowRef, RowNotes]:
    """Each row's notes, for the rows with a watched edge; a row with none is absent.
    Rows may span namespaces; each namespace is read for its own rows only, a row stored in
    a derived shadow under the shadow's target (`RowRef.under_target`). `with_others`
    also counts other writers' rows at the same keys (`RowNotes.others`). A namespace
    whose rows answered unknown for a Postgres head ClickHouse lacked is read again once
    the writes of the namespace and its derived shadow, where a labelled head is owed, that
    the caller's label scope admits are published, waited for up to
    LOOM_PG_PROJECTION_WAIT_MS. Never raises."""
    # Each row under its target, and the rows as the caller named them it answers for.
    served_as: dict[RowRef, list[RowRef]] = {}
    for ref in dict.fromkeys(rows):
        served_as.setdefault(ref.under_target(), []).append(ref)
    by_ns: dict[str, list[RowRef]] = {}
    for ref in served_as:
        by_ns.setdefault(ref.namespace, []).append(ref)
    if not by_ns:
        return {}
    kept = _KeptBudget(KEPT_HEADS_S)
    out, progress, failure = await _read_notes(org, by_ns, scope, slice_s, with_others, kept)
    behind = [ns for ns, p in progress.items() if p.unknown_reason == "projection_lag"]
    if behind and not failure and await _published(org, naming.every_key_name(behind)):
        again, read_again, failure = await _read_notes(
            org,
            {ns: by_ns[ns] for ns in behind},
            scope,
            slice_s,
            with_others,
            kept,
            sequential=True,
        )
        out = {ref: notes for ref, notes in out.items() if ref.namespace not in behind}
        out.update(again)
        progress.update(read_again)
    _note_unknown(op, progress.values(), failure)
    return {ref: notes for target, notes in out.items() for ref in served_as[target]}


async def _read_notes(
    org: str,
    by_ns: Mapping[str, list[RowRef]],
    scope: ReadFilters,
    slice_s: float,
    with_others: bool,
    kept: _KeptBudget,
    *,
    sequential: bool = False,
) -> tuple[dict[RowRef, RowNotes], dict[str, Progress], str]:
    """One read of the notes of `by_ns`'s rows within one slice, its kept heads' statements
    within what is left of `kept`: the notes, each namespace's progress, and the kind of
    the failure that ended the read, "" if none."""
    progress = {ns: Progress() for ns in by_ns}
    out: dict[RowRef, RowNotes] = {}
    budget = slice_s * settings.latency_budget_multiplier

    async def one(namespace: str, refs: list[RowRef]) -> None:
        found = await _namespace_notes(
            org, namespace, refs, scope, with_others, progress[namespace]
        )
        out.update(found)

    try:
        with sequential_reads() if sequential else plain_reads(), statement_timeout(budget):
            async with asyncio.timeout(budget) as limit:
                with _in_slice(limit, kept):
                    await asyncio.gather(*(one(ns, refs) for ns, refs in by_ns.items()))
    except Exception as e:  # noqa: BLE001 — an unread upstream answers unknown, never fails the read
        log.debug("upstream notes unavailable: %s", type(e).__name__)
        for ns, refs in by_ns.items():
            keys = progress[ns].edge_keys
            for ref in refs:
                if ref not in out and (keys is None or ref.memory_key in keys):
                    out[ref] = _UNKNOWN
        return out, progress, type(e).__name__
    return out, progress, ""


@dataclass(slots=True)
class _KeptBudget:
    """What one read of the notes has left for its kept heads' statements, in seconds."""

    left: float


@dataclass(slots=True)
class _Slice:
    """One read's slice (`_read_notes`): its timeout, the budget of its kept heads'
    statements, whether the read is still inside it, the statements under way
    (`_outside_slice`), the time the slice had left when the first of them started, and
    when that was."""

    limit: asyncio.Timeout
    kept: _KeptBudget
    open: bool = True
    outside: int = 0
    left: float = 0.0
    since: float = 0.0


# The slice of the notes read the current task runs in; None outside one.
_SLICE: ContextVar[_Slice | None] = ContextVar("upstream_notes_slice", default=None)


@contextmanager
def _in_slice(limit: asyncio.Timeout, kept: _KeptBudget) -> Iterator[None]:
    """Run the block as one read of the notes inside `limit`, its kept heads' statements
    inside `kept`. The slice closes when the block ends: a namespace's read that runs on
    after another namespace's failure ended the block leaves `limit`, exited, alone."""
    current = _Slice(limit, kept)
    token = _SLICE.set(current)
    try:
        yield
    finally:
        current.open = False
        _SLICE.reset(token)


@asynccontextmanager
async def _outside_slice() -> AsyncIterator[None]:
    """Run the block, a kept heads' statement, outside the current slice of the notes,
    where one runs, and inside what is left of the read's budget for those statements.
    While any such block runs, the clock of the whole read's slice stops, for every
    namespace of the read, and once the last one ends the slice has what it had left when
    the first began; the time between counts against the budget once, however many blocks
    overlap it. A slice that has run out, or a budget spent, raises `TimeoutError` before
    the block, a block that joins others under way included, so it sends nothing, and a
    block that outruns the budget raises it too. Outside a slice the block runs as it is."""
    current = _SLICE.get()
    if current is None or not current.open:
        yield
        return
    loop = asyncio.get_running_loop()
    now = loop.time()
    if current.outside:
        budget = current.kept.left - (now - current.since)
    else:
        current.left = cast(float, current.limit.when()) - now
        budget = current.kept.left
        if current.left <= 0:
            raise TimeoutError
    if budget <= 0:
        raise TimeoutError
    if not current.outside:
        current.limit.reschedule(None)
        current.since = now
    current.outside += 1
    try:
        async with asyncio.timeout(budget):
            yield
    finally:
        current.outside -= 1
        if not current.outside:
            end = loop.time()
            current.kept.left -= end - current.since
            if current.open:
                current.limit.reschedule(end + current.left)


async def _published(org: str, namespaces: list[str]) -> bool:
    """Whether ClickHouse came to hold every memory row `namespaces` committed that the
    caller's label scope admits, waited for up to LOOM_PG_PROJECTION_WAIT_MS as
    `memory.list` waits (`pg_validation.admit`)."""
    from server.memory.app.search import pg_validation
    from server.memory.store import pg_memory

    try:
        scope = await pg_validation.caller_scope(org, namespaces)
        await pg_validation.admit(org, namespaces, owed=pg_memory.MEMORY_ROW, scope=scope)
    except Exception as e:  # noqa: BLE001 — an unpublished upstream answers unknown
        log.debug("upstream notes: writes not published: %s", type(e).__name__)
        return False
    return True


def _note_unknown(op: str, progress: Iterable[Progress], failure: str = "") -> None:
    """A read's one `upstream_unavailable` note: the kind of the failure that ended it
    (`failure`) and each namespace's own reason a row answered unknown, joined. A read
    with neither notes nothing."""
    reasons = {failure, *(p.unknown_reason for p in progress)} - {""}
    if reasons:
        degradations.partial(op, "upstream_unavailable", ", ".join(sorted(reasons)))


@dataclass(frozen=True, slots=True)
class KeysRead:
    """The versions of some keys of one namespace inside a read scope, under the target and
    its derived shadow, the keys moved rows came from and went to included; the identities
    whose list of a key was cut; and, under the Postgres authority, the heads the history
    must hold to be caught up, by the name each is under and its identity."""

    versions: dict[str, list[Version]]
    cut: set[KeyId]
    heads: dict[tuple[str, KeyId], tuple[str, int]]


async def read_keys(
    org: str, namespace: str, keys: Sequence[str], *, scope: ReadFilters
) -> KeysRead:
    """The versions the rule reads for `keys`: one statement, the Postgres heads beside it,
    and the keys of moved rows."""
    keys = sorted(set(keys))
    read = await read_ladder(org, namespace, keys, keys, scope)
    await _read_moves(org, namespace, read, scope)
    return read


async def read_ladder(
    org: str,
    namespace: str,
    keys: list[str],
    head_keys: list[str],
    scope: ReadFilters,
    *,
    label: LabelScope | None = None,
    states: bool = True,
) -> KeysRead:
    """The ladder of `keys` and the Postgres heads of `head_keys`, under `label` (the
    request's label scope of the namespace when None) and, with `states`, the versions'
    kind states. An identity whose head under one name the label scope hides, on label
    state read whole or short, keeps no version under that name, as the ladder reads a
    list whose hidden head the history holds: a version the history holds below it would
    otherwise stand for the key. Its versions under the other name stand as the ladder
    left them: as they read alone once the history holds that head, while before it a cut
    the ladder made under the head's name (a hidden version with a readable one below it,
    or the end of the list) still holds under both names, so the key may read unknown
    until the history catches up. A hidden version with nothing readable below it under
    its name cuts no list (`upstream_reads.ladder_versions`).

    For a request that reads a set of the shadow, the shadow's heads under a kept set the
    ladder leaves out, with the revisions of their row keys the history lacks
    (`upstream_reads.pg_kept_heads`), are read before the ladder: a revision delivered
    between the two reads is then in the ladder, where read the other way round it would be
    in neither. On a read's notes that read runs outside their slice, inside a budget of
    its own (`_outside_slice`).
    The other heads are read beside the ladder. Such a revision is weighed against the
    history's newest version of its row key that the ladder read, and a kept head that
    first read did not see cuts the identity (`upstream_reads.heads_beside`)."""
    kept: dict[KeyId, upstream_reads.KeptHead] = {}
    if pg.enabled():
        if label is None:
            label = await label_scope.scope(org, [namespace])
        async with _outside_slice():
            kept = await upstream_reads.pg_kept_heads(
                org, namespace, head_keys, scope=scope, label=label
            )
    read, found = await asyncio.gather(
        upstream_reads.ladder_versions(
            org, namespace, keys, scope=scope, label=label, states=states
        ),
        upstream_reads.pg_head_versions(org, namespace, head_keys, scope=scope, label=label),
    )
    heads, hidden, unknown = upstream_reads.heads_beside(namespace, found, kept, read)
    versions = read.versions
    for key in {key_id[3] for _, key_id in hidden} & versions.keys():
        versions[key] = [v for v in versions[key] if (v.namespace, v.identity) not in hidden]
    return KeysRead(versions, read.cut | unknown, heads)


async def _namespace_notes(
    org: str,
    namespace: str,
    refs: list[RowRef],
    scope: ReadFilters,
    with_others: bool,
    progress: Progress,
) -> dict[RowRef, RowNotes]:
    edges = [
        e
        for e in await operator_edges.counted_edges(org, namespace, [r.memory_key for r in refs])
        if counted(e)
    ]
    progress.edge_keys = {e.from_key for e in edges}
    if not edges:
        return {}
    read = await read_keys(
        org, namespace, [*progress.edge_keys, *(e.to_key for e in edges)], scope=scope
    )
    now = datetime.now(UTC)
    found = await _judge(org, namespace, refs, edges, read, scope, with_others, progress, now)
    return await _fill_successors(org, namespace, found, scope)


async def _judge(
    org: str,
    namespace: str,
    refs: Sequence[RowRef],
    edges: Sequence[Edge],
    read: KeysRead,
    scope: ReadFilters,
    with_others: bool,
    progress: Progress,
    now: datetime,
) -> dict[RowRef, RowNotes]:
    """The notes of each of `refs` that rests on one of `edges`, judged on `read` at `now`,
    without the successors of departed rows (`_fill_successors`); a row whose history or
    an upstream's cannot be read whole answers unknown, and `progress` says why."""
    lagging = lagging_ids(read.versions, read.heads)
    states, corrections = _states(read.versions, now)
    edges_of: dict[str, list[Edge]] = {}
    for e in edges:
        edges_of.setdefault(e.from_key, []).append(e)
    asked = [r for r in refs if r.memory_key in edges_of]
    cut = read.cut
    dependents = list(dict.fromkeys(asked + (_other_rows(asked, states) if with_others else [])))
    same = SameClaims()
    found: dict[RowRef, RowNotes] = {}
    for attempt in range(_TEXT_ROUNDS + 1):
        same.missing = set()
        found = {
            r: _row_notes(r, edges_of[r.memory_key], states, corrections, same, now, cut, lagging)
            for r in dependents
        }
        if not same.missing:
            break
        if attempt == _TEXT_ROUNDS:
            found = dict.fromkeys(dependents, _UNKNOWN)
            break
        await _read_missing(org, namespace, same, scope)
    if lagging and any(found[r] is _UNKNOWN for r in asked):
        progress.unknown_reason = "projection_lag"
    elif any(found[r] is _UNKNOWN for r in asked):
        progress.unknown_reason = "history_cut"
    if not with_others:
        return {ref: found[ref] for ref in asked}
    # Each row is counted against the rows at its own key only, so a batch of many keys
    # costs in proportion to its rows, not to their square.
    at_key: dict[str, list[RowRef]] = {}
    for r in dependents:
        at_key.setdefault(r.memory_key, []).append(r)
    live = {r[1:] for r in _live_rows(namespace, at_key, states, now)}
    return {
        ref: replace(found[ref], others=_others(ref, at_key[ref.memory_key], found, live))
        for ref in asked
    }


async def _read_missing(org: str, namespace: str, same: SameClaims, scope: ReadFilters) -> None:
    """Read the values `same` missed, for the caller to judge again."""
    texts = await version_rows(org, namespace, sorted(same.missing), scope=scope)
    same.texts.update({ref: row.value_text for ref, row in texts.items()})


async def edge_notes(
    org: str,
    namespace: str,
    edges: Sequence[Edge],
    scope: ReadFilters,
    progress: Progress,
    *,
    with_others: bool,
) -> dict[RowRef, RowNotes]:
    """The notes of every live row inside `scope` at the `from_key` of `edges`, on those
    counted edges, with the successors of departed upstream rows and, `with_others`, the
    other writers' rows at each key (`RowNotes.others`). The rows' keys and the upstream
    keys are read together (`read_keys`)."""
    read = await read_keys(
        org, namespace, [*(e.from_key for e in edges), *(e.to_key for e in edges)], scope=scope
    )
    now = datetime.now(UTC)
    states, _ = _states(read.versions, now)
    refs = _live_rows(namespace, {e.from_key for e in edges}, states, now)
    found = await _judge(org, namespace, refs, edges, read, scope, with_others, progress, now)
    return await _fill_successors(org, namespace, found, scope)


async def rows_notes(
    org: str,
    namespace: str,
    key: str,
    edges: Sequence[Edge],
    read: KeysRead,
    *,
    scope: ReadFilters,
    op: str,
) -> dict[RowRef, RowNotes]:
    """Each live row at `key`, every writer's, with its notes on `edges` (edges out of
    `key`), judged on `read`, which holds `key` and the edges' upstream keys. The changes
    name no successor: what a write settles lists only their kinds and times. A row whose
    notes cannot be judged answers unknown, and `op`'s answer says its notes are partial."""
    now = datetime.now(UTC)
    states, _ = _states({key: read.versions.get(key, [])}, now)
    refs = _live_rows(namespace, [key], states, now)
    if not refs or not edges:
        return {}
    progress = Progress()
    found = await _judge(org, namespace, refs, edges, read, scope, False, progress, now)
    if progress.unknown_reason:
        degradations.partial(op, "upstream_unavailable", progress.unknown_reason)
    return found


async def key_notes(
    org: str, namespace: str, key: str, *, scope: ReadFilters, op: str
) -> dict[RowRef, RowNotes]:
    """Each live row at `key`, every writer's, with its notes on the counted edges out of
    `key` (`rows_notes`), read without the read path's slice: a write answers the notes it
    settled, and one slow statement must not drop them."""
    edges = [e for e in await operator_edges.counted_edges(org, namespace, [key]) if counted(e)]
    if not edges:
        return {}
    read = await read_keys(org, namespace, [key, *(e.to_key for e in edges)], scope=scope)
    return await rows_notes(org, namespace, key, edges, read, scope=scope, op=op)


async def _read_moves(org: str, namespace: str, read: KeysRead, scope: ReadFilters) -> None:
    """Read into `read` the keys moved rows came from (`Version.moved_from`) and the keys
    departed rows name a row at (`duplicate_of`: where a moved row went), and theirs in
    turn, up to `LINEAGE_HOPS`. A key a row went to is read with its Postgres heads, as
    an upstream key is: its rows count for an edge into the key they left."""
    versions = read.versions
    located: set[str] = set()
    for _ in range(LINEAGE_HOPS):
        held = {v.memory_id for vs in versions.values() for v in vs}
        ids = {moved_out(rows) for rows in _rows(versions)} - held - located - {""}
        located |= ids
        found = await upstream_reads.keys_of_ids(org, namespace, sorted(ids), scope=scope)
        went = set(found.values()) - versions.keys()
        came = {v.moved_from[1] for vs in versions.values() for v in vs if v.moved_from}
        came -= versions.keys()
        if not went and not came:
            return
        more = await read_ladder(org, namespace, sorted(came | went), sorted(went), scope)
        versions.update(more.versions)
        read.cut.update(more.cut)
        read.heads.update(more.heads)


def _rows(versions: Mapping[str, list[Version]]) -> list[list[Version]]:
    """Every row's versions in version order, by memory id."""
    by_id: dict[str, list[Version]] = {}
    for vs in versions.values():
        for v in vs:
            by_id.setdefault(v.memory_id, []).append(v)
    return [sorted(vs, key=lambda v: v.version) for vs in by_id.values()]


def lagging_ids(
    versions: Mapping[str, list[Version]], heads: Mapping[tuple[str, KeyId], tuple[str, int]]
) -> set[KeyId]:
    """The identities and keys whose Postgres head under either name the ClickHouse
    history does not hold yet, as the same row and version."""
    held: dict[KeyId, set[tuple[str, int]]] = {}
    for vs in versions.values():
        for v in vs:
            held.setdefault(v.identity, set()).add((v.memory_id, v.version))
    return {key_id for (_, key_id), head in heads.items() if head not in held.get(key_id, set())}


def _states(
    versions: Mapping[str, list[Version]], now: datetime, *, redactions: bool = True
) -> tuple[_States, dict[str, list[Version]]]:
    """Each key's rows as their states at `now`, their times as `event_times` gives them,
    each name's line of a row ended under its own name alone (`standing_lines`), and every
    row's `memory.amend` corrections."""
    states: _States = {}
    corrections: dict[str, list[Version]] = {}
    for key, vs in versions.items():
        rows = states.setdefault(key, {})
        held, fixes = event_times(standing_lines(vs, now), redactions=redactions)
        for v in held:
            rows.setdefault(v.memory_id, []).append(v)
        for c in fixes:
            corrections.setdefault(c.memory_id, []).append(c)
    return states, corrections


def _live_rows(
    namespace: str, keys: Collection[str], states: _States, now: datetime
) -> list[RowRef]:
    """The rows live now at `keys`, one a writer identity."""
    return list(
        dict.fromkeys(
            RowRef(namespace, *vs[-1].identity)
            for key in keys
            for vs in states.get(key, {}).values()
            if alive(vs[-1], now)
        )
    )


def live_identities(read: KeysRead, key: str, now: datetime) -> set[KeyId]:
    """The identities holding a live row at `key` in `read`, a row live under either name
    whose other name's line a delete, a supersession or a stated end or expiry ended
    (`standing_lines`). Under the Postgres authority one whose head the history does not
    hold yet counts as live: a write answers at its commit, before its publication."""
    live = {vs[-1].identity for vs in key_rows(read, key, now=now).values() if alive(vs[-1], now)}
    return live | {i for i in lagging_ids(read.versions, read.heads) if i[3] == key}


def key_rows(
    read: KeysRead, key: str, *, now: datetime, redactions: bool = True
) -> dict[str, list[Version]]:
    """The rows of `key` in `read` as their states at `now` (memory id -> versions in
    version order, their times as `event_times` gives them), `memory.amend` corrections
    left out."""
    states, _ = _states({key: read.versions.get(key, [])}, now, redactions=redactions)
    return states.get(key, {})


def held_keys(versions: Mapping[str, list[Version]], now: datetime) -> set[str]:
    """The keys of `versions` (as `upstream_reads.ladder_versions` reads them) that hold a
    row live at `now`."""
    states, _ = _states(versions, now)
    return {r.memory_key for r in _live_rows("", versions, states, now)}


def _other_rows(refs: Sequence[RowRef], states: _States) -> list[RowRef]:
    """The rows other writers hold at the keys of `refs`."""
    return [
        RowRef(r.namespace, *vs[-1].identity)
        for r in refs
        for vs in states.get(r.memory_key, {}).values()
        if vs[-1].identity != r[1:]
    ]


class _OwnClaim(NamedTuple):
    """A row's states across moves, the run of them that holds its current claim, newest
    first, when its own state run began: setting the row aside, or its refutation,
    starts one, which settles its notes (EPOCH with none), and the version its line
    serves, a lapse copy included, which says whether the row is live."""

    states: list[Version]
    run: list[Version]
    own_start: datetime
    served: Version


def _own_claim(
    ref: RowRef, states: _States, same: SameClaims, cut: set[KeyId], lagging: set[KeyId]
) -> _OwnClaim | None:
    """What the row `ref` says now and since when, or None when its history cannot be read
    whole. The row's versions are read without a lapse copy (`Version.lapse`): a stated
    end or expiry that passed on one name's line, and the expiry sweep's tombstone after
    an expiry, are no one's act, so the claim and its state run are dated by the versions
    its writers stored, and the passing of time settles no note."""
    identity = ref[1:]
    mine = [vs for vs in states.get(ref.memory_key, {}).values() if vs[-1].identity == identity]
    if not mine or identity in lagging:
        return None
    newest = max(mine, key=lambda vs: max(v.version for v in vs if not v.lapse))
    own = [v for v in lineage(newest, states) if not v.lapse]
    run = content_run(own, same, dependent=True, cut=identity in cut)
    if run is None:
        return None
    started = state_run_start(own)
    return _OwnClaim(own, run, started.stamped_at if started else EPOCH, newest[-1])


def _row_notes(
    ref: RowRef,
    edges: Sequence[Edge],
    states: _States,
    corrections: Mapping[str, Sequence[Version]],
    same: SameClaims,
    now: datetime,
    cut: set[KeyId],
    lagging: set[KeyId],
) -> RowNotes:
    """One row's notes over its watched edges, or unknown when its history or an upstream
    key's cannot be read whole."""
    claim = _own_claim(ref, states, same, cut, lagging)
    if claim is None:
        return _UNKNOWN
    own, run, own_start, _ = claim
    lagging_keys = {key_id[3] for key_id in lagging}
    notes = []
    for edge in edges:
        rows = rows_at(edge.to_key, states)
        if lagging_keys & {edge.to_key, *(vs[-1].memory_key for vs in rows.values())}:
            return _UNKNOWN
        since = reference_time(edge, run, own_start)
        cut_rows = {mid for mid, vs in rows.items() if vs[-1].identity in cut}
        found = changes(edge, since, rows, same, now, corrections=corrections, cut=cut_rows)
        if found is None:
            return _UNKNOWN
        found += state_changes(edge, rows, state_reference(edge, run, own_start), now, cut=cut_rows)
        found += reinstated_changes(edge, rows, own[-1], since, now)
        if found:
            notes.append(Note(run[0], edge, since, tuple(found)))
    return RowNotes("changed" if notes else "unchanged", tuple(notes), held=run[0].held)


class Ask(NamedTuple):
    """Whether the version `version` of the upstream row `upstream_id` at `upstream`, which
    stood at `since`, has changed since then, for the reader of `row`."""

    row: RowRef
    upstream: RowRef
    upstream_id: str
    version: int
    since: datetime


class Answer(NamedTuple):
    """When the asked row last stood behind its claim (`upstream.stood_since`), and the
    upstream row's newest text change, supersession or set-aside, None for none now."""

    stood: datetime
    change: Change | None


_ASKED_KINDS: Final = frozenset({"revised", "superseded", "set_aside"})


@dataclass(frozen=True, slots=True)
class _History:
    """The keys asked in one namespace, as the rule reads them."""

    states: _States
    cut: set[KeyId]
    lagging: set[KeyId]
    same: SameClaims = field(default_factory=SameClaims)


async def still_changed(
    org: str, asks: Collection[Ask], *, scope: ReadFilters
) -> dict[Ask, Answer | None]:
    """Each ask judged as an edge `depends_on` from its row to its upstream, written at
    `since`, would be, except that a redaction moves no time; the edge exists only here. The
    two may live in different namespaces. An ask is absent when its row is not live, is set
    aside, refuted or an event distilled from a run, and when either history is missing or
    cannot be read whole; None when the text rounds ended before every text it compares was
    read. Reads as its caller reads and raises a failed read."""
    keys: dict[str, set[str]] = {}
    for ask in asks:
        for ref in (ask.row, ask.upstream):
            keys.setdefault(ref.namespace, set()).add(ref.memory_key)
    reads = await asyncio.gather(
        *(read_keys(org, ns, sorted(asked), scope=scope) for ns, asked in keys.items())
    )
    now = datetime.now(UTC)
    held = {
        ns: _History(
            _states(read.versions, now, redactions=False)[0],
            read.cut,
            lagging_ids(read.versions, read.heads),
        )
        for ns, read in zip(keys, reads, strict=True)
    }
    found, unread = _answers(asks, held, now)
    for _ in range(_TEXT_ROUNDS):
        if not unread:
            break
        missed = [(ns, history.same) for ns, history in held.items() if history.same.missing]
        await asyncio.gather(*(_read_missing(org, ns, same, scope) for ns, same in missed))
        more, unread = _answers(unread, held, now)
        found |= more
    return await _with_live_successors(org, found, scope, now) | dict.fromkeys(unread)


def _answers(
    asks: Iterable[Ask], held: Mapping[str, _History], now: datetime
) -> tuple[dict[Ask, Answer], list[Ask]]:
    """The answers of `asks`, and the asks that compare a text not read yet: each history's
    `same.missing` then holds the texts they miss."""
    found: dict[Ask, Answer] = {}
    unread: list[Ask] = []
    missing: dict[str, set[VersionRef]] = {ns: set() for ns in held}
    for ask in asks:
        own, theirs = held[ask.row.namespace], held[ask.upstream.namespace]
        own.same.missing, theirs.same.missing = set(), set()
        answer = _answer(ask, own, theirs, now)
        if answer is None:
            continue  # whatever its texts say
        if own.same.missing or theirs.same.missing:
            unread.append(ask)
            missing[ask.row.namespace] |= own.same.missing
            missing[ask.upstream.namespace] |= theirs.same.missing
        else:
            found[ask] = answer
    for ns, history in held.items():
        history.same.missing = missing[ns]
    return found, unread


def _answer(ask: Ask, own: _History, theirs: _History, now: datetime) -> Answer | None:
    """One ask on the histories of its row's and its upstream's namespaces, without the
    successor of a superseded upstream."""
    claim = _own_claim(ask.row, own.states, own.same, own.cut, own.lagging)
    if claim is None or not alive(claim.served, now):
        return None
    head = claim.states[-1]
    if head.state or head.event:
        return None
    states = rows_at(ask.upstream.memory_key, theirs.states).get(ask.upstream_id)
    if not states or theirs.lagging & {ask.upstream[1:], states[-1].identity}:
        return None
    # `content_run` reads on through a redacted version. One with another hash than the
    # head's may have said something else; a redaction keeps the hash.
    known = itertools.takewhile(
        lambda v: v.redacted_at is None or v.content_sha256 == head.content_sha256, claim.run
    )
    stood = stood_since(list(known), claim.own_start)
    if not any(v.version == ask.version and v.redacted_at is None for v in states):
        return Answer(stood, None)  # `changes` would compare the versions beside it
    edge = Edge(ask.row.memory_key, ask.upstream.memory_key, "depends_on", written_at=ask.since)
    rows = {ask.upstream_id: states}
    cut = rows.keys() if states[-1].identity in theirs.cut else ()
    found = changes(edge, ask.since, rows, theirs.same, now, cut=cut)
    if found is None:
        return Answer(stood, None)
    found += state_changes(edge, rows, ask.since, now, cut=cut)
    asked = (c for c in found if c.kind in _ASKED_KINDS)
    return Answer(stood, max(asked, key=lambda c: c.changed_at, default=None))


async def _with_live_successors(
    org: str, answers: dict[Ask, Answer], scope: ReadFilters, now: datetime
) -> dict[Ask, Answer]:
    """`answers` with the live row that replaced each superseded upstream; one that none
    inside `scope` replaces did not change."""
    superseded = {
        ask: answer.change
        for ask, answer in answers.items()
        if answer.change is not None and answer.change.kind == "superseded"
    }
    ids: dict[str, set[str]] = {}
    for ask, change in superseded.items():
        if change.successor_id:
            ids.setdefault(ask.upstream.namespace, set()).add(change.successor_id)
    chains = await asyncio.gather(
        *(successor_chains(org, ns, named, scope=scope, now=now) for ns, named in ids.items())
    )
    chain_of = dict(zip(ids, chains, strict=True))
    out = dict(answers)
    for ask, change in superseded.items():
        chain = chain_of.get(ask.upstream.namespace, {})
        successor, _ = chain.get(change.successor_id, (None, None))
        out[ask] = Answer(
            answers[ask].stood, replace(change, successor=successor) if successor else None
        )
    return out


def _others(
    ref: RowRef, at_key: Sequence[RowRef], found: Mapping[RowRef, RowNotes], live: set[KeyId]
) -> dict[tuple[str, str], int]:
    """Per edge, the rows of `at_key`, the rows at `ref`'s key, whose identity and key are
    `live` (the version their line serves is alive, `_live_rows`), that someone other than
    the caller wrote (the writer of their claim's text) and whose note on that edge is
    open."""
    counts: Counter[tuple[str, str]] = Counter()
    for other in at_key:
        notes = found[other].notes
        if other == ref or not notes or other[1:] not in live:
            continue
        head = notes[0].dependent
        if others_writer(text_source(head).actor):
            counts.update({(n.edge.to_key, n.edge.relation) for n in notes})
    return dict(counts)


def _as_version(row: MemoryRow) -> Version:
    """A head read by id, as the rule reads a version."""
    return Version(
        memory_key=row.memory_key,
        memory_id=str(row.memory_id),
        agent=row.agent,
        user_id=row.user_id,
        session_id=row.session_id,
        version=int(row.version or 0),
        stamped_at=datetime.now(UTC),
        status=row.status,
        content_sha256=row.content_sha256,
        actor=row.actor,
        tombstoned_at=as_aware_utc(row.tombstoned_at),
        expires_at=as_aware_utc(row.expires_at),
        valid_to=as_aware_utc(row.valid_to),
        on_expire=row.on_expire,
        superseded_by=row.superseded_by,
        duplicate_of=row.duplicate_of,
        redaction_reason=row.redaction_reason,
    )


async def _fill_successors(
    org: str, namespace: str, found: dict[RowRef, RowNotes], scope: ReadFilters
) -> dict[RowRef, RowNotes]:
    """`found` with each departed upstream row's successor and who superseded it, read
    through `successor_chains`."""
    ids = {
        c.successor_id
        for rn in found.values()
        for n in rn.notes
        for c in n.changes
        if c.successor_id
    }
    successors = await successor_chains(org, namespace, ids, scope=scope, now=datetime.now(UTC))
    if not successors:
        return found
    return {
        ref: replace(rn, notes=tuple(_with_successors(n, successors) for n in rn.notes))
        for ref, rn in found.items()
    }


async def successor_chains(
    org: str, namespace: str, ids: Collection[str], *, scope: ReadFilters, now: datetime
) -> dict[str, tuple[Successor | None, str | None]]:
    """For each of `ids`, a row named as a successor: the live row the chain of
    supersessions from it ends in, inside `scope`, and the actor of the row itself (who
    superseded); None for a chain that leaves the scope or ends in no live row."""
    if not ids:
        return {}
    heads: dict[str, Version] = {}
    asked: set[str] = set()
    frontier = set(ids)
    for _ in range(_SUCCESSOR_HOPS):
        asked |= frontier
        got = await memory_repo.heads_by_ids(org, namespace, sorted(frontier))
        heads.update({mid: _as_version(row) for mid, row in got.items()})
        frontier = {
            nxt
            for v in heads.values()
            if not alive(v, now) and (nxt := v.superseded_by or v.duplicate_of)
        } - asked
        if not frontier:
            break

    def readable(v: Version | None) -> bool:
        return v is not None and row_in_read_scope(scope, v.user_id, v.session_id)

    out: dict[str, tuple[Successor | None, str | None]] = {}
    for mid in ids:
        first = heads.get(mid)
        actor = first.actor if first is not None and readable(first) else None
        v = first
        for _ in range(_SUCCESSOR_HOPS):
            if v is None or not readable(v):
                v = None
                break
            if alive(v, now):
                break
            nxt = v.superseded_by or v.duplicate_of
            v = heads.get(nxt) if nxt else None
        successor = None
        if v is not None and alive(v, now):
            successor = Successor(
                v.memory_key, v.memory_id, v.agent, v.user_id, v.session_id, v.content_sha256
            )
        out[mid] = (successor, actor)
    return out


def _with_successors(
    note: Note, successors: Mapping[str, tuple[Successor | None, str | None]]
) -> Note:
    """`note` with each departed row's successor, and who superseded it."""

    def filled(c: Change) -> Change:
        if not c.successor_id:
            return c
        successor, actor = successors.get(c.successor_id, (None, None))
        return replace(c, successor=successor, changed_by=actor if c.kind == "superseded" else None)

    return replace(note, changes=tuple(filled(c) for c in note.changes))


def keep_call(args: KeepArgs) -> KeepCall:
    """The wire form of a keep call."""
    return KeepCall(arguments=KeepCallArguments.model_validate(args._asdict()))


def change_entry(
    note: Note, c: Change, others: Mapping[tuple[str, str], int], call: KeepCall | None
) -> UpstreamChange:
    """One change of `note` as the wire lists it: `others` is the row's `RowNotes.others`,
    and `call` the keep call it carries. The versions then and now are the stored ones
    whose text they serve (`text_source`), with that version's stamp and writer; the
    change's own time and writer are the version that made it."""
    successor = c.successor
    then = text_source(c.then) if c.then else None
    return UpstreamChange(
        key=c.row.memory_key,
        memory_id=c.row.memory_id,
        agent=c.row.agent,
        user_id=c.row.user_id,
        session_id=c.row.session_id,
        relation=cast(Relation, c.edge.relation),
        change=c.kind,
        changed_at=c.changed_at,
        changed_by=c.changed_by or None,
        cause=UpstreamCause.model_validate(c.cause, from_attributes=True) if c.cause else None,
        successor=SuccessorRef(
            key=successor.memory_key,
            memory_id=successor.memory_id,
            agent=successor.agent,
            user_id=successor.user_id,
            session_id=successor.session_id,
        )
        if successor
        else None,
        since=note.since if c.since is None else c.since,
        version_then=str(version_ref(then)[1]) if then else None,
        version_then_at=then.stamped_at if then else None,
        version_then_by=(then.actor or None) if then else None,
        version_now=str(version_ref(c.row)[1]),
        also_settles_other_writers=others.get((c.edge.to_key, c.edge.relation), 0),
        keep_call=call,
    )


def change_entries(notes: RowNotes, namespace: str) -> tuple[list[UpstreamChange], int]:
    """A row's changes as `memory.get` lists them: newest first, at most `GET_CHANGES`, and
    how many more there are. The newest change of each edge carries the call that keeps
    the row, which lives in `namespace`, resting on it."""
    flat = sorted(
        ((n, c) for n in notes.notes for c in n.changes),
        key=lambda nc: nc[1].changed_at,
        reverse=True,
    )
    called: set[tuple[str, str]] = set()
    entries = []
    for n, c in flat[:GET_CHANGES]:
        edge = (n.edge.to_key, n.edge.relation)
        call = None if edge in called else keep_call(keep_args(namespace, n))
        called.add(edge)
        entries.append(change_entry(n, c, notes.others, call))
    return entries, max(0, len(flat) - GET_CHANGES)


def upstream_flag(notes: RowNotes) -> UpstreamFlag | None:
    """A search hit's newest upstream change, and how many other upstreams changed."""
    found = [c for n in notes.notes for c in n.changes]
    if not found:
        return None
    newest = max(found, key=lambda c: c.changed_at)
    others = {c.edge.to_key for c in found} - {newest.edge.to_key}
    return UpstreamFlag(
        key=newest.edge.to_key,
        change=newest.kind,
        changed_at=newest.changed_at,
        more=len(others),
    )


class RowUpstream(NamedTuple):
    """What a single-row read serves of the row's upstream: its changes, newest first,
    how many more there are, and its state, which its use guidance reads as a search
    hit's does (`not_applicable` with no watched edge)."""

    changes: list[UpstreamChange]
    more: int
    state: str = "not_applicable"


async def upstream_changes(org: str, row: MemoryRow, *, scope: ReadFilters, op: str) -> RowUpstream:
    """The upstream changes `memory.get` lists for the row it serves, how many more there
    are, and the row's state; none for a row with no watched edge. The keep calls name the
    row's target, which holds its edges."""
    ref = RowRef(row.namespace, row.agent, row.user_id, row.session_id, row.memory_key)
    found = await notes_for_rows(org, [ref], scope=scope, with_others=True, op=op)
    notes = found.get(ref)
    return (
        RowUpstream(*change_entries(notes, ref.under_target().namespace), notes.state)
        if notes
        else RowUpstream([], 0)
    )


async def row_flags(
    org: str, rows: Sequence[Mapping[str, Any]], *, op: str
) -> list[tuple[str, UpstreamFlag | None]]:
    """For each row read as a mapping (its `namespace`, writer identity and
    `memory_key`), its upstream state, `not_applicable` with no watched edge, and its
    newest upstream change, read in the request's scope."""
    refs = [
        RowRef(
            str(r.get("namespace") or ""),
            str(r.get("agent") or ""),
            str(r.get("user_id") or ""),
            str(r.get("session_id") or ""),
            str(r.get("memory_key") or ""),
        )
        for r in rows
    ]
    found = await notes_for_rows(
        org, [r for r in refs if r.memory_key], scope=request_scope(), op=op
    )
    return [
        (notes.state, upstream_flag(notes)) if (notes := found.get(r)) else ("not_applicable", None)
        for r in refs
    ]
