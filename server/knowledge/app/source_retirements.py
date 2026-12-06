"""Bounded deletion of stopped sources' owned copies, independent of content sync."""

from __future__ import annotations

import dataclasses
import json
import logging
import time
from collections.abc import Callable
from datetime import UTC, datetime

from server.code.app.index.pass_budget import PassBudget
from server.core import leases
from server.core.ch import sequential_reads
from server.core.pg_lease import PublicationPending
from server.knowledge.api.models_knowledge import KnowledgeBulkDeleteInput
from server.knowledge.app import private_sync, source_sync, writes
from server.knowledge.app import sources as source_ops
from server.knowledge.domain.sources import (
    SYNC_WORKER_ACTOR,
    KnowledgeSource,
    home,
    mirror_uri_suffix,
    turn_lease_name,
)
from server.knowledge.store import documents
from server.knowledge.store import source_retirements as queue
from server.knowledge.store import sources as store
from server.llm import customer
from server.memory.app.provenance import writer_actor
from server.memory.domain.provenance import pipeline_actor
from server.observability import audit
from server.settings import settings
from server.workers import pass_context
from server.workers.status import set_worker_identity

log = logging.getLogger(__name__)

WORKER = "knowledge_source_retire"
MAX_PASS_SECONDS = 60.0  # not a setting: cleanup has its own bounded turn
ASSIGNED_PAGE = 500  # not a setting: knowledge.bulk_delete's own bound, one commit a page
REQUEST_SECONDS = 20.0  # not a setting: what a remove spends retiring before it answers
CLEAR_MARGIN_SECONDS = 60.0  # not a setting: one statement's bound past a sync turn's


def _after() -> tuple[str, str]:
    raw = pass_context.resume_cursor()
    if not raw:
        return "", ""
    value = json.loads(raw)
    if not isinstance(value, list) or len(value) != 2 or not all(isinstance(v, str) for v in value):
        raise ValueError("SYNC_FAILED")
    return value[0], value[1]


def _failure() -> None:
    pass_context.note_failure(RuntimeError("SYNC_FAILED"), "source retirement")


async def run_once() -> None:
    with private_sync.scope():
        await _run_once()


async def _run_once() -> None:
    started = time.monotonic()
    run = source_sync.Pass(
        PassBudget(started, started + MAX_PASS_SECONDS * 0.75),
        int(settings.knowledge_source_retire_documents_per_pass),
    )
    page = await queue.page(_after())
    if not page:
        pass_context.set_cursor(json.dumps(["", ""]))
        pass_context.mark_idle()
        return
    for row in page:
        if run.spent():
            break
        # Registration metadata only: no mirror name goes into worker status.
        pass_context.set_cursor(json.dumps([row["state_key"], row["org_cursor"]]))
        try:
            item = queue.from_row(row)
            async with leases.cluster_lease(
                turn_lease_name(item.org, item.namespace, item.name), ttl_s=120.0
            ):
                with (
                    customer.for_org(item.org, namespace=item.home),
                    pipeline_actor(SYNC_WORKER_ACTOR),
                ):
                    set_worker_identity(WORKER, org=item.org, namespace=item.home)
                    await _retire(item, run)
        except leases.LeaseBusy:
            continue
        except Exception:  # noqa: BLE001 — one queued source must not stop the others
            _failure()
    else:
        if len(page) < queue.PAGE_SIZE:
            pass_context.set_cursor(json.dumps(["", ""]))


def _blocks_retirement(item: queue.Retirement, current: KnowledgeSource | None) -> bool:
    # A queue entry can precede inactivation or outlive its registration. One queued for
    # revoked access retires the copies of a row that stays active.
    return (
        item.reason == queue.REMOVED
        and current is not None
        and current.source_id == item.source_id
        and current.active
    )


async def _retire(item: queue.Retirement, run: source_sync.Pass) -> None:
    async with source_ops.sources_lease(item.org, item.namespace):
        with sequential_reads():
            await source_ops._require_no_erasure(item.org, item.namespace)
            if not await queue.pending(item):
                return
            current = await store.latest_source(item.org, item.namespace, item.name)
        if _blocks_retirement(item, current):
            return
    if item.assigned:
        # Pages of the bulk delete's size inside the pass's time, not the per-pass
        # document count: the copies stay readable until they are tombstoned.
        if not await retire_copies(item, run.budget.exhausted):
            return
    else:
        src = item.source()
        for doc in await store.source_documents(item.org, *home(src)):
            if run.spent():
                return
            pass_context.check_stop()
            run.left -= 1
            await source_sync.retire(src, str(doc["source_uri"]))
    await _finish(item)


async def retire_copies(item: queue.Retirement, spent: Callable[[], bool]) -> bool:
    """Retire the live copies of an assigned source, a page of its key range at a time:
    one commit and one audit row a page, never a row a document. True once a page ends
    the range, False when `spent()` stopped it first. The caller holds the source's turn
    lease."""
    after = ""
    while True:
        with sequential_reads():  # a replica behind an upload would end the range early
            uris = await store.assigned_copies(
                item.org, item.namespace, item.source_id, after, ASSIGNED_PAGE
            )
        if not uris:
            return True
        pass_context.check_stop()
        await retire_listed(item, uris)
        if len(uris) < ASSIGNED_PAGE:
            return True
        if spent():
            return False
        after = uris[-1]


async def retire_listed(item: queue.Retirement, uris: list[str]) -> None:
    """Retire the copies at `uris`, each a live copy of the assigned source `item`
    names, ASSIGNED_PAGE at most: one commit and one audit row, which names the source,
    the count and `item.reason`, never a document. The caller holds the source's turn
    lease."""
    try:
        await writes.handle_knowledge_bulk_delete(
            KnowledgeBulkDeleteInput(org=item.org, namespace=item.namespace, source_uris=uris)
        )
    except PublicationPending:  # the tombstones are committed; the worker publishes them
        pass
    await audit.emit(
        "knowledge.delete",
        org=item.org,
        namespace=item.namespace,
        # The caller in a request of its own (a removal, a worker's commit), the sync
        # worker in a pass.
        actor=writer_actor(SYNC_WORKER_ACTOR),
        subject={
            "source_id": item.source_id,
            "source_name": item.name,
            "documents": len(uris),
            "reason": item.reason,
        },
    )


async def retire_removed(src: KnowledgeSource) -> int:
    """What a removal does for an assigned source once its row is inactive and its entry
    queued: retire its copies for at most REQUEST_SECONDS under its turn lease, as the
    worker does, and answer how many are still live. A held lease (a sync turn, or the
    worker already retiring) is no error, and neither is a lease or a page that fails:
    the worker finishes from the entry."""
    item = queue.Retirement(
        src.org, src.namespace, src.name, src.source_id, src.kind, src.namespace
    )
    deadline = time.monotonic() + REQUEST_SECONDS
    try:
        async with leases.cluster_lease(
            turn_lease_name(src.org, src.namespace, src.name), ttl_s=120.0
        ):
            await retire_copies(item, lambda: time.monotonic() >= deadline)
    except leases.LeaseBusy:
        pass
    except Exception as e:  # noqa: BLE001 — the removal is committed; the worker retires the rest
        log.warning("knowledge.source.remove: retiring %s stopped: %s", src.source_id, e)
    with sequential_reads():
        return await store.count_assigned_copies(src.org, src.namespace, src.source_id)


def _aged(item: queue.Retirement) -> bool:
    """Whether a write sent before the entry was queued has landed by now: the entry is
    older than a sync turn's bound plus one statement's."""
    age = datetime.now(UTC) - datetime.fromisoformat(item.queued_at)
    bound = settings.knowledge_source_sync_max_pass_seconds + CLEAR_MARGIN_SECONDS
    return age.total_seconds() > bound


async def _settled(item: queue.Retirement) -> bool:
    """Whether nothing of the source is left to retire. The caller holds the sources
    lease and reads sequentially."""
    if item.assigned:
        # An empty range alone does not clear the entry: an upload in flight at the
        # removal lands after it, so the entry also outlives a sync turn.
        return _aged(item) and not await store.assigned_copies(
            item.org, item.namespace, item.source_id, "", 1
        )
    if await store.count_documents(item.org, *home(item.source())):
        return False
    if await documents.publications_owed(item.org, item.home, mirror_uri_suffix(item.source_id)):
        _failure()
        return False
    return True


async def _finish(item: queue.Retirement) -> None:
    async with source_ops.sources_lease(item.org, item.namespace):
        with sequential_reads():
            await source_ops._require_no_erasure(item.org, item.namespace)
            if not await queue.pending(item):
                return
            current = await store.latest_source(item.org, item.namespace, item.name)
            if _blocks_retirement(item, current):
                return
            if not await _settled(item):
                return
        if current is not None and current.source_id == item.source_id and current.pending_delete:
            await store.insert_source(dataclasses.replace(current, pending_delete=False))
        await queue.write(item, pending=False)
