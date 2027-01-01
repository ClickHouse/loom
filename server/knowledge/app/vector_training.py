"""A content slice's IVF training, its centre recompute and its coverage check
(docs/architecture/content-shards.md#training). Postgres mode only: ClickHouse-only and
Loom Lite run no content writer, so nothing here runs there.

A slice is a namespace's rows on one shard, with a space of its own under each model. The
writer of the namespace's lowest writer bucket on the shard checks the slice after a batch,
once `content_training_check_seconds` have passed since its last check, one check of the
slice at a time (`content_writer`). A check (`check`) trains each space that is due: one
with no complete generation once its code rows pass `content_exhaustive_rows`, a trained one
once they reach `content_retrain_growth` times the rows its generation was trained on, and a
trained one once the recall check raised its model's probes mark after its newest complete
row. It deletes what a training that stopped or failed left of a space that is not due. It
trains generation g+1 under that bucket's lease (`train`):

1. It writes the slice's `training` mark with the lease's nonce, records the masking pass's
   watermark in it, and stops if the namespace's directory row, read from Postgres, is not
   `active`. It deletes what a stopped training left: every generation but g.
2. Spherical k-means on a sample of the slice's vectors, one sample at a time across the
   server's processes (`training_lock`), its small lists merged, inserted in one insert;
   then it waits the send bound, so every batch that read the generations before g+1's
   centres were visible has landed. Every later batch codes into both.
3. The re-list: each chunk whose newest generation-g row has no g+1 row at the same or a
   later `ins_time` is read with its int8 vector, assigned its g+1 list with the writers'
   own `vector_lists.assign`, and coded into g+1 with the g row's group index and
   `ins_time`, so a narrowing or a widening written since, coded against the same
   centres, wins over it.
4. The re-list once more, which finds only rows that landed during the first; the centre
   recompute of g+1; its complete row; the space's probes mark, read after that row, cleared
   where the space's growth made the training due, and kept where only a raise did; then
   generation g's centres deleted and, once the send bound has passed, its code rows. The
   mark is cleared once those deletes have applied.

A mark is live while the lease that wrote it is held under the same nonce
(`live_training`): one whose lease expired, was released, taken over or handed over is a
stopped training, which the next check cleans up.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass
from typing import Final

import numpy as np

from server.core import (
    ch,
    content_directory,
    file_lock,
    leases,
    rmt_carry,
    runtime_files,
    tenant_pool,
)
from server.core.vectors.index import ivf
from server.knowledge.domain import vector_lists
from server.knowledge.domain.vector_lists import COARSE, FINE, UNTRAINED, Centres
from server.knowledge.store import access_groups as group_store
from server.knowledge.store import vector_codes as store
from server.knowledge.store.vector_codes import MASKING, TRAINING
from server.settings import settings

log = logging.getLogger(__name__)

# The leases this module takes (the fault gate's census reads it): none. A training runs
# under its writer bucket's lease, whose row it reads to tell a live mark from a stopped one.
LEASE_KINDS: tuple[str, ...] = ()

# How often a training waiting for another process's sample and k-means looks again.
# not a setting: the wait itself is the other training's.
_LOCK_POLL_S: Final = 1.0


class Stopped(Exception):
    """The training's bucket lost or released its lease."""


@dataclass(frozen=True)
class Trainer:
    """The writer bucket a training runs under: its namespace's lowest on the shard."""

    entry: content_directory.Entry
    shard_id: int
    shard: ch.ContentShardClient
    nonce: uuid.UUID
    # Inserts under the bucket's lease (`content_writer._sending`).
    sending: Callable[[], AbstractContextManager[object]]
    # Whether the bucket still holds its lease and is not stopping.
    held: Callable[[], bool]

    def raise_if_stopped(self) -> None:
        """Raise `Stopped` once the bucket lost its lease or is stopping."""
        if not self.held():
            raise Stopped()


def lowest_bucket(entry: content_directory.Entry, shard_id: int) -> int:
    """The namespace's lowest writer bucket on shard `shard_id`, whose writer trains the
    slice there."""
    return min(r.first for r in entry.shards if r.shard == shard_id)


def _models(entry: content_directory.Entry) -> list[str]:
    """The models whose spaces the namespace keeps: the serving one, and the one a switch
    builds; a retired space is being deleted."""
    return [m for m in entry.models if m not in entry.retired]


async def run(t: Trainer) -> None:
    """One training check of `t`'s slice and the trainings it starts, as a background task
    of the bucket: a failure is logged, and the next check, after a later batch, tries
    again. It counts under the org's key in the pools' tenant reserve and sends no quota
    key, as a writer's batch sends none: a content shard meters a select with one as that
    org's search CPU."""
    ch.set_query_tag("content_training")
    tenant_pool.set_key(t.entry.org)
    try:
        await check(t)
    except Stopped:
        log.info("content training of %s stopped with its lease", t.entry.namespace)
    except Exception as e:  # noqa: BLE001 — a failed training must not fail the writer
        log.warning("content training of %s failed: %s: %s", t.entry.namespace, type(e).__name__, e)


async def check(t: Trainer) -> None:
    """Train each space of the slice that its growth made due (`vector_lists.due`) or a
    raise of its probes did (`_raise_open`), one at a time, and clean up a space that is
    not: what a training that stopped or failed left, every generation but the newest
    complete one. Only the slice's trainer checks it, one check at a time, so no training of
    the slice runs meanwhile. A check whose bucket lost its lease, or is stopping, while it
    waited for its turn reads nothing."""
    t.raise_if_stopped()
    org_id, ns_id = t.entry.org_id, t.entry.ns_id
    models = _models(t.entry)
    found = await store.generations(t.shard, org_id, ns_id)
    coded = await store.slice_rows(t.shard, org_id, ns_id)
    marks = await store.marks(t.shard, org_id, ns_id, [store.probes_pass(m) for m in models])
    for model in models:
        done = vector_lists.newest_complete(found, model)
        current = UNTRAINED if done is None else done.generation
        grown = vector_lists.due(
            coded.get((model, current), 0),
            done,
            exhaustive_rows=settings.content_exhaustive_rows,
            growth=settings.content_retrain_growth,
        )
        if grown or _raise_open(marks.get(store.probes_pass(model)), done):
            # A raise the training answers stays: its slice misses at the probe table's
            # probes, and a training that only moves the centres would miss again. Growth
            # changes the lists, so their table's probes apply again.
            await train(t, model, found, coded, clear_probes=grown)
            continue
        left_centres, left_codes = _left(model, current, found, coded)
        if left_centres or left_codes:
            async with _marked(t) as active:
                if active:
                    await _keep_only(t, model, current, centres=left_centres, codes=left_codes)


def _raise_open(probes: store.Mark | None, done: vector_lists.Generation | None) -> bool:
    """Whether the recall check raised a space's probes (`probes`, its mark) after the
    complete row of its newest complete generation `done`, so no training has answered the
    raise yet. A space with no complete generation is read whole, which no raise changes."""
    if done is None or probes is None or probes.cleared:
        return False
    return probes.ins_time > done.completed


def _left(
    model: str,
    keep: int,
    found: Sequence[vector_lists.Generation],
    coded: dict[tuple[str, int], int],
) -> tuple[bool, bool]:
    """Whether `model`'s space holds centres, and code rows, of a generation but `keep`."""
    return (
        any(g.model == model and g.generation != keep for g in found),
        any(m == model and g != keep for m, g in coded),
    )


async def train(
    t: Trainer,
    model: str,
    found: Sequence[vector_lists.Generation],
    coded: dict[tuple[str, int], int],
    *,
    clear_probes: bool = False,
) -> None:
    """Train the generation after `model`'s newest complete one on `t`'s slice, from the
    generations (`found`) and code rows (`coded`) a check read, under the slice's training
    mark (`_marked`), which is cleared once generation g's deletes applied. With
    `clear_probes`, the space's probes mark is cleared after the new complete row."""
    async with _marked(t) as active:
        if active:
            await _build(t, model, found, coded, clear_probes)


async def _build(
    t: Trainer,
    model: str,
    found: Sequence[vector_lists.Generation],
    coded: dict[tuple[str, int], int],
    clear_probes: bool,
) -> None:
    """A training's steps under its mark (the module docstring)."""
    org_id, ns_id = t.entry.org_id, t.entry.ns_id
    done = vector_lists.newest_complete(found, model)
    current = UNTRAINED if done is None else done.generation
    target = vector_lists.next_generation(done)
    # A stopped training's generation, or one whose delete did not apply.
    left_centres, left_codes = _left(model, current, found, coded)
    await _keep_only(t, model, current, centres=left_centres, codes=left_codes)
    rows = coded.get((model, current), 0)
    dim = await store.width(t.shard, org_id, ns_id, model)
    if dim is None or not rows:
        return
    lists = vector_lists.lists_for(
        rows,
        list_rows=settings.content_list_rows,
        sample_rows=settings.content_training_sample_rows,
    )
    lock = await training_lock()
    try:
        drawn = await store.sample(
            t.shard,
            org_id,
            ns_id,
            model,
            dim=dim,
            # `lists_for` gives one list to a sample below 76 rows.
            rows=min(settings.content_training_sample_rows, lists * ivf.SAMPLE_PER_CLUSTER),
            of=rows,
            seed=target,
        )
        t.raise_if_stopped()
    except BaseException:
        os.close(lock)
        raise
    if not len(drawn):
        os.close(lock)
        return
    trained = await _k_means(t.raise_if_stopped, lock, drawn, lists, target)
    del drawn
    with t.sending():
        await t.shard.insert("vector_centres", _centre_rows(t.entry, model, target, trained))
    # Every batch that read the generations before these centres were visible lands
    # within the send bound; every later one codes into both generations.
    await asyncio.sleep(rmt_carry.send_bound_s())
    centres = await store.centres(t.shard, org_id, ns_id, model, target)
    await relist(t, model, current, centres, dim)
    await relist(t, model, current, centres, dim)
    await recompute(
        t.shard, org_id, ns_id, model, target, sending=t.sending, stop=t.raise_if_stopped
    )
    t.raise_if_stopped()
    with t.sending():
        await t.shard.insert(
            "vector_centres",
            [store.complete_row(org_id, ns_id, model, target, len(trained.fine), rows)],
        )
    if clear_probes:
        # Read after the complete row, so a raise written while this training ran, which
        # measured the old lists, goes too; one written later is after the complete row.
        pass_ = store.probes_pass(model)
        mark = (await store.marks(t.shard, org_id, ns_id, [pass_])).get(pass_)
        if mark is not None and not mark.cleared:
            await _clear(t, mark)
    await _keep_only(t, model, target, centres=done is not None, codes=True)


async def training_lock() -> int:
    """The server's training lock, held until the descriptor returned is closed: one
    sample and k-means at a time across the server's processes, since each holds its
    sample and about half as much again, by a lock on a file they share
    (`runtime_files.server_file`). The wait polls, so a cancelled one holds nothing, and
    the kernel drops the lock with its process. The rest of a training, its re-lists and
    its recompute a page at a time, runs beside other slices'."""
    path = runtime_files.server_file("content-training") + ".lock"
    fd = runtime_files.open_private(path, os.O_RDWR | os.O_CREAT)
    try:
        while True:
            try:
                file_lock.lock_exclusive(fd)
                return fd
            except BlockingIOError:
                await asyncio.sleep(_LOCK_POLL_S)
    except BaseException:
        os.close(fd)
        raise


async def _k_means(
    stop: Callable[[], None], lock: int, drawn: np.ndarray, lists: int, target: int
) -> vector_lists.Trained:
    """`vector_lists.train` of `drawn` in a thread, which a cancel does not end: it runs on
    to its next `stop` check holding the sample, so the training lock (`lock`) goes when
    the thread ends, not when the await does."""
    job = asyncio.ensure_future(
        asyncio.to_thread(
            vector_lists.train,
            drawn,
            lists,
            min_rows=settings.content_list_min_rows,
            seed=target,
            stop=stop,
        )
    )
    job.add_done_callback(lambda done: _unlock(lock, done))
    return await asyncio.shield(job)


def _unlock(lock: int, job: asyncio.Future[vector_lists.Trained]) -> None:
    """Let the training lock go once k-means ended, and read its outcome, which a
    cancelled await left unread."""
    os.close(lock)
    if not job.cancelled():
        job.exception()


def _centre_rows(
    entry: content_directory.Entry, model: str, generation: int, trained: vector_lists.Trained
) -> list[dict[str, object]]:
    """`trained`'s centres as `vector_centres` rows of `generation`: each fine centre under
    its list id with its coarse list's, and each coarse centre."""
    org_id, ns_id = entry.org_id, entry.ns_id
    rows = []
    coarse_rows = np.zeros(len(trained.coarse), dtype=np.int64)
    np.add.at(coarse_rows, trained.parents, trained.rows)
    for i, (values, scale) in enumerate(vector_lists.quantized(trained.fine)):
        rows.append(
            store.centre_row(
                org_id,
                ns_id,
                model,
                generation,
                FINE,
                vector_lists.list_id(generation, i),
                values,
                scale,
                int(trained.rows[i]),
                parent=vector_lists.list_id(generation, int(trained.parents[i])),
            )
        )
    for j, (values, scale) in enumerate(vector_lists.quantized(trained.coarse)):
        rows.append(
            store.centre_row(
                org_id,
                ns_id,
                model,
                generation,
                COARSE,
                vector_lists.list_id(generation, j),
                values,
                scale,
                int(coarse_rows[j]),
            )
        )
    return rows


async def train_uncoded(
    client: ch.ContentShardClient,
    entry: content_directory.Entry,
    model: str,
    rows: int,
    *,
    before_insert: Callable[[], Awaitable[None]] | None = None,
) -> int | None:
    """Train the first generation of a slice that holds `rows` vectors under `model` and
    no code row yet, its centres and its complete row, from a sample of its vectors, as a
    training's step 2 does: the content tier's cutover, which codes every vector after it
    (`cover`) and then recomputes the centres (`recompute`), and a split's new slice
    (`content_move`), which awaits `before_insert` ahead of each insert. No writer codes
    into the slice meanwhile, so nothing is re-listed. The generation trained, None for a
    slice with no vector."""
    org_id, ns_id = entry.org_id, entry.ns_id
    dim = await store.width(client, org_id, ns_id, model)
    if dim is None or not rows:
        return None
    lists = vector_lists.lists_for(
        rows,
        list_rows=settings.content_list_rows,
        sample_rows=settings.content_training_sample_rows,
    )
    target = vector_lists.next_generation(None)
    lock = await training_lock()
    try:
        drawn = await store.sample(
            client,
            org_id,
            ns_id,
            model,
            dim=dim,
            rows=min(settings.content_training_sample_rows, lists * ivf.SAMPLE_PER_CLUSTER),
            of=rows,
            seed=target,
        )
    except BaseException:
        os.close(lock)
        raise
    if not len(drawn):
        os.close(lock)
        return None
    trained = await _k_means(ivf.going_on, lock, drawn, lists, target)
    del drawn
    if before_insert is not None:
        await before_insert()
    await client.insert("vector_centres", _centre_rows(entry, model, target, trained))
    if before_insert is not None:
        await before_insert()
    await client.insert(
        "vector_centres",
        [store.complete_row(org_id, ns_id, model, target, len(trained.fine), rows)],
    )
    return target


async def relist(t: Trainer, model: str, source: int, target: Centres, dim: int) -> None:
    """Code into `target`'s generation each chunk whose newest row of generation `source`
    has no row there at the same or a later `ins_time`, a page at a time: each row with its
    vector gets its list from `vector_lists.assign`, the writers' own, and keeps its group
    index and `ins_time`."""
    org_id, ns_id = t.entry.org_id, t.entry.ns_id
    after = None
    while True:
        t.raise_if_stopped()
        page = await store.code_page(
            t.shard,
            org_id,
            ns_id,
            model,
            source,
            dim=dim,
            rows=settings.content_relist_page_rows,
            after=after,
        )
        if page is None:
            return
        after = page.last()
        at = np.flatnonzero(page.found)
        if not len(at):
            continue
        lists = await asyncio.to_thread(vector_lists.assign, target, page.values[at])
        keys = [
            (lst, page.doc_keys[i], int(page.versions[i]), int(page.chunks[i]))
            for i, lst in zip(at, lists, strict=True)
        ]
        held = await store.held_codes(t.shard, org_id, ns_id, model, keys)
        wanted = [
            (int(i), key[0])
            for i, key in zip(at, keys, strict=True)
            if held.get(key, -1) < int(page.ins_ms[i])
        ]
        rows = await asyncio.to_thread(_relisted, t.entry, model, page, wanted)
        if rows:
            with t.sending():
                await t.shard.insert("vector_codes", rows)


def _relisted(
    entry: content_directory.Entry, model: str, page: store.CodePage, wanted: list[tuple[int, int]]
) -> list[dict[str, object]]:
    """The code rows of `page`'s rows `wanted` (row, list) as `store.relisted_row` builds
    them, each with its sign code: run off the event loop, as a page holds
    `content_relist_page_rows` rows."""
    return [
        store.relisted_row(entry.org_id, entry.ns_id, model, page, i, list_=lst)
        for i, lst in wanted
    ]


def _covering(
    entry: content_directory.Entry,
    model: str,
    centres: Centres | None,
    page: store.Uncoded,
    indexes: list[int | None],
) -> list[dict[str, object]]:
    """The code rows of `page`'s vectors, each in its list by `vector_lists.assign`, the
    writers' own, under its version's group index, none for a version whose group its
    bucket does not hold: run off the event loop, as `_relisted`."""
    lists = vector_lists.assign(centres, page.values)
    return [
        store.code_row(
            entry.org_id,
            entry.ns_id,
            vector_lists.ChunkVector(
                page.doc_keys[i], int(page.versions[i]), int(page.chunks[i]), model, page.values[i]
            ),
            list_=lst,
            group_index=index,
        )
        for i, (lst, index) in enumerate(zip(lists, indexes, strict=True))
        if index is not None
    ]


async def recompute(
    client: ch.ContentShardClient,
    org_id: int,
    ns_id: int,
    model: str,
    generation: int,
    *,
    sending: Callable[[], AbstractContextManager[object]] = contextlib.nullcontext,
    stop: Callable[[], None] = ivf.going_on,
) -> None:
    """Set each centre of `generation` of `model`'s space to what its list keeps: each fine
    centre to the unit mean of its code rows' int8 vectors, read a page at a time, zero for
    a list left empty, and each coarse centre to its fine centres weighted by their rows.
    The new rows go in one insert, then the rows they replace are deleted
    (`store.replace_centres`). A training's step 4 and the compaction pass call it."""
    shape = await store.layout(client, org_id, ns_id, model, generation)
    if not len(shape.fine) or not shape.dim:
        return
    sums = np.zeros((len(shape.fine), shape.dim), dtype=np.float64)
    counts = np.zeros(len(shape.fine), dtype=np.int64)
    after = None
    while True:
        stop()
        page = await store.code_page(
            client,
            org_id,
            ns_id,
            model,
            generation,
            dim=shape.dim,
            rows=settings.content_relist_page_rows,
            after=after,
        )
        if page is None:
            break
        after = page.last()
        at = page.found
        await asyncio.to_thread(
            vector_lists.add_rows, sums, counts, shape.fine, page.lists[at], page.values[at]
        )
    fine = vector_lists.unit_means(sums)
    parents = np.searchsorted(shape.coarse, shape.parents)
    coarse = vector_lists.coarse_centres(fine, counts, parents, len(shape.coarse))
    coarse_rows = np.zeros(len(shape.coarse), dtype=np.int64)
    np.add.at(coarse_rows, parents, counts)
    rows = [
        store.centre_row(
            org_id,
            ns_id,
            model,
            generation,
            FINE,
            int(shape.fine[i]),
            values,
            scale,
            int(counts[i]),
            parent=int(shape.parents[i]),
        )
        for i, (values, scale) in enumerate(vector_lists.quantized(fine))
    ]
    rows += [
        store.centre_row(
            org_id,
            ns_id,
            model,
            generation,
            COARSE,
            int(shape.coarse[j]),
            values,
            scale,
            int(coarse_rows[j]),
        )
        for j, (values, scale) in enumerate(vector_lists.quantized(coarse))
    ]
    stop()
    with sending():
        await store.replace_centres(client, org_id, ns_id, model, generation, rows)


async def recompute_slice(
    client: ch.ContentShardClient, entry: content_directory.Entry, shard_id: int
) -> bool:
    """The compaction pass's centre recompute of a slice that had a version erased since
    its last run: every complete generation of each space the namespace keeps. Whether it
    ran: a slice with a live training mark is left as it is, for the pass's first run after
    the mark clears."""
    if await live_training(client, entry, shard_id):
        return False
    found = await store.generations(client, entry.org_id, entry.ns_id)
    for model in _models(entry):
        for g in found:
            if g.model == model and g.complete:
                await recompute(client, entry.org_id, entry.ns_id, model, g.generation)
    return True


# -- the training mark ------------------------------------------------------------------------


async def live_training(
    client: ch.ContentShardClient, entry: content_directory.Entry, shard_id: int
) -> store.Mark | None:
    """The slice's training mark while its training runs, None for none: a mark not cleared
    whose nonce still holds the lease of the namespace's lowest writer bucket on the shard.
    One whose lease expired, was released, taken over or handed over is a stopped
    training. The masking and compaction passes and a move's bulk copy wait for none."""
    mark = (await store.marks(client, entry.org_id, entry.ns_id, [TRAINING])).get(TRAINING)
    if mark is None or mark.cleared:
        return None
    name = entry.lease_names()[lowest_bucket(entry, shard_id)]
    row = await leases.writer_row(name)
    if row is None or row.stale or row.nonce != mark.nonce:
        return None
    return mark


@contextlib.asynccontextmanager
async def _marked(t: Trainer) -> AsyncIterator[bool]:
    """The slice's training mark around a training or a clean-up: written first
    (`_write_mark`), then whether the namespace is `active` (`_active`). The mark is cleared
    at the end, and when anything in between fails, since the lease is still held and a
    live mark would hold the masking pass; a stop leaves it, as its nonce no longer holds
    the lease."""
    try:
        await _write_mark(t)
        yield await _active(t)
    except Stopped:
        raise
    except Exception:
        try:
            await _clear_mark(t)
        except Exception as e:  # noqa: BLE001 — the training's own error is the one raised
            log.warning("content training mark not cleared: %s: %s", type(e).__name__, e)
        raise
    await _clear_mark(t)


async def _write_mark(t: Trainer) -> None:
    """The slice's `training` mark under the lease's nonce, then again with the masking
    pass's watermark read just after the first: while the mark is live the masking pass
    advances no watermark of the namespace, and its first run after the mark clears starts
    from the smaller of its watermark and the recorded one."""
    org_id, ns_id = t.entry.org_id, t.entry.ns_id
    names = {"org": t.entry.org, "namespace": t.entry.namespace}
    with t.sending():
        await t.shard.insert(
            "pass_marks", [store.mark_row(org_id, ns_id, names, TRAINING, nonce=t.nonce)]
        )
    masking = (await store.marks(t.shard, org_id, ns_id, [MASKING])).get(MASKING)
    watermark = None if masking is None else masking.watermark
    with t.sending():
        await t.shard.insert(
            "pass_marks",
            [store.mark_row(org_id, ns_id, names, TRAINING, watermark=watermark, nonce=t.nonce)],
        )


async def _clear_mark(t: Trainer) -> None:
    """Clear the slice's training mark if it is still this training's."""
    mark = (await store.marks(t.shard, t.entry.org_id, t.entry.ns_id, [TRAINING])).get(TRAINING)
    if mark is not None and mark.nonce == t.nonce and not mark.cleared:
        await _clear(t, mark)


async def _clear(t: Trainer, mark: store.Mark) -> None:
    """Clear `mark` with a row of the same key and `ins_time`, which hides the mark read and
    leaves a mark written since, whose `ins_time` is later, as it is."""
    row = store.mark_row(
        t.entry.org_id,
        t.entry.ns_id,
        {"org": t.entry.org, "namespace": t.entry.namespace},
        mark.pass_,
        watermark=mark.watermark,
        nonce=mark.nonce,
        probes=mark.probes,
        cleared=True,
        ins_time=mark.ins_time,
    )
    with t.sending():
        await t.shard.insert("pass_marks", [row])


async def _active(t: Trainer) -> bool:
    """Whether the namespace's directory row, read from Postgres after the mark is written,
    is `active`: no training starts on a namespace that moves, and a move's bulk copy waits
    for a mark written before it, so a training is either seen there or sees `moving`."""
    try:
        row = await content_directory.read_for_write(t.entry.org, t.entry.namespace)
    except Exception as e:  # noqa: BLE001 — a dropping or restoring namespace trains nothing
        log.info("content training of %s not started: %s", t.entry.namespace, type(e).__name__)
        return False
    return row.state == "active" and row.ns_id == t.entry.ns_id


async def _keep_only(
    t: Trainer, model: str, generation: int, *, centres: bool, codes: bool
) -> None:
    """Delete every generation of `model`'s space on the slice but `generation`: their
    centres if `centres`, then, if `codes`, their code rows once the send bound has passed.
    A batch that read the generations before the centres' delete, or before the complete
    row a training just wrote, may still code into a deleted generation, and lands within
    the bound, so none lands after the code rows' delete."""
    org_id, ns_id = t.entry.org_id, t.entry.ns_id
    t.raise_if_stopped()
    if centres:
        await store.delete_centres_but(t.shard, org_id, ns_id, model, generation)
    if codes:
        await asyncio.sleep(rmt_carry.send_bound_s())
        t.raise_if_stopped()
        await store.delete_codes_but(t.shard, org_id, ns_id, model, generation)


async def keep_complete(client: ch.ContentShardClient, entry: content_directory.Entry) -> None:
    """A restored slice's spaces before its namespace serves: under each model only the
    newest generation whose complete row the restore brought back (generation 0's one
    list for a space with none), every other generation's centres and code rows deleted.
    A backup copies `vector_centres` and `vector_codes` at different times, and a training
    writes both outside any batch, so the restored tables can disagree on the newest
    complete generation; `cover` then codes what the kept one lacks. Run while the restore
    holds the namespace's writer leases, so no batch codes meanwhile."""
    org_id, ns_id = entry.org_id, entry.ns_id
    found = await store.generations(client, org_id, ns_id)
    for model in _models(entry):
        done = vector_lists.newest_complete(found, model)
        kept = UNTRAINED if done is None else done.generation
        await store.delete_centres_but(client, org_id, ns_id, model, kept)
        await store.delete_codes_but(client, org_id, ns_id, model, kept)


# -- coverage -------------------------------------------------------------------------------


async def cover(
    client: ch.ContentShardClient,
    entry: content_directory.Entry,
    *,
    before_insert: Callable[[], Awaitable[None]] | None = None,
) -> int:
    """Code each vector of the namespace's live versions on the shard that has no code row
    in its space's newest complete generation (generation 0's one list for a space with
    none), as the writers do: its list from `vector_lists.assign`, its version's group
    index in its writer bucket. A version whose group the bucket does not hold admits
    nobody and gets none. Their keys come off one anti-join, spooled whole before any is
    coded, and each page's vectors are read by key (`store.uncoded`). A restore's re-list
    and a move's coverage check before its flip, each run while its operation holds the
    namespace's writer leases, and a split's coding of the vectors it copied, which awaits
    `before_insert` ahead of each page's insert (`content_move`). The rows inserted."""
    org_id, ns_id = entry.org_id, entry.ns_id
    found = await store.generations(client, org_id, ns_id)
    inserted = 0
    for model in _models(entry):
        done = vector_lists.newest_complete(found, model)
        generation = UNTRAINED if done is None else done.generation
        centres = (
            None if done is None else await store.centres(client, org_id, ns_id, model, generation)
        )
        dim = await store.width(client, org_id, ns_id, model)
        if dim is None:
            continue
        pages = store.uncoded(
            client,
            org_id,
            ns_id,
            model,
            generation,
            dim=dim,
            rows=settings.content_relist_page_rows,
        )
        async with contextlib.aclosing(pages):
            async for page in pages:
                indexes = await _indexes(client, entry, page)
                rows = await asyncio.to_thread(_covering, entry, model, centres, page, indexes)
                if rows:
                    if before_insert is not None:
                        await before_insert()
                    await client.insert("vector_codes", rows)
                    inserted += len(rows)
    return inserted


async def _indexes(
    client: ch.ContentShardClient, entry: content_directory.Entry, page: store.Uncoded
) -> list[int | None]:
    """Each row's version's group index in its document's writer bucket, None where the
    bucket does not hold the group."""
    buckets = [content_directory.doc_bucket(k, entry.writer_buckets) for k in page.doc_keys]
    found: dict[tuple[int, bytes], int] = {}
    for bucket in sorted(set(buckets)):
        groups = {g for b, g in zip(buckets, page.groups, strict=True) if b == bucket}
        held = await group_store.stored_indexes(client, entry.org_id, entry.ns_id, bucket, groups)
        found.update({(bucket, g): i for g, i in held.items()})
    return [found.get((b, g)) for b, g in zip(buckets, page.groups, strict=True)]


__all__ = [
    "Stopped",
    "Trainer",
    "check",
    "cover",
    "keep_complete",
    "live_training",
    "lowest_bucket",
    "recompute",
    "recompute_slice",
    "relist",
    "run",
    "train",
    "train_uncoded",
    "training_lock",
]
