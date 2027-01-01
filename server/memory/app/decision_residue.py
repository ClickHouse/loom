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
its newest version there, and that version is older than `SETTLE_NS` (the extractor writes
a row before its edges). Two purges of this build take the namespace's name alone and
leave the key's rows in the shadow on purpose, and the pass leaves what they leave: a
decision move's (`moved`: the decision lives on where it moved), and one that keeps the
row there a person or a process stands behind, which writes the reason to `kept_by` of the
edges it writes `deleted` (`decision_purge.purge_decisions`' `kept_there`). Every other
purge of this build takes both names, so no residue key calls for a retire.

Each residue key is judged as the cascade judges a decision's row in the shadow, over the
head read at the version the page read (a head at another version, written since or not
in the history yet, leaves the key for a later turn): a served row a person or a process
stands behind (`decision_lineage.frozen_by`) stays, unless a provider's terms or the
orphaned purge took the decision, and under a privacy cause its history loses the texts
the extractor wrote there, its own text kept (`decision_purge.redact_other_name`); a
served row whose author is not read waits, since the frozen rule is never guessed; any
other row, a tombstone or history alone, is purged there with every version and copy
(`decision_purge.purge_other_name`), over the head version the pass judged, so a write
since leaves the key for a later pass. Under a provider's terms the rows derived from the
decision go first (`decision_cascade_acts.purge_derived_of`), and a key whose derived rows
are not all gone waits.

Each row whose head the purge took is audited `deleted` (`decision.cascade`, reason
`source_removed:<cause>`), carrying the label of the row as the pass read it, and counted
in the pass's `deleted`; a subject names no document, since a `deleted` edge keeps no
address. Nothing is written to the edges: they read `deleted` already.
"""

from __future__ import annotations

import logging
import time
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Final, Literal, NamedTuple

from server.core import audit_label
from server.knowledge.domain.removals import PRIVACY_CAUSES, TERMS_CAUSES
from server.memory.app import decision_cascade_acts, decision_lineage, decision_purge
from server.memory.domain.lineage import (
    CASCADE_ACTOR,
    EXTRACTOR_ACTORS,
    EXTRACTOR_WRITER,
    MOVED_CAUSE,
    ORPHANED_CAUSE,
)
from server.memory.domain.provenance import pipeline_actor
from server.memory.domain.trust import row_content_sha256
from server.memory.store import MemoryRow
from server.memory.store import decision_sources as store
from server.memory.store.decision_purge import GROUP_KEYS
from server.memory.store.decision_sources import ShadowKey
from server.memory.store.rows import IdentityKey
from server.observability import audit, metrics
from server.workers import pass_context

log = logging.getLogger(__name__)

# not a setting: the shadow's keys one pass reads in a namespace
PAGE_KEYS: Final = 2000
# not a setting: how old a row's newest version is before the pass judges it; the
# extractor writes a row, then its edges (`decision_lineage.record_mined`)
SETTLE_NS: Final = 3600 * 10**9


class Swept(NamedTuple):
    """One namespace's turn: where the next starts ('' from the first key), whether its
    page was cut at its bound, and whether a key of it is left (a purge not confirmed or
    put off, a head at another version, a redaction or derived rows left)."""

    after: str
    cut: bool
    left: bool

    @property
    def behind(self) -> bool:
        """Whether the next turn is owed at the next pass."""
        return self.cut or self.left


@dataclass(slots=True)
class _Page:
    """A page's residue keys as the turn judged them: the purge's cause of each, the head
    read of each that has one, those the turn takes, those it keeps under a privacy cause,
    and whether a key is left for a later turn."""

    causes: Mapping[str, str]
    heads: Mapping[str, MemoryRow]
    taken: list[str] = field(default_factory=list)
    kept: list[str] = field(default_factory=list)
    left: bool = False


def _ident(org: str, namespace: str, key: str) -> IdentityKey:
    """The extractor's row at `key` under `namespace`: what the reads under the key's
    other name take (`decision_purge.rows_under_other_name`)."""
    return (org, namespace, *EXTRACTOR_WRITER, key)


def residue_cause(found: ShadowKey, settled_before: int) -> str | None:
    """The cause of the purge whose confirm left `found`'s rows in the shadow, or None
    where they are not its residue: a key with an edge that is not `deleted` (the cascade
    judges its row there), one no `deleted` edge of which names the memory id of its
    newest version (another incarnation's), one a decision move wrote `deleted`, one whose
    purge kept its row there for a person or a process (`kept_by`), and one whose newest
    version is at or after `settled_before` (nanoseconds, the writer's clock). Of several
    causes, a provider's terms first, then the first by name."""
    if found.standing_edges or found.version >= settled_before:
        return None
    own = [(cause, kept) for memory_id, cause, kept in found.purges if memory_id == found.memory_id]
    causes = sorted({cause for cause, _kept in own})
    if not causes or MOVED_CAUSE in causes or any(kept for _cause, kept in own):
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
    """One page of `namespace`'s shadow from `after`: its residue keys judged (`_judge`),
    the history of each kept under a privacy cause redacted (`_redact_kept`), the rows
    derived from each taken under a provider's terms purged (`_derived_gone`), then the
    taken keys purged there, a group of at most `GROUP_KEYS` keys at a time, and audited.
    Nothing is sent while the mutation tables are behind
    (`decision_purge.mutations_behind`)."""
    page = await store.shadow_keys(org, namespace, PAGE_KEYS, after=after)
    cut = len(page) >= PAGE_KEYS
    following = page[-1].memory_key if cut else ""
    settled = time.time_ns() - SETTLE_NS
    causes = {k.memory_key: c for k in page if (c := residue_cause(k, settled)) is not None}
    if not causes:
        return Swept(following, cut, False)
    if await decision_purge.mutations_behind():
        return Swept(after, False, True)
    judged = await _judge(org, namespace, causes, {k.memory_key: k.version for k in page})
    left = await _redact_kept(org, namespace, judged, counts)
    taken = await _derived_gone(org, namespace, judged, pass_id, counts)
    for start in range(0, len(taken), GROUP_KEYS):
        pass_context.check_stop()
        group = taken[start : start + GROUP_KEYS]
        left |= await _purge(org, namespace, group, judged, pass_id, counts)
    return Swept(following, cut, left or judged.left)


async def _judge(
    org: str, namespace: str, causes: Mapping[str, str], versions: Mapping[str, int]
) -> _Page:
    """The residue keys' heads in the shadow, read once, and the authors of the served
    ones, each key judged (`_judged`) over a head at the version the page read, or none.
    A head at another version (a write since the page's read, or one whose history has not
    reached `loom.memory_versions` yet) leaves its key for a later turn."""
    idents = {k: _ident(org, namespace, k) for k in causes}
    read = await decision_purge.rows_under_other_name(list(idents.values()))
    heads = {k: read[i] for k, i in idents.items() if i in read}
    served = [row for row in heads.values() if decision_lineage.served(row)]
    authors = await decision_lineage.content_authors_of(org, namespace, served) if served else {}
    page = _Page(causes, heads)
    for k, cause in causes.items():
        head = heads.get(k)
        if head is not None and int(head.version) != versions[k]:
            page.left = True
            continue
        act = _judged(head, cause, authors.get(k))
        if act == "take":
            page.taken.append(k)
        elif act == "keep" and cause in PRIVACY_CAUSES:
            page.kept.append(k)
    return page


async def _redact_kept(org: str, namespace: str, page: _Page, counts: Counter[str]) -> bool:
    """The history of each row kept under a privacy cause, as the cascade redacts that of
    a row it keeps in the shadow: the memory versions there that state a text the
    extractor wrote (`EXTRACTOR_ACTORS`), its row's own text kept, redacted
    (`decision_purge.redact_other_name`), since the purge that took the namespace's name
    took every text of the decision there. Answers whether a version is left, one whose
    write had not reached ClickHouse's history included. A version refused as the row's
    live head, which only a head written there since the read can be, is counted
    `other_name_refused`, logged and noted a failure of the pass."""
    left = False
    for k in page.kept:
        key = (namespace, *EXTRACTOR_WRITER, k)
        keeping = {row_content_sha256(page.heads[k])}
        found = await decision_purge.stating_under_other_name(
            org, key, (), keeping=keeping, written_by=EXTRACTOR_ACTORS
        )
        if not found:
            continue
        out = await decision_purge.redact_other_name(
            org, key, (), found=found, keeping=keeping, written_by=EXTRACTOR_ACTORS
        )
        left |= out.left
        if out.refused:
            counts["other_name_refused"] += out.refused
            log.warning(
                "decision_residue: %d version(s) of %s in %s/%s refused under the other name",
                out.refused,
                k,
                org,
                namespace,
            )
            pass_context.note_failure(RuntimeError("HEAD_REFUSED"), "redact_other_name")
    return left


async def _derived_gone(
    org: str, namespace: str, page: _Page, pass_id: str, counts: Counter[str]
) -> list[str]:
    """The taken keys ready for their purge: under a provider's terms, the rows derived
    from the decision go first, as the cascade purges them
    (`decision_cascade_acts.purge_derived_of`, over the decision's row in the shadow,
    audited as the cascade audits them, naming no document), and a key whose derived rows
    are not all confirmed gone is left for a later turn; every other key at once."""
    terms = [k for k in page.taken if page.causes[k] in TERMS_CAUSES]
    if not terms:
        return page.taken
    batch = decision_cascade_acts.Batch(
        org=org,
        namespace=namespace,
        pass_id=pass_id,
        heads={k: page.heads[k] for k in terms if k in page.heads},
        edges={k: [] for k in terms},
        live=lambda _ref: False,
        causes={},
        counts=counts,
    )
    done: set[str] = set()
    try:
        for cause in sorted({page.causes[k] for k in terms}):
            done |= await decision_cascade_acts.purge_derived_of(
                batch,
                [k for k in terms if page.causes[k] == cause],
                cause=cause,
                due_by=datetime.now(UTC),
                purging=set(terms),
            )
    finally:
        await audit.emit_many(
            "decision.cascade",
            org=org,
            namespace=namespace,
            actor=CASCADE_ACTOR,
            subjects=batch.subjects,
        )
    page.left |= len(done) < len(terms)
    return [k for k in page.taken if k not in terms or k in done]


async def _purge(
    org: str, namespace: str, group: list[str], page: _Page, pass_id: str, counts: Counter[str]
) -> bool:
    """One group purged under the shadow's name over the heads the pass read, then
    audited, whether or not the purge returned: whether a key of it is left (a head
    written since, its rows not all gone yet). A key whose head moved since is left out
    of the group, which runs again without it."""
    left = False
    try:
        while group:
            try:
                with pipeline_actor(CASCADE_ACTOR):
                    confirmed = await decision_purge.purge_other_name(
                        org,
                        [(namespace, *EXTRACTOR_WRITER, k) for k in group],
                        vectors="now",
                        held_at={k: int(page.heads[k].version) for k in group if k in page.heads},
                    )
            except decision_purge.HeadsMoved as e:
                left = True
                group = [k for k in group if k not in e.keys]
                continue
            left |= len(confirmed) < len(group)
            break
    finally:
        await _audit_taken(
            org, namespace, [k for k in group if k in page.heads], page, pass_id, counts
        )
    return left


async def _audit_taken(
    org: str, namespace: str, headed: list[str], page: _Page, pass_id: str, counts: Counter[str]
) -> None:
    """Each key of `headed` (those whose head the pass read) whose head is gone when read
    again, audited `deleted` and counted in the pass's `deleted`: a head the purge left
    stays unaudited for the turn that takes it."""
    if not headed:
        return
    still = await decision_purge.rows_under_other_name([_ident(org, namespace, k) for k in headed])
    subjects = [
        _subject(org, namespace, page.heads[k], page.causes[k], pass_id)
        for k in headed
        if _ident(org, namespace, k) not in still
    ]
    counts["deleted"] += len(subjects)
    metrics.record_decision_cascade("deleted", len(subjects))
    await audit.emit_many(
        "decision.cascade", org=org, namespace=namespace, actor=CASCADE_ACTOR, subjects=subjects
    )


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
