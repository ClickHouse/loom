"""What a decision purge of the namespace's name alone left in its derived shadow
(docs/architecture/decision-lineage.md, "Residue in the derived shadow").

A labelled write stores an extractor decision in the namespace's derived shadow with its
identity, key and id, and leaves a tombstone under the namespace's name, where the
decision's edges stay. A purge that took the namespace's name alone (one a build N-1
replica ran, or one that ran before the purge took both names) deleted the rows there and
wrote the key's edges `deleted`, and left the rows in the shadow: the decision's text, its
history and copies, served to the shadow's readers. No candidate arm selects a key whose
edges all read `deleted`, so the cascade never judges it again.

The lineage worker's pass reads the shadow's extractor keys a page at a time by their
history (`decision_sources.shadow_keys`), with each key's edges under the namespace. A key
is residue when every one of its edges reads `deleted`, one of them names the memory id of
its newest version there, none was written by a decision move (whose purge takes the
namespace's name alone by design: the decision lives on where it moved), and that version
is older than `SETTLE_NS` (the extractor writes a row before its edges). Each is judged as
the cascade judges a decision's row in the shadow: a served row a person or a process
stands behind (`decision_lineage.frozen_by`) stays, unless a provider's terms or the
orphaned purge took the decision; a served row whose author is not read waits, since the
frozen rule is never guessed; any other row, a tombstone or history alone, is purged there
with every version and copy (`decision_purge.purge_other_name`), over the head version the
pass judged, so a write since leaves the key for a later pass. Every `deleted` edge comes
from a purge, which takes both names on this build, so no residue key calls for a retire.

Each row whose head the purge took is audited `deleted` (`decision.cascade`, reason
`source_removed:<cause>`), carrying the label of the row as the pass read it, and counted
in the pass's `deleted`; a subject names no document, since a `deleted` edge keeps no
address. Nothing is written to the edges: they read `deleted` already.
"""

from __future__ import annotations

import time
from collections import Counter
from collections.abc import Mapping
from typing import Any, Final, Literal, NamedTuple

from server.core import audit_label
from server.knowledge.domain.removals import TERMS_CAUSES
from server.memory.app import decision_lineage, decision_purge
from server.memory.domain.lineage import (
    CASCADE_ACTOR,
    EXTRACTOR_WRITER,
    MOVED_CAUSE,
    ORPHANED_CAUSE,
)
from server.memory.domain.provenance import pipeline_actor
from server.memory.store import MemoryRow
from server.memory.store import decision_sources as store
from server.memory.store.decision_purge import GROUP_KEYS
from server.memory.store.decision_sources import ShadowKey
from server.memory.store.rows import IdentityKey
from server.observability import audit, metrics

# not a setting: the shadow's keys one pass reads in a namespace
PAGE_KEYS: Final = 2000
# not a setting: how old a row's newest version is before the pass judges it; the
# extractor writes a row, then its edges (`decision_lineage.record_mined`)
SETTLE_NS: Final = 3600 * 10**9


class Swept(NamedTuple):
    """One namespace's turn: where the next starts ('' from the first key) and whether it
    is owed soon (a page cut at its bound, or a purge not confirmed or put off)."""

    after: str
    behind: bool


def _ident(org: str, namespace: str, key: str) -> IdentityKey:
    """The extractor's row at `key` under `namespace`: what the reads under the key's
    other name take (`decision_purge.rows_under_other_name`)."""
    return (org, namespace, *EXTRACTOR_WRITER, key)


def residue_cause(found: ShadowKey, settled_before: int) -> str | None:
    """The cause of the purge whose confirm left `found`'s rows in the shadow, or None
    where they are not its residue: a key with an edge that is not `deleted` (the cascade
    judges its row there), one no `deleted` edge of which names the memory id of its
    newest version (another incarnation's), one a decision move wrote `deleted`, and one
    whose newest version is at or after `settled_before` (nanoseconds, the writer's clock).
    Of several causes, a provider's terms first, then the first by name."""
    if found.standing_edges or found.version >= settled_before:
        return None
    causes = sorted({cause for memory_id, cause in found.purges if memory_id == found.memory_id})
    if not causes or MOVED_CAUSE in causes:
        return None
    return next((c for c in causes if c in TERMS_CAUSES), causes[0])


def _judged(
    row: MemoryRow | None, cause: str, author: str | None
) -> Literal["take", "keep", "wait"]:
    """What the pass does to a residue key whose head in the shadow is `row`: a served row
    a person or a process stands behind stays, and one whose author was not read waits,
    unless a provider's terms or the orphaned purge took the decision (no one stands
    behind a row then); every other row goes."""
    if row is None or not decision_lineage.served(row):
        return "take"
    if cause in TERMS_CAUSES or cause == ORPHANED_CAUSE:
        return "take"
    if author is None:
        return "wait"
    return "keep" if decision_lineage.frozen_by(row, None, content_author=author) else "take"


async def sweep(
    org: str, namespace: str, *, after: str, pass_id: str, counts: Counter[str]
) -> Swept:
    """One page of `namespace`'s shadow from `after`: its residue keys judged and purged
    there, a group of at most `GROUP_KEYS` keys at a time, and audited. Purges wait while
    the mutation tables are behind (`decision_purge.mutations_behind`)."""
    page = await store.shadow_keys(org, namespace, PAGE_KEYS, after=after)
    cut = len(page) >= PAGE_KEYS
    following = page[-1].memory_key if cut else ""
    settled = time.time_ns() - SETTLE_NS
    found = {k.memory_key: c for k in page if (c := residue_cause(k, settled)) is not None}
    if not found:
        return Swept(following, cut)
    if await decision_purge.mutations_behind():
        return Swept(after, True)
    idents = {k: _ident(org, namespace, k) for k in found}
    heads = await decision_purge.rows_under_other_name(list(idents.values()))
    served = [row for row in heads.values() if decision_lineage.served(row)]
    authors = await decision_lineage.content_authors_of(org, namespace, served) if served else {}
    taken = [
        k
        for k, cause in found.items()
        if _judged(heads.get(idents[k]), cause, authors.get(k)) == "take"
    ]
    left = False
    for start in range(0, len(taken), GROUP_KEYS):
        group = taken[start : start + GROUP_KEYS]
        read = {k: heads[idents[k]] for k in group if idents[k] in heads}
        left |= await _purge(org, namespace, group, read, found, pass_id, counts)
    return Swept(following, cut or left)


async def _purge(
    org: str,
    namespace: str,
    group: list[str],
    read: Mapping[str, MemoryRow],
    causes: Mapping[str, str],
    pass_id: str,
    counts: Counter[str],
) -> bool:
    """One group purged under the shadow's name over the heads the pass read (`read`),
    then audited: whether a key of it is left (a head written since, its rows not all gone
    yet). A key whose head moved since is left out of the group, which runs again without
    it."""
    left = False
    while group:
        try:
            with pipeline_actor(CASCADE_ACTOR):
                confirmed = await decision_purge.purge_other_name(
                    org,
                    [(namespace, *EXTRACTOR_WRITER, k) for k in group],
                    vectors="now",
                    held_at={k: int(row.version) for k, row in read.items() if k in group},
                )
        except decision_purge.HeadsMoved as e:
            left = True
            group = [k for k in group if k not in e.keys]
            continue
        left |= len(confirmed) < len(group)
        break
    gone = [k for k in group if k in read]
    still = await decision_purge.rows_under_other_name([_ident(org, namespace, k) for k in gone])
    subjects = [
        _subject(org, namespace, read[k], causes[k], pass_id)
        for k in gone
        if _ident(org, namespace, k) not in still
    ]
    counts["deleted"] += len(subjects)
    metrics.record_decision_cascade("deleted", len(subjects))
    await audit.emit_many(
        "decision.cascade", org=org, namespace=namespace, actor=CASCADE_ACTOR, subjects=subjects
    )
    return left


def _subject(org: str, namespace: str, row: MemoryRow, cause: str, pass_id: str) -> dict[str, Any]:
    """The audit subject of a residue row the purge took: its memory id, the act and the
    purge's cause, carrying the row's label (`audit_label.label_of`), so only a reader of
    the row is served it. It names no document: a `deleted` edge keeps no address."""
    subject = {
        "memory_id": str(row.memory_id),
        "action": "deleted",
        "reason": f"source_removed:{cause}",
        "cause": cause,
        "pass_id": pass_id,
    }
    return audit_label.with_labels(org, namespace, subject, [audit_label.label_of(row)])
