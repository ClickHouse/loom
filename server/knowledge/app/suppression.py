"""The speaker suppression every discussion write of a namespace applies: the turns of
each person a speaker erasure erased there are removed before the write is stored, with
the same renderer and match the saga used, so a re-sync stores the saga's text
(docs/architecture/speaker-erasure.md). A legal hold wins: a held document's turns are
stored, and a wait row has the release erase them.
"""

from __future__ import annotations

import hashlib
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field

from server.core.ch import sequential_reads
from server.core.datetimes import naive_utc_now
from server.erasure.app import speaker_entries
from server.erasure.domain.person_hash import key_prefix, run_hashes, text_names_person
from server.erasure.domain.speaker_match import SuppressionEntry, match_turn_map
from server.knowledge.app import legal_holds
from server.knowledge.app.removal_audit import address_sha256
from server.knowledge.domain.discussion import DiscussionItem
from server.knowledge.domain.legal_holds import HeldSet
from server.knowledge.domain.source_controls import SUPPRESSION_UNREADABLE
from server.knowledge.domain.speaker_text import neutral_title_time, remove_turns
from server.observability import audit

SUPPRESSED_EVENT = "speaker.suppressed"


class SuppressionUnreadable(Exception):
    """The namespace's entries could not be read or decoded: its discussion writes stop
    (`source_controls.SUPPRESSION_UNREADABLE`), never write unsuppressed."""

    reason = SUPPRESSION_UNREADABLE


@dataclass(slots=True)
class SuppressionResult:
    item: DiscussionItem
    dropped: int  # turns removed
    kept_for_holds: int  # turns a legal hold kept
    entries: tuple[str, ...]  # the ids of the entries that matched
    by_entry: dict[str, tuple[int, int]] = field(default_factory=dict)  # (dropped, kept)
    # entry id -> (erasure id, reference): what the audit and wait rows name
    erasures: dict[str, tuple[str, str]] = field(default_factory=dict)


def _key_hash(org: str, key: str) -> str:
    return hashlib.sha256(f"{key_prefix(org)}{key}".encode()).hexdigest()


@dataclass(frozen=True, slots=True)
class Suppressor:
    """The active entries of one namespace, indexed by the hashes a write is tested
    with, so a write no entry names costs one hash per speaker key and title word run."""

    org: str
    entries: tuple[SuppressionEntry, ...]  # creation order
    by_key: Mapping[str, tuple[int, ...]]  # identifier hash -> entry indexes
    by_title_token: Mapping[str, tuple[int, ...]]  # title token hash -> entry indexes

    @classmethod
    def of(cls, org: str, entries: Sequence[SuppressionEntry]) -> Suppressor:
        by_key: dict[str, list[int]] = defaultdict(list)
        by_title: dict[str, list[int]] = defaultdict(list)
        for i, e in enumerate(entries):
            for h in e.person.emails | e.person.slack_ids | e.person.names:
                by_key[h].append(i)
            for h in e.person.title_tokens:
                by_title[h].append(i)
        return cls(
            org,
            tuple(entries),
            {h: tuple(v) for h, v in by_key.items()},
            {h: tuple(v) for h, v in by_title.items()},
        )

    def hits(self, item: DiscussionItem) -> tuple[SuppressionEntry, ...]:
        """The entries whose person a speaker key or the title of `item` names, in
        creation order."""
        if not self.entries:
            return ()
        found: set[int] = set()
        for k in item.turn_map.speaker_keys():
            found.update(self.by_key.get(_key_hash(self.org, k), ()))
        if self.by_title_token:
            for h in run_hashes(self.org, f"{item.title} {item.turn_map.topic}"):
                found.update(self.by_title_token.get(h, ()))
        return tuple(self.entries[i] for i in sorted(found))

    def apply(self, item: DiscussionItem, *, held: bool) -> SuppressionResult:
        """`item` with the turns, participants and title each hit entry removes: the same
        object when none changes it. Held: nothing changes, and the turns the entries match
        are counted in `kept_for_holds` for the wait rows."""
        hit = self.hits(item)
        if not hit:
            return SuppressionResult(item, 0, 0, ())
        address = address_sha256(item.meta.address)
        current = item
        dropped = kept = 0
        matched: list[str] = []
        by_entry: dict[str, tuple[int, int]] = {}
        erasures: dict[str, tuple[str, str]] = {}
        for entry in hit:
            m = match_turn_map(
                entry.person,
                current.turn_map,
                current.text,
                selected=entry.selected_for(address),
            )
            if held:
                if m.turn_ids or m.participants or _retitles(entry, current, address):
                    kept += len(m.turn_ids)
                    matched.append(entry.entry_id)
                    by_entry[entry.entry_id] = (0, len(m.turn_ids))
                    erasures[entry.entry_id] = (entry.erasure_id, entry.reference)
                continue
            retitle_at = None
            if _retitles(entry, current, address):
                when = current.meta.item_time or naive_utc_now()
                retitle_at = neutral_title_time(current.turn_map, when)
            if not m.turn_ids and not m.participants and retitle_at is None:
                continue
            r = remove_turns(
                current.text,
                current.turn_map,
                current.title,
                turn_ids=m.turn_ids,
                participants=m.participants,
                retitle_at=retitle_at,
            )
            if (r.text, r.title, r.turn_map) == (current.text, current.title, current.turn_map):
                continue
            current = DiscussionItem(
                meta=current.meta,
                title=r.title,
                text=r.text,
                turn_map=r.turn_map,
                metadata=current.metadata,
            )
            dropped += r.turns_removed
            matched.append(entry.entry_id)
            by_entry[entry.entry_id] = (r.turns_removed, 0)
            erasures[entry.entry_id] = (entry.erasure_id, entry.reference)
        if not matched:
            return SuppressionResult(item, 0, 0, ())
        return SuppressionResult(current, dropped, kept, tuple(matched), by_entry, erasures)


def _retitles(entry: SuppressionEntry, item: DiscussionItem, address: str) -> bool:
    """Whether `entry` gives `item` a neutral title: not a chat (Slack owns its channel
    names), a title or topic that names the person, a title the admin did not keep, and
    an erasure that retitles later meetings or retitled this one."""
    if item.turn_map.kind == "chat" or address in entry.kept_titles:
        return False
    if not (entry.retitle_later or address in entry.retitled):
        return False
    text = f"{item.title} {item.turn_map.topic}"
    return text_names_person(text, entry.person.needles) is not None


async def suppressor(org: str, namespace: str) -> Suppressor:
    """The namespace's suppressor, from one keyed read. SuppressionUnreadable on a failed
    read, an undecodable entry or more than MAX_ACTIVE_ENTRIES."""
    try:
        with sequential_reads():
            entries = await speaker_entries.active_entries(org, namespace)
    except Exception as e:  # any failed read stops the write, never lets it through
        raise SuppressionUnreadable(namespace) from e
    return Suppressor.of(org, entries)


async def entry_ids(org: str, namespace: str) -> frozenset[str]:
    """The ids of the namespace's active entries, which a write that applied a suppressor
    earlier compares before it stores. SuppressionUnreadable as `suppressor`."""
    try:
        with sequential_reads():
            return await speaker_entries.entry_ids(org, namespace)
    except Exception as e:  # any failed read stops the write, never lets it through
        raise SuppressionUnreadable(namespace) from e


def applied_ids(s: Suppressor) -> frozenset[str]:
    """The ids of the entries `s` was built from, for the compare `entry_ids` answers."""
    return frozenset(e.entry_id for e in s.entries)


async def apply_held(
    s: Suppressor, item: DiscussionItem, *, org: str, namespace: str, held: HeldSet
) -> tuple[SuppressionResult, tuple[int, ...]]:
    """`s.apply(item)` for a document stored in `namespace`; when an entry hits and a hold
    there covers the document (a `document:` target, or a `source:` tag of its stored
    head), the held answer and the numbers of those holds. HoldsUnreadable."""
    result = s.apply(item, held=False)
    if not result.entries or held.empty():
        return result, ()
    address = item.meta.address
    found = await legal_holds.held_documents(org, namespace, [address], held=held)
    hold_ids = tuple(found.get(address, ()))
    if not hold_ids:
        return result, ()
    return s.apply(item, held=True), hold_ids


async def audit_dropped(
    org: str, namespace: str, source_uri: str, result: SuppressionResult, *, actor: str
) -> None:
    """One `speaker.suppressed` audit row per entry that dropped turns from a write stored
    in `namespace`. Never raises."""
    address = address_sha256(source_uri)
    subjects: list[dict[str, object]] = [
        {
            "entry_id": e,
            "erasure_id": result.erasures[e][0],
            "address_sha256": address,
            "turns": dropped,
        }
        for e, (dropped, _kept) in sorted(result.by_entry.items())
        if dropped
    ]
    if subjects:
        await audit.emit_many(
            SUPPRESSED_EVENT, org=org, namespace=namespace, actor=actor, subjects=subjects
        )


async def record_held(
    org: str,
    namespace: str,
    source_uri: str,
    result: SuppressionResult,
    *,
    hold_ids: Sequence[int],
    source_name: str,
) -> None:
    """One wait row per entry whose turns, participants or title the holds `hold_ids` kept
    in a write stored in `namespace`, so their release erases them; a silent attendee's
    row counts no turn. Raises: the write is tried again. A row written ahead of a write
    that never lands is harmless: the release finds nothing to erase."""
    if not hold_ids:
        return
    from server.erasure.app import hold_waits  # its runners reach the knowledge app

    for entry_id, (_dropped, kept) in sorted(result.by_entry.items()):
        erasure_id, reference = result.erasures[entry_id]
        await hold_waits.record_waits(
            org,
            namespace,
            erasure_id,
            "speaker",
            {source_uri: tuple(hold_ids)},
            reference=reference,
            suppression_entry=entry_id,
            turns={source_uri: kept},
            source_names={source_uri: source_name},
            reopen_done=True,
        )


async def after_write(
    org: str,
    namespace: str,
    source_uri: str,
    result: SuppressionResult,
    *,
    hold_ids: Sequence[int],
    source_name: str,
    actor: str,
) -> None:
    """After a suppressed write landed in `namespace` (where the document is stored): its
    audit rows (`audit_dropped`, never raises), then its wait rows (`record_held`,
    raises)."""
    if not result.entries:
        return
    await audit_dropped(org, namespace, source_uri, result, actor=actor)
    await record_held(
        org, namespace, source_uri, result, hold_ids=hold_ids, source_name=source_name
    )


__all__ = [
    "SUPPRESSED_EVENT",
    "SuppressionResult",
    "SuppressionUnreadable",
    "Suppressor",
    "after_write",
    "apply_held",
    "applied_ids",
    "audit_dropped",
    "entry_ids",
    "record_held",
    "suppressor",
]
