"""A content namespace's change of embedding model under the Postgres authority (design
§2.3, docs/architecture/content-shards.md#a-change-of-model): a new space beside the old
one, one namespace at a time.

The directory row names the models its shards hold vectors of (`Entry.models`): the
serving model first, which searches embed with (`serving_model`), and while the namespace
changes model a second one.
- A second model that is the configured content model (`settings.content_model()`) is the
  space being built. The writer queues each chunk it writes under both models
  (`queued_models`), and `advance` queues every live chunk that has no vector under it.
- Once `metering` counts no chunk without a vector under it and an exact read of the
  shards finds none, `advance` names the new model first, deletes the old space's vectors,
  queued chunks, centres and codes on each shard of the namespace, then names the new
  model alone.
- A second model that is not the configured one is a space being deleted: the old one
  after a flip a step did not finish, or one a changed setting abandoned. `advance`
  deletes it and names the serving model alone.

A change of `content_embedding_model` starts switches at the next boot
(`start_at_boot`), at most `content_model_switches` namespaces holding two models at once,
and each flip starts the next. `advance` takes one step and is safe to repeat or to run
twice at once: the directory writes compare the models they read, the queue and the
deletes are idempotent, and the namespace's writer takes the steps with its batches.
ClickHouse-only and Lite have no content namespace and read nothing here.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence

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
    the namespace is switching to, so neither space misses a chunk written meanwhile."""
    building = settings.content_model()
    return (serving_model(entry), *(m for m in entry.models[1:] if m == building))


async def start_at_boot() -> list[Entry]:
    """Under the Postgres authority, in a cell with content namespaces: start the switch of
    the active namespaces that serve another model than the configured one, while at most
    `content_model_switches` hold two models. A content model the settings refuse stops
    the boot. The rows that started."""
    if not pg.enabled() or not await content_directory.any_placed():
        return []
    started = await _start(settings.content_model())
    if started:
        log.info("content model switch: %d namespaces started", len(started))
    return started


async def _start(model: str) -> list[Entry]:
    async with content_directory.writing() as w:
        return await content_directory.start_switches(w, model, settings.content_model_switches)


async def _name(entry: Entry, models: Sequence[str]) -> Entry | None:
    async with content_directory.writing() as w:
        return await content_directory.set_models(w, entry, models)


async def _covered(entry: Entry, model: str) -> bool:
    """Whether every live chunk of the namespace has a vector under `model`: first the
    `metering` count on each shard, then an exact read, which queues the chunks it finds
    with no vector that are not queued yet."""
    clients = [await content_directory.client(s) for s in entry.shard_ids()]
    for client in clients:
        if await store.unembedded(client, entry.org_id, entry.ns_id, model) > 0:
            return False
    covered = True
    for client in clients:
        missing, unqueued = await store.without_vector(client, entry.org_id, entry.ns_id, model)
        if unqueued:
            await store.requeue(
                client,
                entry.org_id,
                entry.ns_id,
                model,
                org=entry.org,
                namespace=entry.namespace,
            )
        covered = covered and not missing
    return covered


async def _delete(entry: Entry, model: str) -> None:
    with governance_journal.not_journalled("knowledge.model_switch"):
        for shard in entry.shard_ids():
            client = await content_directory.client(shard)
            await store.delete_space(client, entry.org_id, entry.ns_id, model)


async def advance(entry: Entry) -> Entry:
    """Take the next step of `entry`'s change of model: queue the chunks the new space
    lacks, or flip to it once it covers every live chunk, or delete a space no longer
    configured. The row as it then stands; `entry` itself when there is no step to take,
    or when another step changed the row first. A namespace that is not `active` waits."""
    if entry.state != "active" or len(entry.models) < 2:
        return entry
    serving, second = entry.models
    model = settings.content_model()
    if second != model:
        await _delete(entry, second)
        return await _name(entry, (serving,)) or entry
    if not await _covered(entry, model):
        return entry
    flipped = await _name(entry, (model, serving))
    if flipped is None:
        return entry
    await _delete(flipped, serving)
    done = await _name(flipped, (model,))
    if done is None:
        return flipped
    log.info("content model switch: a namespace now serves its new model")
    await _start(model)
    return done
