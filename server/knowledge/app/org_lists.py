"""An org's IVF lists for whole-org content searches
(docs/architecture/content-shards.md#org-lists). Postgres mode only: content shards exist
only under the Postgres authority, so ClickHouse-only and Loom Lite never call this module,
create no org row and send no org statement.

An org's set under a model lives on the cell's ClickHouse (`loom.content_org_lists`), and
each chunk's code row under its org list on its shard (`vector_codes_org`). A check of the
org (`check`), under the org's lease and started by a writer's training check, deletes the
set of a model no namespace serves any more, generation by generation, in step 1's order,
then does one step of what is due for each model its namespaces serve:

1. a generation neither complete nor being built, what a stopped training or an older
   complete one left, is deleted: its own and `COMPLETE` rows first, then its rows on every
   shard of the org, then the rest;
2. a generation being built re-lists each namespace serving the model on each of its shards
   (`relist`), records those serving it once none is left to re-list (`SWEPT`), and is
   complete once the masking pass covered each of those still serving it (each serving one,
   when none of those still does);
3. a complete generation re-lists a namespace it has not, one that came to serve the model
   or reached a shard since;
4. a new generation is trained when `vector_lists.due` says so for the org's code rows.

The masking pass adds re-listed members to the sums (`sum_relisted`), subtracts erased ones
before its deletes (`subtract`) and takes out namespaces' members under a model they no
longer serve (`retire`); the compaction pass moves the rows of a list whose members were
all erased (`move_emptied`); a whole-org search reads the lists `search_lists` picks. A
statement over a shard's namespaces names them all at once: `vector_codes_org` is keyed by
the org list before the namespace, so each such statement reads the org's rows there.
"""

from __future__ import annotations

import asyncio
import functools
import logging
import math
import os
import secrets
from collections import defaultdict
from collections.abc import Callable, Collection, Mapping, Sequence
from datetime import UTC, datetime
from typing import Any

import numpy as np

from server.core import (
    background,
    ch,
    content_directory,
    leases,
    org_registry,
    rmt_carry,
    tenant_pool,
)
from server.core.content_directory import Entry
from server.core.ttl_cache import TtlCache
from server.core.vectors.index import ivf
from server.knowledge.app import vector_training
from server.knowledge.domain import org_lists as domain
from server.knowledge.domain import vector_lists
from server.knowledge.domain.org_lists import (
    COMPLETE,
    COUNT,
    COVERED,
    GENERATION,
    RELISTED,
    SUBTRACTED,
    SUMMED,
    SUMMING,
    SWEPT,
    SummedVersion,
)
from server.knowledge.domain.vector_lists import UNTRAINED
from server.knowledge.store import org_lists as store
from server.knowledge.store import vector_codes as code_store
from server.knowledge.store.org_lists import SHARD_TABLE, GenerationState, OrgState, Pair
from server.settings import settings
from server.settings.catalog import parse_probe_table
from server.workers import pass_context

log = logging.getLogger(__name__)

# The leases this module takes (the fault gate's census reads it): one an org, which its
# checks run under.
LEASE_KINDS: tuple[str, ...] = ("content-org-lists",)

_STATES: TtlCache[int, OrgState] = TtlCache(
    lambda: float(settings.content_org_lists_state_ttl_s), name="knowledge.content_org_lists_state"
)
# A generation's lists under one middle node, by (org id, model, generation, its own row's
# insert time, complete, middle node).
_LEAVES: TtlCache[tuple[int, str, int, int, bool, int], domain.Leaves] = TtlCache(
    lambda: float(settings.content_org_lists_state_ttl_s), name="knowledge.content_org_lists_leaves"
)
# The orgs whose check this process started in the last `content_training_check_seconds`.
_STARTED: TtlCache[int, bool] = TtlCache(
    lambda: float(settings.content_training_check_seconds),
    name="knowledge.content_org_lists_started",
)


def lease_name(org_id: int) -> str:
    return f"content-org-lists:{org_id}"


def _wait_s() -> float:
    """How long after a change of the rows writers and searches read every one has read it
    again and every send that read it before has landed."""
    return float(settings.content_org_lists_state_ttl_s) + rmt_carry.send_bound_s()


async def cached_state(org_id: int) -> OrgState:
    """The org's sets as read at most `content_org_lists_state_ttl_s` ago."""
    held = _STATES.get(org_id)
    if held is None:
        held = await store.state(org_id)
        _STATES.put(org_id, held)
    return held


def coded_into(state: OrgState, model: str) -> list[GenerationState]:
    """The generations a writer codes a new row into: the newest complete one, and the one
    a training builds."""
    found = state.of(model)
    built = (vector_lists.newest_complete(found, model), vector_lists.training(found, model))
    return [g for g in built if g is not None]


async def _leaves(
    org_id: int, model: str, g: GenerationState, mids: Sequence[int]
) -> domain.Leaves:
    """The lists under the middle nodes `mids` with their centres, kept for the state
    cache's time: a complete generation's from its sums, another's trained."""
    parts: list[domain.Leaves] = []
    missing = []
    for m in mids:
        held = _LEAVES.get((org_id, model, g.generation, g.ins_ms, g.complete, m))
        if held is None:
            missing.append(m)
        else:
            parts.append(held)
    if missing:
        ranges = [g.upper.mid_lists[m] for m in missing]
        wanted = [lst for first, count in ranges for lst in range(first, first + count)]
        read = await store.leaves(org_id, model, g.generation, wanted, from_sums=g.complete)
        for m, (first, count) in zip(missing, ranges, strict=True):
            at = (read.lists >= first) & (read.lists < first + count)
            one = domain.Leaves(read.lists[at], read.centres[at])
            _LEAVES.put((org_id, model, g.generation, g.ins_ms, g.complete, m), one)
            parts.append(one)
    return domain.join_leaves(parts)


async def assign(
    org_id: int,
    model: str,
    g: GenerationState,
    values: np.ndarray,
    *,
    exclude: Collection[int] = (),
) -> list[int]:
    """The org list of each int8 row of `values` in `g`, through its tree, never one of
    `exclude` while the row's middle nodes hold another."""
    upper = await asyncio.to_thread(lambda: g.upper)
    rows = np.asarray(values).reshape(len(values), -1)
    beam = int(settings.content_org_tree_beam)
    chosen = await asyncio.to_thread(lambda: [domain.beam_mids(upper, r, beam=beam) for r in rows])
    leaves = await _leaves(org_id, model, g, sorted({m for c in chosen for m in c}))
    allowed = []
    for c in chosen:
        under = domain.lists_under(upper, c)
        allowed.append([x for x in under if x not in exclude] or under)
    return await asyncio.to_thread(domain.nearest, leaves, rows, allowed)


# -- the writer ----------------------------------------------------------------------------


async def code_rows(org_id: int, ns_id: int, chunks: Sequence[Any]) -> list[dict[str, Any]]:
    """The `vector_codes_org` rows of a batch's coded chunks (`content_vectors.ToCode`): a
    row of each in every generation of its model writers code into (`coded_into`), none
    where the org has no set. Read from the state cache: a training waits out the cache and
    the send bound before it re-lists."""
    if not chunks:
        return []
    state = await cached_state(org_id)
    out: list[dict[str, Any]] = []
    for model in sorted({c.vector.model for c in chunks}):
        mine = [c for c in chunks if c.vector.model == model]
        values = np.stack([c.vector.values for c in mine])
        for g in coded_into(state, model):
            listed = await assign(org_id, model, g, values)
            out += [
                store.code_row(
                    org_id,
                    ns_id,
                    model,
                    (c.vector.doc_key, c.vector.content_version, c.vector.chunk),
                    c.vector.values,
                    list_=lst,
                    group_index=c.group_index,
                )
                for c, lst in zip(mine, listed, strict=True)
            ]
    return out


def start_check(entry: Entry) -> None:
    """Start a check of the entry's org in the background, at most one every
    `content_training_check_seconds` in this process. The org's lease keeps a check from
    starting while another runs."""
    if entry.org_id in _STARTED:
        return
    _STARTED.put(entry.org_id, True)
    background.detached_task(run(entry.org, entry.org_id), name=f"content-org-lists:{entry.org_id}")


async def run(org: str, org_id: int) -> None:
    """One check of the org under its lease, logged when it fails: the next check tries
    again. It counts under the org's key in the pools' tenant reserve and sends no quota
    key, as a writer's batch sends none: a content shard meters a select with one as that
    org's search CPU."""
    ch.set_query_tag("content_org_lists")
    tenant_pool.set_key(org)
    try:
        lease = await leases.take(
            lease_name(org_id), ttl_s=settings.content_writer_lease_ttl_seconds, renew=True
        )
    except leases.LeaseUnavailable as e:
        log.info("content org lists of %s: lease unavailable: %s", org, e)
        return
    if lease is None:
        return

    def held() -> bool:
        # A move that fences the org stops the check: the cell that serves the org next
        # checks it. So does a shut cell gate, when this process may not have read the fence.
        return lease.held and not org_registry.gate_shut() and not org_registry.fenced(org)

    try:
        await check(org, org_id, held=held)
    except Exception as e:  # noqa: BLE001 — a failed check must not fail the writer
        log.warning("content org lists of %s failed: %s: %s", org, type(e).__name__, e)
    finally:
        await lease.release()


class Stopped(Exception):
    """The check's lease was lost, a move fenced its org, or the cell gate shut."""


def _slices(entries: Sequence[Entry], model: str) -> dict[int, list[Entry]]:
    """The namespaces serving `model`, by shard."""
    out: dict[int, list[Entry]] = defaultdict(list)
    for e in entries:
        if e.models and e.models[0] == model:
            for shard in e.shard_ids():
                out[shard].append(e)
    return dict(out)


async def check(org: str, org_id: int, *, held: Callable[[], bool] = lambda: True) -> None:
    """One check of the org's sets (the module docstring), under its lease (`held`), which
    it asks before its first write and before each model's step."""

    def stop() -> None:
        if not held():
            raise Stopped()

    stop()
    entries = [e for e in await content_directory.org_entries(org) if e.state == "active"]
    state = await store.state(org_id)
    await _count(org, org_id, entries, state.counts)
    present = await store.present(org_id)
    models = sorted({e.models[0] for e in entries if e.models})
    shards = {s for e in entries for s in e.shard_ids()}
    for model in sorted({m for (m, _) in present} - set(models)):
        # No namespace serves the model any more: its set goes generation by generation, in
        # step 1's order.
        stop()
        left = sorted(n for (m, n) in present if m == model)
        await _drop_left(org, org_id, model, left, (), state, shards)
    for model in models:
        stop()
        left = sorted(n for (m, n) in present if m == model)
        slices = _slices(entries, model)
        await _check_model(org, org_id, model, slices, shards, state, left, stop)
    _STATES.pop(org_id)


async def _count(
    org: str, org_id: int, entries: Sequence[Entry], before: Mapping[int, int]
) -> None:
    """Record the org's code rows on each shard as the bitmaps count them (`COUNT`), which a
    whole-org search reads its share against, and none on a shard the org left."""
    by_shard: dict[int, list[int]] = defaultdict(list)
    for e in entries:
        for shard in e.shard_ids():
            by_shard[shard].append(e.ns_id)
    counts = dict.fromkeys(before, 0)
    for shard, ns_ids in sorted(by_shard.items()):
        client = await content_directory.writer_client(shard)
        counts[shard] = sum((await store.org_rows_by_ns(client, org_id, ns_ids)).values())
    await store.insert(
        [
            store.record_row(org, org_id, "", 0, COUNT, shard=s, rows=n)
            for s, n in sorted(counts.items())
        ]
    )


async def _check_model(
    org: str,
    org_id: int,
    model: str,
    slices: Mapping[int, list[Entry]],
    shards: Collection[int],
    state: OrgState,
    present: Sequence[int],
    stop: Callable[[], None],
) -> None:
    """One step for `model` (the module docstring); `present` are its generations with a
    row on the cell, their own row or not. A generation is deleted on every shard of the
    org (`shards`), not only those serving the model now: a deletion cut short may have left
    rows on a shard whose namespaces have moved to another model since."""
    found = state.of(model)
    done, built = vector_lists.newest_complete(found, model), vector_lists.training(found, model)
    keep = {g.generation for g in (done, built) if g is not None}
    left = [n for n in present if n not in keep]
    if left:
        await _drop_left(org, org_id, model, left, keep, state, shards)
        return
    if built is not None:
        await _advance(org, org_id, model, built, slices, stop)
        return
    if done is not None:
        await _relist_each(org, org_id, model, done, slices, stop)
    rows = await _code_rows(org_id, model, slices)
    due = vector_lists.due(
        sum(rows.values()),
        done,
        exhaustive_rows=settings.content_exhaustive_rows,
        growth=settings.content_retrain_growth,
    )
    if due and slices:
        await train(org, org_id, model, done, slices, rows, stop)


async def _code_rows(org_id: int, model: str, slices: Mapping[int, list[Entry]]) -> dict[Pair, int]:
    """Each namespace's code rows on each shard under `model`, as its slice counts them."""
    out: dict[Pair, int] = {}
    for shard, entries in sorted(slices.items()):
        client = await content_directory.writer_client(shard)
        found = await store.slice_rows(client, org_id, [e.ns_id for e in entries], model)
        out |= {(shard, ns_id): n for ns_id, n in found.items()}
    return out


async def _drop_left(
    org: str,
    org_id: int,
    model: str,
    left: Sequence[int],
    keep: Collection[int],
    state: OrgState,
    shards: Collection[int],
) -> None:
    """Delete generations no writer codes into and no search reads, with their rows on
    `shards`. Their own and complete rows go first and the rest last, once every reader has
    read the state again and every send that coded into them has landed; a deletion cut
    short between them leaves rows with no generation row, which the next check finds
    (`store.present`)."""
    for n in left:
        if (model, n) in state.generations:
            await store.drop_levels(org, org_id, model, n, [GENERATION, COMPLETE])
    await asyncio.sleep(_wait_s())
    for shard in sorted(shards):
        client = await content_directory.writer_client(shard)
        await store.drop_other(client, org_id, model, keep)
    for n in left:
        await store.drop_generation(org, org_id, model, n)


async def _relist_each(
    org: str,
    org_id: int,
    model: str,
    g: GenerationState,
    slices: Mapping[int, list[Entry]],
    stop: Callable[[], None],
) -> None:
    for shard, entries in sorted(slices.items()):
        todo = [e for e in entries if (shard, e.ns_id) not in g.relisted]
        if todo:
            await relist(org, org_id, model, g, shard, todo, stop)


async def _advance(
    org: str,
    org_id: int,
    model: str,
    g: GenerationState,
    slices: Mapping[int, list[Entry]],
    stop: Callable[[], None],
) -> None:
    """Re-list each namespace a generation being built has not. The first time that leaves
    none, record the namespaces serving the model (`SWEPT`); on a later check, mark the
    generation complete once the masking pass covered each of those still serving it, or
    each serving one when none of those still does. A namespace placed after the sweep waits
    for none: a search reads the org's lists for it once it is covered."""
    await _relist_each(org, org_id, model, g, slices, stop)
    serving = {(shard, e.ns_id) for shard, entries in slices.items() for e in entries}
    if not g.awaited:
        record = functools.partial(store.record_row, org, org_id, model, g.generation, SWEPT)
        await store.insert([record(shard=s, ns_id=n) for s, n in sorted(serving)])
        return
    awaited = (g.awaited & serving) or serving
    if awaited and awaited <= g.covered:
        await store.insert([store.record_row(org, org_id, model, g.generation, COMPLETE)])


async def train(
    org: str,
    org_id: int,
    model: str,
    done: GenerationState | None,
    slices: Mapping[int, list[Entry]],
    rows: Mapping[Pair, int],
    stop: Callable[[], None],
) -> None:
    """Train the generation after `done` from a sample across the org's namespaces, store
    its tree, wait for every writer to code into it, and re-list its namespaces."""
    target = vector_lists.next_generation(done)
    total = sum(rows.values())
    lists = vector_lists.lists_for(
        total,
        list_rows=settings.content_list_rows,
        sample_rows=settings.content_training_sample_rows,
    )
    take = min(settings.content_training_sample_rows, lists * ivf.SAMPLE_PER_CLUSTER)
    lock = await vector_training.training_lock()
    try:
        sample = await _sample(org_id, model, slices, rows, take=take, seed=target)
        stop()
        if not len(sample):
            return
        tree = await asyncio.to_thread(
            domain.build_tree,
            sample,
            lists,
            min_rows=settings.content_list_min_rows,
            seed=target,
            stop=stop,
        )
    finally:
        os.close(lock)
    del sample
    # Rows of no generation on the shards that serve, what a dropped set left
    # (`after_restore`), go before the new one's lists reuse their ids. A shard restore
    # deletes its restored namespaces' rows on each of their shards when it drops the set
    # (`after_shard_restore`).
    keep = () if done is None else (done.generation,)
    for shard in sorted(slices):
        client = await content_directory.writer_client(shard)
        await store.drop_other(client, org_id, model, keep)
    await store.insert(store.tree_rows(org, org_id, model, tree, generation=target, rows=total))
    # Every batch that read the state before the generation was there has landed by then,
    # and every later one codes into it.
    await asyncio.sleep(_wait_s())
    g = (await store.state(org_id)).generations.get((model, target))
    if g is not None:
        await _advance(org, org_id, model, g, slices, stop)


async def _sample(
    org_id: int,
    model: str,
    slices: Mapping[int, list[Entry]],
    rows: Mapping[Pair, int],
    *,
    take: int,
    seed: int,
) -> np.ndarray:
    """About `take` of the org's vectors under `model`, each slice's share of them by its
    code rows, picked by their key's hash."""
    total = max(sum(rows.values()), 1)
    parts = []
    for shard, entries in sorted(slices.items()):
        client = await content_directory.writer_client(shard)
        for e in entries:
            n = rows.get((shard, e.ns_id), 0)
            dim = await code_store.width(client, org_id, e.ns_id, model) if n else None
            if dim is None:
                continue
            want = max(1, math.ceil(take * n / total))
            parts.append(
                await code_store.sample(
                    client, org_id, e.ns_id, model, dim=dim, rows=want, of=n, seed=seed
                )
            )
    parts = [p for p in parts if len(p)]
    if not parts:
        return np.zeros((0, 0), dtype=np.int8)
    width = max(p.shape[1] for p in parts)
    return np.concatenate([p for p in parts if p.shape[1] == width])


def _ms(ins_ms: int) -> datetime:
    return datetime.fromtimestamp(ins_ms / 1000, UTC)


async def relist(
    org: str,
    org_id: int,
    model: str,
    g: GenerationState,
    shard: int,
    entries: Sequence[Entry],
    stop: Callable[[], None],
) -> None:
    """Place each chunk of each namespace's slice of `entries` on `shard` in its org list of
    `g`, then record the namespace re-listed there with the rows placed: the masking pass
    adds them to the sums. The summed rows an attempt cut short left go first, found for
    every namespace in one read: none is in the sums before its record."""
    client = await content_directory.writer_client(shard)
    ns_ids = [e.ns_id for e in entries]
    left = await store.relisted_left(client, org_id, model, g.generation, ns_ids)
    await store.drop_relisted(client, org_id, model, g.generation, left)
    for e in entries:
        placed = await _place(client, org_id, model, g, e.ns_id, stop)
        while placed is None:
            await store.drop_relisted(client, org_id, model, g.generation, [e.ns_id])
            placed = await _place(client, org_id, model, g, e.ns_id, stop)
        row = store.record_row(
            org, org_id, model, g.generation, RELISTED, shard=shard, ns_id=e.ns_id, rows=placed
        )
        await store.insert([row])


async def _slice_generation(
    client: ch.ContentShardClient, org_id: int, ns_id: int, model: str
) -> int:
    """The newest complete generation of the namespace's slice, which holds a code row of
    every chunk, or its untrained list's."""
    found = await code_store.generations(client, org_id, ns_id)
    done = vector_lists.newest_complete(found, model)
    return UNTRAINED if done is None else done.generation


async def _place(
    client: ch.ContentShardClient,
    org_id: int,
    model: str,
    g: GenerationState,
    ns_id: int,
    stop: Callable[[], None],
) -> int | None:
    """The summed rows placed from the slice's newest complete generation, a page at a time,
    or None when the slice's training replaced that generation meanwhile, which deletes
    its rows: some may never have been read."""
    source = await _slice_generation(client, org_id, ns_id, model)
    placed = 0
    after = None
    while True:
        stop()
        page = await code_store.code_page(
            client,
            org_id,
            ns_id,
            model,
            source,
            dim=g.dim,
            rows=settings.content_relist_page_rows,
            after=after,
        )
        if await _slice_generation(client, org_id, ns_id, model) != source:
            return None
        if page is None:
            return placed
        after = page.last()
        at = np.flatnonzero(page.found)
        if not len(at):
            continue
        listed = await assign(org_id, model, g, page.values[at])
        rows = [
            store.code_row(
                org_id,
                ns_id,
                model,
                (page.doc_keys[i], int(page.versions[i]), int(page.chunks[i])),
                page.values[i],
                list_=lst,
                group_index=int(page.groups[i]),
                summed=True,
                ins_time=_ms(int(page.ins_ms[i])),
            )
            for i, lst in zip(at, listed, strict=True)
        ]
        await client.insert(SHARD_TABLE, rows)
        placed += len(rows)
        # A version the masking pass deleted since the page was read loses what was placed
        # for it; one that ends later is the pass's.
        versions = {(page.doc_keys[i], int(page.versions[i])) for i in at}
        gone = await store.heads_in(client, org_id, ns_id, versions, domain.GONE)
        await store.drop_versions(client, org_id, model, g.generation, ns_id, gone, summed=True)


# -- the masking pass ----------------------------------------------------------------------


def _token(*parts: object) -> str:
    return "org-lists:" + ":".join(str(p) for p in parts)


async def subtract(
    c: ch.ContentShardClient,
    shard: int,
    names: Mapping[int, str],
    versions: Sequence[SummedVersion],
    *,
    run: int,
    step: str,
    batch: int,
) -> int:
    """Return how many of `versions` it took out of the sums on the shard: each one's summed
    members the sums hold, once. A version with a `SUBTRACTED` record is skipped, and each
    page's deltas and records go in one insert. `names` gives each org id its org."""
    done = 0
    states: dict[int, OrgState] = {}
    for page_no, page in enumerate(_pages(versions)):
        pass_context.check_stop()
        by_org: dict[tuple[int, str], set[tuple[int, bytes, int]]] = defaultdict(set)
        for v in page:
            by_org[(v.org_id, v.model)].add((v.ns_id, v.doc_key, v.content_version))
        for (org_id, model), keys in sorted(by_org.items()):
            if org_id not in states:
                states[org_id] = await store.state(org_id)
            gens = {
                g.generation: g
                for g in states[org_id].of(model)
                if any(s == shard for s, _ in g.relisted)
            }
            if not gens:
                continue
            dim = max(g.dim for g in gens.values())
            found = await store.summed_rows(c, org_id, model, keys, dim=dim)
            gone = await store.subtracted(org_id, model, shard, gens, keys)
            sums: dict[int, np.ndarray] = {}
            members: dict[int, int] = {}
            marked: set[tuple[int, int, bytes, int]] = set()
            for i, key in enumerate(found.keys):
                lst = int(found.lists[i])
                g = gens.get(domain.generation_of(lst))
                if g is None or (g.generation, *key) in gone:
                    continue
                # A member in a list its namespace's sums have not reached is not held.
                if lst >= g.summed.get((shard, key[0]), 0):
                    continue
                domain.add_rows(sums, members, [lst], found.values[i : i + 1], sign=-1)
                marked.add((g.generation, *key))
            if not marked:
                continue
            rows = store.delta_rows(names[org_id], org_id, model, sums, members)
            rows += [
                store.record_row(
                    names[org_id],
                    org_id,
                    model,
                    gen,
                    SUBTRACTED,
                    shard=shard,
                    ns_id=ns_id,
                    doc_key=doc_key,
                    content_version=cv,
                )
                for gen, ns_id, doc_key, cv in sorted(marked)
            ]
            token = _token("subtract", org_id, model, shard, run, step, batch, page_no)
            await store.insert(rows, token=token)
            done += len({k[1:] for k in marked})
    return done


def _pages(versions: Sequence[SummedVersion]) -> list[list[SummedVersion]]:
    """`versions` in pages of about `content_relist_page_rows` rows, a version never split
    across two: a version's record says all its members on the shard are subtracted."""
    pages: list[list[SummedVersion]] = []
    rows = 0
    for v in versions:
        if not pages or rows + v.rows > settings.content_relist_page_rows and pages[-1]:
            pages.append([])
            rows = 0
        pages[-1].append(v)
        rows += v.rows
    return pages


async def sum_relisted(c: ch.ContentShardClient, shard: int, orgs: Mapping[int, str]) -> int:
    """Return how many ranges of lists it added to the sums: the members of the namespaces
    re-listed on the shard and not covered yet, each generation's together (`_sum`). Run
    by the masking pass after its deletes, so a member's read and its sum see the same
    rows."""
    added = 0
    for org_id in sorted(await store.holders(orgs)):
        st = await store.state(org_id)
        for g in st.generations.values():
            ns_ids = sorted(n for (s, n) in g.relisted if s == shard and (s, n) not in g.covered)
            if ns_ids:
                added += await _sum(c, orgs[org_id], org_id, g, shard, ns_ids)
    return added


async def _sum(
    c: ch.ContentShardClient,
    org: str,
    org_id: int,
    g: GenerationState,
    shard: int,
    ns_ids: Sequence[int],
) -> int:
    """Add the members of the namespaces `ns_ids` on the shard to the sums of `g` a range of
    lists at a time, in list order, then record each covered; return the ranges added. The
    sum records its namespaces first (`SUMMING`), and each range's deltas go in one insert
    with the record of how far it got (`SUMMED`). A member below where an earlier sum of
    its namespace got is in the sums already and is left out."""
    run = secrets.randbits(63)
    record = functools.partial(store.record_row, org, org_id, g.model, g.generation)
    await store.insert(
        [record(SUMMING, shard=shard, ns_id=n, run=run) for n in ns_ids],
        token=_token("summing", org_id, g.model, g.generation, g.ins_ms, shard, run),
    )
    placed = sum(g.relisted[(shard, n)] for n in ns_ids)
    span = domain.range_span(
        page_rows=settings.content_relist_page_rows, list_rows=placed // max(g.lists, 1)
    )
    reached = {n: g.summed.get((shard, n), 0) for n in ns_ids}
    added = 0
    for first in sorted(await store.ranges(c, org_id, g.model, g.generation, ns_ids, span)):
        end = first + span
        if all(reached[n] >= end for n in ns_ids):
            continue
        pass_context.check_stop()
        got = await store.range_rows(c, org_id, g.model, ns_ids, first, span, dim=g.dim)
        new = [i for i, lst in enumerate(got.lists) if lst >= reached[int(got.ns_ids[i])]]
        sums: dict[int, np.ndarray] = {}
        members: dict[int, int] = {}
        domain.add_rows(sums, members, [int(got.lists[i]) for i in new], got.values[new])
        rows = store.delta_rows(org, org_id, g.model, sums, members)
        rows.append(record(SUMMED, shard=shard, list=end, run=run, rows=len(new)))
        await store.insert(
            rows, token=_token("sum", org_id, g.model, g.generation, g.ins_ms, shard, run, end)
        )
        reached = {n: max(r, end) for n, r in reached.items()}
        added += 1
    await store.insert([record(COVERED, shard=shard, ns_id=n) for n in ns_ids])
    return added


async def retire(c: ch.ContentShardClient, shard: int, entries: Sequence[Entry]) -> int:
    """Return how many versions it took out of the sums: the members of the namespaces of
    `entries` on the shard under each model its directory row retires or no longer names,
    an org's namespaces under a model together (`_subtract_namespaces`), whose rows and
    records of the model then go from the shard."""
    holding = await store.holders({e.org_id for e in entries})
    states: dict[int, OrgState] = {}
    leaving: dict[tuple[int, str], list[Entry]] = defaultdict(list)
    for e in entries:
        if e.org_id not in holding:
            continue
        if e.org_id not in states:
            states[e.org_id] = await store.state(e.org_id)
        gens = states[e.org_id].generations.values()
        held = {g.model for g in gens if (shard, e.ns_id) in g.relisted}
        for model in sorted(m for m in held if m in e.retired or m not in e.models):
            leaving[(e.org_id, model)].append(e)
    done = 0
    for (org_id, model), left in sorted(leaving.items()):
        ns_ids = [e.ns_id for e in left]
        done += await _subtract_namespaces(c, shard, left[0].org, org_id, model, ns_ids)
        await store.drop_namespace_model(c, org_id, ns_ids, model)
        await store.forget_namespaces(left[0].org, org_id, model, shard, ns_ids)
    return done


async def _subtract_namespaces(
    c: ch.ContentShardClient,
    shard: int,
    org: str,
    org_id: int,
    model: str,
    ns_ids: Sequence[int],
    *,
    keys: tuple[int, int] | None = None,
    step: str = "retired",
) -> int:
    """Subtract every summed member of the namespaces `ns_ids` under `model` on the shard,
    of the documents whose first 8 key bytes run over `keys` when given, reading their
    versions from their vectors a page at a time, each version in one page."""
    run = secrets.randbits(63)
    limit = settings.content_relist_page_rows
    done, batch = 0, 0
    after: SummedVersion | None = None
    while True:
        pass_context.check_stop()
        page, full = await store.namespace_versions(
            c, org_id, model, ns_ids, limit=limit, after=after, keys=keys
        )
        if page:
            names = {org_id: org}
            done += await subtract(c, shard, names, page, run=run, step=step, batch=batch)
        if not full:
            return done
        after, batch = page[-1], batch + 1


async def take_out(
    c: ch.ContentShardClient, shard: int, entry: Entry, keys: tuple[int, int]
) -> int:
    """Return how many versions it took out of the sums: the summed members on the shard of
    `entry`'s documents whose first 8 key bytes run from `keys[0]` to `keys[1]`, under each
    model whose sets hold the namespace there. A split's source drops those documents'
    rows next (`content_move`)."""
    if entry.org_id not in await store.holders({entry.org_id}):
        return 0
    state = await store.state(entry.org_id)
    held = {g.model for g in state.generations.values() if (shard, entry.ns_id) in g.relisted}
    done = 0
    for model in sorted(held):
        done += await _subtract_namespaces(
            c, shard, entry.org, entry.org_id, model, [entry.ns_id], keys=keys, step="moved"
        )
    return done


async def holds(entry: Entry, model: str) -> bool:
    """Whether a set of the org under `model` holds the namespace's members on one of its
    shards, which the masking pass takes out once the model is retired (`retire`)."""
    shards = set(entry.shard_ids())
    state = await store.state(entry.org_id)
    return any(s in shards and ns == entry.ns_id for g in state.of(model) for s, ns in g.relisted)


# -- the compaction pass -------------------------------------------------------------------


async def move_emptied(c: ch.ContentShardClient, shard: int, orgs: Mapping[int, str]) -> int:
    """Return how many rows it moved: those on the shard of each list of a complete
    generation whose members were all erased, which no search probes, to their nearest
    remaining lists."""
    moved = 0
    for org_id in sorted(await store.holders(orgs)):
        st = await store.state(org_id)
        for model in sorted({m for (m, _) in st.generations}):
            g = vector_lists.newest_complete(st.of(model), model)
            if g is not None and any(s == shard for s, _ in g.covered):
                moved += await _move_lists(c, org_id, model, g)
    return moved


async def _move_lists(c: ch.ContentShardClient, org_id: int, model: str, g: GenerationState) -> int:
    held = await store.held_lists(c, org_id, model, g.generation)
    if not held:
        return 0
    filled = await store.filled_lists(org_id, model, g.generation)
    emptied = held - filled
    if not emptied or not filled:
        return 0
    rows = await store.list_rows(c, org_id, model, sorted(emptied), dim=g.dim)
    listed = await assign(org_id, model, g, rows.values, exclude=emptied)
    # A row whose middle nodes hold no other list stays for the next run.
    at = [i for i, lst in enumerate(listed) if lst not in emptied]
    if not at:
        return 0
    out = [
        store.code_row(
            org_id,
            int(rows.ns_ids[i]),
            model,
            (rows.doc_keys[i], int(rows.versions[i]), int(rows.chunks[i])),
            rows.values[i],
            list_=listed[i],
            group_index=int(rows.groups[i]),
            ins_time=_ms(int(rows.ins_ms[i])),
        )
        for i in at
    ]
    await c.insert(SHARD_TABLE, out)
    old_keys = [
        (
            int(rows.lists[i]),
            int(rows.ns_ids[i]),
            rows.doc_keys[i],
            int(rows.versions[i]),
            int(rows.chunks[i]),
        )
        for i in at
    ]
    await store.drop_moved(c, org_id, model, old_keys)
    # A version the masking pass deleted since the rows were read loses the copies.
    by_ns: dict[int, set[tuple[bytes, int]]] = defaultdict(set)
    for i in at:
        by_ns[int(rows.ns_ids[i])].add((rows.doc_keys[i], int(rows.versions[i])))
    for ns_id, versions in sorted(by_ns.items()):
        gone = await store.heads_in(c, org_id, ns_id, versions, domain.GONE)
        await store.drop_versions(c, org_id, model, g.generation, ns_id, gone, summed=False)
    return len(out)


# -- the search ----------------------------------------------------------------------------


async def search_lists(
    org_id: int,
    model: str,
    query: np.ndarray,
    *,
    readable_rows: int,
    share: float,
) -> tuple[tuple[int, ...], frozenset[Pair]] | None:
    """The org lists a whole-org search over `model` reads, and the namespaces on shards
    whose rows they hold; None for the namespaces' own lists, when the org has no complete
    generation or the caller's readable rows are below
    `knowledge_content_org_lists_min_share` of the org's."""
    state = await cached_state(org_id)
    g = vector_lists.newest_complete(state.of(model), model)
    if g is None or not g.covered:
        return None
    if not domain.takes_org_arm(
        readable_rows=readable_rows,
        org_rows=sum(state.counts.values()),
        min_share=float(settings.knowledge_content_org_lists_min_share),
    ):
        return None
    table = parse_probe_table(settings.content_probe_table)
    probes = vector_lists.probes(table, lists=max(1, g.lists), slice_count=1, share=share)
    upper = await asyncio.to_thread(lambda: g.upper)
    mids = domain.beam_mids(
        upper, query, beam=int(settings.content_org_tree_beam), wanted_lists=2 * probes
    )
    leaves = await _leaves(org_id, model, g, mids)
    lists = domain.probed(leaves, domain.lists_under(upper, mids), query, probes=probes)
    if not lists:
        return None
    return tuple(lists), frozenset(g.covered)


# -- restores and model changes ------------------------------------------------------------


async def after_restore() -> None:
    """After a restore of the cell's ClickHouse: every org's sets go, since their sums may
    predate subtractions whose rows are gone; each org trains again."""
    await store.drop_every()
    _STATES.clear()
    _LEAVES.clear()


async def after_shard_restore(
    orgs: Mapping[int, str],
    client: ch.ContentShardClient,
    shard: int,
    restored: Sequence[Entry],
) -> None:
    """After a restore of `orgs`' rows (org id to name) on content shard `shard`, behind
    `client`, which brings back the namespaces `restored`: the sets of those orgs that hold
    one go, since their sums may count members the restored rows lack, and each org trains
    again. As in `_drop_left`, their own and complete rows go first and the rest once every
    writer and search has read the state again; a run cut short between them, or a check or
    a masking run that wrote to a set meanwhile, leaves rows of no generation, which the
    org's next check deletes. Then every `vector_codes_org` row of `orgs` behind `client`
    goes, and every one of `restored` on their other shards: no set holds them, and a
    training deletes them only where a namespace of the org serves
    (docs/architecture/content-shards.md#org-lists)."""
    held = await store.holders(orgs.keys())
    if held:
        sets = {org_id: orgs[org_id] for org_id in held}
        await store.drop_orgs(sets, [GENERATION, COMPLETE])
        for org_id in held:
            _STATES.pop(org_id)
        await asyncio.sleep(_wait_s())
        await store.drop_orgs(sets)
    await store.drop_restored(client, orgs.keys())
    elsewhere: dict[tuple[int, int], list[int]] = defaultdict(list)
    for e in restored:
        for other in e.shard_ids():
            if other != shard:
                elsewhere[(other, e.org_id)].append(e.ns_id)
    for (other, org_id), ns_ids in sorted(elsewhere.items()):
        c = await content_directory.writer_client(other)
        await store.drop_restored_namespaces(c, org_id, ns_ids)


async def space_deleted(entry: Entry, model: str) -> None:
    """A namespace's space under a model its directory row retired went: its org rows of
    that model, which no set holds (`holds`), go on each of its shards."""
    for shard in entry.shard_ids():
        client = await content_directory.writer_client(shard)
        await store.drop_namespace_model(client, entry.org_id, [entry.ns_id], model)


__all__ = [
    "LEASE_KINDS",
    "after_restore",
    "after_shard_restore",
    "assign",
    "cached_state",
    "check",
    "code_rows",
    "coded_into",
    "holds",
    "lease_name",
    "move_emptied",
    "relist",
    "retire",
    "run",
    "search_lists",
    "space_deleted",
    "start_check",
    "subtract",
    "sum_relisted",
    "take_out",
    "train",
]
