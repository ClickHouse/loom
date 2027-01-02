"""Rows that read for nobody because an item of their label left Loom, and rows kept for
people who left (docs/architecture/labels.md, "When items leave"): the label item upkeep's
check of the label sets, the worklist kinds that list such rows to the people who may
delete them, and `memory.delete_unreadable`, which deletes one by its id.

The read check decides what is served, never this module: a row whose label carries an
item no list admits reads for nobody, its person and every reader of its target included,
whether or not the upkeep has reached its set, and reads again once the item is shared
with a list that admits them. An item has left when its mirror is no longer live, its
document no longer serves it or its source is no longer active (`item_check.gone`), or
when its label set loads short of the items it counts, an erasure or a privacy removal
having taken one (`namespace_labels.as_counted`). The upkeep stores the sets it finds so
(`store.label_item_upkeep`), but none of a shadow an erasure unfinished since the sets were
read may reach, and the worklist names their live rows by id, never by content or item: a
row kept for the caller to the caller (`label_item_gone`, "kept in your own scope"); to an
admin of the namespace each labelled row, each row kept for a writer identity that names
no person, and each row kept for a person who left, named by the person. Each row kept
for a person who left (`decision_owners.departed_people`, matched under every verified
spelling of the person, `aliases.verified_ties`) is listed to the namespace's admins
whether or not its items are there (`kept_person_inactive`), the person's first entry
counting the person's rows.

`memory.delete_unreadable` deletes one such row by its id through `memory.delete`'s path
(`handlers.delete_unread_row`): the row's person deletes a gone row kept for them, and an
admin of the namespace a gone labelled row, a gone row kept for a writer identity, or any
row kept for a person who left. Whether the row is there, its label and whether its items
are gone are read again, as decision statements and the items with sequential consistency,
before it is deleted, and a lock on the row does not stop it, since no caller can read the
row to unlock it. Any other caller, a bot's token and any other id are answered
`deleted: false`, as for a missing row.
"""

from __future__ import annotations

import logging
import time
import uuid
from collections import Counter
from collections.abc import Collection, Mapping, Sequence
from datetime import datetime
from typing import Final

import server.memory.store as memory_repo
from server.auth import aliases, authz, namespace_labels
from server.auth.fail_closed import note_answered_unverified
from server.core import ch, label_scope, naming, pg
from server.core.datetimes import to_naive_utc
from server.core.error_summary import error_summary
from server.core.logging_config import log_value
from server.erasure.app import ledger_reads
from server.erasure.domain.scopes import may_cover
from server.knowledge.app import item_check
from server.memory.api.models_unreadable import (
    MemoryDeleteUnreadableInput,
    MemoryDeleteUnreadableOutput,
)
from server.memory.app import decision_owners, handlers, labels
from server.memory.app.declassify import is_bot
from server.memory.domain import labels as label_rules
from server.memory.domain.worklist import KEPT_PERSON_INACTIVE, LABEL_ITEM_GONE, Caller, Entry
from server.memory.store import label_item_upkeep as store
from server.memory.store import label_sets, label_sets_pg
from server.memory.store.label_item_upkeep import CarriedSet
from server.observability import degradations, metrics
from server.operations.base import Role

log = logging.getLogger(__name__)

OP: Final = "memory.delete_unreadable"
# The label of a `label_item_gone` entry: a row kept for the caller, and a row kept for a
# writer identity that names no person. A row kept for a person who left is named by the
# person; a labelled row by nothing more than its state.
KEPT_FOR_YOU: Final = "kept in your own scope"
KEPT_FOR_A_WRITER: Final = "kept for a writer that names no person"
# An entry's state: whether its row is kept for one reader, or labelled.
KEPT: Final = "kept"
LABELLED: Final = "labelled"


# --- The upkeep's check --------------------------------------------------------------------


async def check_sets(org: str, sets: Sequence[CarriedSet], since: int) -> Counter[str]:
    """Check `sets`, live label sets that carry items read at `since` (Unix seconds), and
    store what changed: a set an item of which left Loom (its items as its label set counts
    them, `as_counted`) is stored as gone, and one stored as gone whose items each have a
    list again as back, but not a set an erasure may reach (`_past_erasures`). Counts
    `checked`, `gone` and `back`. Raises what a read or the write raises: nothing of the
    sets is stored then."""
    if not sets:
        return Counter()
    loaded = await namespace_labels.item_sets(org, {s.item_set_id for s in sets})
    items_of = {
        s: namespace_labels.as_counted(loaded.get(s.item_set_id, ()), s.item_count) for s in sets
    }
    gone_items = await item_check.gone(org, [i for items in items_of.values() for i in items])
    stored = await store.states(org, [(s.shadow, s.label_set_id) for s in sets])
    changes = [
        (s.shadow, s.label_set_id, gone)
        for s, items in items_of.items()
        if (gone := not gone_items.isdisjoint(items))
        != stored.get((s.shadow, s.label_set_id), False)
    ]
    changes = await _past_erasures(org, changes, since)
    await store.write_states(org, changes)
    found = Counter(checked=len(sets), gone=sum(g for *_, g in changes))
    found["back"] = len(changes) - found["gone"]
    metrics.count_label_items_gone("gone", found["gone"])
    metrics.count_label_items_gone("back", found["back"])
    return found


async def clear_stale(org: str, after: tuple[str, int]) -> tuple[int, tuple[str, int] | None]:
    """Store as back each of the org's next `store.STORED_MAX` sets stored as gone after
    `after` (shadow, label set id) in key order that is no longer a live label set carrying
    items: a set removed, or of a shadow erased, but none an erasure may reach
    (`_past_erasures`). How many were, and the last set read when more may follow it, None
    once the record's end is read. Raises what a read or the write raises."""
    since = int(time.time())
    stored = await store.stored_gone(org, after, store.STORED_MAX)
    if not stored:
        return 0, None
    live = await (label_sets_pg if pg.enabled() else label_sets).items_carried(org, stored)
    stale = [(shadow, i, False) for shadow, i in stored if not live.get((shadow, i), (0, 0))[0]]
    stale = await _past_erasures(org, stale, since)
    await store.write_states(org, stale)
    metrics.count_label_items_gone("back", len(stale))
    return len(stale), stored[-1] if len(stored) == store.STORED_MAX else None


async def _past_erasures(
    org: str, changes: list[tuple[str, int, bool]], since: int
) -> list[tuple[str, int, bool]]:
    """`changes` (shadow, label set id, gone) but those of a shadow an erasure unfinished at
    `since` (Unix seconds, when the sets were read) may reach: one of the shadow's target,
    or of a scope that may name it. Its label state step deletes the shadow's rows here,
    and a write landing after it would keep them for good; once the erasure is done the
    shadow holds no set to write again. A user erasure deletes none of them, and one the
    recovery worker gave up on runs no step until it is resumed. Read only when a change
    is to be written: one ledger read for the org."""
    if not changes:
        return changes
    unfinished = await ledger_reads.unfinished_since(
        org, since, ledger_reads.LEDGER_CLOCK_MARGIN_S, skip_abandoned=True
    )
    scopes = [
        (str(r["scope_type"]), str(r["scope_value"]))
        for r in unfinished
        if r["scope_type"] != "user_id"
    ]
    if not scopes:
        return changes
    reached = {
        shadow
        for shadow in {shadow for shadow, _, _ in changes}
        if any(may_cover(kind, value, naming.target_of(shadow)) for kind, value in scopes)
    }
    return [c for c in changes if c[0] not in reached]


# --- Who left --------------------------------------------------------------------------------


async def _left(org: str, people: Collection[str]) -> dict[str, datetime]:
    """Those of `people` (lower-cased kept persons) whose account left, by any verified
    spelling of the person, each with when its directory row last changed. Raises when the
    directory cannot be read."""
    if not people:
        return {}
    departed, _capped = await decision_owners.departed_people(org)
    if not departed:
        return {}
    ties = await aliases.verified_ties(org, sorted(people), include_inactive=True)
    out: dict[str, datetime] = {}
    for person in people:
        for spelling in (person, *ties.get(person, ())):
            if (since := departed.get(spelling.lower())) is not None:
                out[person] = since
                break
    return out


# --- The worklist kinds ----------------------------------------------------------------------


async def gone_waiting(
    org: str, namespace: str, limit: int, caller: Caller
) -> tuple[int, bool, list[Entry]]:
    """The `label_item_gone` entries of `namespace`: the live rows of its derived shadow
    whose label set the upkeep stored as gone, the longest gone first, those the caller may
    delete (module docstring). Each names the row by its id (`target_key`, `ref`), its writer
    agent, whether it is kept or labelled (`state`), who it is kept for (`label`) and since
    when the upkeep found its set gone. None to a bot's token. The sets the caller may not
    delete are left out before the sets' bound, so a count past the sets or rows one read
    takes is a floor over the caller's own, and so is an admin's whose directory read
    failed, which leaves out the rows kept for people who left and notes
    `departed_unread`."""
    if is_bot():
        return 0, False, []
    shadow = naming.shadow_of(namespace)
    me = labels.request_person()
    if caller.role == "admin":
        found, shown, capped = await _listed_to_admin(org, shadow, me)
    else:
        found, shown, capped = await _kept_for(org, shadow, me)
    if not shown:
        return 0, capped, []
    rows = await store.rows_carrying(org, shadow, shown, store.ROWS_LISTED_MAX + 1)
    capped = capped or len(rows) > store.ROWS_LISTED_MAX
    listed = sorted(
        (
            Entry(
                kind=LABEL_ITEM_GONE,
                target_kind="memory",
                target_key=r.memory_id,
                agent=r.agent,
                # The id memory.delete_unreadable takes.
                ref=r.memory_id,
                revision=None,
                state=shown[r.label_set_id][0],
                label=shown[r.label_set_id][1],
                waiting_since=to_naive_utc(found[r.label_set_id]),
            )
            for r in rows[: store.ROWS_LISTED_MAX]
        ),
        key=lambda e: (e.waiting_since, e.ref),
    )
    return len(listed), capped, listed[: max(0, limit)]


_Listed = tuple[dict[int, datetime], dict[int, tuple[str, str]], bool]


async def _kept_for(org: str, shadow: str, me: str) -> _Listed:
    """The gone sets of `shadow` kept for `me`, a caller who is no admin of its target, the
    longest gone first, at most `store.SETS_LISTED_MAX`, each with when it was found and
    its entry's state and label, and whether more are: read among the sets that hold the
    person's kept entry alone (`namespace_labels.kept_sets`), so no other set takes a place.
    Nothing for a request that reads as no person."""
    if not me:
        return {}, {}, False
    mine = (await namespace_labels.kept_sets(org, me)).get(shadow, frozenset())
    gone = await store.gone_among(org, shadow, mine) if mine else {}
    found = dict(list(gone.items())[: store.SETS_LISTED_MAX])
    return found, dict.fromkeys(found, (KEPT, KEPT_FOR_YOU)), len(gone) > len(found)


async def _listed_to_admin(org: str, shadow: str, me: str) -> _Listed:
    """`_kept_for` of a namespace admin, `me`: the gone sets it is listed (`_admin_shown`).
    The shadow's gone sets are read once, the longest gone first, as many as the shadow's
    live sets one read loads (`namespace_labels.SETS_READ_MAX`), and judged a part of
    `store.SETS_LISTED_MAX` at a time until the bound holds listed ones, so a set kept for
    a person who has not left, which no admin is listed, takes no place. Capped where more
    listed sets than the bound are found, where the shadow holds more gone sets than the
    read takes, a bound the same for every admin of the shadow, and where a part's
    directory read failed."""
    gone = await store.gone_in(org, shadow, namespace_labels.SETS_READ_MAX + 1)
    ids = list(gone)
    capped = len(ids) > namespace_labels.SETS_READ_MAX
    del ids[namespace_labels.SETS_READ_MAX :]
    found: dict[int, datetime] = {}
    shown: dict[int, tuple[str, str]] = {}
    for start in range(0, len(ids), store.SETS_LISTED_MAX):
        part = {i: gone[i] for i in ids[start : start + store.SETS_LISTED_MAX]}
        judged, unread = await _admin_shown(org, shadow, part, me)
        capped = capped or unread
        # In the order the sets were found gone, so the rows read keep the longest gone.
        for set_id in (i for i in part if i in judged):
            if len(shown) == store.SETS_LISTED_MAX:
                return found, shown, True
            shown[set_id], found[set_id] = judged[set_id], part[set_id]
    return found, shown, capped


async def _admin_shown(
    org: str, shadow: str, page: Mapping[int, datetime], me: str
) -> tuple[dict[int, tuple[str, str]], bool]:
    """Of `page`, gone sets of `shadow`, those a namespace admin, `me`, is listed, each with
    its entry's state and label: a set kept for the admin, a labelled set, one kept for a
    writer identity and one kept for a person who left; and whether the directory read
    failed, which leaves out the sets kept for people who left, noted."""
    entries_of = await _entries(org, shadow, page)
    persons = {i: label_rules.kept_person(e) for i, e in entries_of.items()}
    unread = False
    left: Mapping[str, datetime] = {}
    try:
        left = await _left(org, {p for p in persons.values() if p and p != me})
    except Exception as e:  # noqa: BLE001 — the other rows are still listed; the count is a floor
        log.warning("people who left of org %s unread: %s", log_value(org), error_summary(e))
        # The rows kept for people who left are left out: a smaller answer.
        degradations.partial("namespace.worklist", "departed_unread", LABEL_ITEM_GONE)
        unread = True
    shown: dict[int, tuple[str, str]] = {}
    for set_id, entries in entries_of.items():
        kept, person = label_scope.holds_kept(entries), persons[set_id]
        if kept and person and person == me:
            shown[set_id] = (KEPT, KEPT_FOR_YOU)
        elif not kept:
            shown[set_id] = (LABELLED, "")
        elif not person:
            shown[set_id] = (KEPT, KEPT_FOR_A_WRITER)
        elif person in left:
            shown[set_id] = (KEPT, person)
    return shown, unread


async def _entries(org: str, shadow: str, ids: Collection[int]) -> dict[int, tuple[str, ...]]:
    """The entries of each label set of `ids` that `shadow` holds: from the shadow's live
    sets as this process keeps them (`namespace_labels.shadow_sets`), and by id those that
    copy lacks, a set removed since or one past a capped load (`sets_by_id`)."""
    held = (await namespace_labels.shadow_sets(org, [shadow]))[shadow]
    out = {s.label_set_id: s.entries for s in held.sets if s.label_set_id in ids}
    if missing := [i for i in ids if i not in out]:
        out.update(await namespace_labels.sets_by_id(org, shadow, missing))
    return out


async def kept_inactive_waiting(
    org: str, namespace: str, limit: int, caller: Caller
) -> tuple[int, bool, list[Entry]]:
    """The `kept_person_inactive` entries of `namespace`: one per live row of its derived
    shadow kept for a person whose account left, whether or not its items are there, each
    naming the row by its id (`target_key`, `ref`), its writer agent, the person (`label`)
    and when the person left. The person who left first comes first, each person's oldest
    row first, and each person's first entry counts the person's rows in `open_count`. None
    to a bot's token. A count is a floor past the people one directory read takes, past the
    label sets one read of the shadow loads, or past the rows one read takes. A directory
    read that fails fails the kind."""
    del caller  # listed to an admin alone (`listing_role`)
    if is_bot():
        return 0, False, []
    # The directory first: one read this process keeps, and most orgs name nobody who left.
    # `_left` takes it again from that copy.
    departed, capped = await decision_owners.departed_people(org)
    if not departed:
        return 0, capped, []
    shadow = naming.shadow_of(namespace)
    held = (await namespace_labels.shadow_sets(org, [shadow]))[shadow]
    capped = capped or held.capped
    persons = {
        s.label_set_id: person
        for s in held.sets
        if s.label_set_id in held.kept and (person := label_rules.kept_person(s.entries))
    }
    left = await _left(org, set(persons.values()))
    # The sets of the person who left first come first, so a cut of the rows keeps theirs.
    sets = {i: p for _, p, i in sorted((left[p], p, i) for i, p in persons.items() if p in left)}
    rows = await store.rows_carrying(org, shadow, sets, store.ROWS_LISTED_MAX + 1)
    capped = capped or len(rows) > store.ROWS_LISTED_MAX
    by_person: dict[str, list[store.HeadRow]] = {}
    for r in rows[: store.ROWS_LISTED_MAX]:
        by_person.setdefault(sets[r.label_set_id], []).append(r)
    entries: list[Entry] = []
    for person, kept in by_person.items():
        kept.sort(key=lambda r: (r.created_at, r.memory_id))
        entries += [
            Entry(
                kind=KEPT_PERSON_INACTIVE,
                target_kind="memory",
                target_key=r.memory_id,
                agent=r.agent,
                # The id memory.delete_unreadable takes.
                ref=r.memory_id,
                revision=None,
                state=KEPT,
                label=person,
                waiting_since=to_naive_utc(left[person]),
                open_count=None if n else len(kept),
            )
            for n, r in enumerate(kept)
        ]
    return len(entries), capped, entries[: max(0, limit)]


# --- memory.delete_unreadable ----------------------------------------------------------------


async def handle_delete_unreadable(
    input: MemoryDeleteUnreadableInput,
) -> MemoryDeleteUnreadableOutput:
    """`memory.delete_unreadable` (module docstring)."""
    missing = MemoryDeleteUnreadableOutput(deleted=False)
    try:
        memory_id = str(uuid.UUID(input.memory_id))
    except ValueError:
        return missing
    if naming.is_shadow(input.namespace) or is_bot():
        return missing
    org, shadow = input.org, naming.shadow_of(input.namespace)
    # Each read that decides whether the row is there and the caller may delete it.
    with ch.decision_reads():
        heads = await memory_repo.heads_by_ids_for_write(org, shadow, [memory_id], strong=True)
        row = heads.get(memory_id)
        if row is None or not row.label_set_id:
            return missing
        set_id = int(row.label_set_id)
        entries = (await namespace_labels.sets_by_id(org, shadow, [set_id])).get(set_id)
        if entries is None or not await _may_delete(org, input.namespace, shadow, set_id, entries):
            return missing
    if not await handlers.delete_unread_row(row):
        return missing
    return MemoryDeleteUnreadableOutput(deleted=True)


async def _may_delete(
    org: str, namespace: str, shadow: str, set_id: int, entries: Sequence[str]
) -> bool:
    """Whether the caller may delete a row of `shadow` stored under the label set `set_id`
    of `entries` (module docstring). An admin grant that cannot be read refuses, and marks
    the answer the server's."""
    kept, person = label_scope.holds_kept(entries), label_rules.kept_person(entries)
    if kept and person and person == labels.request_person():
        return await _items_gone(org, shadow, set_id)
    admin = await authz.row_reach(org, namespace, Role.ADMIN)
    if admin is None:
        note_answered_unverified()
    if admin is not True:
        return False
    if kept and person:
        return person in await _left(org, [person])
    return await _items_gone(org, shadow, set_id)


async def _items_gone(org: str, shadow: str, set_id: int) -> bool:
    """Whether an item of the label set `set_id` of `shadow` left Loom, read now with
    sequential consistency, inside the caller's decision reads."""
    with ch.sequential_reads():
        item_set, items = await labels.items_of_set(org, shadow, set_id)
        return bool(item_set) and bool(await item_check.gone(org, items))


__all__ = [
    "KEPT_FOR_YOU",
    "check_sets",
    "clear_stale",
    "gone_waiting",
    "handle_delete_unreadable",
    "kept_inactive_waiting",
]
