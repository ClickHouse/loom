"""Under the Postgres authority a read made for a caller waits for the publication of the
revisions it reads alone: one of a name whose rows its label scope may leave out (the
derived shadow, and the namespace itself where a removal entry the caller does not hold
lapsed) that the scope does not admit holds no wait, answers no 503, confirms no marker,
names no parked write and withholds nothing, so none of them says such a write is in
flight. A revision the caller reads, or one whose journal row is not found, still holds the
read and answers 503 past the wait. Each class of wait is tried through callers of it in
two worlds, with and without the hidden revision; every other caller passes its scope or
says why it waits for every revision (`_EVERY_REVISION`). A derived shadow a read serves but
does not list holds it for its caller's own revisions alone, found by their writer."""

from __future__ import annotations

import ast
import json
import re
from collections.abc import Awaitable, Callable
from datetime import datetime
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest

from server.core import label_scope, pg, unconfirmed
from server.memory.app import provenance
from server.memory.app.pg_admission import ProjectionBehindError
from server.memory.app.search import pg_validation
from server.memory.store import pg_memory
from server.settings import settings

_ORG, _NS, _SHADOW = "o", "n", "n~derived"
# A removal entry that lapsed: a row of the namespace that carries it is hidden from a
# caller who does not hold it.
_ENTRY = "src#1:everyone"
# The caller reads the shadow's set 1, and a removal hides some rows of the namespace.
_HIDES = label_scope.LabelScope(targets=(_NS,), shadows={_SHADOW: (1,)}, unheld={_NS: (_ENTRY,)})
# The caller reads the shadow's set 1 and every row of the namespace.
_HOLDS = label_scope.LabelScope(targets=(_NS,), shadows={_SHADOW: (1,)})
_SELF_MANAGED = unconfirmed.Listing("c", False, {})
_SHARED = unconfirmed.Listing("c", True, {})
# The caller's writer actor (`provenance.writer_actor`), which its own writes carry.
_ME = "me"


def _row(name: str, label_set: int = 0, removed: tuple[str, ...] = ()) -> dict[str, Any]:
    """A revision's journal row, with the label columns `label_scope.admits` reads."""
    return {
        "namespace": name,
        "label_set_id": label_set,
        "input_namespaces": [],
        "reach_removed": list(removed),
        "actor": "",
    }


class _Publication:
    """The authority's publication state as the waits read it: owed deliveries, markers
    and parked deliveries, each with its revision's journal row (None: not found). What the
    lanes do with an owed delivery a read waits for is `lands`: nothing (the wait runs
    out), "publish" or "park". `past` is how many reads of the revisions find a name holding
    more than they read before one reads them all; `parked_past` the names holding more
    parked deliveries than a read takes, none of a revision the caller reads. A delivery,
    marker or parked delivery is the caller's own when it names the caller's writer as who
    committed its revision (`own_unpublished`): its journal row's writer, or the writer who
    made a copy of the row (`_copied`). `own_unpublished` finds none past the bound, as
    `own_past` makes it find more than it reads as `past` does `unpublished`."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, scope: label_scope.LabelScope) -> None:
        from server.memory.app import pg_delivery

        self.owed: list[tuple[str, int, dict[str, Any] | None]] = []
        self.markers: list[tuple[int, str, int, dict[str, Any] | None]] = []
        self.parked: list[tuple[str, int, dict[str, Any] | None]] = []
        self.listing: unconfirmed.Listing | None = None
        self.confirmed: list[list[int]] = []
        self.noted: list[str] = []
        self.lands = ""
        self.past = 0
        self.parked_past: list[str] = []
        self.judged = 0
        self.own_past = 0

        def listed(name: str, namespaces: Any) -> bool:
            return namespaces is None or name in namespaces

        def kept(row: dict[str, Any] | None, judged: label_scope.LabelScope) -> bool:
            return row is None or label_scope.admits(row, judged, table="loom.memory")

        def parked_in(namespaces: Any) -> bool:
            names = [n for n, _, _ in self.parked] + self.parked_past
            return any(listed(n, namespaces) for n in names)

        async def _barrier(
            org: str, namespaces: Any, owed: int, *, parked: Any = None, marked: bool = False
        ) -> pg_memory.Barrier:
            behind: dict[str, int] = {}
            for name, seq, _ in self.owed:
                if listed(name, namespaces):
                    behind[name] = max(behind.get(name, 0), seq)
            held = parked is not None and parked_in(namespaces)
            newest = max((m for m, n, *_ in self.markers if listed(n, namespaces)), default=0)
            return pg_memory.Barrier(behind, parked=held, marked=newest if marked else 0)

        async def _backlog(
            org: str,
            name: str,
            through: int,
            owed: int,
            *,
            seqs: Any = None,
            include_parked_history: bool = False,
        ) -> bool:
            rows = self.owed + (self.parked if include_parked_history else [])
            past = include_parked_history and seqs is None and name in self.parked_past
            return past or any(
                n == name and s <= through and (seqs is None or s in seqs) for n, s, _ in rows
            )

        async def _any(org: str, namespaces: Any, owed: int, *, marked: bool, parked: bool) -> bool:
            owing = any(listed(n, namespaces) for n, _, _ in self.owed)
            return (
                owing
                or (parked and parked_in(namespaces))
                or (marked and any(listed(n, namespaces) for _, n, _, _ in self.markers))
            )

        async def _unpublished(
            org: str,
            namespaces: Any,
            owed: int,
            *,
            marked: bool,
            scope: label_scope.LabelScope,
            parked: Any = None,
            read: Any = None,
        ) -> pg_memory.Pending | None:
            self.judged += 1
            if self.past:
                self.past -= 1
                return None
            found = [
                pg_memory.Unpublished(n, s, 0)
                for n, s, row in self.owed
                if listed(n, namespaces) and kept(row, scope)
            ]
            if marked:
                found += [
                    pg_memory.Unpublished(n, s, m)
                    for m, n, s, row in self.markers
                    if listed(n, namespaces) and kept(row, scope)
                ]
            # A "heads" revision is judged by its journal row, so one not found is not kept.
            held = parked is not None and any(
                listed(n, namespaces) and kept(row, scope) and (row or parked != "heads")
                for n, _, row in self.parked
            )
            # A name past the bound holds a parked one, whoever reads it.
            held |= parked is not None and any(listed(n, namespaces) for n in self.parked_past)
            return pg_memory.Pending(found, held)

        async def _own_unpublished(
            org: str,
            namespaces: Any,
            owed: int,
            *,
            actor: str,
            marked: bool,
            parked: Any = None,
        ) -> pg_memory.Pending | None:
            if self.own_past:
                self.own_past -= 1
                return None

            def mine(name: str, row: dict[str, Any] | None) -> bool:
                committer = row and row.get("committed_by", row["actor"])
                return name in namespaces and committer == actor

            found = [pg_memory.Unpublished(n, s, 0) for n, s, row in self.owed if mine(n, row)]
            if marked:
                found += [
                    pg_memory.Unpublished(n, s, m) for m, n, s, row in self.markers if mine(n, row)
                ]
            if len(found) > pg_memory.UNPUBLISHED_MAX:
                return None
            held = parked is not None and any(mine(n, row) for n, _, row in self.parked)
            return pg_memory.Pending(found, held)

        async def _parked_in(org: str, namespaces: Any, owed: int, kind: Any) -> bool:
            return parked_in(namespaces)

        async def _parked_among(org: str, name: str, seqs: Any, owed: int, kind: Any) -> bool:
            return any(
                n == name and s in seqs and (row or kind != "heads") for n, s, row in self.parked
            )

        async def _deliver(org: str, name: str, seqs: Any, **_k: Any) -> None:
            landing = [d for d in self.owed if d[0] == name and (seqs is None or d[1] in seqs)]
            if self.lands:
                self.owed = [d for d in self.owed if d not in landing]
            if self.lands == "park":
                self.parked += landing

        def unshown(asked: list[int]) -> None:
            # The markers a wait is asked to confirm, none of which a replica shows.
            self.confirmed.append(asked)
            if asked:
                raise ProjectionBehindError("not on every replica")

        async def _confirm(org: str, namespaces: Any, *_a: Any, **_k: Any) -> None:
            unshown([m for m, n, *_ in self.markers if listed(n, namespaces)])

        async def _kept(org: str, which: Any, listing: Any, *, deadline: float) -> None:
            unshown(
                [
                    m
                    for m, n, s, _ in self.markers
                    if m in which.ids.get(n, ()) or s in which.seqs.get(n, ())
                ]
            )

        monkeypatch.setattr(pg, "enabled", lambda: True)
        monkeypatch.setattr(pg, "unstorable", lambda *_a: False)
        monkeypatch.setattr(unconfirmed, "listing", AsyncMock(side_effect=lambda: self.listing))
        monkeypatch.setattr(pg_memory, "barrier", _barrier)
        monkeypatch.setattr(pg_memory, "search_backlog", _backlog)
        monkeypatch.setattr(pg_memory, "unpublished_any", _any)
        monkeypatch.setattr(pg_memory, "unpublished", _unpublished)
        monkeypatch.setattr(pg_memory, "own_unpublished", _own_unpublished)
        monkeypatch.setattr(provenance, "writer_actor", lambda fallback="": _ME)
        monkeypatch.setattr(pg_memory, "parked_in", _parked_in)
        monkeypatch.setattr(pg_memory, "parked_among", _parked_among)
        monkeypatch.setattr(pg_validation, "wait_confirmed", _confirm)
        monkeypatch.setattr(pg_validation, "wait_kept", _kept)
        monkeypatch.setattr(pg_validation, "note_parked", lambda: self.noted.append("parked"))
        monkeypatch.setattr(pg_delivery, "deliver_namespace", _deliver)
        monkeypatch.setattr(settings, "pg_projection_wait_ms", 20)
        monkeypatch.setattr(label_scope, "scope", AsyncMock(return_value=scope))


Read = Callable[[pytest.MonkeyPatch], Awaitable[Any]]


async def _memory_list(monkeypatch: pytest.MonkeyPatch) -> Any:
    from server.memory.api.models_crud import MemoryListInput, MemoryListOutput
    from server.memory.app import decision_filters, query

    monkeypatch.setattr(decision_filters, "resolve_filters", AsyncMock(return_value=None))
    monkeypatch.setattr(
        query,
        "_handle_memory_list",
        AsyncMock(return_value=MemoryListOutput(entries=[], truncated=False)),
    )
    monkeypatch.setattr(query, "_record_read_exposure", lambda *_a: None)
    out = await query.handle_memory_list(MemoryListInput(org=_ORG, namespace=_NS, agent="a"))
    return out.entries


async def _past_time(monkeypatch: pytest.MonkeyPatch) -> Any:
    from server.memory.app import past_time

    return await past_time._admit(_ORG, _NS)


async def _definition_disputes(monkeypatch: pytest.MonkeyPatch) -> Any:
    from server.memory.api.models_lifecycle import MemoryDefinitionsDisputesInput
    from server.memory.app import definition_disputes

    monkeypatch.setattr(definition_disputes, "disputes", AsyncMock(return_value="disputes"))
    monkeypatch.setattr(definition_disputes, "_attach_requests", AsyncMock())
    return await definition_disputes.handle_memory_definitions_disputes(
        MemoryDefinitionsDisputesInput(org=_ORG, namespace=_NS)
    )


async def _profile_structured(monkeypatch: pytest.MonkeyPatch) -> Any:
    """profile.structured in a namespace with a schema, whose wait covers the namespace."""
    from server.memory.api.models_profile import ProfileStructuredInput
    from server.memory.app import profile_schema
    from server.memory.store import profile_sources

    zone = {"type": "string", "description": "the user's time zone"}
    schema = {
        "schema_json": json.dumps({"type": "object", "properties": {"timezone": zone}}),
        "schema_sha256": "s",
    }
    monkeypatch.setattr(profile_schema.repo, "get", AsyncMock(return_value=schema))
    monkeypatch.setattr(profile_sources, "profile_row", AsyncMock(return_value=None))
    monkeypatch.setattr(profile_sources, "sources_digest", AsyncMock(return_value=("", 0)))
    out = await profile_schema.handle_profile_structured(
        ProfileStructuredInput(org=_ORG, namespace=_NS, agent="a", user_id="u")
    )
    return out.status


async def _upstream_notes(monkeypatch: pytest.MonkeyPatch) -> Any:
    """The re-read of upstream notes, which waits for the namespace and its shadow and
    answers whether they were published."""
    from server.core import naming
    from server.memory.app import upstream

    return await upstream._published(_ORG, naming.every_key_name([_NS]))


async def _inventory(monkeypatch: pytest.MonkeyPatch) -> Any:
    from server.identity.api.models_inventory import NamespaceInventoryInput
    from server.identity.app import namespace_inventory

    monkeypatch.setattr(namespace_inventory, "_inventory", AsyncMock(return_value="inventory"))
    return await namespace_inventory.handle_namespace_inventory(
        NamespaceInventoryInput(org=_ORG, namespace=_NS)
    )


async def _keys_held(monkeypatch: pytest.MonkeyPatch) -> Any:
    import server.memory.store as memory_repo
    from server.memory.app import key_holders

    monkeypatch.setattr(memory_repo, "rows_at_keys", AsyncMock(return_value=[]))
    return await key_holders.keys_held(_ORG, _NS, ["k"])


async def _trace_hits_read(monkeypatch: pytest.MonkeyPatch) -> Any:
    """The served-hit check of a search's trace (`key_holders.trace_hits_read`), whose wait
    covers the namespace and its readable shadow; given no hit it reads no row past the
    wait."""
    from server.memory.app import key_holders

    return await key_holders.trace_hits_read(_ORG, _NS, set())


async def _run_keys_served(monkeypatch: pytest.MonkeyPatch) -> Any:
    """The keys a run was served (`key_holders.run_keys_served`), whose one wait covers the
    namespace and its readable shadow, over a trace that lists no key."""
    import server.memory.store as memory_repo
    from server.memory.app import key_holders

    monkeypatch.setattr(memory_repo, "run_trace_keys", AsyncMock(return_value=[]))
    return await key_holders.run_keys_served(_ORG, _NS, "r1", 5)


async def _run_list(monkeypatch: pytest.MonkeyPatch) -> Any:
    """run.list's one wait before it judges the keys its rows store
    (`run._stored_keys_published`), which covers the namespace and its readable shadow: a
    wait that runs out answers the lists unread, `degraded` naming `stored_keys_unread`,
    rather than a 503. Its answer: whether the wait passed, and the notes it left."""
    from contextlib import AsyncExitStack

    from server.observability import degradations
    from server.tasks.app import run

    with degradations.scoped():
        async with AsyncExitStack() as held:
            published = await run._stored_keys_published("run.list", _ORG, [_NS], held)
        return published, [note.split(" (")[0] for note in degradations.current()]


async def _run_reliance(monkeypatch: pytest.MonkeyPatch) -> Any:
    """run.reliance's one wait before it judges the keys a run's row and receipts store
    (`run._stored_keys_published`), over every namespace the request names, another one
    first, and their readable shadows, under one scope loaded over all of them: the world's
    scope answers a load whose targets hold the namespace it is of, and any other load the
    plain namespace filter, which reads no shadow's set. A wait that runs out lists no
    memory item, `degraded` naming `stored_keys_unread`, rather than a 503. Its answer:
    whether the wait passed, and the notes it left."""
    from contextlib import AsyncExitStack

    from server.observability import degradations
    from server.tasks.app import run

    world = label_scope.scope

    async def loaded(org: str, targets: Any) -> label_scope.LabelScope:
        if targets is not None and _NS in targets:
            return await world(org, targets)
        return label_scope.LabelScope(targets=None if targets is None else tuple(targets))

    monkeypatch.setattr(label_scope, "scope", loaded)
    with degradations.scoped():
        async with AsyncExitStack() as held:
            published = await run._stored_keys_published("run.reliance", _ORG, ["m", _NS], held)
        return published, [note.split(" (")[0] for note in degradations.current()]


async def _validate(monkeypatch: pytest.MonkeyPatch) -> Any:
    """namespace.validate, whose checks read the namespace and its readable shadow: a wait
    that runs out is a `skipped` line of its report rather than a 503."""
    from server.identity.api.models_namespace_catalog import NamespaceValidateInput
    from server.identity.app import namespace_validate

    async def report(input: Any, rules: Any, label: Any) -> list[str]:
        return rules.skipped

    monkeypatch.setattr(namespace_validate, "_validate", report)
    return await namespace_validate.handle_namespace_validate(
        NamespaceValidateInput(org=_ORG, namespace=_NS)
    )


async def _proposals(monkeypatch: pytest.MonkeyPatch) -> Any:
    """memory.proposals' wait for the queue's rows, in the namespace and its readable
    shadow, which refuses while one of them is parked."""
    from server.memory.app import proposals_ops

    return await proposals_ops._admit_proposals(_ORG, _NS)


async def _dedup_list(monkeypatch: pytest.MonkeyPatch) -> str:
    """memory.dedup.list over one cluster of the namespace, whose wait covers the namespace
    and its readable shadow: the cluster's `bulk_revision`, withheld ('') while a write it
    waited past may still change the cluster."""
    from server.core import ch as ch_module
    from server.memory import store as memory_repo
    from server.memory.api.models_graph import MemoryDedupListInput
    from server.memory.app.dedup import handle_memory_dedup_list
    from server.memory.store.dedup import DuplicateCluster, DuplicateRef
    from server.memory.store.rows import IdHead
    from tests.unit.ch_fake import RecordingCH

    async def clusters(*_a: Any, **_k: Any) -> list[DuplicateCluster]:
        refs = tuple(
            DuplicateRef(mid, (_ORG, _NS, "agent", "-", "-", key), datetime(2026, 5, 18), 1)
            for mid, key in (("dup-a", "key_a"), ("dup-b", "key_b"))
        )
        return [DuplicateCluster(canonical_id="canon", dup_count=2, dups=refs)]

    async def heads(org: str, ids: Any, namespaces: Any, *, strong: bool, label: Any) -> Any:
        return [IdHead(_NS, mid, None, "active", False) for mid in ids]

    canonical = {
        "mid": "canon",
        "org": _ORG,
        "namespace": _NS,
        "user_id": "-",
        "session_id": "-",
        "memory_key": "canonical",
        "agent": "agent",
        "version": 1,
        "created_at": datetime(2026, 5, 17),
    }
    monkeypatch.setattr(memory_repo, "find_duplicate_clusters", clusters)
    monkeypatch.setattr(memory_repo, "live_heads", heads)
    ch = RecordingCH().on("FROM loom.memory", [canonical])
    monkeypatch.setattr(ch_module, "get_client", lambda: ch)
    out = await handle_memory_dedup_list(MemoryDedupListInput(org=_ORG, namespace=_NS))
    return out.clusters[0].bulk_revision


# Each caller by the class of its wait, and whether it lists the derived shadow, whose
# revisions the scope admits it then waits for: one that does not waits there for its
# caller's own alone.
_ADMIT = [
    pytest.param(_memory_list, False, id="memory.list"),
    pytest.param(_past_time, False, id="past-time-read"),
    pytest.param(_definition_disputes, False, id="memory.definitions.disputes"),
    pytest.param(_profile_structured, False, id="profile.structured"),
    pytest.param(_upstream_notes, True, id="upstream-notes"),
]
_PUBLISHED_READS = [
    pytest.param(_inventory, False, id="namespace.inventory"),
    pytest.param(_keys_held, False, id="key-holders"),
    pytest.param(_trace_hits_read, True, id="served-hits"),
    pytest.param(_run_keys_served, True, id="run-served-keys"),
    pytest.param(_run_list, True, id="run.list"),
    pytest.param(_run_reliance, True, id="run.reliance"),
    pytest.param(_validate, True, id="namespace.validate"),
]
_REVIEW_ROWS = [pytest.param(_proposals, True, id="memory.proposals")]
_READS = [*_ADMIT, *_PUBLISHED_READS, *_REVIEW_ROWS]

Write = Callable[[_Publication], None]


def _owed(name: str, row: dict[str, Any] | None) -> Write:
    def write(world: _Publication) -> None:
        world.owed.append((name, 41, row))

    return write


def _marked(name: str, row: dict[str, Any] | None) -> Write:
    """A revision published, whose marker a self-managed replica may not show yet."""

    def write(world: _Publication) -> None:
        world.listing = _SELF_MANAGED
        world.markers.append((7, name, 41, row))

    return write


def _parked(name: str, row: dict[str, Any] | None) -> Write:
    def write(world: _Publication) -> None:
        world.parked.append((name, 41, row))

    return write


_REMOVED_ROW = _row(_NS, removed=(_ENTRY,))
_THEIR_SHADOW_ROW = _row(_SHADOW, label_set=2)
# A scope that reads the shadow's set 3 on the caller's own rows alone
# (`LabelScope.own_only`: a set whose items' lists admit it but a collection limit of its
# clamp refuses).
_OWN_ONLY = label_scope.LabelScope(
    targets=(_NS,), own_only={_SHADOW: frozenset({3})}, own_actor=_ME
)


def _written(label_set: int, actor: str) -> dict[str, Any]:
    """The journal row of a write `actor` stored in the shadow under `label_set`."""
    return {**_row(_SHADOW, label_set), "actor": actor}


def _copied(row: dict[str, Any], by: str) -> dict[str, Any]:
    """`row` as a copy writer `by` committed (a tombstone or a pin of the memory): its
    journal row keeps its earlier writer's `actor`, and its delivery and marker name `by`
    (`pg_memory.commit_versions`' writer)."""
    return {**row, "committed_by": by}


# Writes the caller does not read: (scope, write).
_HIDDEN = [
    pytest.param(_HIDES, _owed(_NS, _REMOVED_ROW), id="namespace-row-a-removal-hides"),
    pytest.param(_HIDES, _marked(_NS, _REMOVED_ROW), id="namespace-row-marked"),
    pytest.param(_HIDES, _parked(_NS, _REMOVED_ROW), id="namespace-row-parked"),
    pytest.param(_HOLDS, _owed(_SHADOW, _THEIR_SHADOW_ROW), id="shadow-row-of-another"),
    pytest.param(_HOLDS, _marked(_SHADOW, _THEIR_SHADOW_ROW), id="shadow-row-marked"),
    pytest.param(_HOLDS, _parked(_SHADOW, _THEIR_SHADOW_ROW), id="shadow-row-parked"),
    pytest.param(
        _OWN_ONLY, _owed(_SHADOW, _written(3, "other")), id="another-writers-row-of-an-own-set"
    ),
]


async def _outcome(
    monkeypatch: pytest.MonkeyPatch, read: Read, scope: label_scope.LabelScope, *writes: Write
) -> tuple[Any, list[list[int]], list[str]]:
    """What a read answers in a world holding `writes` (its answer, or the 503's code),
    the markers it asked a replica to show, and the parked writes it named."""
    world = _Publication(monkeypatch, scope)
    for write in writes:
        write(world)
    try:
        answer = await read(monkeypatch)
    except ProjectionBehindError as e:
        answer = e.code
    return answer, world.confirmed, world.noted


@pytest.mark.parametrize(("read", "_lists_shadow"), _READS)
@pytest.mark.parametrize(("scope", "hidden"), _HIDDEN)
async def test_a_revision_the_caller_does_not_read_changes_nothing_a_read_answers(
    monkeypatch: pytest.MonkeyPatch,
    read: Read,
    _lists_shadow: bool,
    scope: label_scope.LabelScope,
    hidden: Write,
) -> None:
    """Two worlds, one holding a revision the caller does not read that ClickHouse lacks,
    a self-managed replica may not show yet, or whose delivery parked. Fails when the read
    answers otherwise in the two (503 PROJECTION_BEHIND, a report's `skipped` line, an
    upstream note left unknown, a parked queue), asks a replica for its marker or names its
    parked write: each would tell the caller a write it may not read is in flight."""
    quiet = await _outcome(monkeypatch, read, scope)
    assert quiet[0] != ProjectionBehindError.code and quiet[1:] == ([], [])
    assert await _outcome(monkeypatch, read, scope, hidden) == quiet


# Revisions of other writers the caller reads: (scope, write, whether it is in the shadow).
_READABLE = [
    pytest.param(_HIDES, _owed(_NS, _row(_NS)), False, id="namespace-row-it-reads"),
    pytest.param(_HIDES, _owed(_NS, None), False, id="namespace-row-not-found"),
    pytest.param(_HIDES, _marked(_NS, _row(_NS)), False, id="namespace-row-marked"),
    pytest.param(_HOLDS, _owed(_NS, _row(_NS)), False, id="namespace-read-whole"),
    pytest.param(_HOLDS, _owed(_SHADOW, _row(_SHADOW, 1)), True, id="its-shadow-row"),
    pytest.param(_HOLDS, _owed(_SHADOW, None), True, id="shadow-row-not-found"),
    pytest.param(_HOLDS, _marked(_SHADOW, _row(_SHADOW, 1)), True, id="its-shadow-row-marked"),
]


@pytest.mark.parametrize(("read", "lists_shadow"), _READS)
@pytest.mark.parametrize(("scope", "readable", "in_shadow"), _READABLE)
async def test_a_revision_the_caller_reads_still_holds_the_read(
    monkeypatch: pytest.MonkeyPatch,
    read: Read,
    lists_shadow: bool,
    scope: label_scope.LabelScope,
    readable: Write,
    in_shadow: bool,
) -> None:
    """Fails when a revision of another writer the caller reads, or one whose journal row
    the wait cannot find, of a name the read lists, that ClickHouse lacks or a replica may
    not show, does not change the answer from a world without it, where the read would
    miss what a writer it reads just wrote; or when one in a derived shadow the read does
    not list changes it, which waits there for its caller's own writes alone."""
    quiet = await _outcome(monkeypatch, read, scope)
    held = await _outcome(monkeypatch, read, scope, readable)
    assert (held != quiet) is (lists_shadow or not in_shadow)


# The caller's own writes stored in the shadow, each under a label set it reads, a delete
# of another writer's memory among them (of a set the caller reads on its own rows alone,
# it reads no row of another writer, so there is nothing of it to read back).
_OWN_WRITES = [
    pytest.param(_HOLDS, _written(1, _ME), id="labelled-write"),
    pytest.param(_OWN_ONLY, _written(3, _ME), id="write-of-a-set-read-on-its-own-rows"),
    pytest.param(_HOLDS, _copied(_written(1, "w"), _ME), id="delete-of-anothers-write"),
]


@pytest.mark.parametrize(("read", "_lists_shadow"), _READS)
@pytest.mark.parametrize(("scope", "row"), _OWN_WRITES)
async def test_the_callers_own_write_to_the_shadow_holds_the_read_until_published(
    monkeypatch: pytest.MonkeyPatch,
    read: Read,
    _lists_shadow: bool,
    scope: label_scope.LabelScope,
    row: dict[str, Any],
) -> None:
    """The caller's own write, stored in the namespace's derived shadow under a label set
    the caller reads, read right after the write answered at its commit: a new revision,
    or the caller's delete of another writer's memory, whose journal row keeps that
    writer. Fails when the read answers before ClickHouse holds the write, so it misses
    what its caller just wrote, or when it does not answer once the write is published."""
    quiet = await _outcome(monkeypatch, read, scope)
    held = await _outcome(monkeypatch, read, scope, _owed(_SHADOW, row))
    published = await _outcome(monkeypatch, read, scope, _owed(_SHADOW, row), _lands("publish"))
    assert held != quiet
    assert published[0] != ProjectionBehindError.code and published[1:] == ([], [])


@pytest.mark.parametrize(("scope", "row"), _OWN_WRITES)
async def test_dedup_list_waits_for_the_callers_own_write_to_the_shadow_then_offers_it(
    monkeypatch: pytest.MonkeyPatch, scope: label_scope.LabelScope, row: dict[str, Any]
) -> None:
    """memory.dedup.list right after the caller's own write to the shadow: it lists the
    shadow when the scope reads a set of it, and serves it unlisted when it reads its sets
    on the caller's own rows alone (`_OWN_ONLY`), where its wait (`admit_review_rows`) and
    its check before offering the cluster's `bulk_revision` (`unsettled`) take the caller's
    own revisions. Fails when the list answers before ClickHouse holds the write, or
    withholds the revision once the write is published."""
    quiet = await _outcome(monkeypatch, _dedup_list, scope)
    held = await _outcome(monkeypatch, _dedup_list, scope, _owed(_SHADOW, row))
    published = await _outcome(
        monkeypatch, _dedup_list, scope, _owed(_SHADOW, row), _lands("publish")
    )
    assert quiet[0] and held == (ProjectionBehindError.code, [], [])
    assert published == quiet


# The readers that serve the derived shadow but do not list it.
_UNLISTED = [p for p in _READS if not p.values[1]]


@pytest.mark.parametrize(("read", "_lists_shadow"), _UNLISTED)
@pytest.mark.parametrize(
    "row", [pytest.param(_THEIR_SHADOW_ROW, id="hidden"), pytest.param(_row(_SHADOW, 1), id="read")]
)
async def test_a_shadow_past_the_bound_with_no_write_of_the_callers_leaves_the_read_as_it_was(
    monkeypatch: pytest.MonkeyPatch, read: Read, _lists_shadow: bool, row: dict[str, Any]
) -> None:
    """A reader that serves the derived shadow without listing it, over a shadow holding
    more owed deliveries than a read takes, of other writers alone (of a set the caller
    does not read, or of one it reads). Fails when the read waits for them, answers 503 or
    a `skipped` line, or sends the statement that judges revisions by the label scope:
    its answer would turn on other writers' backlog, which the read does not wait for."""
    quiet = await _outcome(monkeypatch, read, _HOLDS)
    world = _Publication(monkeypatch, _HOLDS)
    world.past = 10_000
    # Long enough that a read held to its deadline could not pass for one answered at once.
    monkeypatch.setattr(settings, "pg_projection_wait_ms", 5_000)
    _owed(_SHADOW, row)(world)
    assert await read(monkeypatch) == quiet[0]
    assert world.judged == 0
    assert (world.confirmed, world.noted) == ([], [])


@pytest.mark.parametrize(("read", "_lists_shadow"), _UNLISTED)
async def test_another_writers_copies_of_the_callers_rows_past_the_bound_leave_the_read_as_it_was(
    monkeypatch: pytest.MonkeyPatch, read: Read, _lists_shadow: bool
) -> None:
    """A reader that serves the derived shadow without listing it, over a shadow owing
    more of another writer's tombstones of the caller's own memories than a read takes:
    their journal rows keep the caller as their writer, and their deliveries name the
    writer who committed them. Fails when the read waits for them, answers 503 or a
    `skipped` line: its answer would turn on another writer's backlog."""
    quiet = await _outcome(monkeypatch, read, _HOLDS)
    world = _Publication(monkeypatch, _HOLDS)
    # Long enough that a read held to its deadline could not pass for one answered at once.
    monkeypatch.setattr(settings, "pg_projection_wait_ms", 5_000)
    tombstone = _copied(_written(1, _ME), "other")
    world.owed += [(_SHADOW, seq, tombstone) for seq in range(1, pg_memory.UNPUBLISHED_MAX + 2)]
    assert await read(monkeypatch) == quiet[0]
    assert world.judged == 0
    assert (world.confirmed, world.noted) == ([], [])


@pytest.mark.parametrize(("past", "wait_ms", "held"), [(2, 1000, False), (10_000, 50, True)])
async def test_the_callers_own_writes_past_the_bound_hold_the_read_until_the_deadline(
    monkeypatch: pytest.MonkeyPatch, past: int, wait_ms: int, held: bool
) -> None:
    """`memory.list`, which serves the derived shadow without listing it, while the shadow
    holds more of the caller's own owed deliveries than one read takes. Fails when the read
    answers before they drain below the bound, or answers once its deadline passed with
    them still there."""

    def backlog(world: _Publication) -> None:
        world.own_past = past
        monkeypatch.setattr(settings, "pg_projection_wait_ms", wait_ms)

    own = _owed(_SHADOW, _written(1, _ME))
    answer = await _outcome(monkeypatch, _memory_list, _HOLDS, own, _lands("publish"), backlog)
    assert (answer[0] == ProjectionBehindError.code) is held


@pytest.mark.parametrize(
    "kind", [pytest.param("heads", id="admit-heads"), pytest.param("history", id="admit-history")]
)
async def test_a_parked_backlog_of_others_in_the_shadow_names_no_parked_write(
    monkeypatch: pytest.MonkeyPatch, kind: pg_memory.Parked
) -> None:
    """A wait through `admit` that names a parked write of the kind `memory.search_trace`
    ("heads") or a search at a past time ("history") asks for, and lists the namespace
    alone, over a shadow it reads a set of that holds more parked
    deliveries than a read takes and a parked one of each set, none the caller's. Fails
    when it names `writes_parked` for them, which no retry would end; one of the caller's
    own parked there is named."""

    async def named(monkeypatch: pytest.MonkeyPatch) -> Any:
        scope = await pg_validation.caller_scope(_ORG, [_NS])
        return await pg_validation.admit(_ORG, [_NS], parked=kind, scope=scope)

    others = (
        _parked_past(_SHADOW),
        _parked(_SHADOW, _THEIR_SHADOW_ROW),
        _parked(_SHADOW, _row(_SHADOW, 1)),
    )
    assert await _outcome(monkeypatch, named, _HOLDS, *others) == (False, [], [])
    own = _parked(_SHADOW, _written(1, _ME))
    assert await _outcome(monkeypatch, named, _HOLDS, *others, own) == (False, [], ["parked"])


@pytest.mark.parametrize(
    ("kind", "row"),
    [
        pytest.param("heads", _row(_NS), id="search-trace"),
        pytest.param("history", _row(_NS), id="past-time-search"),
        pytest.param("history", None, id="past-time-search-row-not-found"),
    ],
)
async def test_a_parked_revision_is_named_only_when_the_caller_reads_it(
    monkeypatch: pytest.MonkeyPatch, kind: pg_memory.Parked, row: dict[str, Any] | None
) -> None:
    """A read that names a parked write (`memory.search_trace` its parked heads, a search
    at a past time any parked revision) over a namespace a removal narrows. Fails when a
    parked revision the caller does not read is named, or one it reads, or one whose
    journal row is not found where its history is read, is not."""

    async def named(monkeypatch: pytest.MonkeyPatch) -> Any:
        scope = await pg_validation.caller_scope(_ORG, [_NS])
        return await pg_validation.admit(_ORG, [_NS], parked=kind, scope=scope)

    quiet = await _outcome(monkeypatch, named, _HIDES)
    hidden = await _outcome(monkeypatch, named, _HIDES, _parked(_NS, _REMOVED_ROW))
    readable = await _outcome(monkeypatch, named, _HIDES, _parked(_NS, row))
    assert quiet == hidden == (False, [], [])
    assert readable == (False, [], ["parked"])


async def test_an_org_wide_wait_under_a_scope_waits_for_every_revision(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A wait over every namespace of the org, which no read made for a caller takes,
    waits at the barrier under a scope too. Fails when a revision the scope leaves out
    does not hold it: such a wait would end before a revision it never judged."""
    org_wide = label_scope.LabelScope(targets=None, unheld={_NS: (_ENTRY,)})

    async def wait(monkeypatch: pytest.MonkeyPatch) -> Any:
        return await pg_validation.admit(_ORG, None, owed=pg_memory.MEMORY_ROW, scope=org_wide)

    assert await _outcome(monkeypatch, wait, org_wide) == (False, [], [])
    for owed in (_owed(_NS, _REMOVED_ROW), _owed("m", _row("m"))):
        assert (await _outcome(monkeypatch, wait, org_wide, owed))[0] == ProjectionBehindError.code


@pytest.mark.parametrize(
    ("inner", "held"),
    [
        pytest.param(_HIDES, False, id="under-the-scope"),
        pytest.param(None, True, id="every-revision"),
    ],
)
async def test_a_nested_wait_follows_how_the_enclosing_one_waited(
    monkeypatch: pytest.MonkeyPatch, inner: label_scope.LabelScope | None, held: bool
) -> None:
    """A `published_reads` inside one that waited under a scope, in a world holding a
    revision that scope leaves out. Fails when a nested wait for every revision takes the
    enclosing wait as its own, which did not wait for that revision, or when one under the
    scope is held by it."""

    async def nested(monkeypatch: pytest.MonkeyPatch) -> str:
        async with pg_validation.published_reads(_ORG, [_NS], scope=_HIDES):
            async with pg_validation.published_reads(_ORG, [_NS], scope=inner):
                return "read"

    answer = (await _outcome(monkeypatch, nested, _HIDES, _owed(_NS, _REMOVED_ROW)))[0]
    assert answer == (ProjectionBehindError.code if held else "read")


async def test_a_shadow_marker_on_shared_merge_tree_leaves_the_read_as_it_was(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """On SharedMergeTree a marker makes a read sequential, and `memory.dedup.list` then
    withholds its bulk revisions while one stands. Fails when a marker of a shadow revision
    the caller does not read makes the read sequential or withholds them; one it reads
    still does."""

    async def sequential(monkeypatch: pytest.MonkeyPatch) -> Any:
        scope = await pg_validation.caller_scope(_ORG, [_NS])
        names = label_scope.read_names(scope)
        admitted = await pg_validation.admit_review_rows(_ORG, names, scope=scope)
        assert scope is not None
        unsettled = await pg_validation.unsettled(
            _ORG, names, pg_memory.MEMORY_ROW, parked="history", scope=scope
        )
        return admitted, unsettled

    def shared(row: dict[str, Any]) -> Write:
        def write(world: _Publication) -> None:
            world.listing = _SHARED
            world.markers.append((7, _SHADOW, 41, row))

        return write

    def listing(world: _Publication) -> None:
        world.listing = _SHARED

    quiet = await _outcome(monkeypatch, sequential, _HOLDS, listing)
    assert quiet == ((False, False), [], [])
    hidden = await _outcome(monkeypatch, sequential, _HOLDS, shared(_THEIR_SHADOW_ROW))
    assert hidden == quiet
    readable = await _outcome(monkeypatch, sequential, _HOLDS, shared(_row(_SHADOW, 1)))
    assert readable == ((True, True), [], [])


async def test_dedup_list_offers_its_bulk_revision_whatever_a_hidden_shadow_marker_says(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """memory.dedup.list over a namespace whose readable shadow holds the marker, on
    SharedMergeTree, of a revision of another person's label set. Fails when the cluster's
    `bulk_revision` is withheld for it, where it is offered without it."""

    def shared(world: _Publication) -> None:
        world.listing = _SHARED

    def hidden(world: _Publication) -> None:
        world.markers.append((7, _SHADOW, 41, _THEIR_SHADOW_ROW))

    quiet = await _outcome(monkeypatch, _dedup_list, _HOLDS, shared)
    assert quiet[0]
    assert await _outcome(monkeypatch, _dedup_list, _HOLDS, shared, hidden) == quiet


_REVIEW_QUEUES = [
    pytest.param(_proposals, id="memory.proposals"),
    pytest.param(_dedup_list, id="memory.dedup.list"),
]


@pytest.mark.parametrize("read", _REVIEW_QUEUES)
async def test_a_parked_revision_the_caller_reads_in_its_shadow_refuses_the_queue(
    monkeypatch: pytest.MonkeyPatch, read: Read
) -> None:
    """A parked delivery of a revision in the caller's readable shadow. Fails when the
    queue answers for one the caller reads, where a missing proposal or duplicate would read
    as an empty queue, or refuses for one it does not read."""
    quiet = await _outcome(monkeypatch, read, _HOLDS)
    assert quiet[0] != ProjectionBehindError.code
    hidden = await _outcome(monkeypatch, read, _HOLDS, _parked(_SHADOW, _THEIR_SHADOW_ROW))
    assert hidden == quiet
    readable = await _outcome(monkeypatch, read, _HOLDS, _parked(_SHADOW, _row(_SHADOW, 1)))
    assert readable[0] == ProjectionBehindError.code


def _lands(how: str) -> Write:
    """What the lanes do with a delivery a read waits for: "publish" or "park" it."""

    def write(world: _Publication) -> None:
        world.lands = how

    return write


@pytest.mark.parametrize("read", _REVIEW_QUEUES)
async def test_a_revision_the_caller_reads_that_parks_while_the_queue_waits_refuses_it(
    monkeypatch: pytest.MonkeyPatch, read: Read
) -> None:
    """A revision of the caller's readable shadow owed when the queue starts to wait.
    Fails when the queue answers once that delivery parked during the wait, or refuses once
    it was published."""
    owed = _owed(_SHADOW, _row(_SHADOW, 1))
    published = await _outcome(monkeypatch, read, _HOLDS, owed, _lands("publish"))
    assert published[0] != ProjectionBehindError.code
    parked = await _outcome(monkeypatch, read, _HOLDS, owed, _lands("park"))
    assert parked[0] == ProjectionBehindError.code


@pytest.mark.parametrize(
    ("kind", "row", "named"),
    [
        pytest.param("heads", _row(_NS), True, id="search-trace"),
        pytest.param("heads", None, False, id="search-trace-row-not-found"),
        pytest.param("history", _row(_NS), True, id="past-time-search"),
        pytest.param("history", None, True, id="past-time-search-row-not-found"),
    ],
)
async def test_a_revision_the_caller_reads_that_parks_while_a_read_waits_is_named(
    monkeypatch: pytest.MonkeyPatch,
    kind: pg_memory.Parked,
    row: dict[str, Any] | None,
    named: bool,
) -> None:
    """A read that names a parked write, over a namespace a removal narrows, waiting for
    a revision it reads. Fails when that delivery parks during the wait and the read does
    not name it (`writes_parked`), names one published, or, for live heads alone, names one
    whose journal row it cannot judge."""

    async def read(monkeypatch: pytest.MonkeyPatch) -> Any:
        scope = await pg_validation.caller_scope(_ORG, [_NS])
        return await pg_validation.admit(_ORG, [_NS], parked=kind, scope=scope)

    owed = _owed(_NS, row)
    published = await _outcome(monkeypatch, read, _HIDES, owed, _lands("publish"))
    assert published == (True, [], [])
    parked = await _outcome(monkeypatch, read, _HIDES, owed, _lands("park"))
    assert parked == (True, [], ["parked"] if named else [])


@pytest.mark.parametrize(
    ("scope", "write", "unsettled"),
    [
        pytest.param(_HOLDS, _owed(_SHADOW, _row(_SHADOW, 1)), True, id="owed-it-reads"),
        pytest.param(_HOLDS, _parked(_SHADOW, _row(_SHADOW, 1)), True, id="parked-it-reads"),
        pytest.param(_HOLDS, _owed(_SHADOW, None), True, id="owed-row-not-found"),
        pytest.param(_HOLDS, _owed(_SHADOW, _THEIR_SHADOW_ROW), False, id="owed-of-another"),
        pytest.param(_HOLDS, _parked(_SHADOW, _THEIR_SHADOW_ROW), False, id="parked-of-another"),
        # A shadow whose sets the caller reads on its own rows alone, which the list serves
        # without listing: the caller's own revisions there, and no other writer's.
        pytest.param(_OWN_ONLY, _owed(_SHADOW, _written(3, _ME)), True, id="own-only-own-owed"),
        pytest.param(_OWN_ONLY, _parked(_SHADOW, _written(3, _ME)), True, id="own-only-own-parked"),
        pytest.param(
            _OWN_ONLY,
            _owed(_SHADOW, _copied(_written(3, "w"), _ME)),
            True,
            id="own-only-own-delete-of-anothers",
        ),
        pytest.param(
            _OWN_ONLY, _owed(_SHADOW, _written(3, "other")), False, id="own-only-owed-of-another"
        ),
        pytest.param(
            _OWN_ONLY,
            _owed(_SHADOW, _copied(_written(3, _ME), "other")),
            False,
            id="own-only-anothers-delete-of-its-own",
        ),
    ],
)
async def test_unsettled_follows_the_revisions_the_caller_reads_in_its_shadow(
    monkeypatch: pytest.MonkeyPatch, scope: label_scope.LabelScope, write: Write, unsettled: bool
) -> None:
    """`memory.dedup.list` withholds a cluster's `bulk_revision` while a write it waited
    past may change the cluster. Fails when an owed or parked revision of the readable
    shadow the caller reads does not count as unsettled, or one it does not read does; or,
    in a shadow the list serves without listing, when a revision the caller committed does
    not, or another writer's does."""

    async def read(monkeypatch: pytest.MonkeyPatch) -> Any:
        scope = await pg_validation.caller_scope(_ORG, [_NS])
        assert scope is not None
        names = label_scope.read_names(scope)
        return await pg_validation.unsettled(
            _ORG, names, pg_memory.MEMORY_ROW, parked="history", scope=scope
        )

    assert await _outcome(monkeypatch, read, scope) == (False, [], [])
    assert await _outcome(monkeypatch, read, scope, write) == (unsettled, [], [])


async def test_the_revisions_are_judged_only_once_the_probe_finds_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the read that judges the revisions of a name runs while the probe finds
    nothing owed, marked or parked there: each read with a shadow would pay it."""
    world = _Publication(monkeypatch, _HOLDS)
    assert await _upstream_notes(monkeypatch) is True and world.judged == 0
    world.owed.append((_SHADOW, 41, _THEIR_SHADOW_ROW))
    assert await _upstream_notes(monkeypatch) is True and world.judged == 1


@pytest.mark.parametrize(("past", "wait_ms", "held"), [(2, 1000, False), (10_000, 50, True)])
async def test_a_name_holding_more_than_a_read_takes_is_read_again_until_the_deadline(
    monkeypatch: pytest.MonkeyPatch, past: int, wait_ms: int, held: bool
) -> None:
    """A name holding more owed deliveries than one read takes (`UNPUBLISHED_MAX`),
    whoever reads them. Fails when the read refuses before its deadline while that backlog
    drains, or answers once the deadline passed with the backlog still there."""

    def backlog(world: _Publication) -> None:
        world.past = past
        monkeypatch.setattr(settings, "pg_projection_wait_ms", wait_ms)

    owed = _owed(_SHADOW, None)
    answer = await _outcome(monkeypatch, _upstream_notes, _HOLDS, owed, _lands("publish"), backlog)
    assert answer == (not held, [], [])


@pytest.mark.parametrize(
    ("owing", "answered"),
    [
        pytest.param(pg_memory.UNPUBLISHED_MAX, True, id="at-the-bound"),
        pytest.param(pg_memory.UNPUBLISHED_MAX + 1, False, id="past-the-bound"),
    ],
)
async def test_the_parked_row_does_not_count_toward_the_bound(
    monkeypatch: pytest.MonkeyPatch, owing: int, answered: bool
) -> None:
    """The names a read waits for hold `owing` owed deliveries it reads, and one of them
    more parked deliveries than one read takes, none of which it reads. Fails when the row
    that says a parked delivery is held counts toward `UNPUBLISHED_MAX`, so the read at the
    bound waits for, and past its deadline refuses over, parked deliveries the caller does
    not read, or when one owed delivery past the bound is answered."""
    rows = [
        {"namespace": (_NS, _SHADOW)[seq % 2], "seq": seq, "marker": 0, "kind": "owed"}
        for seq in range(1, owing + 1)
    ]
    rows.insert(0, {"namespace": None, "seq": None, "marker": None, "kind": "parked"})

    async def fetch(sql: str, *args: Any) -> list[dict[str, Any]]:
        return rows[: args[int(re.findall(r"LIMIT \$(\d+)$", sql)[0]) - 1]]

    monkeypatch.setattr(pg, "fetch", fetch)
    monkeypatch.setattr(pg, "unstorable", lambda *_a: False)
    found = await pg_memory.unpublished(
        _ORG, [_NS, _SHADOW], pg_memory.SEARCHED, marked=False, scope=_HIDES, parked="history"
    )
    if answered:
        assert found is not None and len(found.revisions) == owing and found.parked
    else:
        assert found is None


def _parked_past(name: str) -> Write:
    """More parked deliveries in `name` than one read takes (`UNPUBLISHED_MAX`), none of a
    revision the caller reads: nothing drains them."""

    def write(world: _Publication) -> None:
        world.parked_past.append(name)

    return write


@pytest.mark.parametrize(
    "kind",
    [pytest.param("heads", id="search-trace"), pytest.param("history", id="past-time-search")],
)
async def test_a_name_holding_more_parked_deliveries_than_a_read_takes_names_one(
    monkeypatch: pytest.MonkeyPatch, kind: pg_memory.Parked
) -> None:
    """A read that names a parked write, over a namespace a removal narrows that holds
    more parked deliveries than one read takes. Fails when the read answers 503, which no
    retry ends, or names no parked write, where a caller who reads the namespace whole is
    answered and told of one."""

    async def named(monkeypatch: pytest.MonkeyPatch) -> Any:
        scope = await pg_validation.caller_scope(_ORG, [_NS])
        return await pg_validation.admit(_ORG, [_NS], parked=kind, scope=scope)

    whole = await _outcome(monkeypatch, named, _HOLDS, _parked_past(_NS))
    assert whole == (False, [], ["parked"])
    assert await _outcome(monkeypatch, named, _HIDES, _parked_past(_NS)) == whole


@pytest.mark.parametrize("read", _REVIEW_QUEUES)
async def test_a_shadow_holding_more_parked_deliveries_than_a_read_takes_refuses_the_queue(
    monkeypatch: pytest.MonkeyPatch, read: Read
) -> None:
    """The caller's readable shadow holds more parked deliveries than one read takes.
    Fails when the queue answers, where a missing proposal or duplicate would read as an
    empty queue, or refuses as for a write still owed, which a retry ends."""
    _parked_past(_SHADOW)(_Publication(monkeypatch, _HOLDS))
    with pytest.raises(ProjectionBehindError, match="is parked"):
        await read(monkeypatch)


def _backlog(past: int) -> Write:
    """`past` reads of the revisions find a name holding more than they read."""

    def write(world: _Publication) -> None:
        world.past = past

    return write


async def _search_wait(monkeypatch: pytest.MonkeyPatch) -> Any:
    scope = await pg_validation.caller_scope(_ORG, [_NS])
    return await pg_validation.admit(_ORG, [_NS], parked="heads", scope=scope)


async def _queue_wait(monkeypatch: pytest.MonkeyPatch) -> Any:
    scope = await pg_validation.caller_scope(_ORG, [_NS])
    return await pg_validation.admit_review_rows(_ORG, [_NS], scope=scope)


_READ_ROW = _row(_NS)


@pytest.mark.parametrize(
    ("read", "writes", "outcomes"),
    [
        pytest.param(_search_wait, (), [], id="nothing-owed"),
        pytest.param(_search_wait, (_owed(_NS, _REMOVED_ROW),), [], id="owed-it-does-not-read"),
        pytest.param(_search_wait, (_marked(_NS, _REMOVED_ROW),), [], id="marked-it-does-not-read"),
        pytest.param(_search_wait, (_parked(_NS, _REMOVED_ROW),), [], id="parked-it-does-not-read"),
        pytest.param(
            _search_wait, (_owed(_NS, _READ_ROW), _lands("publish")), ["passed"], id="published"
        ),
        pytest.param(_search_wait, (_owed(_NS, _READ_ROW),), ["deadline"], id="owed-past-it"),
        pytest.param(_search_wait, (_marked(_NS, _READ_ROW),), ["deadline"], id="unconfirmed"),
        pytest.param(
            _search_wait,
            (_owed(_NS, _READ_ROW), _lands("publish"), _backlog(2)),
            ["passed"],
            id="backlog-drains",
        ),
        pytest.param(
            _search_wait,
            (_owed(_NS, _READ_ROW), _backlog(10_000)),
            ["deadline"],
            id="backlog-stays",
        ),
        pytest.param(
            _queue_wait, (_owed(_NS, _READ_ROW), _lands("park")), ["unpublished"], id="parks"
        ),
        pytest.param(_queue_wait, (_parked(_NS, _READ_ROW),), [], id="parked-before-it-waits"),
        pytest.param(
            _queue_wait,
            (_parked(_NS, _READ_ROW), _backlog(2)),
            [],
            id="parked-after-a-backlog",
        ),
        # A read again past the bound is a wait, whoever's revisions the name holds.
        pytest.param(
            _search_wait,
            (_owed(_NS, _REMOVED_ROW), _lands("publish"), _backlog(2)),
            ["passed"],
            id="backlog-of-others",
        ),
    ],
)
async def test_a_wait_for_the_revisions_the_caller_reads_records_its_sample(
    monkeypatch: pytest.MonkeyPatch, read: Read, writes: tuple[Write, ...], outcomes: list[str]
) -> None:
    """A wait over a namespace a removal narrows records one `loom.pg.search_wait_ms`
    sample once it waited for a revision the caller reads, or read again a name holding
    more than one read takes, with the outcome a wait at the barrier records
    (`admit_seen`), and none when it had nothing to wait for or refused a parked delivery.
    Fails when such a wait records no sample, so `LoomSearchWaitDeadline` misses its 503;
    records one inside its private work, which drops it; records one for a revision the
    caller does not read below the bound; or records a refusal of a parked delivery as a
    deadline."""
    from server.core.diagnostics import codes_only
    from server.observability import pg_pipeline

    samples: list[tuple[str, bool]] = []

    def record(outcome: str, wait_ms: float) -> None:
        assert wait_ms >= 0
        samples.append((outcome, codes_only()))

    monkeypatch.setattr(pg_pipeline, "record_search_wait", record)
    await _outcome(monkeypatch, read, _HIDES, *writes)
    assert samples == [(outcome, False) for outcome in outcomes]


async def test_the_scope_a_wait_loads_notes_nothing_the_reads_did_not(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A read that loads its caller's label scope for the wait alone. Fails when that load
    notes what the scope lets in (the shadows on the reply, the platform grants on the
    call's audit rows), which no read of the call served; a read that takes the scope still
    notes it. The real loader's case, with an audience cut, is in
    `test_namespace_labels_items.py`."""
    from server.auth import namespace_labels

    noted: list[label_scope.LabelScope] = []

    async def loader(org: str, targets: Any) -> label_scope.LabelScope:
        namespace_labels._note_taken(_HOLDS)
        return _HOLDS

    monkeypatch.setattr(namespace_labels, "_note_admitted", noted.append)
    monkeypatch.setattr(label_scope, "_loader", loader)
    monkeypatch.setattr(pg, "enabled", lambda: True)
    assert await pg_validation.caller_scope(_ORG, [_NS, _SHADOW]) == _HOLDS
    assert noted == []
    assert await label_scope.scope(_ORG, [_NS]) == _HOLDS
    assert noted == [_HOLDS]


# The callers that wait for every revision of their names, whatever their caller reads,
# by (file, function), with the reason.
_EVERY_REVISION = {
    ("server/memory/app/apply_everywhere.py", "_undo_tags"): (
        "an undo decides a write from the head's two newest versions, read with its reach"
    ),
    ("server/memory/app/namespace_rollback.py", "_wait_apart"): (
        "the pass after the answer writes the keys its caller does not read"
    ),
    ("server/memory/app/copy_rules.py", "_evaluate"): (
        "the evaluation decides over every row of the destination and its shadow"
    ),
    ("server/memory/app/user_corrections_ops.py", "_write_team"): (
        "every row at the key decides the write"
    ),
    ("server/memory/app/finding_counts.py", "_waiting"): "a pass with no caller",
    ("server/memory/app/team_promotion.py", "_groups"): (
        "every supporting copy decides the publication, whoever reads it"
    ),
    ("server/memory/app/record_admission.py", "_writers_published"): (
        "a record is judged by its writer's row, which hides the record only once published"
    ),
    ("server/memory/app/decision_residue.py", "_published"): (
        "a pass with no caller, which keeps a row a person brought back by any version of it"
    ),
    ("server/memory/app/session_memory.py", "_every_row_published"): (
        "a receipt is judged by every row of its key, and a row its caller does not read "
        "hides the key only once published"
    ),
}
_WAITS = {"admit", "published_reads", "admit_review_rows"}


class _Waits(ast.NodeVisitor):
    """The calls of one of `_WAITS` on `pg_validation` in one file, each with the function
    it is made in."""

    def __init__(self) -> None:
        self.functions: list[str] = []
        self.found: list[tuple[str, ast.Call]] = []

    def visit_FunctionDef(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        self.functions.append(node.name)
        self.generic_visit(node)
        self.functions.pop()

    visit_AsyncFunctionDef = visit_FunctionDef

    def visit_Call(self, node: ast.Call) -> None:
        func = node.func
        if (
            isinstance(func, ast.Attribute)
            and func.attr in _WAITS
            and isinstance(func.value, ast.Name)
            and func.value.id == "pg_validation"
        ):
            self.found.append((self.functions[-1] if self.functions else "", node))
        self.generic_visit(node)


def _calls() -> list[tuple[str, str, ast.Call]]:
    """Every call of one of `_WAITS` on `pg_validation` under server/, with its file and
    the function it is made in."""
    root = Path(__file__).resolve().parents[2]
    found = []
    for path in sorted((root / "server").rglob("*.py")):
        waits = _Waits()
        waits.visit(ast.parse(path.read_text(encoding="utf-8")))
        found += [(path.relative_to(root).as_posix(), name, call) for name, call in waits.found]
    return found


def test_every_wait_for_publication_follows_its_callers_scope_or_says_why_not() -> None:
    """Fails when a call of `pg_validation.admit`, `published_reads` or
    `admit_review_rows` passes no `scope` and is not listed in `_EVERY_REVISION` with its
    reason, or when a listed one no longer exists: a read made for a caller that waits for
    every revision answers 503 for a write it may not read."""
    calls = _calls()
    unscoped = {
        (path, name)
        for path, name, call in calls
        if not any(k.arg == "scope" for k in call.keywords)
    }
    assert unscoped == set(_EVERY_REVISION)
