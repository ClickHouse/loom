"""The purge of mined decisions (docs/architecture/decision-lineage.md, "Purge"): every
version and copy of the extractor's decisions, under every `memory_id` a key ever held,
when the document they were mined from is removed for privacy or a speaker is erased.

Per namespace, in groups of at most `GROUP_KEYS` keys: the ids and records are read
first; then, inside the rule-256 fence a forget takes (`refusals.forget_fence`), the
Postgres authority's rows (the memory heads, then the record heads and the record jobs'
copies, each step waiting out the sends it scrubbed), under Postgres the wait for the
namespace's content sends in flight, and then every ClickHouse table of
`DECISION_PURGE_TABLES`; then a residue check, of the Postgres heads too. Once every group
has run, and under Postgres once the org's content key partition is rewritten
(`key_rewrite`), the lineage edges of the keys with nothing left are written `deleted`. A
key whose rows are still readable (a running mutation, a fence that was busy, a delivery
that landed during the deletes) keeps its edges and is answered unconfirmed, for the
caller's next call, as is the group while a content send of its namespace may still land. No
content refusal is recorded: a purged decision is not refused.

`purge_derived` runs the same group steps over the rows any writer derived from a decision
a provider's terms purge (`removals.TERMS_CAUSES`), each group one identity's keys, with
records of any schema and the tables only a derived row fills (`DERIVED_PURGE_TABLES`),
after one statement per table that names no writer for the keys it takes whole; a row its
caller keeps at one of the keys keeps what serves it there. The mutations of every group's
rows go once, after the groups, so one writer's never keeps the next waiting. Its residue
check alone confirms a row, and only a derived extractor decision's own edges are written
`deleted`. A group that fails is the next pass's, and a stopped pass starts no further
group.
"""

from __future__ import annotations

import logging
import time
from collections import defaultdict
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from datetime import datetime
from typing import Final, Literal

from server.core import (
    ch_params,
    content_deliveries,
    governance_journal,
    key_rewrite,
    lease_writes,
    pg,
    rmt_carry,
)
from server.core.ch import decision_reads, write_limit_s
from server.core.datetimes import UNIX_EPOCH, as_aware_utc
from server.memory.app import webhooks
from server.memory.domain.decision_schema import SCHEMA_NAME
from server.memory.domain.lineage import ERASURE_CAUSE, MemoryKey
from server.memory.domain.set_chunk_session import set_chunk_session_id
from server.memory.domain.webhook_events import memory_change
from server.memory.store import decision_purge as store
from server.memory.store import (
    decision_reviews,
    decision_sources,
    memory_rows_by_identity_keys,
    pg_memory,
    pg_records,
    pg_shared,
    refusals,
)
from server.memory.store.lifecycle import downgrade_consolidated_dependents
from server.memory.store.rows import IDENTITY_COLUMNS, IdentityKey, KeyInNamespace
from server.workers import pass_context

log = logging.getLogger(__name__)

# not a setting: one mutation running and one queued, per table (ClickHouse orders a
# table's mutations across all parts; a sum over tables would let one table queue six)
MUTATIONS_AHEAD_PER_TABLE: Final = 2
# not a setting: the share of the fence block's time left the wait for content sends may
# take; the rest is the ClickHouse deletes'
SENDS_SHARE: Final = 0.5


async def mutations_behind() -> bool:
    """True when a table of `MUTATION_TABLES` holds `MUTATIONS_AHEAD_PER_TABLE`
    unfinished mutations, any writer's: the caller defers its purges."""
    running = await store.unfinished_mutations()
    return any(n >= MUTATIONS_AHEAD_PER_TABLE for n in running.values())


def _groups(keys: Sequence[MemoryKey]) -> dict[str, list[str]]:
    """The keys by namespace; ValueError for a key of another identity."""
    out: dict[str, set[str]] = defaultdict(set)
    for ns, agent, user_id, session_id, key in keys:
        if (agent, user_id, session_id) != store.EXTRACTOR:
            raise ValueError("purge_decisions takes the extractor's decisions only")
        out[ns].add(key)
    return {ns: sorted(ks) for ns, ks in sorted(out.items())}


def groups_of(identities: Sequence[IdentityKey]) -> list[tuple[store.Identity, list[str]]]:
    """The groups of one namespace's rows, as `purge_derived` runs them and the cascade
    counts them against its pass's budget: an identity's keys, at most `GROUP_KEYS` a
    group, in identity order."""
    by_identity: dict[store.Identity, set[str]] = defaultdict(set)
    for ident in identities:
        by_identity[store.writer_of(ident)].add(store.key_of(ident))
    groups: list[tuple[store.Identity, list[str]]] = []
    for identity, keys in sorted(by_identity.items()):
        names = sorted(keys)
        for start in range(0, len(names), store.GROUP_KEYS):
            groups.append((identity, names[start : start + store.GROUP_KEYS]))
    return groups


def _widths(
    ids: Mapping[str, Collection[str]], records: Mapping[str, Collection[str]]
) -> Callable[[str], tuple[int, int, int, int]]:
    def widths(key: str) -> tuple[int, int, int, int]:
        return (
            ch_params.rendered_width(key),
            ch_params.rendered_width(set_chunk_session_id(key)),
            sum(ch_params.rendered_width(i) for i in ids.get(key, ())),
            sum(ch_params.rendered_width(r) for r in records.get(key, ())),
        )

    return widths


async def purge_decisions(
    org: str,
    keys: Sequence[MemoryKey],
    *,
    cause: str,
    pass_id: str,
    vectors: Literal["now", "window"],
    due_by: datetime | None = None,
) -> int:
    """Remove these extractor decisions with every version, under every `memory_id` the
    key ever held, and every derived copy. Another identity's key raises ValueError.
    Takes the rule-256 fence itself, per group, around its deletes only; a caller holds
    no fence (it would wait on itself). `vectors`: `window` joins the memory index's purge
    window, closed no later than `due_by`; `now` asks for the rebuild at the next audit.
    Idempotent. Answers the keys confirmed purged (edges written `deleted`); the caller
    calls again with the rest."""
    if vectors not in ("now", "window"):
        raise ValueError(f"vectors is 'now' or 'window', not {vectors!r}")
    clean: list[tuple[str, list[MemoryKey]]] = []
    for namespace, names in _groups(keys).items():
        for start in range(0, len(names), store.GROUP_KEYS):
            group = names[start : start + store.GROUP_KEYS]
            with governance_journal.not_journalled("decision.purge"):
                ready = await _purge_group(
                    org, namespace, store.EXTRACTOR, group, vectors=vectors, due_by=due_by
                )
            if ready:
                clean.append((namespace, [(namespace, *store.EXTRACTOR, k) for k in ready]))
    if clean and pg.enabled():
        # The keys' content keys went with their rows, in this call, an earlier one or an
        # erasure page: no edge reads `deleted` before a rewrite of their partition has
        # dropped them, so a rewrite that fails leaves the keys to the caller's next call.
        # One rewrite serves every group, and none runs while the last one covered each key
        # delete in the partition.
        await key_rewrite.rewrite(org)
    confirmed = 0
    for namespace, read_clean in clean:
        with governance_journal.not_journalled("decision.purge"):
            done = await _confirm(org, read_clean, cause=cause, pass_id=pass_id)
            if done:
                await _focus_resting(org, namespace, done)
        confirmed += len(done)
    return confirmed


async def purge_derived(
    org: str,
    namespace: str,
    identities: Sequence[IdentityKey],
    *,
    kept: Collection[IdentityKey],
    cause: str,
    pass_id: str,
    due_by: datetime,
) -> set[IdentityKey]:
    """Remove these rows of `namespace`, any writer's, with every version, under every
    `memory_id` each ever held, and every copy. `kept`: the other rows at their keys,
    which stay. First, once, the tables that name no writer at the keys no row of `kept`
    holds, which are taken whole, and the suggestions of the rows
    (`store.delete_key_derived`). Then by the steps of `purge_decisions`' groups, one
    identity's keys a group: the ids and records read first; inside the forget fence, the
    Postgres authority's rows, the wait for the namespace's content sends, then every
    lightweight delete of `DERIVED_PURGE_TABLES`, a statement that binds part of a
    writer's identity leaving a key where a kept row shares it; then the residue check.
    Then, once for every group's rows left, the mutations (`_send_mutations`), and the
    edges of the extractor decisions confirmed (`_close_edges`). Vectors join the memory
    index's purge window, closed no later than `due_by`. A group that fails is logged and
    noted and left for the next pass; once the pass is asked to stop, neither the first
    statements nor a further group start. Answers the rows with nothing left. No content
    refusal is recorded. Under Postgres no edge reads `deleted` before a rewrite of the
    key partition dropped the content keys the rows took: `_close_edges` rewrites before
    a derived decision's, the decision purge that follows before its own."""
    if not identities or pass_context.stop_requested():
        return set()
    whole = {store.key_of(i) for i in identities} - {store.key_of(i) for i in kept}
    others = [store.writer_key_of(i) for i in kept]
    partial = [store.writer_key_of(i) for i in identities if store.key_of(i) not in whole]
    with governance_journal.not_journalled("decision.purge"):
        await store.delete_key_derived(org, namespace, sorted(whole), partial)
    confirmed: set[IdentityKey] = set()
    mutations: dict[KeyInNamespace, set[str]] = {}
    for identity, group in groups_of(identities):
        if pass_context.stop_requested():
            break  # the rest are found again by the next pass
        try:
            with governance_journal.not_journalled("decision.purge"):
                ready = await _purge_group(
                    org,
                    namespace,
                    identity,
                    group,
                    derived=True,
                    kept=others,
                    vectors="window",
                    due_by=due_by,
                    mutations=mutations,
                )
        except Exception as e:  # noqa: BLE001 — one writer's rows must not keep the others back
            log.warning("decision purge: a writer's derived rows kept: %s", type(e).__name__)
            pass_context.note_failure(e, "purge_derived")
            continue
        confirmed.update((org, namespace, *identity, k) for k in ready)
    left = {row: ids for row, ids in mutations.items() if (org, namespace, *row) not in confirmed}
    await _send_mutations(org, namespace, left)
    decisions = sorted(store.key_of(i) for i in confirmed if store.writer_of(i) == store.EXTRACTOR)
    if decisions:
        await _close_edges(org, namespace, decisions, cause=cause, pass_id=pass_id)
    log.info(
        "decision purge: %d of %d derived rows purged for %s (pass %s)",
        len(confirmed),
        len(identities),
        cause,
        pass_id,
    )
    return confirmed


async def derived_identities(
    org: str, namespace: str, keys: Sequence[str]
) -> dict[IdentityKey, store.Held]:
    """Every identity holding a row at `keys` and when it last wrote one
    (`store.identities_at`, the history and the promoted rows included), and under
    Postgres the authority's memory and shared heads, which a send may not have landed
    yet: the later write and a memory head's id count. A promoted row names no id: its
    own is no memory row's."""
    found = await store.identities_at(org, namespace, keys)
    if pg.enabled():
        heads = await pg_memory.identities_at_keys(org, namespace, keys)
        for agent, user_id, session_id, key, written_at, memory_id in heads:
            _hold(found, (org, namespace, agent, user_id, session_id, key), written_at, memory_id)
        promoted = await pg_shared.promoted_heads(org, namespace, keys)
        for key, head in promoted.items():
            _hold(found, (org, namespace, *store.SHARED, key), head.promoted_at, "")
    return found


def _hold(
    found: dict[IdentityKey, store.Held],
    ident: IdentityKey,
    written_at: datetime | None,
    memory_id: str,
) -> None:
    """Fold an authority head into `found`: the later write time, and the head's id."""
    held = found.get(ident)
    times = [as_aware_utc(written_at)] if written_at is not None else []
    if held is not None:
        times.append(held.written_at)
    found[ident] = store.Held(
        max(times, default=UNIX_EPOCH), memory_id or (held.memory_id if held else "")
    )


async def _purge_group(
    org: str,
    namespace: str,
    identity: store.Identity,
    group: list[str],
    *,
    derived: bool = False,
    kept: Collection[KeyInNamespace] = (),
    vectors: Literal["now", "window"],
    due_by: datetime | None,
    mutations: dict[KeyInNamespace, set[str]] | None = None,
) -> list[str]:
    """The group's deletes, then its residue check: the keys with nothing left. The
    extractor's decision records, or with `derived` the identity's records of any schema
    and the tables only a derived row fills. `kept`: the rows at the keys that stay.
    `mutations`: the call's rows, each with every id it held, which the group's join once
    its deletes ran, for the call to send their mutations once (`_send_mutations`); without
    it the group sends its own inside its fence."""
    identities = [(org, namespace, *identity, k) for k in group]
    schemas = None if derived else (SCHEMA_NAME,)
    # 1: every id each key ever held, read before any delete, on every call
    with decision_reads():
        heads = await memory_rows_by_identity_keys(
            identities, sequential=True, include_tombstoned=True
        )
    ids = await store.incarnations(org, namespace, group, identity=identity)
    for ident, row in heads.items():
        ids.setdefault(store.key_of(ident), set()).add(str(row.memory_id))
    if pg.enabled() and identity == store.SHARED:
        # A promoted row's head has its own id, which no memory row holds.
        for key, head in (await pg_shared.promoted_heads(org, namespace, group)).items():
            ids.setdefault(key, set()).add(head.memory_id)
    records = await store.record_ids(org, namespace, group, identity=identity, derived=derived)
    if pg.enabled():
        # A record whose send is pending is in no ClickHouse table yet.
        pending = await pg_records.record_ids_of(
            org, namespace, group, writer=identity, schemas=schemas
        )
        for key, held in pending.items():
            records.setdefault(key, set()).update(held)
    shared = await store.shared_keys(org, namespace, group, identity=identity)
    rows = _rows(org, namespace, [(*identity, k) for k in group])
    # The group's keys in parts whose keys, ids and record ids each fit one form field;
    # the deletes and the residue check bind one part at a time.
    parts = list(ch_params.chunks_multi(group, widths=_widths(ids, records)))
    fence = refusals.forget_fence(rows)
    sends: list[content_deliveries.InFlight] = []
    try:
        async with lease_writes.fenced_many(
            sorted(fence.names), gates=fence.gates, slots=fence.slots, wait_s=write_limit_s()
        ) as uncertain:
            if pg.enabled():  # 3: the authority first; nothing is sent to ClickHouse yet
                pairs = [(namespace, i) for k in group for i in ids.get(k, ())]
                await pg_memory.delete_pg_memory_keys(org, pairs, rows=rows)
                every = {r for held in records.values() for r in held}
                gone = await pg_records.purge_writer_heads(
                    org, namespace, group, every, writer=identity, schemas=schemas
                )
                # A head a write committed since the reads names a record they missed.
                for key, held in gone.items():
                    records.setdefault(key, set()).update(held)
                parts = list(ch_params.chunks_multi(group, widths=_widths(ids, records)))
                sends = await _content_sends_left(org, namespace)
            uncertain(True)
            await _delete(
                org,
                namespace,
                identity,
                parts,
                ids,
                records,
                shared,
                vectors=vectors,
                due_by=due_by,
                derived=derived,
                kept=kept,
            )
            deleted = {(*identity, k): ids.get(k, set()) for k in group}
            if mutations is None:
                await store.send_mutations(org, namespace, deleted)
            else:
                mutations.update(deleted)
            uncertain(False)
    except lease_writes.FenceUnavailableError as e:
        log.warning(
            "decision purge fence unavailable",
            extra={"org": org, "namespace": namespace, "cause": lease_writes.cause_summary(e)},
        )
        return []
    except refusals.RefusalLocked:
        log.info("decision purge: an erasure holds %s; the group waits for the next call", org)
        return []
    live = [row for ident, row in heads.items() if row.tombstoned_at is None]
    for key in group:
        try:
            await downgrade_consolidated_dependents(org, namespace, key)
        except Exception as e:  # noqa: BLE001 — a summary's downgrade must not keep the purge back
            log.warning("decision purge: summaries of a purged key kept: %s", type(e).__name__)
    if live:
        await webhooks.announce(
            [("memory.tombstoned", memory_change(r, int(r.version))) for r in live]
        )
    if sends:
        # The next call deletes by key what such a send landed, then confirms.
        log.info(
            "decision purge: %d content sends of namespace %s (org %s) may still land; the "
            "group waits for the next call",
            len(sends),
            namespace,
            org,
        )
        return []
    return await _clean(org, namespace, identity, parts, ids, identities, schemas=schemas)


async def _focus_resting(org: str, namespace: str, keys: list[str]) -> None:
    """Queue the pages resting on the confirmed keys for the settle: no version is left
    for a delta read to find them by."""
    from server.knowledge.app import resting_documents

    try:
        n = await resting_documents.focus_resting(org, namespace, keys)
    except Exception as e:  # noqa: BLE001 — the purge is confirmed; the rolling sweep settles the pages within a day
        log.warning("decision purge: resting pages not queued: %s", type(e).__name__)
        return
    if n:
        log.info("decision purge: %d resting pages queued", n)


async def _content_sends_left(org: str, namespace: str) -> list[content_deliveries.InFlight]:
    """Wait for the namespace's content sends in flight, up to `SENDS_SHARE` of the fence
    block's time left, and answer those still there. Read after the Postgres deletes
    committed: a send admitted under a purged key's head lock before them opened its row
    before that. A chunk send takes no head lock: one that opens later retires its own
    chunks once its read after the insert finds the key gone (`set_chunks`)."""
    end = rmt_carry.lease_writes_end()
    if end is None:
        raise RuntimeError("the purge waits for content sends inside its fence")
    now = time.monotonic()
    until = now + (end - rmt_carry.send_bound_s() - now) * SENDS_SHARE
    seen = await content_deliveries.in_scope(org, [namespace])
    return await content_deliveries.wait_gone(org, seen, until=until)


def _rows(org: str, namespace: str, rows: Iterable[KeyInNamespace]) -> list[dict[str, str]]:
    """The rows as the forget fence and the Postgres deletes take them."""
    return [dict(zip(IDENTITY_COLUMNS, (org, namespace, *row), strict=True)) for row in rows]


async def _send_mutations(
    org: str, namespace: str, rows: Mapping[KeyInNamespace, Collection[str]]
) -> None:
    """The mutations of a derived call's rows its groups deleted and left unconfirmed, each
    with every id it held: once for the call, one statement a table for every writer,
    inside one forget fence over the rows (`store.send_mutations`). A table takes no
    mutation while one runs, so a mutation a group sent would keep each later group's
    rows waiting a pass. A busy fence, an erasure holding the org or a failure leaves them
    to the next pass, which finds the rows again by their history."""
    if not rows:
        return
    fence = refusals.forget_fence(_rows(org, namespace, rows))
    try:
        async with lease_writes.fenced_many(
            sorted(fence.names), gates=fence.gates, slots=fence.slots, wait_s=write_limit_s()
        ) as uncertain:
            uncertain(True)
            with governance_journal.not_journalled("decision.purge"):
                await store.send_mutations(org, namespace, rows)
            uncertain(False)
    except lease_writes.FenceUnavailableError as e:
        log.warning(
            "decision purge fence unavailable",
            extra={"org": org, "namespace": namespace, "cause": lease_writes.cause_summary(e)},
        )
    except refusals.RefusalLocked:
        log.info("decision purge: an erasure holds %s; the mutations wait for the next call", org)
    except Exception as e:  # noqa: BLE001 — the rows confirmed must still be answered
        log.warning("decision purge: derived rows' mutations not sent: %s", type(e).__name__)
        pass_context.note_failure(e, "purge_derived")


async def _close_edges(
    org: str, namespace: str, keys: list[str], *, cause: str, pass_id: str
) -> None:
    """The edges of the extractor decisions a derived call confirmed gone, written
    `deleted` as `purge_decisions` writes a decision's (`_confirm`), under Postgres after
    the key partition's rewrite, then the pages resting on them focused. The decisions are
    gone and stay answered: an edge rewritten since its read, or a step that fails, leaves
    the edges to the decision's own cascade, which deletes them once their documents go."""
    try:
        if pg.enabled():
            await key_rewrite.rewrite(org)
        with governance_journal.not_journalled("decision.purge"):
            clean = [(namespace, *store.EXTRACTOR, k) for k in keys]
            done = await _confirm(org, clean, cause=cause, pass_id=pass_id)
            if done:
                await _focus_resting(org, namespace, done)
    except Exception as e:  # noqa: BLE001 — the rows confirmed must still be answered
        log.warning("decision purge: a derived decision's edges kept: %s", type(e).__name__)
        pass_context.note_failure(e, "purge_derived")


def _ids_of(part: Sequence[str], ids: Mapping[str, Collection[str]]) -> dict[str, Collection[str]]:
    return {k: ids[k] for k in part if k in ids}


async def _delete(
    org: str,
    namespace: str,
    identity: store.Identity,
    parts: Sequence[list[str]],
    ids: Mapping[str, Collection[str]],
    records: Mapping[str, Collection[str]],
    shared: set[str],
    *,
    vectors: Literal["now", "window"],
    due_by: datetime | None,
    derived: bool,
    kept: Collection[KeyInNamespace],
) -> None:
    """Step 4 inside the fence, a part of the group at a time: every copy a lightweight
    delete takes, the heads last. The mutations follow (`store.send_mutations`)."""
    for part in parts:
        part_ids = _ids_of(part, ids)
        part_records = sorted({r for k in part for r in records.get(k, ())})
        await store.delete_embeddings(
            org, namespace, part, vectors=vectors, due_by=due_by, identity=identity
        )
        await store.delete_rows(
            org,
            namespace,
            part,
            part_ids,
            part_records,
            identity=identity,
            derived=derived,
            kept=kept,
        )
        unshared = [k for k in part if k not in shared]
        for pair in store.GRAPH_PAIRS:
            owned = await store.graph_owned_only(pair, org, namespace, unshared)
            await store.delete_graph(pair, org, namespace, owned)
        await store.delete_links(org, namespace, unshared)
        await store.delete_after_graph(org, namespace, part, part_ids, identity=identity, kept=kept)
        if derived:
            await store.delete_derived(org, namespace, part, identity=identity, kept=kept)
        # A purged decision's review records go with it (they hold who confirmed it and
        # their reason and note), under every id the key ever held.
        await decision_reviews.delete_by_memory_ids(
            org, namespace, sorted(set().union(*part_ids.values()))
        )
        await store.delete_heads(org, namespace, part, identity=identity)


async def _clean(
    org: str,
    namespace: str,
    identity: store.Identity,
    parts: Sequence[list[str]],
    ids: Mapping[str, Collection[str]],
    identities: Sequence[IdentityKey],
    *,
    schemas: Sequence[str] | None,
) -> list[str]:
    """The residue check, a part at a time as the deletes bound them: the keys with
    nothing left. Under Postgres a memory, shared or record head the authority still
    holds counts too."""
    left: set[str] = set()
    for part in parts:
        left.update(
            await store.residue(org, namespace, part, _ids_of(part, ids), identity=identity)
        )
    if pg.enabled():
        every = [k for p in parts for k in p]
        heads = await pg_memory.heads_by_keys(identities, include_tombstoned=True)
        left.update(store.key_of(ident) for ident in heads)
        if identity == store.SHARED:
            left.update(await pg_shared.promoted_heads(org, namespace, every))
        left.update(
            await pg_records.writer_head_keys(
                org, namespace, every, writer=identity, schemas=schemas
            )
        )
    return [k for part in parts for k in part if k not in left]


async def _confirm(org: str, clean: list[MemoryKey], *, cause: str, pass_id: str) -> list[str]:
    """The edges of the keys with nothing left (`_clean`) written `deleted`: no edge reads
    `deleted` while a row of its key is readable. Answers the keys confirmed."""
    edges = await decision_sources.edges_of_decisions(org, clean)
    erasure = cause == ERASURE_CAUSE
    todo = [e for es in edges.values() for e in es if erasure or e.state != "deleted"]
    written = await decision_sources.set_edge_state(
        todo, state="deleted", cause=cause, pass_id=pass_id
    )
    if written == len(todo):
        return [c[4] for c in clean]
    # An edge rewritten since its read keeps its key unconfirmed until the next call.
    again = await decision_sources.edges_of_decisions(org, clean)
    held = {k for k, es in again.items() if any(erasure or e.state != "deleted" for e in es)}
    return [c[4] for c in clean if c not in held]
