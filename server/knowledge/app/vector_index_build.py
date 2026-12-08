"""The build of a namespace's document vector index: what one pass decides and does.

Writes keep an index complete from the moment a namespace's method is `hnsw`. The
build copies what was there before, waits until ClickHouse's merges have built the
graphs, checks the result on the namespace's own vectors, and drops the partitions
when the index is turned off, erased or stale. It is the only writer of the `build`
slot, and a `ready` row it wrote in the last ten minutes is the one thing that says an
index is whole: a pass that cannot read the fleet, the state or the parts writes none.

Every decision is made from rows: the state table, the `build` row's `detail` (the
phase, the cursor, the counts) and ClickHouse's own clock, which computes every age.
Nothing is kept between passes, so another process continues a build where the row
says it is. Two passes that overlap are harmless: the fill copies only rows the index
lacks, a partition drop of an empty partition does nothing, and a row two fills both
inserted fails the uniqueness check, which starts the build again.

A namespace's turn, by its `build` row:

- none, `off`, or one that names another reset, model or width: begin. The build
  writes `building`, waits until no earlier fill statement can still commit, drops
  the namespace's partitions, copies its live chunks in batches along `source_uri`,
  walks them again once every writer writes index rows, until a walk copies nothing,
  waits for the graphs, then checks: every key once, the graphs inside ClickHouse's
  index cache, recall against the exact scan.
- `ready`: verify. A process below the migration that beat since the stamp starts
  the build again once it is gone. A stamp older than ten minutes goes back to the
  catch-up walk and the checks, and a recall under the floor there, in an index that
  holds dead rows, starts the build again instead of failing it. Otherwise the pass
  reads the parts, runs one candidate read, which keeps the graph loaded, and writes
  the row again. Hourly it also audits: chunks the index lacks are copied and
  counted, and dead rows past their bound start the build again.
- `failed`: nothing, until a newer reset.

A reset whose partition drop is still to come belongs to an erasure: the build waits
for the erasure's second reset.
"""

from __future__ import annotations

import json
import logging
import time
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

from server.core import instances
from server.core.ch import get_client, own_write_reads, write_limit_s
from server.core.error_summary import error_summary
from server.core.logging_config import log_value
from server.embedding import get_embedder
from server.erasure.app import saga_steps
from server.knowledge.app import vector_index_state
from server.knowledge.domain import vector_index as vi
from server.knowledge.domain.vector_index import IndexState
from server.knowledge.store import vector_index as repo
from server.workers import pass_context

log = logging.getLogger(__name__)

WORKER = "knowledge_vector_index"
_ACTOR = "process:knowledge-vector-index"
# No batch, check or audit starts after this long in a pass.
# not a setting: the pass deadline is derived from it.
PASS_BUDGET_SECONDS = 100.0
# The statements a turn started inside the budget end inside this: a fill and a count
# run two minutes each at most, and a recall check a few seconds per million chunks.
MAX_PASS_SECONDS = PASS_BUDGET_SECONDS + 500.0
_CURSOR = "cursor"
_INSERTED = "inserted"
# The times of a `build` row's `detail`, each written by ClickHouse from its own clock.
_TIMES = (vi.FILL_STARTED_AT, *vi.BUILD_TIMES)


@dataclass
class Pass:
    """What one pass read once, for every namespace's turn."""

    # The serving document model and the width the table's index is declared for.
    model: str
    width: int
    # Milliseconds since the newest beat of a process below the migration, and whether
    # one of them is live.
    below_age_ms: int
    below_live: bool
    # The graph bytes of every ready index, by (org, namespace), as last recorded.
    ready_graphs: dict[tuple[str, str], int] = field(default_factory=dict)
    started: float = field(default_factory=lambda: time.monotonic())

    def spent(self) -> bool:
        """Whether the pass's budget is used up; raises when the pass was stopped."""
        pass_context.check_stop()
        return time.monotonic() - self.started > PASS_BUDGET_SECONDS


def whole_after_ms() -> int:
    """How long after a method row changes, or a partition is dropped, every chunk
    write that started before it has ended: the state cache period plus a write's time
    limit. A chunk written inside it can lack its index row."""
    return int((vi.STATE_CACHE_SECONDS + write_limit_s()) * 1000)


async def read_pass(states: Sequence[IndexState]) -> Pass:
    """The pass's own reads: the fleet, the serving model and the declared width.
    Raises when one cannot be read, so the pass writes no stamp."""
    below_age_ms, below_live = await instances.read_below(get_client(), vi.VECTOR_INDEX_MIGRATION)
    return Pass(
        model=get_embedder().model_name,
        width=await repo.declared_width(),
        below_age_ms=below_age_ms,
        below_live=below_live,
        ready_graphs={
            (s.org, s.namespace): int(s.detail.get("graph_bytes") or 0)
            for s in states
            if s.method == vi.HNSW and s.build == vi.READY
        },
    )


class _Turn:
    """One namespace's turn: the `detail` it is changing and the times ClickHouse is to
    stamp into it with the next write."""

    def __init__(self, state: IndexState, env: Pass) -> None:
        self.state, self.env = state, env
        # The times stay in the row: the statement that writes it carries them over.
        self.detail: dict[str, Any] = {k: v for k, v in state.detail.items() if k not in _TIMES}
        self.stamps: list[str] = []
        self.keep: tuple[str, ...] = _TIMES
        # The build began in this turn: the ages the state read holds are another's.
        self.fresh = False

    @property
    def scope(self) -> tuple[str, str]:
        return self.state.org, self.state.namespace

    async def write(self, value: str, *stamp: str) -> str:
        """Write the `build` row; `value` back, as the turn's outcome."""
        if value != vi.READY:
            # Only a ready index's graphs are read: one that is being built again, or
            # failed, takes no room in the cache from the turns that follow in this pass.
            self.env.ready_graphs.pop(self.scope, None)
        await repo.write_build(
            *self.scope,
            value,
            detail=json.dumps(self.detail, sort_keys=True),
            keep=self.keep,
            stamp=[*self.stamps, *stamp],
            actor=_ACTOR,
        )
        self.stamps, self.keep = [], _TIMES
        return value

    async def begin(self) -> str:
        """Start the build again from an empty partition. Of the held row's times only
        the last fill start is kept: the drop waits it out."""
        self.detail = {
            "reset": self.state.reset,
            "model": self.env.model,
            "width": self.env.width,
            "phase": vi.PHASE_DROP,
        }
        self.keep, self.fresh = (vi.FILL_STARTED_AT,), True
        await self.write(vi.BUILDING, vi.STARTED_AT)
        return await _build(self)

    async def still_asked(self) -> bool:
        """Whether the state, read now, still asks for this build: the method is
        `hnsw` and the newest reset is the one the build names, with no erasure's drop
        to come."""
        with own_write_reads():
            now = await repo.build_state(*self.scope)
        return (
            now.method == vi.HNSW
            and now.reset == self.detail.get("reset")
            and not now.reset_pending
        )


async def advance(state: IndexState, env: Pass) -> str:
    """One turn of a namespace whose method is `hnsw`; what it left the build as, or
    `waiting` when it wrote nothing."""
    if state.reset_pending or env.below_live or not env.width:
        # An erasure's drop is to come, a process that writes no index row is live, or
        # the table declares no index: no build and no stamp.
        return "waiting"
    turn = _Turn(state, env)
    if state.build not in (vi.BUILDING, vi.READY, vi.FAILED) or (
        state.detail.get("reset") != state.reset
    ):
        return await turn.begin()
    if state.build == vi.FAILED:
        return vi.FAILED
    ready = state.build == vi.READY
    begun_ms = state.build_age_ms if ready else state.ages_ms.get(vi.STARTED_AT, 0)
    if not state.names(model=env.model, width=env.width) or env.below_age_ms < begun_ms:
        # Another model or width serves, or a process below the migration beat since:
        # it may have written chunks with no index row and erased without the drop.
        return await turn.begin()
    if ready and state.build_age_ms <= vi.STAMP_FRESH_SECONDS * 1000:
        return await _verify(turn)
    if ready:
        # Nobody vouched for the index for ten minutes: catch up before anything else.
        turn.detail.update({"phase": vi.PHASE_CATCH_UP, _CURSOR: "", _INSERTED: 0})
    return await _build(turn)


async def _walk(turn: _Turn, value: str) -> bool | None:
    """Copy the chunks the index lacks, in batches along `source_uri` from the cursor
    in the turn's detail. True when the walk reached the end, False when the pass's
    budget ran out first, None when the state stopped asking for this build. A batch
    that lacks nothing issues no insert. Before each fill statement the state is read
    again and the row is written with the cursor and the fill start; what the
    statement copies is added to the detail's count. One statement copies at most a
    batch of rows, so a batch that lacks more, because one address holds more chunks
    than a batch, is walked again before the cursor moves."""
    env, d = turn.env, turn.detail
    org, namespace = turn.scope
    while not env.spent():
        after = str(d.get(_CURSOR) or "")
        upto, last = await repo.batch_end(
            org, namespace, model=env.model, after=after, rows=vi.FILL_BATCH_ROWS
        )
        if not upto:
            return True
        span: dict[str, Any] = {"model": env.model, "dim": env.width, "after": after, "upto": upto}
        lacking = await repo.missing(org, namespace, **span)
        if lacking:
            if not await turn.still_asked():
                return None
            await turn.write(value, vi.FILL_STARTED_AT)
            await repo.fill(org, namespace, rows=vi.FILL_BATCH_ROWS, **span)
            d[_INSERTED] = int(d.get(_INSERTED) or 0) + min(lacking, vi.FILL_BATCH_ROWS)
            if lacking > vi.FILL_BATCH_ROWS:
                continue
        d[_CURSOR] = upto
        if last:
            return True
    return False


async def _build(turn: _Turn) -> str:
    """Take a `building` build as far as this pass can; what it left the build as."""
    d, state = turn.detail, turn.state
    org, namespace = turn.scope
    dropped_ms = state.ages_ms.get(vi.DROPPED_AT)
    if d.get("phase") == vi.PHASE_DROP:
        if await vector_index_state.fill_wait_seconds(org, [namespace]) > 0:
            return "waiting"  # a fill statement that read a chunk may still commit
        await saga_steps.drop_chunk_vectors_of_build(org, namespace)
        d.update({"phase": vi.PHASE_FILL, _CURSOR: ""})
        turn.stamps.append(vi.DROPPED_AT)
        dropped_ms = 0
    if d.get("phase") == vi.PHASE_FILL:
        done = await _walk(turn, vi.BUILDING)
        if done is None:
            return "waiting"
        if not done:
            return await turn.write(vi.BUILDING)
        d.update({"phase": vi.PHASE_CATCH_UP, _CURSOR: "", _INSERTED: 0})
    if d.get("phase") == vi.PHASE_CATCH_UP:
        if min(state.method_age_ms, dropped_ms or 0) < whole_after_ms():
            return await turn.write(vi.BUILDING)  # a write may still skip its index row
        done = await _walk(turn, vi.BUILDING)
        if done is None:
            return "waiting"
        if not done or d.get(_INSERTED):
            # Out of budget, or the walk copied something: walk again from the start.
            d.update({_CURSOR: "", _INSERTED: 0} if done else {})
            return await turn.write(vi.BUILDING)
        d.update({"phase": vi.PHASE_SETTLE, _CURSOR: ""})
    return await _settle(turn)


def _worn(turn: _Turn, counts: dict[str, int]) -> bool:
    """Whether the index is to be built again from an empty partition: it holds a key
    twice (two fills inserted one row), or its dead rows, the rows whose chunk is no
    longer live, passed their bound: a share of the partition, or any at all in a
    build that has been ready for seven days."""
    ready_ms = 0 if turn.fresh else turn.state.ages_ms.get(vi.READY_AT, 0)
    return (
        counts["n"] != counts["keys"]
        or counts["dead"] > vi.DEAD_ROWS_SHARE * counts["n"]
        or bool(counts["dead"] and ready_ms > vi.DEAD_ROWS_SECONDS * 1000)
    )


async def _settle(turn: _Turn) -> str:
    """Wait for ClickHouse's merges to build the graphs, then check the index and call
    it ready, failed, or one to build again."""
    env, d = turn.env, turn.detail
    org, namespace = turn.scope
    parts = await repo.parts(org, namespace, model=env.model)
    d.update(rows=parts["n"], estimate=parts["estimate"], graph_bytes=parts["graph_bytes"])
    if parts["estimate"] >= vi.RESCORING_BOUND_ROWS or env.spent():
        return await turn.write(vi.BUILDING)
    counts = await repo.counts(org, namespace, model=env.model)
    if _worn(turn, counts):
        return await turn.begin()
    graphs = parts["graph_bytes"] + sum(
        size for scope, size in env.ready_graphs.items() if scope != turn.scope
    )
    cache = await repo.index_cache_bytes()
    if graphs > vi.INDEX_CACHE_SHARE * cache:
        # A graph larger than the cache is loaded again by every read, silently.
        d.update(reason=vi.CACHE_TOO_SMALL, graph_bytes=graphs, cache_bytes=cache)
        return await turn.write(vi.FAILED)
    checked = await _recall(turn)
    d["checked_recall"] = checked
    if checked < vi.RECALL_FLOOR:
        if counts["dead"] and not turn.fresh and vi.READY_AT in turn.state.ages_ms:
            # A dead row takes a candidate from a live one, and enough of them near a
            # sampled vector leave its live neighbours out. That is the index's wear, not
            # its graph: an index that has been ready is built again from the live
            # chunks, and the check of that build decides.
            return await turn.begin()
        d["reason"] = vi.RECALL_CHECK_FAILED
        return await turn.write(vi.FAILED)
    d.update(missing=0, dead=counts["dead"])
    for key in ("phase", _CURSOR, _INSERTED):
        d.pop(key, None)
    env.ready_graphs[turn.scope] = parts["graph_bytes"]
    # A build that only caught up keeps the time it was first ready.
    first = (vi.READY_AT,) if turn.fresh or vi.READY_AT not in turn.state.ages_ms else ()
    return await turn.write(vi.READY, vi.AUDITED_AT, *first)


async def _candidates(turn: _Turn, vector: Sequence[float]) -> list[dict[str, Any]]:
    return await repo.candidates(
        turn.state.org,
        [turn.state.namespace],
        model=turn.env.model,
        vector=vector,
        count=vi.CANDIDATE_COUNT,
        candidate_list=vi.SEARCH_CANDIDATE_LIST,
        seconds=vi.VERIFY_READ_SECONDS,
    )


async def _recall(turn: _Turn) -> float:
    """Recall@10 of the index on the namespace's own vectors: each sampled vector's
    nearest keys among its candidates against the exact scan of `loom.chunks`, the
    vector's own chunk left out of both. A search takes spare keys beyond its page,
    which the rows whose chunk is gone use up, so an exact neighbour is found when it
    is among them."""
    env = turn.env
    org, namespace = turn.scope
    found: list[list[tuple[str, int, int]]] = []
    exact: list[list[tuple[str, int, int]]] = []
    for row in await repo.sample(org, namespace, model=env.model, vectors=vi.RECALL_SAMPLE_VECTORS):
        own = (str(row["source_uri"]), int(row["chunk_idx"]), int(row["doc_version"]))
        found.append(
            await repo.nearest_keys(
                org,
                namespace,
                model=env.model,
                vector=row["embedding"],
                count=vi.CANDIDATE_COUNT,
                candidate_list=vi.SEARCH_CANDIDATE_LIST,
                seconds=vi.VERIFY_READ_SECONDS,
                but=own,
                keys=vi.RECALL_NEIGHBOURS + vi.CANDIDATE_SPARE_KEYS,
            )
        )
        exact.append(
            await repo.exact_neighbours(
                org,
                namespace,
                model=env.model,
                dim=env.width,
                vector=row["embedding"],
                but=own,
                count=vi.RECALL_NEIGHBOURS,
            )
        )
    return vi.recall(found, exact)


async def _verify(turn: _Turn) -> str:
    """Vouch for a ready index again: read its parts, run one candidate read with a
    stored vector, audit it when an hour has passed, and write the row. That write is
    the stamp a search checks."""
    env, d, state = turn.env, turn.detail, turn.state
    org, namespace = turn.scope
    parts = await repo.parts(org, namespace, model=env.model)
    d.update(rows=parts["n"], estimate=parts["estimate"], graph_bytes=parts["graph_bytes"])
    env.ready_graphs[turn.scope] = parts["graph_bytes"]
    for row in await repo.sample(org, namespace, model=env.model, vectors=1):
        await _candidates(turn, row["embedding"])
    audited_ms = state.ages_ms.get(vi.AUDITED_AT)
    if _CURSOR in d or audited_ms is None or audited_ms >= vi.AUDIT_SECONDS * 1000:
        done = await _walk(turn, vi.READY)
        if done is None:
            return "waiting"
        if done:
            counts = await repo.counts(org, namespace, model=env.model)
            if _worn(turn, counts):
                return await turn.begin()
            d.update(missing=int(d.pop(_INSERTED, 0) or 0), dead=counts["dead"])
            d.pop(_CURSOR, None)
            turn.stamps.append(vi.AUDITED_AT)
    return await turn.write(vi.READY)


async def turn_off(state: IndexState) -> str:
    """Drop the partitions of a namespace whose method is `brute_force` and write
    `off`, once every writer has read the method and no fill statement can still
    commit."""
    if state.method_age_ms < whole_after_ms():
        return "waiting"
    if await vector_index_state.fill_wait_seconds(state.org, [state.namespace]) > 0:
        return "waiting"
    await saga_steps.drop_chunk_vectors_of_build(state.org, state.namespace)
    await repo.write_build(state.org, state.namespace, vi.OFF, detail="{}", actor=_ACTOR)
    return vi.OFF


async def sweep(states: Sequence[IndexState]) -> int:
    """Drop the partitions of every namespace that holds index rows and no `method`
    row, and delete a `build` row that has none beside it: what an erasure of the
    namespace's state left behind a build. How many namespaces it cleared."""
    swept = 0
    for org, namespace in await repo.orphans():
        await saga_steps.drop_chunk_vectors_of_build(org, namespace)
        swept += 1
    for state in states:
        if state.build and not state.method:
            await saga_steps.delete_chunk_vector_build_row(state.org, state.namespace)
            swept += 1
    return swept


def _sweep_due() -> bool:
    """Whether an hour has passed since the sweep the worker's cursor names. The
    cursor is the pass row's, so another process reads it; the hour is this process's
    clock, which only paces a drop that is safe at any time."""
    try:
        return time.time() - float(pass_context.resume_cursor() or 0) >= vi.AUDIT_SECONDS
    except ValueError:
        return True


async def run_once() -> dict[str, int]:
    """One pass over every namespace that holds a state row. With no namespace whose
    method is `hnsw`, and none turned off since its last build, it is the state read
    alone, and hourly the read of the index table's partitions."""
    with own_write_reads():
        states = await repo.build_states()
    outcome: Counter[str] = Counter()
    indexed = [s for s in states if s.method == vi.HNSW]
    env = await read_pass(states) if indexed else None
    # Ready indexes first: vouching is a few small statements, and a search stops
    # trusting an index whose stamp is ten minutes old.
    for state in sorted(indexed, key=lambda s: s.build != vi.READY):
        assert env is not None
        try:
            outcome[await advance(state, env)] += 1
        except Exception as e:  # noqa: BLE001 — one namespace's failure must not cost the others their stamp
            pass_context.note_failure(e, "vector index build")
            log.warning(
                "vector index build: %s/%s stays as it is: %s",
                log_value(state.org),
                log_value(state.namespace),
                error_summary(e),
            )
            outcome["errors"] += 1
    for state in states:
        if state.method == vi.BRUTE_FORCE and state.build != vi.OFF:
            outcome[await turn_off(state)] += 1
    if _sweep_due():
        outcome["swept"] += await sweep(states)
        pass_context.set_cursor(str(int(time.time())))
    else:
        pass_context.set_cursor(pass_context.resume_cursor())
    return dict(outcome)
