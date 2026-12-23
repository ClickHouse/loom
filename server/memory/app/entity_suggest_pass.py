"""The entity suggestion pass (docs/architecture/entity-identity.md#the-suggestion-pass):
one walk over the namespaces that hold an entity kind, each from its watermark.

For a namespace, the pass reads the entity addresses its live `mentions` links wrote
since its watermark and the records written since, and plans pairs
(`server.memory.domain.entity_suggest`): a name-only mention with the records its value
names best, and a changed record with its name twins and the holders of a key it shares
without being one identity. A pair already decided, dropped or under a decision is left;
an open pair with the same evidence is left as it is, and one with new evidence gets a
new version that keeps when it opened. The open suggestions of a namespace are capped,
the oldest dropped past it, and a suggestion dropped more than DROPPED_KEEP_DAYS ago is
deleted, so its pair may open again. The watermark is written last: a pass cut before it
plans the same window again, and writes the same rows.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections import defaultdict
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any, Final

from server.core import org_registry
from server.core.datetimes import naive_utc_now_ms
from server.core.errors import BackendUnavailableError
from server.core.repo_base import _CHClient
from server.identity.app import namespace_ontology
from server.knowledge.app import entity_link_reads
from server.knowledge.domain.addresses import key
from server.knowledge.domain.item_links import passing
from server.memory.app.provenance import writer_actor
from server.memory.domain.entity_kinds import EntityRecord, EntitySpec, parse_address
from server.memory.domain.entity_suggest import (
    ACTOR,
    DROPPED_KEEP_DAYS,
    PAIRS_PER_PASS_MAX,
    POOL_MAX,
    Cursor,
    PairEvidence,
    PairRow,
    keep_open,
    name_query_keys,
    over_cap,
    plan_mention,
    plan_record,
)
from server.memory.domain.provenance import pipeline_actor
from server.memory.store import entity_pairs
from server.memory.store import entity_records as records
from server.observability import metrics
from server.settings import settings
from server.workers import pass_context

log = logging.getLogger(__name__)

_SOURCE_CLASS: Final = "derived"
_ATTEMPTS: Final = 3  # not a setting: tries of one namespace on a transient store error
_BACKOFF_S: Final = 1.0


@dataclass
class NamespaceOutcome:
    """What one namespace's pass did."""

    mentions: int = 0
    records: int = 0
    opened: int = 0
    refreshed: int = 0
    outranked: int = 0
    dropped_over_cap: int = 0
    aged_out: int = 0
    # whether a window was full, so the namespace has more to read
    full: bool = False


@dataclass
class Progress:
    """What one walk did, and where it stopped."""

    cursor: Cursor
    namespaces: int = 0
    mentions: int = 0
    records: int = 0
    opened: int = 0
    refreshed: int = 0
    outranked: int = 0
    dropped_over_cap: int = 0
    aged_out: int = 0
    waiting: str = ""
    behind: bool = False

    def add(self, done: NamespaceOutcome) -> None:
        self.namespaces += 1
        self.mentions += done.mentions
        self.records += done.records
        self.opened += done.opened
        self.refreshed += done.refreshed
        self.outranked += done.outranked
        self.dropped_over_cap += done.dropped_over_cap
        self.aged_out += done.aged_out
        self.behind = self.behind or done.full


async def run(ch: _CHClient, cursor: Cursor, *, deadline: float) -> Progress:
    """The walk from `cursor` until the last namespace or `deadline`, leaving out the
    orgs the registry refuses; the cursor is saved past each namespace done."""
    progress = Progress(cursor)
    refused = await org_registry.work_refused()
    if refused is None:  # a shut cell gate: nothing may be taken
        progress.waiting = "org_registry"
        return progress
    at = cursor
    while True:
        if time.monotonic() >= deadline:
            progress.behind = True
            break
        pass_context.check_stop()
        found = await namespace_ontology.next_entity_namespace(at.org, at.namespace, refused)
        if found is None:
            at = Cursor()
            break
        org, ns = found
        if org_registry.takes_work(org, refused):
            done = await _retried(ch, org, ns, deadline)
            if done is not None:
                progress.add(done)
        at = Cursor(org, ns)
        pass_context.set_cursor(at.text())
    progress.cursor = at
    pass_context.set_cursor(at.text())
    if progress.behind:
        pass_context.mark_behind()
    else:  # the walk reached its end
        pass_context.mark_idle()
    return progress


async def _retried(
    ch: _CHClient, org: str, namespace: str, deadline: float
) -> NamespaceOutcome | None:
    """`namespace_pass`, tried again on a transient store error while the pass has time;
    None once it gave up, the failure noted."""
    for attempt in range(1, _ATTEMPTS + 1):
        try:
            return await namespace_pass(ch, org, namespace)
        except BackendUnavailableError as e:
            if attempt == _ATTEMPTS or time.monotonic() + _BACKOFF_S * attempt >= deadline:
                pass_context.note_failure(e, "entity_resolution.namespace")
                return None
            await asyncio.sleep(_BACKOFF_S * attempt)
    return None


@dataclass
class _Plan:
    """One kind's pairs planned in a namespace, and the open rows they outrank."""

    kind: str
    planned: list[PairEvidence]
    outranked: list[PairRow]
    # the addresses of the window's changed records of the kind
    window: list[str]
    # record address -> the record, for each record the window read
    known: dict[str, EntityRecord]


async def namespace_pass(ch: _CHClient, org: str, namespace: str) -> NamespaceOutcome:
    """One namespace's window: plan, filter, write, cap and age out, then the
    watermark (docs/architecture/entity-identity.md#the-suggestion-pass)."""
    out = NamespaceOutcome()
    kinds = await namespace_ontology.load_entity_kinds(org, namespace)
    if not kinds:
        return out
    with pipeline_actor(ACTOR):
        actor = writer_actor()
        w = await entity_pairs.read_watermark(org, namespace, ch=ch)
        forms = await entity_link_reads.mention_forms_since(
            org, namespace, w.links_version, limit=PAIRS_PER_PASS_MAX
        )
        changed = await records.changed_since(
            org, namespace, w.records_version, limit=PAIRS_PER_PASS_MAX, ch=ch
        )
        out.full = len(forms) >= PAIRS_PER_PASS_MAX or len(changed) >= PAIRS_PER_PASS_MAX
        plans = await _mention_plans(ch, org, namespace, kinds, [f.address for f in forms])
        out.mentions = len(forms)
        live = [r for r in changed if r.kind in kinds and r.state == "live"]
        out.records = len(live)
        for kind, plan in (await _record_plans(ch, org, namespace, kinds, live)).items():
            held = plans.setdefault(kind, _Plan(kind, [], [], [], {}))
            held.planned += plan.planned
            held.window += plan.window
            held.known |= plan.known
        rows, opened, refreshed = await _rows(ch, org, namespace, list(plans.values()), actor)
        await entity_pairs.insert(rows, ch=ch)
        out.opened, out.refreshed = opened, refreshed
        out.outranked = sum(len(p.outranked) for p in plans.values())
        out.dropped_over_cap = await _cap(ch, org, namespace, actor)
        out.aged_out = await _age_out(ch, org, namespace)
        moved = entity_pairs.Watermark(
            _advanced(w.links_version, [f.version for f in forms]),
            _advanced(w.records_version, [r.version for r in changed]),
        )
        if moved != w:
            await entity_pairs.write_watermark(org, namespace, moved, ch=ch)
    metrics.record_entity_suggestions("open", opened)
    metrics.record_entity_suggestions("dropped", out.outranked + out.dropped_over_cap)
    return out


def _advanced(old: int, versions: Sequence[int]) -> int:
    """The watermark past a window of `versions`, read oldest first. A full window may
    have cut rows of its newest version, which one write shares, so it stops one short
    of it and the next pass reads that version again, rewriting nothing; unless that
    would not move it at all."""
    if not versions:
        return old
    newest = max(versions)
    if len(versions) < PAIRS_PER_PASS_MAX or newest - 1 <= old:
        return max(old, newest)
    return newest - 1


async def _mention_plans(
    ch: _CHClient,
    org: str,
    namespace: str,
    kinds: Mapping[str, EntitySpec],
    addresses: Sequence[str],
) -> dict[str, _Plan]:
    """kind -> the pairs of the name-only mentions among `addresses`: those of a kind of
    the namespace that no alias row and no record key there answers. One alias read,
    then per kind one key read, one pool read per 200 mentions and one open-row read."""
    refs = {}
    for a in addresses:
        ref = parse_address(a)
        if ref is not None and ref.kind in kinds:
            refs[a] = ref
    if not refs:
        return {}
    aliased = {
        r.alias_address
        for r in await entity_link_reads.entity_alias_rows(
            org, sorted({key(org, a) for a in refs}), [namespace]
        )
    }
    by_kind: dict[str, list[str]] = defaultdict(list)
    for a, ref in refs.items():
        if a not in aliased:
            by_kind[ref.kind].append(a)
    limit = settings.knowledge_entity_name_candidates_max
    out: dict[str, _Plan] = {}
    for kind, mentions in sorted(by_kind.items()):
        held = {
            r.key
            for r in await records.by_keys(
                org,
                [namespace],
                kind,
                [refs[a].key for a in mentions],
                history_days=settings.knowledge_entity_catalog_history_days,
                ch=ch,
            )
        }
        names = [a for a in mentions if refs[a].key not in held]
        if not names:
            continue
        pools = await records.by_name_keys(
            org,
            namespace,
            kind,
            [name_query_keys([refs[a].key]) for a in names],
            history_days=settings.knowledge_entity_catalog_history_days,
            pool=POOL_MAX,
            ch=ch,
        )
        planned = [
            e
            for a, pool in zip(names, pools, strict=True)
            for e in plan_mention(a, kind, kinds[kind], pool, limit=limit)
        ]
        existing = await entity_pairs.open_for_mentions(org, namespace, kind, names, ch=ch)
        write, drop = keep_open(existing, planned, limit=limit)
        out[kind] = _Plan(kind, write, drop, [], {})
    return out


async def _record_plans(
    ch: _CHClient,
    org: str,
    namespace: str,
    kinds: Mapping[str, EntitySpec],
    changed: Sequence[EntityRecord],
) -> dict[str, _Plan]:
    """kind -> the pairs of the `changed` records: per kind, one pool read per 200
    records and one holder read per 1,000 match keys, never two reads a record."""
    by_kind: dict[str, list[EntityRecord]] = defaultdict(list)
    for r in changed:
        by_kind[r.kind].append(r)
    limit = settings.knowledge_entity_name_candidates_max
    days = settings.knowledge_entity_catalog_history_days
    out: dict[str, _Plan] = {}
    for kind, recs in sorted(by_kind.items()):
        pools = await records.by_name_keys(
            org,
            namespace,
            kind,
            [name_query_keys(r.names) for r in recs],
            history_days=days,
            pool=POOL_MAX,
            ch=ch,
        )
        holders = await records.holders_by_match_key(
            org,
            namespace,
            kind,
            sorted({m for r in recs for m in r.match_keys}),
            history_days=days,
            pool=POOL_MAX,
            ch=ch,
        )
        planned: list[PairEvidence] = []
        known: dict[str, EntityRecord] = {r.address: r for r in recs}
        for r, pool in zip(recs, pools, strict=True):
            mine = {m: holders.get(m, []) for m in r.match_keys}
            planned += plan_record(r, kind, kinds[kind], pool, mine, limit=limit)
            known |= {p.address: p for p in pool}
            known |= {h.address: h for hs in mine.values() for h in hs}
        out[kind] = _Plan(kind, planned, [], [r.address for r in recs], known)
    return out


def _same_evidence(row: PairRow, e: PairEvidence, co_mentions: int) -> bool:
    return (
        row.pair_kind == e.pair_kind
        and round(row.name_score, 4) == round(e.name_score, 4)
        and tuple(row.shared_keys) == e.shared_keys
        and tuple(row.person_keys) == e.person_keys
        and row.co_mentions == co_mentions
    )


async def _rows(
    ch: _CHClient, org: str, namespace: str, plans: Sequence[_Plan], actor: str
) -> tuple[list[dict[str, Any]], int, int]:
    """The rows to insert for `plans`, the suggestions they open and those they refresh:
    a planned pair no decision or kept drop holds, with its co-mentions, unless an open
    row has the same evidence; the outranked open rows, dropped; and the open rows of
    the window's records whose person keys moved, restated."""
    now, now_ns = naive_utc_now_ms(), time.time_ns()
    rows: list[dict[str, Any]] = []
    opened = refreshed = 0
    for plan in plans:
        ends = sorted({end for e in plan.planned for end in e.ends} | set(plan.window))
        stored = await entity_pairs.pairs_of(org, namespace, plan.kind, ends, ch=ch)
        suggestions = {r.ends: r for r in stored if not r.decision_id}
        decided = {r.ends for r in stored if r.decision_id and r.revoked_at is None}
        wanted = []
        for e in dict.fromkeys(plan.planned):
            row = suggestions.get(e.ends)
            # a decision, or a decided or kept dropped suggestion, holds the pair
            if e.ends not in decided and (row is None or row.state == "open"):
                wanted.append(e)
        counts = await _co_mentions(org, namespace, wanted)
        for e, n in zip(wanted, counts, strict=True):
            row = suggestions.get(e.ends)
            if row is not None and _same_evidence(row, e, n):
                continue
            rows.append(
                entity_pairs.pair_row(
                    org,
                    namespace,
                    e,
                    co_mentions=n,
                    opened_at=row.opened_at if row is not None else now,
                    version=passing(now_ns, row.version) if row is not None else now_ns,
                    actor=actor,
                    source_class=_SOURCE_CLASS,
                )
            )
            if row is None:
                opened += 1
            else:
                refreshed += 1
        written = {e.ends for e in wanted}
        for r in plan.outranked:
            rows.append(_restated(org, r, "dropped", "outranked", now_ns, actor))
        rows += _person_keys_moved(org, stored, plan.known, written, now_ns, actor)
    return rows, opened, refreshed


def _restated(
    org: str, row: PairRow, state: str, reason: str, now_ns: int, actor: str
) -> dict[str, Any]:
    return entity_pairs.restated_row(
        org,
        row,
        state=state,
        reason=reason,
        version=passing(now_ns, row.version),
        actor=actor,
        source_class=_SOURCE_CLASS,
    )


def _person_keys_moved(
    org: str,
    stored: Sequence[PairRow],
    known: Mapping[str, EntityRecord],
    written: Collection[tuple[str, str]],
    now_ns: int,
    actor: str,
) -> list[dict[str, Any]]:
    """The open suggestion rows not written again whose ends are records the window read
    and whose person keys those records no longer hold alike, restated with them."""
    out = []
    for r in stored:
        if r.decision_id or r.state != "open" or r.ends in written:
            continue
        ends = [known[end] for end in r.ends if end in known]
        if len(ends) < (1 if r.pair_kind == "mention_record" else 2):
            continue
        keys = tuple(sorted({k for e in ends for k in e.person_keys}))
        if keys != tuple(r.person_keys):
            out.append(_restated(org, replace(r, person_keys=keys), "open", "", now_ns, actor))
    return out


def _end_keys(org: str, end: str, mention: str, owned: Mapping[str, Sequence[str]]) -> list[int]:
    """The address keys an end is named by: a mention's own; a record's and those of the
    live aliases it owns."""
    names = [end] if end == mention else [end, *owned.get(end, ())]
    return [key(org, a) for a in names]


async def _co_mentions(org: str, namespace: str, pairs: Sequence[PairEvidence]) -> list[int]:
    """Per pair, the namespace's items that mention both ends: one alias read and one
    count per CO_MENTION_PAIRS_MAX pairs."""
    out: list[int] = []
    step = entity_link_reads.CO_MENTION_PAIRS_MAX
    for start in range(0, len(pairs), step):
        part = pairs[start : start + step]
        owners = sorted({end for e in part for end in e.ends if end != e.mention})
        owned = await entity_link_reads.owned_alias_addresses(org, namespace, owners)
        out += await entity_link_reads.co_mentions_many(
            org,
            namespace,
            [
                (
                    _end_keys(org, e.left, e.mention, owned),
                    _end_keys(org, e.right, e.mention, owned),
                )
                for e in part
            ],
        )
    return out


async def _cap(ch: _CHClient, org: str, namespace: str, actor: str) -> int:
    """Drop the oldest open suggestions past `knowledge_entity_suggestions_max`."""
    excess = over_cap(
        await entity_pairs.open_total(org, namespace, ch=ch),
        settings.knowledge_entity_suggestions_max,
    )
    if not excess:
        return 0
    now_ns = time.time_ns()
    oldest = await entity_pairs.oldest_open(org, namespace, excess, ch=ch)
    await entity_pairs.insert(
        [_restated(org, r, "dropped", "over_cap", now_ns, actor) for r in oldest], ch=ch
    )
    return len(oldest)


async def _age_out(ch: _CHClient, org: str, namespace: str) -> int:
    """Delete the suggestions dropped more than DROPPED_KEEP_DAYS ago, every version."""
    cuts = await entity_pairs.expired_dropped(
        org, namespace, keep_days=DROPPED_KEEP_DAYS, limit=PAIRS_PER_PASS_MAX, ch=ch
    )
    if cuts:
        await entity_pairs.delete_suggestions(org, namespace, cuts, ch=ch)
    return len(cuts)
