"""A content namespace's change of embedding model under the Postgres authority
(docs/architecture/content-shards.md#a-change-of-model): a new space beside the old one, one
namespace at a time.

The directory row says where a namespace is, and a step acts on the row alone, never on
this process's `content_embedding_model`, which reaches the replicas one restart at a
time:
- `models` names the serving model first, which searches embed with (`serving_model`),
  and while the namespace switches the model it switches to. The writer queues each chunk
  it writes under both (`queued_models`), and `advance` queues every live chunk that has
  no vector under the second.
- `retired` names the models whose space is being deleted: the old serving model after a
  flip, or a model a boot abandoned. `advance` deletes them once a read of the row confirms
  it still retires them, then clears them.
- Once `metering` and an exact read of the shards agree that the second model's space holds
  every live chunk the serving space holds, `advance` names it alone and retires the old
  one, in one compare-and-set, then deletes the old space. A chunk written meanwhile, queued
  under both, holds it back only while the serving space has its vector and the new one not
  yet.

A boot decides, under the switches' lock (`start_at_boot`): every switching row is pointed
at the configured content model, the model it switched to retired, and the rows that are
not switching start, while at most `content_model_switches` rows switch. A step that
leaves a row serving one model and retiring none starts the next row, toward the model
that row now serves, which is the one the last boot configured. Each directory write
compares the row it read and the queue and the deletes are idempotent, so a step is safe
to repeat or to run twice at once. ClickHouse-only and Lite have no content namespace and
read nothing here.
"""

from __future__ import annotations

import logging

from server.core import content_directory, governance_journal, pg
from server.core.content_directory import Entry, NamespaceNotPlaced
from server.knowledge.store import content_vectors as store
from server.settings import settings

log = logging.getLogger(__name__)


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
    content model the settings refuse, or a namespace serving a model this process cannot
    embed with, stops the boot. The rows written."""
    if not pg.enabled() or not await content_directory.any_placed():
        return []
    model = settings.content_model()
    for served in await content_directory.serving_models():
        if why := settings.content_model_refusal(served):
            raise ValueError(
                f"content namespaces serve {served!r}, which this process cannot embed "
                f"with: {why}. A change of content model keeps embedding_model and names "
                "another width of it"
            )
    async with content_directory.writing() as w:
        written = await content_directory.redirect_switches(w, model)
        written += await content_directory.start_switches(w, model, settings.content_model_switches)
    if written:
        log.info("content model switch: %d namespaces pointed at the content model", len(written))
    return written


async def _covered(entry: Entry) -> bool:
    """Whether the space of the model `entry` switches to holds every live chunk the serving
    space holds. A chunk written meanwhile is queued under both, so neither space has it
    until the drain embeds it. Not while a shard's `metering` counts more chunks without a
    vector under the new model than under the serving one (the difference is the backfill
    still to do) and it has chunks queued under the new one; else an exact read of each
    shard counts the live chunks with a serving vector and no new one, queues under the new
    model those without a vector not queued yet, and moves both models' counts to what it
    found, so a count that drifted either way is put right."""
    serving, model = entry.models
    clients = [await content_directory.client(s) for s in entry.shard_ids()]
    counts = []
    for client in clients:
        counted = [
            await store.unembedded(client, entry.org_id, entry.ns_id, m) for m in entry.models
        ]
        if counted[1] > counted[0] and await store.any_queued(
            client, entry.org_id, entry.ns_id, model
        ):
            return False
        counts.append(counted)
    covered = True
    for client, counted in zip(clients, counts, strict=True):
        found = await store.backfill(client, entry.org_id, entry.ns_id, serving, model)
        if found.unqueued:
            await store.requeue(client, entry.org_id, entry.ns_id, serving, model)
        missing = (found.unserved, found.unembedded)
        for m, was, now in zip(entry.models, counted, missing, strict=True):
            if now != was:
                await store.count_unembedded(
                    client,
                    entry.org_id,
                    entry.ns_id,
                    m,
                    now - was,
                    org=entry.org,
                    namespace=entry.namespace,
                )
        covered = covered and not found.behind
    return covered


async def _retire(entry: Entry) -> Entry:
    """Delete the spaces `entry` retires on each shard of the namespace once a read of its
    row confirms it still retires them, then clear them. A row left serving one model
    starts the next switch, in the same transaction. The row as it then stands, or
    `entry` when the row moved on."""
    if not await content_directory.unchanged(entry):
        return entry
    with governance_journal.not_journalled("knowledge.model_switch"):
        for shard in entry.shard_ids():
            client = await content_directory.client(shard)
            for model in entry.retired:
                await store.delete_space(
                    client,
                    entry.org_id,
                    entry.ns_id,
                    model,
                    org=entry.org,
                    namespace=entry.namespace,
                )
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
    if not await _covered(entry):
        return entry
    serving, model = entry.models
    async with content_directory.writing() as w:
        flipped = await content_directory.set_models(w, entry, (model,), (serving,))
    if flipped is None:
        return entry
    log.info("content model switch: a namespace now serves its new model")
    return await _retire(flipped)
