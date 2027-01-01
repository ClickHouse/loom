"""What a deployment decision stratum reads of mined decisions
(`server.knowledge.app.decision_strata`): each origin's sampled decisions and which people
fields each mined version states when it draws, which sampled decisions a reader's read
returns when a reply names them, each sampled decision's standing review by a person once
it is drawn, and the mined decisions that quote the documents it labelled: the
namespace's own, and the per-item decisions of its mirror a caller's list admits. A review
says whether the head its read judged carries a label (`audit_label.label_of`), and a
mined decision of the namespace's own whether the record its key is judged by, read
whatever the caller reads, carries one, so a report can count apart what every admin
reads. The decisions mined from the namespace's per-item items, held in its live mirror
(`decision_mirror.item_mirror`), are drawn, named and counted only for a caller the current
list of the item each governs from admits (`decision_mirror.Admission`,
`decision_mirror.counted_records`), and their rows and reviews are read as private work
(`served_item_decisions`, `item_reviews`)."""

from __future__ import annotations

import asyncio
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import date
from typing import TYPE_CHECKING, Any, Final

from server.core import audit_label
from server.core.ch import decision_reads
from server.core.datetimes import naive_utc_now
from server.core.diagnostics import private_work
from server.core.hashing import served_content_sha256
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
from server.memory.store.reads import own_heads_by_ids
from server.memory.store.rows import MemoryRow

if TYPE_CHECKING:
    from server.knowledge.app.source_access import ReadPlan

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
    # Whether the decision's head carries a label (`audit_label.label_of`), so not every
    # reader of the namespace reads it; False for a head the request does not read.
    carries_label: bool = False


@dataclass(frozen=True, slots=True)
class MinedOn:
    """A mined decision as the sampled documents it quotes hold it."""

    namespace: str
    memory_key: str
    # The memory id of its newest edge on the items read; a move copies the edges with it.
    memory_id: str
    # (doc_namespace, source_uri, char_start, char_end) of each located quote on a sampled
    # document, the offsets in the document's whole text at its pinned revision
    quotes: tuple[tuple[str, str, int, int], ...]
    # The people fields its record states; '' or None for a field it does not state.
    maker: str = ""
    owner: str = ""
    due: date | None = None
    # Whether a report's stored figures leave it out: the active record its key is judged
    # by (`records.judged_record_labels`), which the caller reads, carries a label. False
    # for a per-item decision, which is counted apart.
    carries_label: bool = False


@dataclass(frozen=True, slots=True)
class PerItemOn:
    """`per_item_on_items`' answer: the per-item decisions the caller is admitted to, and
    those it left out because the copy of the item each governs from could not be
    confirmed now (`decision_mirror.CountedRecords.unconfirmed`)."""

    found: list[MinedOn] = field(default_factory=list)
    # Their quotes and memory ids alone: the people fields are not taken, so whether the
    # gold of an item one quotes is found is not known.
    unconfirmed: list[MinedOn] = field(default_factory=list)


async def _active(org: str, refs: Iterable[_Ref]) -> dict[_Ref, records.DecisionRecord]:
    """The active record of each `(namespace, memory_key)` of `refs` that the request
    reads in the namespace itself, none of its derived shadow's, as the draw reads its
    candidates; a key with no active record the request's label condition keeps is absent.
    Of a key's several writers' records, the extractor's, else the first by writer
    (`_preferred`), so the record a decision's people fields come from does not depend on
    the order the read returns them in."""
    by_namespace: dict[str, list[str]] = defaultdict(list)
    for namespace, key in refs:
        by_namespace[namespace].append(key)
    out: dict[_Ref, records.DecisionRecord] = {}
    for namespace, keys in by_namespace.items():
        for r in await records.active_decision_records(org, namespace, keys, own_rows=True):
            ref = (namespace, r.memory_key)
            if ref not in out or _preferred(r) < _preferred(out[ref]):
                out[ref] = r
    return out


def _preferred(r: records.DecisionRecord) -> tuple[bool, tuple[str, str, str], int, str]:
    """The order `_active` takes a key's record in: the extractor's first, then by writer,
    and of one writer's racing records the newest version, as `records.judged_record_labels`
    orders them in its statement."""
    return (r.identity != EXTRACTOR_WRITER, r.identity, -r.version, r.record_id)


async def _people(org: str, refs: Iterable[_Ref]) -> dict[_Ref, People]:
    """The people fields of the extractor's active record of each `(namespace,
    memory_key)` of `refs` that the request reads (`_active`, `_people_of`)."""
    return {ref: _people_of(r) for ref, r in (await _active(org, refs)).items()}


def _people_of(r: records.DecisionRecord) -> People:
    """The people fields an active decision record states: none for a record another
    writer than the extractor holds."""
    if r.identity[0] != EXTRACTOR_AGENT:
        return People()
    return read_people(parse_record_json(r.record_json), writer_agent=EXTRACTOR_AGENT)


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
    org: str, namespace: str, items: Sequence[tuple[str, str, int]]
) -> list[MinedOn]:
    """The extractor's decisions of `namespace` with a live edge on one of `items`
    (doc_namespace, source_uri, revision) at that revision, each with those edges' located
    quotes and the people fields its active record states under a stated basis. A quote
    with no offsets is left out, and so is a decision with no located quote, or with no
    active record the request's label condition keeps: as a draw leaves it out of its
    sample, a report counts no decision its caller's read hides. A per-item decision,
    which the namespace's mirror holds, is not read here (`per_item_on_items`).

    A decision is judged by one record of its key, the same whoever reports: the
    extractor's, else the first by writer (`records.judged_record_labels`), read whatever
    the caller reads, its id and label columns alone, as private work. A decision is kept
    only while the record the caller's read takes (`_active`) is that one, and says
    whether it carries a label (`MinedOn.carries_label`), which a report's stored figures
    leave out. An admin who reads only another writer's record at a key whose record
    carries a label is answered as if no record of it were read: counting it through the
    other record would tell that admin the hidden record exists and carries a label. A
    record that carries no label every admin reads, so each one's people fields come
    from it."""
    edges = await edges_on_items(org, [namespace], items)
    quotes = _located(edges)
    held = await _active(org, quotes)
    with private_work():
        judged = await records.judged_record_labels(
            org, namespace, sorted({key for _, key in quotes})
        )
    kept = {
        ref: r
        for ref, r in held.items()
        if (j := judged.get(ref[1])) is not None and j.record_id == r.record_id
    }
    return [
        replace(d, carries_label=judged[d.memory_key].carries_label)
        for d in _mined_on(
            quotes, {ref: _people_of(r) for ref, r in kept.items()}, _newest_ids(edges)
        )
    ]


async def per_item_on_items(
    org: str,
    collection: str,
    mirror: str,
    items: Sequence[tuple[str, str, int]],
    plan: ReadPlan | None,
) -> PerItemOn:
    """The per-item decisions of `mirror`, the mirror a read of `collection` folds in
    (`decision_mirror.item_mirror`), with a live edge on one of `items` at that revision,
    as `mined_on_items` reads them, each kept only while the list of the item it governs
    from admits the caller now under `plan`, the read's one counting plan
    (`decision_mirror.counting_plan`): no role reads one past that list, an admin's
    included. None, with no read, under no plan. Every read of the mirror is private
    work, counted in no part of `Server-Timing`: the edges in a statement of their own,
    then, once, the records of the decisions they name (`decision_mirror.counted_records`),
    whose people fields are taken only for those the check admits. The check serves and
    marks nothing, so the request's statements and answer are the same whether refused
    per-item decisions quote `items` or not. A decision whose governing item's copy is
    past its source's recheck age with no live answer from the source is left out, not
    refused, and answered in `PerItemOn.unconfirmed`. Raises BackendUnavailableError when
    the check's read failed: a count under it was never taken."""
    if not mirror or not items or plan is None:
        return PerItemOn()
    with private_work():
        edges = await edges_on_items(org, [mirror], items)
    quotes = _located(edges)
    if not quotes:
        return PerItemOn()
    counted = await decision_mirror.counted_records(
        plan, org, collection, mirror, sorted({key for _, key in quotes})
    )
    ids = _newest_ids(edges)
    people = {(mirror, r.memory_key): _people_of(r) for r in counted.admitted}
    unread = {(mirror, key): People() for key in counted.unconfirmed}
    return PerItemOn(_mined_on(quotes, people, ids), _mined_on(quotes, unread, ids))


def not_held(own: Sequence[MinedOn], mirrored: Sequence[MinedOn]) -> list[MinedOn]:
    """The decisions of `mirrored` that no decision of `own` (the namespace's decisions
    the caller's read keeps) holds under the same key and memory id: a decision a move
    holds in both, from its copy into the namespace until the mirror's rows are purged, is
    one, the namespace's, as a draw takes it (`mined_candidates`)."""
    held = {(d.memory_key, d.memory_id) for d in own}
    return [d for d in mirrored if (d.memory_key, d.memory_id) not in held]


def _located(edges: Iterable[Mapping[str, Any]]) -> dict[_Ref, list[tuple[str, str, int, int]]]:
    """The located quotes of `edges` by decision: (doc_namespace, source_uri, char_start,
    char_end) of each quote with both offsets."""
    quotes: dict[_Ref, list[tuple[str, str, int, int]]] = defaultdict(list)
    for r in edges:
        for q in quotes_from_json(str(r["quotes"])):
            if q.char_start is not None and q.char_end is not None:
                quotes[(str(r["namespace"]), str(r["memory_key"]))].append(
                    (str(r["doc_namespace"]), str(r["source_uri"]), q.char_start, q.char_end)
                )
    return quotes


def _newest_ids(edges: Iterable[Mapping[str, Any]]) -> dict[_Ref, str]:
    """The memory id of each decision's newest edge by version of `edges`, its edges on
    the items read; a move copies the edges with it."""
    newest: dict[_Ref, tuple[int, str]] = {}
    for r in edges:
        ref = (str(r["namespace"]), str(r["memory_key"]))
        found = (int(r["version"]), str(r["memory_id"]))
        newest[ref] = max(newest.get(ref, found), found)
    return {ref: memory_id for ref, (_, memory_id) in newest.items()}


def _mined_on(
    quotes: Mapping[_Ref, Sequence[tuple[str, str, int, int]]],
    people: Mapping[_Ref, People],
    ids: Mapping[_Ref, str],
) -> list[MinedOn]:
    """Each decision of `quotes` with its located quotes, its memory id of `ids` and the
    people fields `people` gives it under a stated basis; one `people` holds no fields for
    is left out."""
    out: list[MinedOn] = []
    for (held, key), located in quotes.items():
        if (p := people.get((held, key))) is None:
            continue
        out.append(
            MinedOn(
                held,
                key,
                ids[(held, key)],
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
    (`mined_candidates`), whose row the request reads in `namespace` itself: the extractor's
    live row at the key holds that id, the request's label scope admits that row
    (`own_heads_by_ids`: a report reads none of the derived shadow's heads), and it is not a
    `high` row past its retention (`lapsed`). A sampled decision's id, key and lineage are
    named only while the decision is served to the reader, so one purged or deleted is not
    read, whichever writer's record holds its key, nor one whose key the extractor holds
    under a new id, nor one whose row carries a removal the reader does not hold. The read
    decides whether an item is listed or its claim released, so its statements are decision
    statements. No ref, no read."""
    return set(await _served_heads(org, namespace, refs))


async def _served_heads(
    org: str, namespace: str, refs: Iterable[tuple[str, str]]
) -> dict[tuple[str, str], MemoryRow]:
    """{(memory_key, memory_id): its head} for each of `refs` `served_decisions` serves. The
    heads read are noted as `own_heads_by_ids` notes them, except inside
    `audit_label.unnoted`."""
    asked = set(refs)
    if not asked:
        return {}
    with decision_reads():
        heads = await own_heads_by_ids(org, namespace, sorted({mid for _, mid in asked}))
    now = naive_utc_now()
    return {
        ref: head
        for memory_id, head in heads.items()
        if (ref := (head.memory_key, memory_id)) in asked
        and (head.agent, head.user_id, head.session_id) == EXTRACTOR_WRITER
        and not lapsed(head.sensitivity, head.expires_at, now)
    }


async def served_item_decisions(
    org: str, collection: str, refs: Iterable[tuple[str, str, str]]
) -> set[tuple[str, str]]:
    """The `(memory_key, memory_id)` pairs of `refs`, each `(item_namespace, memory_key,
    memory_id)` a decision of `collection` first said in a document of `item_namespace`,
    that the request reads in the collection's live mirror now: one first said in a per-item
    item of that mirror, or in a document of the collection itself, as a decision a
    narrowing moved or copied into the mirror with its edges is. The live mirror is the one
    whose admission may admit the request (`decision_mirror.item_admission`,
    `Admission.opens`); a decision is served there as `served_decisions` serves a row of the
    namespace, and admitted to the caller by the current list of the item it governs from
    (`Admission.admit`). One first said in a mirror that is no longer the live one is not
    read, nor one the mirror no longer stores, as one moved into the collection. None, with
    no read of the mirror's rows, while the request is admitted to no per-item decision; a
    check that fails admits none, and one that raises fails the read. The mirror's rows and
    the check are read as private work, counted in no part of `Server-Timing`, and the rows
    are noted for the request's audit rows only once admitted (`audit_label.note`), so a
    request whose lists refuse every decision asked reads and notes as one asking of
    decisions the mirror never held."""
    asked = set(refs)
    if not asked:
        return set()
    admission = await decision_mirror.item_admission(org, collection)
    if admission is None or not await admission.opens():
        return set()
    stores = {collection, admission.mirror}
    held = {(key, memory_id) for first, key, memory_id in asked if first in stores}
    with private_work(), audit_label.unnoted():
        heads = await _served_heads(org, admission.mirror, held)
        admitted = await admission.admit(sorted({key for key, _ in heads}))
    served = {ref: head for ref, head in heads.items() if ref[0] in admitted}
    for head in served.values():
        audit_label.note(head)
    return set(served)


async def reviews(org: str, refs: Iterable[_Ref]) -> dict[_Ref, Review]:
    """For each `(namespace, memory_id)` of `refs`, the decision's standing review by a
    person, whoever made it, folded from its review records and its attestation as every
    read folds them (`review_state.adopted`): `wrong` while a mark stands, `correct` while a
    person's confirm or correction stands at its current content, with the people fields the
    corrections changed, else `pending`. A decision deleted or no longer the head of its key
    in the namespace (`own_heads_by_ids`: a report reads none of the derived shadow's
    heads), or one past the record limit, is `pending`. Each review of a head the request
    reads says whether that head carries a label (`audit_label.label_of`), the row its label
    condition admitted. The records are read a form field's worth of decisions at a time
    (`decision_reviews.records_of`), beside the heads' reads of each namespace."""
    pairs = list(refs)
    by_namespace: dict[str, list[str]] = defaultdict(list)
    for namespace, memory_id in pairs:
        by_namespace[namespace].append(memory_id)
    read, heads = await asyncio.gather(
        decision_reviews.records_of(org, pairs),
        asyncio.gather(*(own_heads_by_ids(org, ns, ids) for ns, ids in by_namespace.items())),
    )
    out: dict[_Ref, Review] = {}
    for (namespace, ids), found in zip(by_namespace.items(), heads, strict=True):
        for memory_id in ids:
            head = found.get(memory_id)
            if head is None:
                out[(namespace, memory_id)] = PENDING
                continue
            carries = audit_label.label_of(head) is not None
            out[(namespace, memory_id)] = replace(_review(head, read), carries_label=carries)
    return out


async def item_reviews(org: str, refs: Iterable[_Ref]) -> dict[_Ref, Review]:
    """`reviews` of decisions a collection's mirror stores, each read for a caller the
    current list of the item it governs from admits: as private work, counted in no part
    of `Server-Timing`, and noted for no audit row (`audit_label.unnoted`), so a caller
    whose lists admit none reads nothing more than with no such decision. No read for no
    ref."""
    pairs = list(refs)
    if not pairs:
        return {}
    with private_work(), audit_label.unnoted():
        return await reviews(org, pairs)


PENDING: Final = Review("pending")


def _review(head: MemoryRow, read: decision_reviews.RecordsRead) -> Review:
    sha = served_content_sha256(head.value)
    facts = row_facts(head, current_sha256=sha)
    try:
        folded = adopted(read.get(str(head.memory_id)), facts)
    except decision_reviews.RecordsTooMany:
        return PENDING
    if standing_reject(folded) is not None:
        return Review("wrong")
    confirmation = derive_confirmation(folded, current_sha256=sha, head_actor=facts.head_actor)
    if confirmation.state == "unconfirmed":
        return PENDING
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
    "PENDING",
    "STATED_BASES",
    "MinedOn",
    "PerItemOn",
    "Review",
    "corrected_people",
    "item_reviews",
    "mined_candidates",
    "mined_on_items",
    "not_held",
    "people_stated",
    "per_item_on_items",
    "reviews",
    "served_decisions",
    "served_item_decisions",
]
