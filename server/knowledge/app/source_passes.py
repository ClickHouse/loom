"""The pass records of document sources (`loom.knowledge_source_passes`) and what
`knowledge.source.list`, `knowledge.source.inspect` and `knowledge.catalog` answer of them:
each source's listing progress and its last good passes
(docs/features/knowledge.md, Coverage: passes and backfill progress).

A pass is recorded once its turn's leases are released, so a slow insert holds no lease,
and only once every live replica runs the migration that makes the table: an erasure on
an older build would leave the rows it does not know of. A record that fails is counted
and dropped; the sync state the turn wrote stands without it.

A source whose counts not every reader of its namespace may see (any but a shared
namespace source and one assigned to a worker subject with namespace access:
`source_passes.counts_shown`) shows a platform admin whose request is not narrowed to
an audience everything: its listing, the passes recorded in its mirror and their rate.
Anyone else, a platform admin's narrowed request included, is shown of its progress only
the documents they may read, which `knowledge.catalog` counts and `knowledge.source.list`
and `knowledge.source.inspect` leave null. A source's last good passes go only to a
caller shown its sync block, which says when it synced and why, and of them only their
codes and times where its counts are not shown."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Container, Mapping, Sequence
from contextlib import nullcontext
from dataclasses import asdict, dataclass, field
from datetime import timedelta
from typing import Any

from server.auth import machines
from server.core import request_work
from server.core.ch import query_tag
from server.core.datetimes import iso_seconds, utc_now
from server.core.diagnostics import private_work
from server.knowledge.api.models_source_progress import (
    GOOD_WINDOW_DAYS,
    KnowledgeSourcePass,
    KnowledgeSourceProgress,
)
from server.knowledge.domain import source_passes as passes
from server.knowledge.domain.sources import KnowledgeSource, is_assigned, json_object
from server.knowledge.store import source_passes as store
from server.knowledge.store import sources as source_store
from server.observability import degradations, metrics

log = logging.getLogger(__name__)

# The window `rate_per_hour` sums the written documents of.
RATE_WINDOW = timedelta(hours=1)
# The window a last good pass is read from: of a source that syncs many times a day, the
# whole kept history is thousands of passes.
GOOD_WINDOW = timedelta(days=GOOD_WINDOW_DAYS)


async def record(records: Sequence[passes.PassRecord]) -> None:
    """Insert `records`, once every live replica runs the passes migration. Never raises."""
    if not records:
        return
    try:
        with query_tag("knowledge.source_passes.record"):
            if not await machines.fleet_at_cached(store.PASSES_MIGRATION):
                metrics.record_source_pass_records("waiting", len(records))
                return
            await store.insert(records)
        metrics.record_source_pass_records("written", len(records))
    except Exception as e:  # noqa: BLE001 — a pass's record must not fail the turn it records
        log.warning("source pass records: insert failed: %s", type(e).__name__)
        metrics.record_source_pass_records("failed", len(records))


@dataclass(slots=True)
class Coverage:
    """One source's `progress` and `last_good_pass`, as one caller is shown them."""

    progress: KnowledgeSourceProgress
    last_good_pass: list[KnowledgeSourcePass] = field(default_factory=list)


def _good(row: Mapping[str, Any], shown: bool) -> KnowledgeSourcePass:
    """A last good pass from its row; with its counts only when they are `shown`."""
    counts = {
        k: int(row[k]) if shown else 0
        for k in ("listed", "written", "unchanged", "retired", "failed", "withheld")
    }
    return KnowledgeSourcePass(
        engine=str(row["engine"]),
        pass_id=str(row["pass_id"]),
        trigger=str(row["trigger"]),
        full=bool(row["full"]),
        started_at=iso_seconds(row["started_at"]),
        ended_at=iso_seconds(row["last_ended_at"]),
        **counts,
    )


@dataclass(frozen=True, slots=True)
class MirrorSide:
    """What a request read of its namespace's mirror (`mirror_side`), once for every
    answer that needs it: the live mirror ('' for none) and, by source id, the sync state
    each source whose listing lives there keeps there (`source_sync.mirror_state`).
    `failed`: the read failed, and nothing of the mirror is known."""

    mirror: str = ""
    states: Mapping[str, dict[str, Any]] = field(default_factory=dict)
    failed: bool = False


async def mirror_side(
    org: str, namespace: str, srcs: Sequence[KnowledgeSource], *, mirror_figures_shown: bool
) -> MirrorSide:
    """The mirror side of `srcs`, the namespace's sources: read only for a caller shown a
    mirror's figures (`coverage`), and only when one of them keeps its copies there
    (`copies_in_mirror`); empty with no mirror and for an unbound direct call. A failed
    read is noted as `mirror_unread`."""
    from server.knowledge.app import mirrors  # it reaches the sync modules

    if not mirror_figures_shown or not any(passes.copies_in_mirror(s) for s in srcs):
        return MirrorSide()
    try:
        mirror = await mirrors.live_mirror(org, namespace)
        if not mirror:
            return MirrorSide()
        if not request_work.mark_mirrored():
            return MirrorSide()  # an unbound direct call reads no mirror
        listed = [s for s in srcs if passes.listing_in_mirror(s)]
        with private_work():
            states = (
                await source_store.read_states(
                    org, mirror, {s.source_id: s.source_id for s in listed}
                )
                if listed
                else {}
            )
    except Exception as e:  # noqa: BLE001 — a failed mirror read leaves the mirror's figures out
        degradations.partial("knowledge", "mirror_unread", e)
        return MirrorSide(failed=True)
    return MirrorSide(
        mirror, {sid: json_object(row.get("detail", "")) for sid, row in states.items()}
    )


async def coverage(
    org: str,
    namespace: str,
    srcs: Sequence[KnowledgeSource],
    details: Mapping[str, Mapping[str, Any]],
    *,
    mirror_figures_shown: bool,
    op: str,
    sync_block_shown: Container[str],
    admitted: Mapping[str, int | None] | None = None,
    side: MirrorSide | None = None,
) -> dict[str, Coverage]:
    """{name: Coverage} of `srcs`, the namespace's, from their sync states `details` (by
    name), for a caller shown the figures of copies only some readers of the namespace
    may read (`mirror_figures_shown`: a platform admin whose request is not narrowed to an
    audience, which reads as that audience) or not. Only the sources `sync_block_shown`
    names, whose sync block the caller is shown, answer their last good passes (of the
    last `GOOD_WINDOW`). `admitted` gives the documents the caller may read of each source
    whose counts it is not shown, by name: the catalogue's cards count them; a source it
    does not name shows none. A caller shown a mirror's figures reads them from `side`
    when the request read it (`mirror_side`), else here. The records are read only
    once every live replica writes them (`record`); records that cannot be read leave the
    rate and the last good passes out, which is noted (`passes_unread`)."""
    if not srcs:
        return {}
    now = utc_now()
    shown = {s.name: mirror_figures_shown or passes.counts_shown(s) for s in srcs}
    mirrored_ids = {s.source_id for s in srcs if passes.copies_in_mirror(s)}
    # A caller not shown a mirror's figures reads no mirror, and none it passed is shown.
    if side is None or not mirror_figures_shown:
        side = await mirror_side(org, namespace, srcs, mirror_figures_shown=mirror_figures_shown)
    mirror, mirrored_states = side.mirror, side.states
    admitted = admitted or {}
    # Where the records a caller is shown live: one shown a mirror's figures reads its.
    read_from = {
        s.source_id: mirror if mirror and s.source_id in mirrored_ids else namespace for s in srcs
    }
    good: dict[str, list[KnowledgeSourcePass]] = {}
    rates: dict[tuple[str, str], int] | None = {}
    rows: list[dict[str, Any]] = []
    try:
        with query_tag("knowledge.source_passes.read"), private_work() if mirror else nullcontext():
            if await machines.fleet_at_cached(store.PASSES_MIGRATION):
                nss = sorted({namespace, mirror} - {""})
                synced = [s.source_id for s in srcs if s.name in sync_block_shown]
                # Only a source whose counts the caller is shown answers its rate.
                rated = [s.source_id for s in srcs if shown[s.name]]
                rows, rates = await asyncio.gather(
                    store.last_good(org, nss, synced, now - GOOD_WINDOW),
                    store.written_since(org, nss, rated, now - RATE_WINDOW),
                )
            else:
                rates = None  # nothing is recorded yet
    except Exception as e:  # noqa: BLE001 — the pass records must not fail the answer
        degradations.partial(op, "passes_unread", e)
        rows, rates = [], None
    by_id = {s.source_id: s for s in srcs}
    for row in rows:
        src = by_id.get(str(row["source_id"]))
        if src is not None and row["namespace"] == read_from[src.source_id]:
            good.setdefault(src.name, []).append(_good(row, shown[src.name]))
    out: dict[str, Coverage] = {}
    stamp = now.replace(microsecond=0).isoformat()
    for src in srcs:
        detail = details.get(src.name) or {}
        state = mirrored_states.get(src.source_id, {}) if passes.listing_in_mirror(src) else detail
        rate = None if rates is None else rates.get((src.source_id, read_from[src.source_id]))
        view = passes.progress_view(
            engine=passes.engine_of(src),
            listing=passes.ListingProgress.of(state),
            running=passes.running_turn(detail) if is_assigned(src) else None,
            kind=passes.kind_progress(src, state),
            rate=rate,
            shown=shown[src.name],
            admitted_documents=admitted.get(src.name),
            now=stamp,
        )
        out[src.name] = Coverage(
            progress=KnowledgeSourceProgress(**asdict(view)),
            last_good_pass=sorted(good.get(src.name, []), key=lambda p: p.engine),
        )
    return out
