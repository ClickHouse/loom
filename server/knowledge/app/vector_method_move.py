"""The check of a document namespace's move to a scan or to clusters: the method it
moves from serves until the recall@10 of the method it moves to, on the namespace's own
vectors, reaches the floor (`vi.RECALL_FLOOR_METHOD`).

`methods.switch` writes the move as the namespace's `build` row, `queued`, naming the
method under `method` and what serves meanwhile under `serving`, with the figures of
the graph it moves from when one serves (`domain.move_of`, `domain.kept_graph`). One
turn per namespace and pass, after the graph turns over the same state read
(`build.Plane.after_pass`), which vouch for that graph meanwhile (`build.advance`):

- `exact` reads every vector at full precision: its recall is 1, and the move is
  `ready` at once.
- `codes_first`: recall@10 of the copy read codes first, as a search of the copy reads
  it (`copy_repo.candidates`), against the exact neighbours of
  `vi.RECALL_SAMPLE_VECTORS` stored vectors of the copy.
- `ivf`: recall@10 of the read the namespace's searches take once `ivf` serves, on the
  same sample: through the clusters of the generation its `generation` row names, at
  the probes and the codes multiplier that generation recorded, as the `ivf` build's
  check reads them (`vector_ivf_build.read_candidates`); with none, the whole copy as
  one cluster.

At the floor the row is `ready` with the target serving and the recall, audited as
`vector_index.method_serving`: searches move to it, and the graph build drops the old
graph's partitions and writes `off` once no search reads them (`build.end_move`); an
`ivf` build begins after that. Below the floor it is `failed` with the reason
`recall_check_failed`, counted under the copy table for `LoomVectorBuildFailed`, and
audited as `vector_index.build_failed`: the method it moves from keeps serving until
the scope is set again, but a graph only for an audit period from the move's start,
the scan after it (`build.advance`), and its partitions are then dropped
(`build.end_move`). A check the pass's budget cut is written `verifying`, with its
sample and the exact neighbours scanned so far (`vector_ivf_build.recall_reference`),
and goes on in the next pass.

Each turn reads the namespace's state again first, and checks nothing for a row that
is no longer a move still to check, for a `method` row that configures another method,
or while an erasure's drop is to come.
"""

from __future__ import annotations

import json
import logging
import time
from collections import Counter
from collections.abc import Awaitable, Callable, Sequence
from typing import Any, Final

from server.core import org_registry
from server.core.ch import own_write_reads, set_query_tag
from server.core.error_summary import error_summary
from server.core.logging_config import log_value
from server.core.vectors.index import build, methods
from server.core.vectors.index import domain as vi
from server.core.vectors.index import state as index_state
from server.core.vectors.index.domain import IndexState
from server.embedding import get_embedder
from server.knowledge.app import ivf_routers, vector_ivf_build, vector_ivf_maintenance
from server.knowledge.domain.vector_index import DOCUMENT_INDEX
from server.knowledge.store import vector_copy as copy_repo
from server.observability import audit
from server.settings import settings
from server.workers import pass_context

log = logging.getLogger(__name__)

QUERY_TAG: Final = "worker.knowledge_vector_index.move"
# The values of a move's `build` row its check takes a turn for: queued, or cut by a
# pass's budget.
_CHECKED: Final = frozenset({vi.QUEUED, vi.VERIFYING})
# The times of a `build` row's `detail`, which the state store writes: a write keeps
# them as the row holds them.
_TIMES: Final = (vi.FILL_STARTED_AT, *vi.BUILD_TIMES)

# A copy read of one query vector: the candidates nearest it.
Read = Callable[[Sequence[float]], Awaitable[list[dict[str, Any]]]]


def checked(state: IndexState) -> bool:
    """Whether the namespace's `build` row is a move whose check is still to run: queued
    or cut, to the method its `method` row configures (`IndexState.move`,
    `methods.configured`), a cleared override's class default included."""
    move = state.move()
    if move is None or state.build not in _CHECKED:
        return False
    return methods.configured(state.method or "", "documents") == move.target


async def run_once(after: build.AfterPass) -> dict[str, int]:
    """One pass over every document namespace whose move is still to check (`checked`),
    of the orgs that take work, over the state the graph pass read, inside the budget
    of the worker's pass, ahead of the `ivf` builds and the upkeep. Its outcomes are
    named `move.<outcome>`; with no such namespace it reads nothing."""
    build.seed_reasons(vector_ivf_build.COPY_TABLE_NAME, (vi.RECALL_CHECK_FAILED,))
    asked = [s for s in after.states if checked(s)]
    if not asked:
        return {}
    set_query_tag(QUERY_TAG)
    model = get_embedder().model_name
    deadline = after.started + build.PASS_BUDGET_SECONDS - vector_ivf_maintenance.UPKEEP_SECONDS

    def spent() -> bool:
        pass_context.check_stop()
        return time.monotonic() > deadline

    outcome: Counter[str] = Counter()
    for state in asked:
        if not org_registry.takes_work(state.org, after.refused):
            continue
        try:
            outcome[f"move.{await turn(state, model=model, spent=spent)}"] += 1
        except Exception as e:  # noqa: BLE001 — one namespace's failure must not cost the others their check
            pass_context.note_failure(e, "vector method move")
            log.warning(
                "vector method move: %s/%s stays as it is: %s",
                log_value(state.org),
                log_value(state.namespace),
                error_summary(e),
            )
            outcome["move.errors"] += 1
    return dict(outcome)


async def turn(state: IndexState, *, model: str, spent: Callable[[], bool]) -> str:
    """Check the namespace's move, read again now, of the serving `model`: what it left
    the row as, or `waiting` when it wrote nothing."""
    org, namespace = state.org, state.namespace
    with own_write_reads():
        now = await index_state.build_state(DOCUMENT_INDEX, org, namespace)
    move = now.move()
    if move is None or not checked(now) or now.reset_pending:
        return "waiting"
    detail = {k: v for k, v in now.detail.items() if k not in _TIMES}
    if move.target == vi.EXACT:
        recall = 1.0
    else:
        if spent():
            return "waiting"
        reference = await vector_ivf_build.recall_reference(
            org,
            namespace,
            model=model,
            detail=detail,
            rows=await copy_repo.chunk_rows(org, namespace, model=model),
            seed=vi.stamp_ms(now.detail.get(vi.STARTED_AT)) or 0,
            spent=spent,
        )
        if reference is None:
            await _write(now, vi.VERIFYING, detail)
            return vi.VERIFYING
        # Searches route by a generation only for a `method` row that names `ivf`.
        routed = now.method == vi.IVF
        read = await _read(org, namespace, move.target, model=model, routed=routed)
        recall, _strict = await vector_ivf_build.recall_of(*reference, read)
    detail.pop(vector_ivf_build.RECALL_REFERENCE, None)
    detail["recall"] = recall
    if recall >= vi.RECALL_FLOOR_METHOD:
        return await _serve(now, move, detail)
    return await _fail(now, move, detail)


async def _read(org: str, namespace: str, target: str, *, model: str, routed: bool) -> Read:
    """The copy read a search of the namespace takes once `target` serves: codes first
    over the whole copy, or, `routed`, through the clusters of the generation the
    `generation` row names now, at that generation's probes and multiplier (the
    settings' at least), as a search reads them; with none, the whole copy as one
    cluster at the settings' multiplier."""
    count, seconds = vi.CANDIDATE_COUNT, copy_repo.FILL_SECONDS
    cents = None
    if target == vi.IVF and routed:
        rows = await index_state.read_slots(
            DOCUMENT_INDEX, [methods.GENERATION_SLOT], org=org, namespace=namespace
        )
        value = str((rows[0] if rows else {}).get("value") or "")
        if methods.generation_of(value):
            cents = await ivf_routers.load_generation(org, namespace, model, value)
    if cents is not None:
        held = cents
        probes = max(settings.vector_ivf_probes, held.probes)
        multiplier = max(settings.vector_ivf_codes_multiplier, held.codes_multiplier)

        async def clustered(vector: Sequence[float]) -> list[dict[str, Any]]:
            return await vector_ivf_build.read_candidates(
                org,
                namespace,
                held,
                model=model,
                vector=vector,
                count=count,
                probes=probes,
                multiplier=multiplier,
            )

        return clustered
    one = settings.vector_ivf_codes_multiplier if target == vi.IVF else None

    async def whole(vector: Sequence[float]) -> list[dict[str, Any]]:
        return await copy_repo.candidates(
            org,
            [namespace],
            model=model,
            vector=vector,
            count=count,
            seconds=seconds,
            multiplier=one,
        )

    return whole


async def _serve(state: IndexState, move: vi.Move, detail: dict[str, Any]) -> str:
    """Write the move `ready` with its target serving, and audit it."""
    detail[vi.SERVING] = move.target
    detail.pop("reason", None)
    await _write(state, vi.READY, detail, vi.READY_AT)
    log.info(
        "vector method move %s/%s: %s serves after %s, recall %s",
        log_value(state.org),
        log_value(state.namespace),
        move.target,
        move.serving,
        detail["recall"],
    )
    await audit.emit(
        build.METHOD_SERVING_EVENT,
        org=state.org,
        namespace=state.namespace,
        actor=DOCUMENT_INDEX.actor,
        subject={
            "index": DOCUMENT_INDEX.index_name,
            "method": move.target,
            "recall": detail["recall"],
            "moved_from": move.serving,
        },
    )
    return vi.READY


async def _fail(state: IndexState, move: vi.Move, detail: dict[str, Any]) -> str:
    """Write the move `failed` below the floor, the method it moves from still serving,
    count it under the copy table and audit it, naming what serves as the status does."""
    serving = move.serving
    if serving == vi.BRUTE_FORCE:
        serving = methods.class_scan("documents")
    detail["reason"] = vi.RECALL_CHECK_FAILED
    await _write(state, vi.FAILED, detail)
    build.record_failed(vector_ivf_build.COPY_TABLE_NAME, vi.RECALL_CHECK_FAILED)
    log.warning(
        "vector method move %s/%s to %s failed: recall %s; %s keeps serving",
        log_value(state.org),
        log_value(state.namespace),
        move.target,
        detail["recall"],
        serving,
    )
    await audit.emit(
        build.BUILD_FAILED_EVENT,
        org=state.org,
        namespace=state.namespace,
        actor=DOCUMENT_INDEX.actor,
        subject={
            "index": DOCUMENT_INDEX.index_name,
            "method": move.target,
            "reason": vi.RECALL_CHECK_FAILED,
            "recall": detail["recall"],
            "serving": serving,
        },
    )
    return vi.FAILED


async def _write(state: IndexState, value: str, detail: dict[str, Any], *stamp: str) -> None:
    """Write the namespace's `build` row as `value` with `detail`, its times kept, unless
    the pass was stopped."""
    pass_context.check_stop()
    await index_state.write_build(
        DOCUMENT_INDEX,
        state.org,
        state.namespace,
        value,
        detail=json.dumps(detail, sort_keys=True),
        keep=_TIMES,
        stamp=list(stamp),
        actor=DOCUMENT_INDEX.actor,
    )
