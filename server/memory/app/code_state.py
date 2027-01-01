"""The code state of the memories a read serves by their own rows (memory.list,
memory.bulk_get, memory.get_by_id, memory.get): the worst state of each one's links, the
commit that put it there, and the links."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final, cast

from server.code.app import memory_links as code
from server.code.domain.index.repos import derived_once
from server.core.ch import pool_has_room, stops_when_cut
from server.memory.api.models_crud import (
    CodeStateOptional,
    DependenciesOptional,
    MemoryGetByIdOutput,
    MemoryGetOutput,
    _MemoryListEntry,
)
from server.memory.app.code_link_reads import (
    by_place,
    code_namespace_for,
    current,
    head_of,
    readable_namespaces,
    served_link,
)
from server.memory.domain import code_change
from server.memory.domain.code_change import CodeState, DependencyChange
from server.memory.domain.fact_scope import REPO_PREFIX
from server.memory.store import code_links as store
from server.memory.store.code_links import LinkRow, StoredAt
from server.memory.store.rows import MemoryRow
from server.observability import degradations
from server.observability.budget_shape import note_budget_shape

log = logging.getLogger(__name__)

# not a setting: the seconds the link read may add to an answer, priced in the shape below
WITHIN_S = 0.25
# the shape of a request that made a bounded link read
SHAPE: Final = "code_links"
# the fields a point read takes from its memory's links
_FIELDS = frozenset({"code", *CodeStateOptional.model_fields})
# and those memory.get alone takes from them
_DEPENDENCIES = frozenset(DependenciesOptional.model_fields)


class LinksUnread(Exception):
    """The code links of a page could not be read; its cause says why."""


@dataclass(frozen=True, slots=True)
class CodeStateOut:
    """What a read says of the code one memory is linked to."""

    code_state: CodeState
    changed_since: str
    # current and in repositories the caller may read, each in the state its last check left,
    # with `confirmed` where that mark is cleared and `code_state` leaves it out
    links: tuple[LinkRow, ...]
    # what that code calls or reads that changed, and how many more (`code_change.dependencies`)
    deps: list[DependencyChange]
    deps_more: int


def wants_states(fields: Sequence[str]) -> bool:
    """Whether a point read of `fields` (empty: every field) serves any of its links."""
    return not fields or not _FIELDS.isdisjoint(fields)


def wants_dependencies(fields: Sequence[str]) -> bool:
    """Whether memory.get of `fields` serves what the code of those links relies on."""
    return not fields or not _DEPENDENCIES.isdisjoint(fields)


async def page_states(
    org: str,
    rows: Sequence[MemoryRow | Mapping[str, Any]],
    *,
    within_s: float | None = WITHIN_S,
) -> dict[StoredAt, CodeStateOut]:
    """By the stored row (`store.stored_at`), the code state of each of `rows` that has a
    link the caller may see:
    one statement for them all, and none when no row names an indexed repository. Raises
    `LinksUnread` when the links cannot be read. With a bound (`within_s`; None: none) the
    request's shape is noted as `SHAPE` first, so an op prices that shape and calls this
    after its other notes, except memory.list's `restore_marks` and `private`, noted after
    it: each of those shapes prices the page and its link read too, and the private read
    runs beside them. The read then starts only with a free pool slot and is cut after
    `within_s`."""
    try:
        with derived_once():  # each repository is asked for its trunk, and the gate for each link's
            linkable = _linkable(org, rows) if code.code_namespaces() else []
            if not linkable:
                return {}
            if within_s is not None:
                note_budget_shape(SHAPE)
                if not pool_has_room(1):
                    raise TimeoutError("no free ClickHouse pool slot")
            async with asyncio.timeout(within_s):
                return await _states(org, linkable)
    except Exception as e:
        raise LinksUnread from e


def _linkable(
    org: str, rows: Sequence[MemoryRow | Mapping[str, Any]]
) -> list[tuple[dict[str, Any], str]]:
    """The head of each of `rows` that names an indexed repository, with its code namespace.
    Finding one scans every configured entry and the rows of a page share a few
    repositories, so each distinct (namespace, `repo:` tags) is asked once."""
    heads = [head_of(r) for r in rows]
    named = [
        (h["namespace"], frozenset(t for t in h["tags"] if t.startswith(REPO_PREFIX)))
        for h in heads
    ]
    cns_of = {(ns, tags): code_namespace_for(org, ns, list(tags)) for ns, tags in set(named)}
    return [(h, cns_of[n]) for h, n in zip(heads, named, strict=True) if cns_of[n]]


async def _states(
    org: str, linkable: list[tuple[dict[str, Any], str]]
) -> dict[StoredAt, CodeStateOut]:
    with stops_when_cut():
        stored = store.by_stored(await store.for_memories(org, [h["mid"] for h, _ in linkable]))
    links = {
        store.stored_at(h): [
            a
            for a in current(org, h, stored[store.stored_at(h)], cns=cns)
            if a["state"] in code_change.STATE_RANK
        ]
        for h, cns in linkable
        if store.stored_at(h) in stored
    }
    seen = await readable_namespaces(org, {a["code_namespace"] for v in links.values() for a in v})
    states: dict[StoredAt, CodeStateOut] = {}
    for h, _ in linkable:
        mine = [a for a in links.get(store.stored_at(h), ()) if a["code_namespace"] in seen]
        visible = sorted(mine, key=by_place)
        stand = code_change.standing(visible, *code_change.clear_times(h))
        if state := code_change.worst([a["state"] for a in stand]):
            kept = [
                cast(LinkRow, {**a, "confirmed": s["confirmed"]})
                for a, s in zip(visible, stand, strict=True)
            ]
            states[store.stored_at(h)] = CodeStateOut(
                state,
                code_change.worst_commit(stand),
                tuple(kept),
                *code_change.dependencies(stand),
            )
    return states


async def read_states(
    op: str,
    org: str,
    rows: Sequence[MemoryRow | Mapping[str, Any]],
    *,
    within_s: float | None = WITHIN_S,
) -> dict[StoredAt, CodeStateOut]:
    """`page_states` for an answer of `op`, which goes out without them when the links
    cannot be read and says so in `degraded`."""
    try:
        return await page_states(org, rows, within_s=within_s)
    except LinksUnread as e:
        degradations.partial(op, "code_links_dropped")
        log.warning("%s: code links unavailable: %r", op, e.__cause__)
        return {}


def state_of(
    states: Mapping[StoredAt, CodeStateOut], row: MemoryRow | Mapping[str, Any]
) -> CodeStateOut | None:
    """The state `page_states` read of `row`, if any."""
    return states.get(store.stored_at(head_of(row)))


def set_states(
    served: Iterable[
        tuple[
            _MemoryListEntry | MemoryGetOutput | MemoryGetByIdOutput, MemoryRow | Mapping[str, Any]
        ]
    ],
    states: Mapping[StoredAt, CodeStateOut],
) -> None:
    """Set each served memory's `code_state` and `changed_since`, and `code` where the
    answer has it, from the state of the row it serves."""
    for out, row in served:
        state = state_of(states, row)
        if state is None:
            continue
        out.code_state, out.changed_since = state.code_state, state.changed_since
        if isinstance(out, MemoryGetOutput):
            out.code = [served_link(a) for a in state.links]


def set_dependencies(
    out: MemoryGetOutput, row: MemoryRow, states: Mapping[StoredAt, CodeStateOut]
) -> None:
    """Set the changed dependencies of the memory memory.get serves, from `row`."""
    if state := state_of(states, row):
        out.dependencies_changed, out.dependencies_changed_more = state.deps, state.deps_more
        out.dependencies_note = code_change.dependency_note(state.deps, state.deps_more)
