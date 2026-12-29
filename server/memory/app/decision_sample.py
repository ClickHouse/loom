"""What a deployment decision stratum reads of mined decisions
(`server.knowledge.app.decision_strata`): each origin's sampled decisions and which people
fields each mined version states when it draws, which sampled decisions a reader's read
returns when a reply names them, each sampled decision's standing review by a person once
it is drawn, and the mined decisions that quote the documents it labelled. The decisions
mined from the namespace's per-item items, held in its live mirror, are drawn and named
only for a caller the current list of the item each governs from admits
(`decision_mirror.Admission`)."""

from __future__ import annotations

import asyncio
from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import date
from typing import Final

from server.core.ch import decision_reads
from server.core.datetimes import naive_utc_now
from server.core.hashing import served_content_sha256
from server.knowledge.app import source_access
from server.memory.app import decision_mirror
from server.memory.app.decision_trust import row_facts
from server.memory.app.decisions import parse_record_json
from server.memory.domain.decision_people import People, read_people
from server.memory.domain.lineage import EXTRACTOR_AGENT, EXTRACTOR_WRITER, quotes_from_json
from server.memory.domain.review_state import (
    ReviewOutcome,
    ReviewRecord,
    adopted,
    derive_confirmation,
    live_reviews,
    standing_reject,
)
from server.memory.domain.sensitive_retention import lapsed
from server.memory.store import decision_reviews, records
from server.memory.store.decision_sample import edges_on_items
from server.memory.store.decision_sample import mined_candidates as mined_candidates
from server.memory.store.reads import heads_by_ids
from server.memory.store.rows import MemoryRow

# The bases under which the miner states a people field itself: said in the item, or read
# from an upstream field. An asserted, reviewed or self basis is no statement of the miner.
STATED_BASES: Final = frozenset({"stated", "field"})
# Each people field a record holds, by the name a precision item's body gives it.
_PEOPLE_KEYS: Final = {"decision_maker": "maker", "owner": "owner", "due": "due"}

_Ref = tuple[str, str]


@dataclass(frozen=True, slots=True)
class Review:
    """A sampled decision's standing review by a person."""

    outcome: ReviewOutcome
    # The people fields (`maker`, `owner`, `due`) a standing correction changed on the way
    # to the decision's current content.
    corrected: frozenset[str] = frozenset()


@dataclass(frozen=True, slots=True)
class MinedOn:
    """A mined decision as the sampled documents it quotes hold it."""

    namespace: str
    memory_key: str
    # (doc_namespace, source_uri, char_start, char_end) of each located quote on a sampled
    # document, the offsets in the document's whole text at its pinned revision
    quotes: tuple[tuple[str, str, int, int], ...]
    # The people fields its record states; '' or None for a field it does not state.
    maker: str = ""
    owner: str = ""
    due: date | None = None


async def _people(org: str, refs: Iterable[_Ref]) -> dict[_Ref, People]:
    """The people fields of the extractor's active record of each `(namespace,
    memory_key)` of `refs` that the request reads: none for a key whose active record
    another writer holds, and a key with no active record the request's label condition
    keeps is absent."""
    by_namespace: dict[str, list[str]] = defaultdict(list)
    for namespace, key in refs:
        by_namespace[namespace].append(key)
    out: dict[_Ref, People] = {}
    for namespace, keys in by_namespace.items():
        for r in await records.active_decision_records(org, namespace, keys):
            if r.identity[0] != EXTRACTOR_AGENT:
                out[(namespace, r.memory_key)] = People()
                continue
            record = parse_record_json(r.record_json)
            out[(namespace, r.memory_key)] = read_people(record, writer_agent=EXTRACTOR_AGENT)
    return out


async def people_stated(org: str, refs: Iterable[_Ref]) -> dict[_Ref, dict[str, bool]]:
    """For each `(namespace, memory_key)` of `refs` whose active record the request reads,
    whether the extractor's record states its decision maker, owner and due date (`maker`,
    `owner`, `due`). A field a record does not hold, or holds under another basis, reads
    False; so does every field of a key whose active record another writer holds. A key
    with no active record the request's label condition keeps is absent."""
    return {
        ref: {
            "maker": people.decision_maker_basis in STATED_BASES,
            "owner": people.owner_basis in STATED_BASES,
            "due": people.due_basis in STATED_BASES,
        }
        for ref, people in (await _people(org, refs)).items()
    }


async def mined_on_items(
    org: str, namespaces: Sequence[str], items: Sequence[tuple[str, str, int]]
) -> list[MinedOn]:
    """The extractor's decisions of `namespaces` with a live edge on one of `items`
    (doc_namespace, source_uri, revision) at that revision, each with those edges' located
    quotes and the people fields its active record states under a stated basis. A quote
    with no offsets is left out, and so is a decision with no located quote, or with no
    active record the request's label condition keeps: as a draw leaves it out of its
    sample, a report counts no decision its caller's read hides."""
    quotes: dict[_Ref, list[tuple[str, str, int, int]]] = defaultdict(list)
    for r in await edges_on_items(org, namespaces, items):
        for q in quotes_from_json(str(r["quotes"])):
            if q.char_start is not None and q.char_end is not None:
                quotes[(str(r["namespace"]), str(r["memory_key"]))].append(
                    (str(r["doc_namespace"]), str(r["source_uri"]), q.char_start, q.char_end)
                )
    people = await _people(org, quotes)
    out: list[MinedOn] = []
    for (namespace, key), located in quotes.items():
        if (p := people.get((namespace, key))) is None:
            continue
        out.append(
            MinedOn(
                namespace,
                key,
                tuple(located),
                maker=p.decision_maker.name
                if p.decision_maker and p.decision_maker_basis in STATED_BASES
                else "",
                owner=p.owner.name if p.owner and p.owner_basis in STATED_BASES else "",
                due=p.due if p.due_basis in STATED_BASES else None,
            )
        )
    return out


async def served_decisions(
    org: str, namespace: str, refs: Iterable[tuple[str, str]]
) -> set[tuple[str, str]]:
    """The `(memory_key, memory_id)` pairs of `refs`, each a decision the extractor mined
    (`mined_candidates`), whose row the request reads in `namespace` as `memory.get_by_id`
    serves it: the extractor's live row at the key holds that id, the request's label
    scope admits that row (`heads_by_ids`), and it is not a `high` row past its retention
    (`lapsed`). A sampled decision's id, key and lineage are named only while the
    decision is served to the reader, so one purged or deleted is not read, whichever
    writer's record holds its key, nor one whose key the extractor holds under a new id,
    nor one whose row carries a removal the reader does not hold. The read decides
    whether an item is listed or its claim released, so its statements are decision
    statements. No ref, no read."""
    asked = set(refs)
    if not asked:
        return set()
    with decision_reads():
        heads = await heads_by_ids(org, namespace, sorted({mid for _, mid in asked}))
    now = naive_utc_now()
    return {
        (head.memory_key, memory_id)
        for memory_id, head in heads.items()
        if (head.agent, head.user_id, head.session_id) == EXTRACTOR_WRITER
        and not lapsed(head.sensitivity, head.expires_at, now)
    } & asked


async def item_admission(org: str, collection: str) -> decision_mirror.Admission | None:
    """Who reads the per-item decisions of `collection` a stratum draws and names, held in
    its one live mirror (`decision_mirror.item_mirrors`): that mirror's admission, for a
    caller's own read that may be served a mirrored copy (`source_access.serves_copies`)
    and whose per-item read plan may admit one (`Admission.opens`), as every read that
    folds them in decides. None, with no read of the mirror, for any other read, and for
    a collection with no live mirror or several: a stale or retired mirror is never read."""
    if not source_access.serves_copies([collection]):
        return None
    mirror = (await decision_mirror.item_mirrors(org, [collection])).get(collection, "")
    if not mirror:
        return None
    admission = decision_mirror.Admission(org, collection, mirror)
    return admission if await admission.opens() else None


async def served_item_decisions(
    org: str, collection: str, refs: Iterable[tuple[str, str, str]]
) -> set[tuple[str, str]]:
    """The `(memory_key, memory_id)` pairs of `refs`, each `(mirror, memory_key,
    memory_id)` a per-item decision of `collection` sampled in a mirror, that the request
    reads now: held in the collection's live mirror, whose admission admits the request
    (`item_admission`), served there as `served_decisions` serves a row of the namespace,
    and admitted to the caller by the current list of the item it governs from
    (`Admission.admit`). One sampled in a mirror that is no longer the live one is not
    read. None, with no read of the mirror's rows, while the request is admitted to no
    per-item decision; a check that fails admits none, and one that raises fails the
    read."""
    asked = set(refs)
    if not asked:
        return set()
    admission = await item_admission(org, collection)
    if admission is None:
        return set()
    held = {(key, memory_id) for mirror, key, memory_id in asked if mirror == admission.mirror}
    served = await served_decisions(org, admission.mirror, held)
    admitted = await admission.admit(sorted({key for key, _ in served}))
    return {(key, memory_id) for key, memory_id in served if key in admitted}


async def reviews(org: str, refs: Iterable[_Ref]) -> dict[_Ref, Review]:
    """For each `(namespace, memory_id)` of `refs`, the decision's standing review by a
    person, whoever made it, folded from its review records and its attestation as every
    read folds them (`review_state.adopted`): `wrong` while a mark stands, `correct` while
    a person's confirm or correction stands at its current content, with the people fields
    the corrections changed, else `pending`. A decision deleted or no longer the head of
    its key in the namespace (`heads_by_ids`), or one past the record limit, is
    `pending`. The records are read a form field's worth of decisions at a time
    (`decision_reviews.records_of`), beside the heads' reads of each namespace."""
    pairs = list(refs)
    by_namespace: dict[str, list[str]] = defaultdict(list)
    for namespace, memory_id in pairs:
        by_namespace[namespace].append(memory_id)
    read, heads = await asyncio.gather(
        decision_reviews.records_of(org, pairs),
        asyncio.gather(*(heads_by_ids(org, ns, ids) for ns, ids in by_namespace.items())),
    )
    out: dict[_Ref, Review] = {}
    for (namespace, ids), found in zip(by_namespace.items(), heads, strict=True):
        for memory_id in ids:
            head = found.get(memory_id)
            out[(namespace, memory_id)] = _PENDING if head is None else _review(head, read)
    return out


_PENDING: Final = Review("pending")


def _review(head: MemoryRow, read: decision_reviews.RecordsRead) -> Review:
    sha = served_content_sha256(head.value)
    facts = row_facts(head, current_sha256=sha)
    try:
        folded = adopted(read.get(str(head.memory_id)), facts)
    except decision_reviews.RecordsTooMany:
        return _PENDING
    if standing_reject(folded) is not None:
        return Review("wrong")
    confirmation = derive_confirmation(folded, current_sha256=sha, head_actor=facts.head_actor)
    if confirmation.state == "unconfirmed":
        return _PENDING
    return Review("correct", corrected_people(folded, current_sha256=sha))


def corrected_people(records: Sequence[ReviewRecord], *, current_sha256: str) -> frozenset[str]:
    """The people fields the standing corrections changed on the way to `current_sha256`:
    each correction whose content leads to it, followed back through the content each
    corrected, by a precision item's names for them."""
    by_after: dict[str, list[ReviewRecord]] = defaultdict(list)
    for r in live_reviews(records):
        if r.action == "correct":
            by_after[r.sha256_after].append(r)
    changed: set[str] = set()
    seen: set[str] = set()
    todo = [current_sha256]
    while todo:
        sha = todo.pop()
        if sha in seen:
            continue
        seen.add(sha)
        for r in by_after.get(sha, ()):
            changed.update(r.fields)
            todo.append(r.sha256_before)
    return frozenset(_PEOPLE_KEYS[f] for f in changed if f in _PEOPLE_KEYS)


__all__ = [
    "STATED_BASES",
    "MinedOn",
    "Review",
    "corrected_people",
    "item_admission",
    "mined_candidates",
    "mined_on_items",
    "people_stated",
    "reviews",
    "served_decisions",
    "served_item_decisions",
]
