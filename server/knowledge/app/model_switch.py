"""A content namespace's change of embedding model under the Postgres authority
(docs/architecture/content-shards.md#a-change-of-model): a new space beside the old one, one
namespace at a time.

The directory row says where a namespace is, and a step acts on the row alone, never on
this process's `content_embedding_model`, which reaches the replicas one restart at a
time:
- `models` names the serving model first, which searches embed with (`serving_model`),
  and while the namespace switches the model it switches to. The writer queues each chunk
  it writes under both (`queued_models`), and `advance` queues every live chunk that has
  a vector under the first, or is queued for one, and has none under the second: a chunk
  outside its org's embedding cap, which has neither, is never queued. A chunk queued under
  the first is queued beside that row, so the drain reads them together, or at the step's
  time while this process cannot embed the first, whose rows the drain never takes.
- `retired` names the models whose space is being deleted: the old serving model after a
  flip, or a model a boot abandoned. `advance` deletes them once a read of the row confirms
  it still retires them, then clears them.
- Once the second model's space holds every live chunk the serving space holds, `advance`
  names it alone and retires the old one, in one compare-and-set, then deletes the old
  space.

A boot decides, under the switches' lock (`start_at_boot`): every switching row is pointed
at the configured content model, the model it switched to retired, and the rows that are not
switching start, while at most `content_model_switches` rows switch. A step that leaves a
row serving one model and retiring none starts the next row, toward the model that row now
serves, which is the one the last boot configured. Each directory write compares the row it
read, and the queue and the deletes are idempotent, so a step is safe to repeat; two steps
at once may each queue a chunk at their own time while this process cannot embed the serving
model, and the drain may then embed it twice. The `metering` counts of chunks without a
vector it writes are approximate: the next exact read narrows a drift, and at the flip only
the step whose compare-and-set wins writes the new model's count. ClickHouse-only and Lite
have no content namespace and read nothing here.

Each pass of the embedding drain steps every switching row of the cell (`step_all`), under
one lease, so a namespace with no writes still takes its steps: its backfill is queued,
and it flips and frees its place among the switches once the drain filled its new space.
"""

from __future__ import annotations

import logging
from typing import Final

from server.core import ch, content_directory, governance_journal, leases, org_registry, pg
from server.core.content_directory import Entry, NamespaceNotPlaced
from server.knowledge.app import org_lists
from server.knowledge.store import content_vectors as store
from server.settings import settings
from server.workers import pass_context

log = logging.getLogger(__name__)

STEP_LEASE = "content-model-switch"
LEASE_KINDS: Final = (STEP_LEASE,)


def serving_model(entry: Entry) -> str:
    """The model a search of `entry`'s namespace embeds its query with."""
    if not entry.models:
        raise NamespaceNotPlaced("a content namespace's directory row names no model")
    return entry.models[0]


def queued_models(entry: Entry) -> tuple[str, ...]:
    """The models a chunk the writer inserts is queued under: the serving one, and the one
    the namespace switches to unless its old space is still being deleted, so neither
    space misses a chunk written meanwhile."""
    return (serving_model(entry), *(m for m in entry.models[1:] if m not in entry.retired))


async def start_at_boot() -> list[Entry]:
    """Under the Postgres authority, in a cell with content namespaces: point every
    switching namespace at the configured content model, and start the switch of the
    active ones that serve another, while at most `content_model_switches` switch. A
    previous model the settings refuse stops every Postgres boot; a content model they
    refuse stops a boot whose cell has content namespaces. A namespace serving a model this
    process cannot embed with, other than the previous model, is logged and switches like
    any other: until its switch flips, its searches have no vector leg
    (`embedding.content.query_vectors`). The rows written."""
    if not pg.enabled():
        return []
    # Before any_placed(): every content query reads it.
    previous = settings.content_previous_model()
    if not await content_directory.any_placed():
        return []
    model = settings.content_model()
    for served in await content_directory.serving_models():
        if served != previous and (why := settings.content_model_refusal(served)):
            log.warning(
                "content model switch: namespaces serve %r, which this process cannot embed "
                "with (%s): their searches have no vector leg until each switches to %r",
                served,
                why,
                model,
            )
    async with content_directory.writing() as w:
        written = await content_directory.redirect_switches(w, model)
        written += await content_directory.start_switches(w, model, settings.content_model_switches)
    if written:
        log.info("content model switch: %d namespaces pointed at the content model", len(written))
    return written


# A shard's client, a model and the delta that moves its `metering` count to what an exact
# read found.
_Delta = tuple[ch.ContentShardClient, str, int]


async def _covered(entry: Entry) -> tuple[bool, list[_Delta]]:
    """Whether the space of the model `entry` switches to holds every live chunk the serving
    space holds, and the deltas that move both models' counts to what the exact read found:
    reads each shard's queue first, then each shard exactly
    (docs/architecture/content-shards.md#a-change-of-model)."""
    serving, model = entry.models
    clients = [await content_directory.writer_client(s) for s in entry.shard_ids()]
    for client in clients:
        if await store.queued_alone(client, entry.org_id, entry.ns_id, serving, model):
            return False, []
    # The drain never takes a row under a serving model this process cannot embed, so a
    # chunk queued there is queued under the new model at the requeue's time, not beside it.
    beside = settings.content_model_refusal(serving) is None
    covered, deltas = True, []
    for client in clients:
        found = await store.backfill(client, entry.org_id, entry.ns_id, serving, model)
        if found.unqueued:
            await store.requeue(client, entry.org_id, entry.ns_id, serving, model, beside=beside)
        deltas += [
            (client, serving, found.unserved - found.counted_unserved),
            (client, model, found.unembedded - found.counted_unembedded),
        ]
        covered = covered and not found.behind
    return covered, deltas


async def _count(entry: Entry, deltas: list[_Delta]) -> None:
    """Add each delta to its shard's `metering` count of its model."""
    for client, model, delta in deltas:
        if delta:
            await store.count_unembedded(
                client,
                entry.org_id,
                entry.ns_id,
                model,
                delta,
                org=entry.org,
                namespace=entry.namespace,
            )


async def _retire(entry: Entry) -> Entry:
    """Delete the spaces `entry` retires on each shard of the namespace once a read of its
    row confirms it still retires them and no org set holds their members, which the
    masking pass takes out first (`org_lists.retire`), then clear them. A row left serving
    one model starts the next switch, in the same transaction. The row as it then stands,
    or `entry` when the row moved on or a set still holds a space."""
    if not await content_directory.unchanged(entry):
        return entry
    for model in entry.retired:
        if await org_lists.holds(entry, model):
            return entry
    with governance_journal.not_journalled("knowledge.model_switch"):
        for shard in entry.shard_ids():
            client = await content_directory.writer_client(shard)
            for model in entry.retired:
                await store.delete_space(
                    client,
                    entry.org_id,
                    entry.ns_id,
                    model,
                    org=entry.org,
                    namespace=entry.namespace,
                )
    for model in entry.retired:
        await org_lists.space_deleted(entry, model)
    async with content_directory.writing() as w:
        done = await content_directory.set_models(w, entry, entry.models, ())
        if done is not None and len(done.models) == 1:
            await content_directory.start_switches(
                w, done.models[0], settings.content_model_switches
            )
    return done or entry


async def advance(entry: Entry) -> Entry:
    """Take the next step of `entry`'s change of model, as its row names it: delete the
    spaces it retires, or queue the chunks the new space lacks, or flip to it once it holds
    every live chunk the serving space holds and delete the old one. The row as it then
    stands; `entry` itself when there is no step to take, or when another step or a boot
    changed the row first. A namespace that is not `active` waits."""
    if entry.state != "active" or (len(entry.models) < 2 and not entry.retired):
        return entry
    if entry.retired:
        return await _retire(entry)
    covered, deltas = await _covered(entry)
    if not covered:
        await _count(entry, deltas)
        return entry
    serving, model = entry.models
    async with content_directory.writing() as w:
        flipped = await content_directory.set_models(w, entry, (model,), (serving,))
    if flipped is None:
        return entry
    # Only the step that flipped writes the new model's delta: no later step reads that
    # count exactly, and two steps that read at once would both write it. The old model's
    # count goes with its space.
    await _count(entry, [(c, m, n) for c, m, n in deltas if m == model])
    log.info("content model switch: a namespace now serves its new model")
    return await _retire(flipped)


async def step_all() -> int:
    """Under the steps' lease, take the next step of each switching namespace of the cell,
    one at a time (`advance`), skipping the orgs that take no work. A step that fails, its
    shard unreachable say, is noted on the pass and the others go on. The namespaces
    stepped; 0 while another process holds the lease."""
    refused = await org_registry.work_refused()
    if refused is None:
        return 0
    try:
        async with leases.cluster_lease(
            STEP_LEASE, ttl_s=settings.content_embed_drain_lease_ttl_seconds
        ):
            stepped = 0
            for entry in await content_directory.switching():
                pass_context.check_stop()
                if not org_registry.takes_work(entry.org, refused):
                    continue
                try:
                    await advance(entry)
                except Exception as e:  # noqa: BLE001 — one namespace's step must not stop the others
                    pass_context.note_failure(e, "content model switch")
                    continue
                stepped += 1
            return stepped
    except leases.LeaseBusy:
        return 0
