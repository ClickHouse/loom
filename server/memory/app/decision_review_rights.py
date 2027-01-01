"""Who reviews a per-item decision, and whom its owner field may name
(docs/architecture/decision-lineage.md, Reviewing per-item decisions).

A per-item decision lives in its collection's mirror and is read only by people the
current list of the item it governs from admits (`decision_mirror`): a caller the list
refuses answers as for a missing decision, before any role is asked. An admitted caller
who writes the collection, or who took part in that same item, reviews it (`rights`,
`reviewers`): every surface judges the participant rule on the governing item, whichever
item a later version quotes. A collection admin writes it too, so an admin the list admits
reviews it by the first rule. When no person the list admits does either, the decision has
no reviewer: a participant counts only while they read the collection, since one who does
not reaches none of its decisions. The people the list admits see it with every action
refused, no default view or count holds it, and the collection's admins read only how many
wait (`unreviewed`).

Whether the list admits a person other than the caller is judged by `item_check` from the
items' metadata alone: only an item its source reads under a shared or a crawl credential,
with a current listing, can be judged, and an item that cannot be judged claims nothing,
neither a reviewer nor the absence of one. A decision's owner names a person only while the
list admits that person (`owners_admitted`): a write stores an owner the list does not
admit, or cannot judge, as a name alone (`owner_for_write`), a read serves one the list no
longer admits as a name alone (`served_owners`), and that decision is listed to its
reviewers until one of them sets a new owner (`unadmitted_owners`). An owner a write
stored as a name alone names no person a read can judge, so it is not listed. Nothing is
written when a list changes: its state at each read decides.

Every read made for these rules runs as private work (`diagnostics.private_work`), as the
list check's own reads do (`decision_mirror`): an answer that serves no per-item decision,
its `Server-Timing` included, is the same whether refused decisions sit in the mirror or
not. The reads of the records and participants that decide who reviews are decision
statements (`ch.decision_reads`).
"""

from __future__ import annotations

import logging
from collections import defaultdict
from collections.abc import Collection, Hashable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime
from typing import Any, Final, Literal, NamedTuple

from server.auth import aliases
from server.core import ch, request_work
from server.core.diagnostics import private_work
from server.core.error_summary import error_summary
from server.core.label_scope import ItemRef
from server.core.logging_config import log_value
from server.identity.app import readers
from server.knowledge.app import discussion_reads, item_check
from server.memory.app import decision_mirror, decision_owners, entity_key, person_identity
from server.memory.app.decisions import parse_record_json
from server.memory.domain.decision_people import (
    People,
    PersonRef,
    owner_name_only,
    read_people,
)
from server.memory.domain.person_identity import email_key
from server.memory.store import decision_owners as owners_store
from server.memory.store.records import active_decision_records
from server.observability import degradations

log = logging.getLogger(__name__)

# What let a caller review a per-item decision, named on the review's audit row.
ReviewRule = Literal["", "writer", "participant"]
WRITER: Final = "writer"
PARTICIPANT: Final = "participant"
# An item's recorded participants (`discussion_reads.participants_of`): their emails,
# lower-cased, and their person keys.
type Participants = tuple[frozenset[str], frozenset[str]]
_NOBODY: Final[Participants] = (frozenset(), frozenset())
# Where a read of a mirror's open owned rows stops, in the review queue's order: a row's
# said time, its key and its memory id.
type OwnedAt = tuple[datetime, str, str]


class Rights(NamedTuple):
    """A caller's rights on a per-item decision the list of its item admits them to."""

    review: bool  # they confirm, correct, mark wrong and reassign it
    rule: ReviewRule  # what lets them, '' when nothing does
    no_reviewer: bool  # no person the list admits may review it


def rights(*, writer: bool, participant: bool, unreviewed: bool) -> Rights:
    """The rights of a caller the list admits: review as a writer of the collection
    (`writer`, an admin among them), else as a person who took part in the item
    (`participant`); else none, and `no_reviewer` when no person the list admits may
    review it either (`unreviewed`)."""
    if writer:
        return Rights(True, WRITER, False)
    if participant:
        return Rights(True, PARTICIPANT, False)
    return Rights(False, "", unreviewed)


@contextmanager
def _deciding() -> Iterator[None]:
    """A read whose answer decides who reviews a per-item decision: a decision statement
    (`ch.decision_reads`), run as private work."""
    with ch.decision_reads(), private_work():
        yield


def _took_part(spellings: Collection[str], keys: Collection[str], held: Participants) -> bool:
    """Whether a person of `spellings` (lower-cased) and person `keys` is among an item's
    recorded participants `held`; a name never matches."""
    emails, participant_keys = held
    return not emails.isdisjoint(spellings) or not participant_keys.isdisjoint(keys)


async def records_by_id(
    org: str, mirror: str, rows: Mapping[str, tuple[str, str]]
) -> dict[str, dict[str, Any]]:
    """memory_id -> the active record in `mirror` of each of `rows` (a memory id -> (its
    key, its writer's agent)), which names the item its per-item decision governs from,
    matched on the key and the agent alone: a mirror's decisions are the extractor's, whose
    user and session are '-'. An id whose record is not found is absent. Each record is
    read once per request, since the review queue's legs and the worklist's listers page
    through the same decisions and none of them writes one: at most one statement."""
    if not rows:
        return {}
    known: dict[tuple[str, str], dict[str, Any] | None] = request_work.memo(
        "decision_review_rights.records"
    ).setdefault((org, mirror), {})
    if missing := set(rows.values()) - known.keys():
        with _deciding():
            found = await active_decision_records(org, mirror, sorted({k for k, _ in missing}))
        by_key_agent = {(r.memory_key, r.identity[0]): r for r in found}
        for key_agent in missing:
            row = by_key_agent.get(key_agent)
            known[key_agent] = None if row is None else parse_record_json(row.record_json)
    return {mid: rec for mid, key_agent in rows.items() if (rec := known[key_agent]) is not None}


async def _participants(
    org: str, mirror: str, uris: Collection[str], *, live: bool = False
) -> dict[str, Participants]:
    """The recorded participants of each of `uris` in `mirror`
    (`discussion_reads.participants_of`), none for an item with no turn map: each item's
    are read once per request, as `records_by_id` reads records. A write's owner check
    reads them `live`, past what the request read before, since a worker pass that indexes
    items and writes their decisions shares one request context."""
    known: dict[str, Participants] = request_work.memo(
        "decision_review_rights.participants"
    ).setdefault((org, mirror), {})
    if missing := sorted(set(uris) if live else set(uris) - known.keys()):
        with _deciding():
            found = await discussion_reads.participants_of(org, mirror, missing)
        known.update({uri: found.get(uri, _NOBODY) for uri in missing})
    return {uri: known[uri] for uri in uris}


async def reviewers(
    org: str,
    mirror: str,
    items: Mapping[str, str],
    *,
    writes: bool,
    spellings: Collection[str],
    keys: Collection[str],
    judge: bool = True,
    participants: Mapping[str, Participants] | None = None,
) -> tuple[frozenset[str], frozenset[str]]:
    """Of `items` (an id -> the item in `mirror` its per-item decision governs from, each
    one its list admits the caller to), those the caller reviews and, with `judge`, of the
    others those no person the list admits may review (`unreviewed`). A writer of the
    collection (`writes`) reviews each; anyone else those whose governing item a person of
    `spellings` (lower-cased) and person `keys` took part in, by its recorded participants
    (`participants`, a map of every item's, read when not given): one read for every item,
    which `unreviewed` reuses. Raises when it fails."""
    wanted = {key: item for key, item in items.items() if item}
    if writes:
        return frozenset(wanted), frozenset()
    if not wanted:
        return frozenset(), frozenset()
    took = participants
    if took is None:
        took = await _participants(org, mirror, set(wanted.values()))
    reviewing = frozenset(
        key for key, item in wanted.items() if _took_part(spellings, keys, took.get(item, _NOBODY))
    )
    others = {key: item for key, item in wanted.items() if key not in reviewing}
    if not (judge and others):
        return reviewing, frozenset()
    return reviewing, await unreviewed(org, mirror, others, participants=took)


async def unreviewed(
    org: str,
    mirror: str,
    items: Mapping[str, str],
    *,
    participants: Mapping[str, Participants] | None = None,
    for_count: bool = False,
) -> frozenset[str]:
    """Of `items` (an id -> the item in `mirror` its per-item decision governs from), those
    no person the item's list admits may review: none of the collection's writers and none
    who took part in the item (`participants`, read when not given) and reads the
    collection (`_reading`), since the list check asks only which of the people it is given
    the list admits, and a participant who cannot read the collection reaches none of its
    decisions. Nothing is claimed of an item the check cannot judge, nor of one with a
    participant known by a person key alone, whom no list check can ask after, nor of one
    whose list refuses a person whose identity could not be resolved, nor when the
    collection's writers cannot all be named (a grant to everyone, a group of groups, past
    the bound) or a read fails, which `degraded` names: a decision is never withheld from a
    reviewer on a guess. With `for_count`, a failure affects only the admin's count.
    A page needs to be read again only when its own reviewer check fails."""
    failure = "reviewer_count_unread" if for_count else "reviewers_unread"
    wanted = {key: item for key, item in items.items() if item}
    if not wanted:
        return frozenset()
    try:
        with private_work():
            collection = await decision_mirror.collection_of(org, mirror)
            writers = await readers.people_holding(org, collection, "writer")
            if writers is None:
                return frozenset()
            uris = sorted(set(wanted.values()))
            took = participants
            if took is None:
                took = await _participants(org, mirror, uris)
            emailed = await _emailed(org, {uri: took.get(uri, _NOBODY) for uri in uris})
            reading = await _reading(org, collection, {e for got in emailed.values() for e in got})
            asked = {
                ItemRef(mirror, uri): [*sorted(writers), *sorted(emails & reading)]
                for uri, emails in emailed.items()
            }
            judged = await item_check.readers_by_item(org, asked, first_only=True)
    except Exception as e:  # noqa: BLE001 — a read is served without the no-reviewer state
        degradations.partial("decision_trust", failure, e)
        return frozenset()
    if judged is None:
        degradations.partial("decision_trust", failure)
        return frozenset()
    # A refused person whose identity could not be resolved may be one the list admits.
    nobody = {
        ref.source_uri for ref, found in judged.items() if not (found.admitted or found.unresolved)
    }
    return frozenset(key for key, item in wanted.items() if item in nobody)


async def _emailed(org: str, took: Mapping[str, Participants]) -> dict[str, frozenset[str]]:
    """Each item of `took` whose every participant a recorded email names, mapped to those
    emails: every person key among its participants is the key of one of them. An item
    with a key no email gives (a chat handle with no email, a key an upstream id links) is
    left out. Raises when the entity key cannot load."""
    if any(keys for _, keys in took.values()):
        await entity_key.ensure()
    out: dict[str, frozenset[str]] = {}
    for uri, (emails, keys) in took.items():
        if keys <= {email_key(org, e) for e in emails}:
            out[uri] = emails
    return out


async def _reading(org: str, collection: str, emails: Collection[str]) -> frozenset[str]:
    """Those of `emails` (lower-cased) an account that reads `collection` holds verified
    (`aliases.verified_ties`, `readers.holding`): an email no account holds, or whose
    account holds no grant there, names no person who reads the collection's decisions.
    Raises when a read fails."""
    ties = await aliases.verified_ties(org, sorted(emails)) if emails else {}
    spellings = [s for tied in ties.values() for s in tied]
    held = await readers.holding(org, collection, "viewer", spellings) if spellings else set()
    return frozenset(e for e, tied in ties.items() if not held.isdisjoint(tied))


async def owners_admitted[K: Hashable](
    org: str,
    mirror: str,
    owners: Mapping[K, tuple[str, tuple[str, ...]]],
    *,
    participants: Mapping[str, Participants] | None = None,
    live: bool = False,
) -> dict[K, bool]:
    """For each of `owners` (an id -> (the item in `mirror` its per-item decision governs
    from, its owner's person keys)), whether the item's list admits the owner now: a person
    who reads the collection, holds one of those keys (`_holders`, given the items'
    `participants` when the caller read them, else read `live` for a write), and whom the
    list admits. An owner no reader of the collection holds is refused, since no list
    admits a person the collection does not. An id is left out when its item cannot be
    judged, when its owner's holder cannot be named, when the list admits none of its
    holders but refuses one whose identity could not be resolved, or when a read fails: its
    caller keeps the owner as a name alone, as for a refusal. Another owner's holders on
    the same item never decide it."""
    keyed = {key: (item, keys) for key, (item, keys) in owners.items() if item and keys}
    if not keyed:
        return {}
    try:
        with private_work():
            named = await _holders(org, mirror, keyed, participants, live=live)
            asked: dict[ItemRef, set[str]] = defaultdict(set)
            for key, people in named.items():
                asked[ItemRef(mirror, keyed[key][0])] |= people
            judged = await item_check.readers_by_item(
                org, {ref: sorted(people) for ref, people in asked.items()}
            )
    except Exception as e:  # noqa: BLE001 — an owner unjudged is kept as a name alone
        log.warning("owner check of org %s unread: %s", log_value(org), error_summary(e))
        degradations.partial("decision_people", "owners_unjudged", e)
        return {}
    if judged is None:
        degradations.partial("decision_people", "owners_unjudged")
        return {}
    out: dict[K, bool] = {}
    for key, people in named.items():
        found = judged.get(ItemRef(mirror, keyed[key][0]))
        if found is None:
            continue
        if not found.admitted.isdisjoint(people):
            out[key] = True
        elif found.unresolved.isdisjoint(people):
            out[key] = False
    return out


async def _holders[K: Hashable](
    org: str,
    mirror: str,
    keyed: Mapping[K, tuple[str, tuple[str, ...]]],
    participants: Mapping[str, Participants] | None,
    *,
    live: bool,
) -> dict[K, set[str]]:
    """The people who read the collection of `mirror` and hold each owner's person keys
    (`keyed`: an id -> (its item, the keys)). An owner who took part in the item is found
    by the recorded email whose key they hold, among the items' `participants` (read when
    not given, `live` for a write: `_participants`), the reader checked by the account that
    holds it verified (`_reading`), so no read lists the collection's readers; only an
    owner no such email names as a reader, such as one who took part under an account
    that holds no grant there and reads it through another, is looked for among them
    (`_reader_keys`), and is left out when they cannot all be named. An empty set: no
    reader of the collection holds the keys."""
    collection = await decision_mirror.collection_of(org, mirror)
    took = participants
    if took is None:
        items = {item for item, _ in keyed.values()}
        took = await _participants(org, mirror, items, live=live)
    await entity_key.ensure()
    by_email = {
        key: {e for e in took.get(item, _NOBODY)[0] if email_key(org, e) in keys}
        for key, (item, keys) in keyed.items()
    }
    reading = await _reading(org, collection, {e for found in by_email.values() for e in found})
    named = {key: held for key, found in by_email.items() if (held := found & reading)}
    rest = {key: keys for key, (_, keys) in keyed.items() if key not in named}
    if rest and (holders := await _reader_keys(org, collection)) is not None:
        named |= {key: {s for k in keys for s in holders.get(k, ())} for key, keys in rest.items()}
    return named


async def _reader_keys(org: str, collection: str) -> Mapping[str, frozenset[str]] | None:
    """Each person key held by a reader of `collection` -> those readers, by their verified
    spellings (`person_identity.identify_principals`); None when the readers cannot all be
    named (`readers.people_reading`: a grant to everyone, a group of groups, past its
    bound). Read once per request, however many pages and checks ask."""
    memo = request_work.memo("decision_review_rights.reader_keys")
    if (org, collection) not in memo:
        held: dict[str, frozenset[str]] | None = None
        if (everyone := await readers.people_reading(org, collection)) is not None:
            identities = await person_identity.identify_principals(org, sorted(everyone))
            holders: dict[str, set[str]] = defaultdict(set)
            for subject, identity in identities.items():
                for k in identity.keys:
                    holders[k].add(subject)
            held = {k: frozenset(subjects) for k, subjects in holders.items()}
        memo[(org, collection)] = held
    found: Mapping[str, frozenset[str]] | None = memo[(org, collection)]
    return found


def _linked(people: People) -> bool:
    """Whether `people`'s owner names a person or a team beyond their name."""
    return people.owner is not None and bool(people.owner.keys or people.owner.group)


async def owner_for_write(
    org: str, mirror: str, payload: dict[str, Any], prior: Mapping[str, Any] | None
) -> dict[str, Any]:
    """The record fields `payload` of a per-item decision written in `mirror`, with an
    owner the write sets that the list of its governing item does not admit, or cannot be
    judged to, stored as a name alone: no person keys and no group, so no people tag,
    address or filter reaches a person through it. The owner `prior` stores (the fields
    of the active record the write replaces; None for a new decision) is kept as it is: a
    read judges it against the list as it stands then (`served_owners`), so a write of
    another field never unlinks it."""
    people = read_people(payload, writer_agent="")
    if not _linked(people):
        return payload
    if prior is not None and read_people(prior, writer_agent="").owner == people.owner:
        return payload
    assert people.owner is not None
    item = decision_mirror.governing_item(payload)
    admitted = await owners_admitted(org, mirror, {"": (item, people.owner.keys)}, live=True)
    return payload if admitted.get("") else owner_name_only(payload)


def name_alone(people: People) -> People:
    """`people` with its owner as a name alone, as a read serves an owner the list of the
    decision's item does not admit."""
    return replace(people, owner=PersonRef(people.owner.name)) if people.owner else people


async def served_owners[K: Hashable](
    org: str, mirror: str, decisions: Mapping[K, tuple[Mapping[str, Any], People]]
) -> tuple[dict[K, People], frozenset[K]]:
    """Each of `decisions`' people (an id -> (its active record in `mirror`, which names
    the item it governs from, and its people as read)) as a read serves them, an owner the
    item's list does not admit now, or cannot be judged to, served as a name alone; and
    the ids whose owner the list was judged to refuse, which wait for a reviewer to set a
    new owner."""
    linked = {
        key: (decision_mirror.governing_item(record), people.owner.keys)
        for key, (record, people) in decisions.items()
        if people.owner is not None and _linked(people)
    }
    if not linked:
        return {key: people for key, (_, people) in decisions.items()}, frozenset()
    admitted = await owners_admitted(org, mirror, linked)
    out = {
        key: name_alone(people) if key in linked and not admitted.get(key, False) else people
        for key, (_, people) in decisions.items()
    }
    return out, frozenset(key for key, ok in admitted.items() if not ok)


async def owners_unserved[K: Hashable](
    org: str, mirror: str, records: Mapping[K, Mapping[str, Any]]
) -> frozenset[K]:
    """The keys of `records` (a key -> a per-item decision's active record in `mirror`)
    whose stored owner a read serves as a name alone (`served_owners`): a filter by the
    owner's person, or a match of their people tags, must not reach these decisions."""
    held = {key: (rec, read_people(rec, writer_agent="")) for key, rec in records.items()}
    served, _ = await served_owners(org, mirror, held)
    return frozenset(key for key, (_, p) in held.items() if _linked(p) and not _linked(served[key]))


class Waiting(NamedTuple):
    """A per-item decision whose owner its item's list does not admit."""

    memory_key: str
    memory_id: str
    said: datetime  # its said time, else its write time


class PageRights(NamedTuple):
    """What a caller may do with a page of per-item decisions read in a mirror
    (`page_rights`)."""

    records: dict[str, dict[str, Any]]  # memory_id -> the active record, of each found
    items: dict[str, str]  # memory_id -> its governing item, of those the list admits
    reviewing: frozenset[str]  # of those, the ids the caller reviews
    unreviewed: frozenset[str]  # with `judge`, the ids no person the list admits may review
    participants: Mapping[str, Participants]  # with `with_participants`, the items'


async def page_rights(
    org: str,
    collection: str,
    mirror: str,
    rows: Mapping[str, tuple[str, str]],
    *,
    writes: bool,
    spellings: Collection[str],
    keys: Collection[str],
    judge: bool = True,
    with_participants: bool = False,
) -> PageRights:
    """The per-item decisions of `rows` (a memory id -> (its key, its writer's agent), read
    in `collection`'s live `mirror`) whose item's list admits the caller
    (`decision_mirror.admit`), and which of them the caller reviews (`reviewers`): as a
    writer of the collection (`writes`), else by taking part in the item (a person of
    `spellings`, lower-cased, and person `keys`); with `judge`, also those no person the
    list admits may review. The one chain every surface that lists them runs. With
    `with_participants`, the recorded participants of the admitted decisions' items are
    read once and returned, for a caller that judges their owners too. The records, the
    admission and the participants of a decision an earlier read of the request judged
    are not read again. Its callers read `rows` only for a request a per-item decision
    may be served to (`decision_mirror.serves_items`). Raises when a read fails, the list
    check's included (`decision_mirror.admit`'s `listing`)."""
    records = await records_by_id(org, mirror, rows)
    admitted = await decision_mirror.admit(org, collection, mirror, records, listing=True)
    items = {mid: decision_mirror.governing_item(records[mid]) for mid in admitted}
    took: Mapping[str, Participants] | None = None
    if with_participants:
        took = await _participants(org, mirror, {item for item in items.values() if item})
    reviewing, no_reviewer = await reviewers(
        org,
        mirror,
        items,
        writes=writes,
        spellings=spellings,
        keys=keys,
        judge=judge,
        participants=took,
    )
    return PageRights(records, items, reviewing, no_reviewer, took or {})


def _owned(rows: Sequence[owners_store.OwnedRow]) -> dict[str, tuple[str, str]]:
    """Each of the open owned `rows`' memory id -> (its key, its writer's agent)."""
    return {r.memory_id: (r.memory_key, r.writer[0]) for r in rows}


async def unadmitted_owners(
    org: str,
    collection: str,
    mirror: str,
    *,
    writes: bool,
    spellings: Collection[str],
    keys: Collection[str],
    limit: int = decision_mirror.MIRROR_FETCH_MAX,
    after: OwnedAt | None = None,
) -> tuple[list[Waiting], OwnedAt | None]:
    """The open per-item decisions of `collection`, read in its live `mirror`, that the
    caller reviews (`page_rights`) and whose owner the list of their item does not admit
    now, among the `limit` open owned rows of the mirror after `after` in the review
    queue's order (newest said first, then by key and id); and where the read stopped
    when more rows follow, from which the next read goes on, else None. A decision whose
    owner left is not listed here, since `owner_inactive` lists it, unless it is `high`:
    `owner_inactive` names no `high` decision, so the owner of one is judged by the list
    whether or not they left. Nor is an owner listed whom the list cannot be judged for,
    whom no reassignment would name; an owner a write stored as a name alone holds no owner
    tag, so no row of theirs is read. The worklist's count reads the first
    `decision_mirror.MIRROR_FETCH_MAX` rows, a floor when more follow, and the queue's
    `kind=owner_unadmitted` reads as many a page from its cursor, so its first page reaches
    what the count counts and its pages reach every one: both are this list. Nothing is
    read for a request no per-item decision may be served to
    (`decision_mirror.serves_items`). Raises when a read fails."""
    if not decision_mirror.serves_items(collection):
        return [], None
    with private_work():
        rows = await owners_store.open_owned_rows(
            org, mirror, None, limit=limit + 1, with_high=True, after=after
        )
        left = set((await decision_owners.inactive_keys(org)).owner_tags) if rows else set()
    stop: OwnedAt | None = None
    if len(rows) > limit:
        rows = rows[:limit]
        stop = (rows[-1].said, rows[-1].memory_key, rows[-1].memory_id)
    rows = [r for r in rows if r.high or left.isdisjoint(r.owner_tags)]
    got = await page_rights(
        org,
        collection,
        mirror,
        _owned(rows),
        writes=writes,
        spellings=spellings,
        keys=keys,
        judge=False,
        with_participants=True,
    )
    owners = {
        mid: (got.items[mid], people.owner.keys)
        for mid in got.reviewing
        if (people := read_people(got.records[mid], writer_agent="")).owner is not None
    }
    judged = await owners_admitted(org, mirror, owners, participants=got.participants)
    waiting = [
        Waiting(r.memory_key, r.memory_id, r.said) for r in rows if judged.get(r.memory_id) is False
    ]
    return waiting, stop


async def inactive_owned(
    org: str,
    collection: str,
    mirror: str,
    owner_tags: Mapping[str, int],
    *,
    writes: bool,
    spellings: Collection[str],
    keys: Collection[str],
) -> tuple[list[owners_store.OwnerCount], bool]:
    """The open per-item decisions of `collection`, read in its live `mirror`, that the
    caller reviews (`page_rights`) and whose owner's tags are among `owner_tags` (a departed
    person's tag -> the person's number), counted per person as
    `store.decision_owners.count_by_owner` counts them, each count naming the mirror they
    are read in; and whether the read stopped at its bound, so each count is a floor. At
    most `decision_mirror.MIRROR_FETCH_MAX` decisions are read, the newest first, no
    `high` one among them, and none for a request no per-item decision may be served to
    (`decision_mirror.serves_items`). Raises when a read fails."""
    if not decision_mirror.serves_items(collection):
        return [], False
    bound = decision_mirror.MIRROR_FETCH_MAX
    with private_work():
        # The count names an owner and their oldest decision: no `high` row is read.
        rows = await owners_store.open_owned_rows(
            org, mirror, sorted(owner_tags), limit=bound + 1, with_high=False
        )
    capped, rows = len(rows) > bound, rows[:bound]
    got = await page_rights(
        org,
        collection,
        mirror,
        _owned(rows),
        writes=writes,
        spellings=spellings,
        keys=keys,
        judge=False,
    )
    by_person: dict[int, list[owners_store.OwnedRow]] = defaultdict(list)
    for r in rows:
        if r.memory_id in got.reviewing:
            for person in sorted({owner_tags[t] for t in r.owner_tags if t in owner_tags}):
                by_person[person].append(r)
    counts: list[owners_store.OwnerCount] = []
    for person, held in by_person.items():
        oldest = min(held, key=lambda r: (r.said, r.memory_key, r.memory_id))
        counts.append(
            owners_store.OwnerCount(
                mirror,
                person,
                len(held),
                oldest.said,
                oldest.memory_key,
                oldest.memory_id,
                oldest.writer,
                oldest.source_class,
            )
        )
    return counts, capped


__all__ = [
    "PARTICIPANT",
    "WRITER",
    "OwnedAt",
    "PageRights",
    "Participants",
    "ReviewRule",
    "Rights",
    "Waiting",
    "inactive_owned",
    "name_alone",
    "owner_for_write",
    "owners_admitted",
    "owners_unserved",
    "page_rights",
    "records_by_id",
    "reviewers",
    "rights",
    "served_owners",
    "unadmitted_owners",
    "unreviewed",
]
