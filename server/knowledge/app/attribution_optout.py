"""A namespace's attribution opt-out list (`server.knowledge.domain.attribution_optout`):
its read for a meeting write, the plan of a change that its settings call previews, and
the rewrite of the stored meeting maps that name a listed person, run right after the
change is confirmed and again by the source governance worker as a backstop
(docs/architecture/speaker-erasure.md, Attribution opt-out).

A rewrite keeps every word: each listed person's turns read `Participant`, and their
name and email leave the map's participants and speaker keys. The older versions, which
still name them, are purged. A held map is left as it is until its hold is released.
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Final

from server.core import governance_journal
from server.core.background import create_deferred_task
from server.core.ch import own_write_reads, set_query_tag
from server.core.datetimes import utc_now
from server.core.errors import BadConfigError, HoldsUnreadableError
from server.erasure.domain.person_hash import person_hash
from server.erasure.domain.speaker_match import match_turn_map
from server.knowledge.app import legal_holds, speaker_documents
from server.knowledge.app.removal_audit import address_sha256
from server.knowledge.domain import kinds, speaker_text
from server.knowledge.domain.attribution_optout import (
    MAX_ENTRIES,
    OptOut,
    OptOutEntry,
    attribution_hash,
    changed_list,
    decode,
    entry_of,
    parse_person,
)
from server.knowledge.domain.legal_holds import HoldsUnreadable, unreadable_message
from server.knowledge.domain.source_controls import OPTOUT_UNREADABLE
from server.knowledge.domain.sources import json_object
from server.knowledge.store import attribution_optout as store
from server.knowledge.store.mirrors import mirrors_of
from server.memory.app.provenance import writer_actor

log = logging.getLogger(__name__)

# The migration that adds the list's column: a change waits until every replica runs it,
# since an older build writes the namespace row without the column and clears the list.
ATTRIBUTION_OPT_OUT_MIGRATION = 305
PREVIEW_MAX = 10_000  # not a setting: the stored maps one preview reads
REWRITE_PAGE = 50  # not a setting: the maps one rewrite page loads
REWRITE_SECONDS = 60.0  # not a setting: the rewrite run right after a confirm
RERUN_SECONDS = 24 * 3600  # not a setting: a listed namespace's rewrite runs again after it
REVIEW_ROUTE = "internal:attribution-opt-out"
ACTOR = "process:attribution-opt-out"
CAUSE: Final = "attribution_opt_out"

_BAD_PERSON = "Write a person as an email, or as Name <email>."
_TOO_MANY = f"A namespace's opt-out list holds at most {MAX_ENTRIES:,} people."
_TOO_LARGE = (
    f"More than {PREVIEW_MAX:,} stored meeting maps name these people; add fewer at a time."
)


class OptOutUnreadable(Exception):
    """The list could not be read or decoded: the namespace's meeting writes stop
    (`source_controls.OPTOUT_UNREADABLE`) rather than write a name the list may hold."""

    reason = OPTOUT_UNREADABLE


async def read(org: str, namespace: str) -> OptOut:
    """The namespace's list, read with sequential consistency so a write right after an
    admin's confirm applies it on any replica. No row reads as an empty list."""
    try:
        with own_write_reads():
            raw = await store.read_list(org, namespace)
        return OptOut(org, decode(raw))
    except Exception as e:
        raise OptOutUnreadable(type(e).__name__) from e


@dataclass(frozen=True, slots=True)
class Planned:
    """A change to the list: what to store, and what its preview counts."""

    entries: tuple[OptOutEntry, ...]  # the list to store
    added: tuple[OptOutEntry, ...]
    removed: tuple[str, ...]  # email hashes
    maps: tuple[tuple[str, int], ...]  # (address, revision) of the namespace's own maps
    held: int
    mirrored: bool
    attribution_hash: str


async def plan_change(
    org: str,
    namespace: str,
    current: Sequence[OptOutEntry],
    add: Sequence[str],
    remove: Sequence[str],
    *,
    actor: str,
) -> Planned:
    """The list after adding `add` and removing `remove` (people as `parse_person` reads
    them), and the namespace's stored meeting maps that name an added person, read as the
    rewrite reads them. A map in a mirror is rewritten too but never counted. 422
    BAD_CONFIG for a person it cannot read (`optout_person`), a list past MAX_ENTRIES
    (`optout_limit`) or more maps than one preview reads (`optout_too_large`); 503
    HOLDS_UNREADABLE when the holds are not read."""
    at = utc_now()
    try:
        added = tuple(entry_of(org, a, actor=actor, at=at) for a in add)
        removed = tuple(sorted({person_hash(org, "email", parse_person(r)[0]) for r in remove}))
    except ValueError as e:
        raise BadConfigError(_BAD_PERSON, reason="optout_person") from e
    entries = changed_list(current, added, removed)
    if len(entries) > MAX_ENTRIES:
        raise BadConfigError(_TOO_MANY, reason="optout_limit")
    uris = await _naming(org, namespace, OptOut(org, added), limit=PREVIEW_MAX + 1)
    if len(uris) > PREVIEW_MAX:
        raise BadConfigError(_TOO_LARGE, reason="optout_too_large")
    try:
        held = await legal_holds.held_documents(org, namespace, uris)
    except HoldsUnreadable as e:
        raise HoldsUnreadableError(unreadable_message("holds")) from e
    heads = await speaker_documents.version_heads(org, namespace, uris)
    maps = tuple(sorted((u, heads[u]) for u in uris if u in heads and u not in held))
    mirrored = bool(await mirrors_of(org, [namespace], live_only=True))
    return Planned(
        entries,
        added,
        removed,
        maps,
        len(held),
        mirrored,
        attribution_hash(org, namespace, added, removed, maps),
    )


async def _naming(org: str, namespace: str, optout: OptOut, *, limit: int) -> list[str]:
    """The heads of `namespace` whose meeting map names a listed person: by email, then
    by a display name alone, at most `limit` of each."""
    if optout.empty():
        return []
    person = optout.person()
    found: list[str] = []
    for name_only in (False, True):
        found += await speaker_documents.matching_by_hash(
            org, namespace, person, name_only=name_only, kind="meeting", limit=limit
        )
    return found


@dataclass(slots=True)
class Tally:
    rewritten: int = 0
    held: int = 0
    unread: bool = False
    behind: bool = False  # stopped at its deadline with maps left


async def rewrite_namespace(org: str, namespace: str, *, stop_at: float, actor: str) -> Tally:
    """Rewrite every free meeting map of `namespace` and of its mirrors that names a
    listed person, a page at a time until none is left or `stop_at`, and purge the
    versions below each rewrite. Idempotent: a rewritten map names no listed person. A
    map whose head moved since its load is left for the next run."""
    tally = Tally()
    try:
        optout = await read(org, namespace)
    except OptOutUnreadable as e:
        log.warning("attribution opt-out list unread: %s", e)
        tally.unread = True
        return tally
    if optout.empty():
        return tally
    run_id = "oo_" + uuid.uuid4().hex[:12]
    for target in [namespace, *await mirrors_of(org, [namespace], live_only=True)]:
        await _rewrite_target(
            org, target, optout, run_id, stop_at=stop_at, actor=actor, tally=tally
        )
    return tally


async def _rewrite_target(
    org: str,
    target: str,
    optout: OptOut,
    run_id: str,
    *,
    stop_at: float,
    actor: str,
    tally: Tally,
) -> None:
    after, person = "", optout.person()
    while True:
        if time.monotonic() >= stop_at:
            tally.behind = True
            return
        uris = sorted(await _naming_after(org, target, optout, after))
        if not uris:
            return
        try:
            held = await legal_holds.held_documents(org, target, uris)
        except HoldsUnreadable:
            held = dict.fromkeys(uris, ())
        tally.held += len(held)
        free = [u for u in uris if u not in held]
        below: dict[str, int] = {}
        for d in (await speaker_documents.load_current(org, target, free)).values():
            m = match_turn_map(person, d.turn_map, d.text, selected=None)
            if not (m.turn_ids or m.participants):
                continue
            r = speaker_text.relabel_turns(
                d.text,
                d.turn_map,
                d.row.title,
                turn_ids=m.turn_ids,
                participants=m.participants,
            )
            metadata, tags = kinds.author_kept(json_object(d.row.metadata), d.row.tags, r.turn_map)
            w = await speaker_documents.store_rewrite(
                org,
                target,
                d,
                r,
                cause=CAUSE,
                run_id=run_id,
                actor=actor,
                review_route=REVIEW_ROUTE,
                metadata=metadata,
                tags=tags,
            )
            if w.written:
                tally.rewritten += 1
                if not w.pending:  # a rewrite still owed to ClickHouse is purged next run
                    below[d.source_uri] = w.revision
        if below:
            await _purge(org, target, below, run_id, actor=actor)
        after = uris[-1]
        if len(uris) < REWRITE_PAGE:
            return


async def _purge(org: str, target: str, below: dict[str, int], run_id: str, *, actor: str) -> None:
    """The versions below each rewritten map, which name the listed people: a removal
    recorded first, by the maps' address hashes."""
    async with governance_journal.removal(
        "namespace.attribution_opt_out",
        org=org,
        namespace=target,
        body=governance_journal.paged(
            "addresses", sorted(address_sha256(u) for u in below), run_id=run_id
        ),
        actor=actor,
    ):
        await speaker_documents.purge_older_versions(
            org, target, below, erasure_id=run_id, actor=actor, cause=CAUSE
        )


async def _naming_after(org: str, target: str, optout: OptOut, after: str) -> list[str]:
    """One page of the heads after `after` whose meeting map names a listed person."""
    person = optout.person()
    found: list[str] = []
    for name_only in (False, True):
        found += await speaker_documents.matching_by_hash(
            org,
            target,
            person,
            name_only=name_only,
            kind="meeting",
            limit=REWRITE_PAGE,
            after=after,
        )
    return sorted(set(found))[:REWRITE_PAGE]


_TASKS: set[asyncio.Task[Tally | None]] = set()


def schedule_rewrite(org: str, namespace: str) -> None:
    """Start the namespace's rewrite after the response, for REWRITE_SECONDS; the source
    governance worker's leg finishes what it leaves."""
    actor = writer_actor(ACTOR)
    task = create_deferred_task(_rewrite_now(org, namespace, actor), name="attribution-opt-out")
    _TASKS.add(task)
    task.add_done_callback(_TASKS.discard)


async def _rewrite_now(org: str, namespace: str, actor: str) -> Tally | None:
    set_query_tag("attribution_opt_out_rewrite")
    try:
        return await rewrite_namespace(
            org, namespace, stop_at=time.monotonic() + REWRITE_SECONDS, actor=actor
        )
    except Exception as e:  # noqa: BLE001 — the governance worker's leg finishes the rewrite
        log.warning("attribution opt-out rewrite stopped: %s", type(e).__name__)
        return None


async def drain(timeout_s: float = 5.0) -> int:
    """Wait for the rewrites still running (at most `timeout_s`); how many were. Tests
    call it to observe the rewrite."""
    live = [t for t in _TASKS if not t.done()]
    if live:
        await asyncio.wait(live, timeout=timeout_s)
    return len(live)


@dataclass(slots=True)
class LegTally:
    namespaces: int = 0  # namespaces whose rewrite ran
    rewritten: int = 0
    behind: bool = False

    def counts(self) -> dict[str, int]:
        return {"optout_namespaces": self.namespaces, "optout_rewritten": self.rewritten}

    def any(self) -> bool:
        return bool(self.namespaces or self.rewritten)


async def optout_leg(*, stop_at: float) -> LegTally:
    """The backstop: the rewrite of each namespace whose list changed since the leg last
    ran it, or that it last ran RERUN_SECONDS ago (a hold released since, a confirm whose
    rewrite stopped), up to `stop_at`. A namespace it does not reach, or leaves with maps,
    marks the pass behind."""
    tally = LegTally()
    listed = await store.namespaces_with_lists()
    states = await store.read_states([(n.org, n.namespace) for n in listed])
    now = utc_now()
    for n in listed:
        state = states.get((n.org, n.namespace))
        if state is not None and state.digest == n.digest:
            if (now - state.ran_at).total_seconds() < RERUN_SECONDS:
                continue
        if time.monotonic() >= stop_at:
            tally.behind = True
            break
        done = await rewrite_namespace(n.org, n.namespace, stop_at=stop_at, actor=ACTOR)
        tally.namespaces += 1
        tally.rewritten += done.rewritten
        if done.behind:
            tally.behind = True
            break
        if not done.unread:
            await store.write_state(n.org, n.namespace, digest=n.digest, ran_at=now)
    return tally


__all__ = [
    "ATTRIBUTION_OPT_OUT_MIGRATION",
    "OptOutUnreadable",
    "Planned",
    "Tally",
    "optout_leg",
    "plan_change",
    "read",
    "rewrite_namespace",
    "schedule_rewrite",
]
