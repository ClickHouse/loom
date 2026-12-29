"""Orphaned decisions: per-item decisions of a collection that no one can read, counted for
the collection's admins and deleted by them (docs/architecture/decision-lineage.md, The
orphaned purge).

A per-item decision is orphaned once no live item of its list origin is left to govern it
(`origin_item` emptied, `store.decision_orphans`): no list admits anyone to it. The
`decision_orphaned` worklist kind gives the collection one entry, its count of them in
`open_count`, with no title, text, key or source. `decision.purge_orphaned` counts and
hashes them in a dry run, and with the dry run's hash marks each one's edges `retired` with
cause `orphaned` and no text, an edge's privacy cause kept, then touches the mirror's write
mark: the decision cascade's next pass selects each marked key and deletes it whole, under
the privacy cause behind it if any, across its passes, so no request waits on a mutation. A
marked decision leaves the count at once. Every call first checks that a decision cascade
runs to finish the purge (`cascade_runs`). A decision whose item a presenter lists again is
governed by it and is served once more, and is left unmarked by a purge that read it before
the listing.
"""

from __future__ import annotations

import hashlib
from collections.abc import Sequence
from datetime import datetime
from typing import Final

from server.core import namespace_write_marks
from server.core.ch import decision_reads, get_client, own_write_reads
from server.core.errors import PreconditionFailedError
from server.knowledge.domain.removals import PRIVACY_CAUSES
from server.memory.api.models_decision import (
    DecisionPurgeOrphanedInput,
    DecisionPurgeOrphanedOutput,
)
from server.memory.app import decision_mirror
from server.memory.app.decisions import parse_record_json
from server.memory.domain.lineage import (
    EXTRACTOR_WRITER,
    ORPHANED_CAUSE,
    LineageEdge,
    orphan_marked,
)
from server.memory.domain.worklist import DECISION_ORPHANED, Caller, Entry
from server.memory.store import active_decision_records, decision_sources
from server.memory.store import decision_orphans as store
from server.settings import settings

# not a setting: the most orphaned decisions one count reads and one purge takes; past it
# the count is a floor and a purge takes the first by memory id
ORPHANS_MAX: Final = 10_000
# The worklist entry's label: it names no decision.
LABEL: Final = "Orphaned decisions"
CASCADE_OFF: Final = (
    "Decisions are deleted by the decision cascade, which does not run on this deployment: "
    "an operator turns it on (LOOM_DECISION_CASCADE_ENABLED) and runs background workers "
    "(LOOM_BACKGROUND_WORKERS)."
)
CHANGED: Final = (
    "The orphaned decisions changed since the dry run: run it again without "
    "`preview_sha256` and confirm the hash it answers."
)


def cascade_runs() -> bool:
    """Whether a decision cascade runs to finish a purge: `decision_cascade_enabled`, and
    where nothing runs outside this process (chDB) this process's workers running it. On a
    server a workers pod runs what a serving process does not, and its switches are not
    visible here, so the setting alone decides."""
    from server.workers import registry

    if not settings.decision_cascade_enabled:
        return False
    if not registry.runs_nowhere_else():
        return True
    return settings.workers_mode() != "off" and "decision_cascade" in (
        registry.enabled_worker_names()
    )


async def count(org: str, collection: str) -> tuple[int, bool, datetime | None]:
    """The collection's orphaned decisions up to `ORPHANS_MAX`, whether more are, and when
    the oldest counted one was last written (None for none)."""
    mirror = await decision_mirror.item_mirror(org, collection)
    if not mirror:
        return 0, False, None
    with decision_reads():
        n, oldest = await store.count(org, mirror, ORPHANS_MAX + 1)
    return min(n, ORPHANS_MAX), n > ORPHANS_MAX, oldest


async def any_orphaned(org: str, collection: str) -> bool:
    """Whether the collection holds an orphaned decision, read without the sort and the
    count of `count` (`store.exists`)."""
    mirror = await decision_mirror.item_mirror(org, collection)
    if not mirror:
        return False
    with decision_reads():
        return await store.exists(org, mirror)


async def ids(
    org: str, collection: str, *, limit: int = ORPHANS_MAX
) -> tuple[str, list[tuple[str, str]]]:
    """The collection's live mirror and its first `limit` orphaned decisions in memory-id
    order, each as (memory id, key); ('', []) for a collection with none."""
    mirror = await decision_mirror.item_mirror(org, collection)
    if not mirror:
        return "", []
    with decision_reads():
        return mirror, await store.ids(org, mirror, limit)


async def mark(org: str, mirror: str, memory_keys: Sequence[str]) -> int:
    """Mark the decisions at `memory_keys` of `mirror` that are still orphaned for the
    cascade's purge: the edges of theirs that take the mark (`_to_mark`), any
    incarnation's, written `retired` with cause `orphaned` and their quotes, speaker and
    check flags emptied, only at the version read; then the mirror's write mark touched,
    so the cascade sweeps it at its next pass. A key whose active record names a governing
    item again, handed back to an item a presenter lists since the keys were read, is
    left unmarked (`_still_orphaned`): the cascade deletes a marked key whatever its head.
    Answers the keys with a marked edge after the write: a key each of whose edges was
    rewritten since the read, or with no edge to take the mark, stays orphaned for the
    next call."""
    # The record and edge reads choose what the cascade erases, so they run as decision
    # reads.
    with own_write_reads(), decision_reads():
        still = await _still_orphaned(org, mirror, memory_keys)
        if not still:
            return 0
        keys = [(mirror, *EXTRACTOR_WRITER, k) for k in still]
        held = await decision_sources.edges_of_decisions(org, keys)
        await decision_sources.set_edge_state(
            [e for of_key in held.values() for e in _to_mark(of_key)],
            state="retired",
            cause=ORPHANED_CAUSE,
            scrub_text=True,
        )
        after = await decision_sources.edges_of_decisions(org, keys)
    namespace_write_marks.touch(org, mirror, "memory")
    return sum(orphan_marked(of_key) for of_key in after.values())


async def _still_orphaned(org: str, mirror: str, memory_keys: Sequence[str]) -> list[str]:
    """The keys of `memory_keys` whose active record in `mirror` governs from no item, read
    again as written: none of a key relisted, or written again or deleted, since the keys
    were read."""
    held = await active_decision_records(org, mirror, list(memory_keys), ch=get_client())
    return [
        r.memory_key
        for r in held
        if not decision_mirror.governing_item(parse_record_json(r.record_json))
    ]


def _to_mark(edges: Sequence[LineageEdge]) -> list[LineageEdge]:
    """The edges of one decision the purge's mark is written on: each one not deleted or
    marked that carries no privacy cause, which the cascade's delete runs under (a
    provider's terms purge what was derived from the decision, an erasure deletes its
    edges), as its own phase 1 leaves one (`decision_cascade_acts._mark`). An unmarked
    decision every edge of which carries one takes the mark on its first `kept` edge, whose
    cause a keep copied from its document's removal, which the cascade reads again; with
    none, each edge is a privacy mark, which already selects it for the cascade."""
    standing = [e for e in edges if e.state != "deleted"]
    free = [e for e in standing if e.cause not in (*PRIVACY_CAUSES, ORPHANED_CAUSE)]
    if free or orphan_marked(standing):
        return free
    return [e for e in standing if e.state == "kept"][:1]


def preview_sha256(memory_ids: Sequence[str]) -> str:
    """The hash a purge confirms: of the sorted memory ids, one a line."""
    return hashlib.sha256("\n".join(sorted(memory_ids)).encode()).hexdigest()


async def handle_decision_purge_orphaned(
    input: DecisionPurgeOrphanedInput,
) -> DecisionPurgeOrphanedOutput:
    """decision.purge_orphaned: refused `cascade_off` before anything is read when no
    decision cascade runs. Without `preview_sha256`, the dry run: the collection's orphaned
    decisions counted and hashed, the first `ORPHANS_MAX` by memory id, nothing deleted.
    With the dry run's hash, that set marked for the cascade's purge (`mark`); another hash
    is refused `preview_changed`, so a decision readable again since the dry run is never
    deleted."""
    if not cascade_runs():
        raise PreconditionFailedError(CASCADE_OFF, reason="cascade_off")
    mirror, found = await ids(input.org, input.namespace, limit=ORPHANS_MAX + 1)
    capped, found = len(found) > ORPHANS_MAX, found[:ORPHANS_MAX]
    sha = preview_sha256([memory_id for memory_id, _ in found])
    out = DecisionPurgeOrphanedOutput(count=len(found), capped=capped, preview_sha256=sha)
    if not input.preview_sha256:
        return out
    if input.preview_sha256 != sha:
        raise PreconditionFailedError(CHANGED, reason="preview_changed")
    if found:
        out.queued = await mark(input.org, mirror, [key for _, key in found])
    return out


def purge_audit_subject(
    inp: DecisionPurgeOrphanedInput, out: dict[str, object]
) -> dict[str, object]:
    """What a purge's audit row records: the count, whether it was capped, the keys
    queued and the hash; no decision's id, key or text."""
    return {
        "count": out["count"],
        "capped": out["capped"],
        "queued": out["queued"],
        "preview_sha256": out["preview_sha256"],
        "dry_run": not inp.preview_sha256,
    }


async def orphaned_waiting(
    org: str, namespace: str, limit: int, caller: Caller
) -> tuple[int, bool, list[Entry]]:
    """The `decision_orphaned` kind: one entry for a collection whose mirror holds orphaned
    decisions, its count of them in `open_count` (a floor with `state` `capped` past
    `ORPHANS_MAX`) and the oldest one's last write in `waiting_since`, naming no decision;
    none when it holds none. A read of no entry (`limit` 0, as a count-only read and the
    badge make) answers the kind's total alone, from a read of whether any is orphaned,
    never the capped count. The kind's listing role already asked for an admin of the
    collection."""
    if limit == 0:
        return int(await any_orphaned(org, namespace)), False, []
    n, capped, oldest = await count(org, namespace)
    if not n or oldest is None:
        return 0, False, []
    entry = Entry(
        kind=DECISION_ORPHANED,
        target_kind="memory",
        # The collection is the address; no decision is named.
        target_key="",
        agent="-",
        ref="",
        revision=None,
        state="capped" if capped else "open",
        label=LABEL,
        waiting_since=oldest,
        open_count=n,
    )
    return 1, False, [entry]


__all__ = [
    "LABEL",
    "ORPHANS_MAX",
    "any_orphaned",
    "cascade_runs",
    "count",
    "handle_decision_purge_orphaned",
    "ids",
    "mark",
    "orphaned_waiting",
    "preview_sha256",
    "purge_audit_subject",
]
