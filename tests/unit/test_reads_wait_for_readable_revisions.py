"""Under the Postgres authority a read made for a caller waits for the publication of the
revisions it reads alone: one of a name whose rows its label scope may leave out (the
derived shadow, and the namespace itself where a removal entry the caller does not hold
lapsed) that the scope does not admit holds no wait, answers no 503, confirms no marker,
names no parked write and withholds nothing, so none of them says such a write is in
flight. A revision the caller reads, or one whose journal row is not found, still holds the
read and answers 503 past the wait. Each class of wait is tried through callers of it in
two worlds, with and without the hidden revision; every other caller passes its scope or
says why it waits for every revision (`_EVERY_REVISION`)."""

from __future__ import annotations

import ast
from collections.abc import Awaitable, Callable
from datetime import datetime
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest

from server.core import label_scope, pg, unconfirmed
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
    and parked deliveries, each with its revision's journal row (None: not found). Nothing
    is published while a read waits, so a wait for one of them runs out."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, scope: label_scope.LabelScope) -> None:
        from server.memory.app import pg_delivery

        self.owed: list[tuple[str, int, dict[str, Any] | None]] = []
        self.markers: list[tuple[int, str, int, dict[str, Any] | None]] = []
        self.parked: list[tuple[str, int, dict[str, Any] | None]] = []
        self.listing: unconfirmed.Listing | None = None
        self.confirmed: list[list[int]] = []
        self.noted: list[str] = []

        def listed(name: str, namespaces: Any) -> bool:
            return namespaces is None or name in namespaces

        def kept(row: dict[str, Any] | None, judged: label_scope.LabelScope) -> bool:
            return row is None or label_scope.admits(row, judged, table="loom.memory")

        async def _barrier(
            org: str, namespaces: Any, owed: int, *, parked: Any = None, marked: bool = False
        ) -> pg_memory.Barrier:
            behind: dict[str, int] = {}
            for name, seq, _ in self.owed:
                if listed(name, namespaces):
                    behind[name] = max(behind.get(name, 0), seq)
            held = parked is not None and any(listed(n, namespaces) for n, _, _ in self.parked)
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
            return any(
                n == name and s <= through and (seqs is None or s in seqs) for n, s, _ in rows
            )

        async def _unpublished(
            org: str,
            namespaces: Any,
            owed: int,
            *,
            marked: bool,
            scope: label_scope.LabelScope,
            parked: Any = None,
        ) -> list[Any] | None:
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
            if parked is not None and any(
                listed(n, namespaces) and kept(row, scope) and (row or parked != "heads")
                for n, _, row in self.parked
            ):
                found.append(pg_memory.Unpublished("", 0, 0, True))
            return found

        async def _parked_in(org: str, namespaces: Any, owed: int, kind: Any) -> bool:
            return any(listed(n, namespaces) for n, _, _ in self.parked)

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

        async def _nothing(*_a: Any, **_k: Any) -> int:
            return 0

        monkeypatch.setattr(pg, "enabled", lambda: True)
        monkeypatch.setattr(pg, "unstorable", lambda *_a: False)
        monkeypatch.setattr(unconfirmed, "listing", AsyncMock(side_effect=lambda: self.listing))
        monkeypatch.setattr(pg_memory, "barrier", _barrier)
        monkeypatch.setattr(pg_memory, "search_backlog", _backlog)
        monkeypatch.setattr(pg_memory, "unpublished", _unpublished)
        monkeypatch.setattr(pg_memory, "parked_in", _parked_in)
        monkeypatch.setattr(pg_validation, "wait_confirmed", _confirm)
        monkeypatch.setattr(pg_validation, "wait_kept", _kept)
        monkeypatch.setattr(pg_validation, "note_parked", lambda: self.noted.append("parked"))
        monkeypatch.setattr(pg_delivery, "deliver_namespace", _nothing)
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


# Each caller by the class of its wait, and whether it waits for the derived shadow.
_ADMIT = [
    pytest.param(_memory_list, False, id="memory.list"),
    pytest.param(_past_time, False, id="past-time-read"),
    pytest.param(_definition_disputes, False, id="memory.definitions.disputes"),
    pytest.param(_upstream_notes, True, id="upstream-notes"),
]
_PUBLISHED_READS = [
    pytest.param(_inventory, False, id="namespace.inventory"),
    pytest.param(_keys_held, False, id="key-holders"),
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
# Writes the caller does not read: (scope, write, whether it is in the shadow).
_HIDDEN = [
    pytest.param(_HIDES, _owed(_NS, _REMOVED_ROW), False, id="namespace-row-a-removal-hides"),
    pytest.param(_HIDES, _marked(_NS, _REMOVED_ROW), False, id="namespace-row-marked"),
    pytest.param(_HIDES, _parked(_NS, _REMOVED_ROW), False, id="namespace-row-parked"),
    pytest.param(_HOLDS, _owed(_SHADOW, _THEIR_SHADOW_ROW), True, id="shadow-row-of-another"),
    pytest.param(_HOLDS, _marked(_SHADOW, _THEIR_SHADOW_ROW), True, id="shadow-row-marked"),
    pytest.param(_HOLDS, _parked(_SHADOW, _THEIR_SHADOW_ROW), True, id="shadow-row-parked"),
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


@pytest.mark.parametrize(("read", "_reads_shadow"), _READS)
@pytest.mark.parametrize(("scope", "hidden", "_in_shadow"), _HIDDEN)
async def test_a_revision_the_caller_does_not_read_changes_nothing_a_read_answers(
    monkeypatch: pytest.MonkeyPatch,
    read: Read,
    _reads_shadow: bool,
    scope: label_scope.LabelScope,
    hidden: Write,
    _in_shadow: bool,
) -> None:
    """Two worlds, one holding a revision the caller does not read that ClickHouse lacks,
    a self-managed replica may not show yet, or whose delivery parked. Fails when the read
    answers otherwise in the two (503 PROJECTION_BEHIND, a report's `skipped` line, an
    upstream note left unknown, a parked queue), asks a replica for its marker or names its
    parked write: each would tell the caller a write it may not read is in flight."""
    quiet = await _outcome(monkeypatch, read, scope)
    assert quiet[0] != ProjectionBehindError.code and quiet[1:] == ([], [])
    assert await _outcome(monkeypatch, read, scope, hidden) == quiet


_READABLE = [
    pytest.param(_HIDES, _owed(_NS, _row(_NS)), False, id="namespace-row-it-reads"),
    pytest.param(_HIDES, _owed(_NS, None), False, id="namespace-row-not-found"),
    pytest.param(_HIDES, _marked(_NS, _row(_NS)), False, id="namespace-row-marked"),
    pytest.param(_HOLDS, _owed(_NS, _row(_NS)), False, id="namespace-read-whole"),
    pytest.param(_HOLDS, _owed(_SHADOW, _row(_SHADOW, 1)), True, id="its-shadow-row"),
    pytest.param(_HOLDS, _owed(_SHADOW, None), True, id="shadow-row-not-found"),
    pytest.param(_HOLDS, _marked(_SHADOW, _row(_SHADOW, 1)), True, id="its-shadow-row-marked"),
]


@pytest.mark.parametrize(("read", "reads_shadow"), _READS)
@pytest.mark.parametrize(("scope", "readable", "in_shadow"), _READABLE)
async def test_a_revision_the_caller_reads_still_holds_the_read(
    monkeypatch: pytest.MonkeyPatch,
    read: Read,
    reads_shadow: bool,
    scope: label_scope.LabelScope,
    readable: Write,
    in_shadow: bool,
) -> None:
    """Fails when a revision the caller reads, or one whose journal row the wait cannot
    find, of a name the read waits for, that ClickHouse lacks or a replica may not show,
    does not change the answer from a world without it: the read would miss what the
    caller, or a writer it reads, just wrote."""
    quiet = await _outcome(monkeypatch, read, scope)
    held = await _outcome(monkeypatch, read, scope, readable)
    assert (held != quiet) is (reads_shadow or not in_shadow)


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


async def test_an_org_wide_wait_waits_for_the_revisions_the_scope_admits_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A wait over every namespace of the org (an org pattern's sweep). Fails when a
    revision of a namespace the caller's org-wide scope leaves out holds it, or one it
    reads does not."""
    org_wide = label_scope.LabelScope(targets=None, unheld={_NS: (_ENTRY,)})

    async def sweep(monkeypatch: pytest.MonkeyPatch) -> Any:
        return await pg_validation.admit(_ORG, None, owed=pg_memory.MEMORY_ROW, scope=org_wide)

    assert await _outcome(monkeypatch, sweep, org_wide) == (False, [], [])
    hidden = _owed(_NS, _REMOVED_ROW)
    assert await _outcome(monkeypatch, sweep, org_wide, hidden) == (False, [], [])
    readable = _owed("m", _row("m"))
    assert (await _outcome(monkeypatch, sweep, org_wide, readable))[0] == ProjectionBehindError.code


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

    async def bulk(monkeypatch: pytest.MonkeyPatch) -> str:
        monkeypatch.setattr(memory_repo, "find_duplicate_clusters", clusters)
        monkeypatch.setattr(memory_repo, "live_heads", heads)
        ch = RecordingCH().on("FROM loom.memory", [canonical])
        monkeypatch.setattr(ch_module, "get_client", lambda: ch)
        out = await handle_memory_dedup_list(MemoryDedupListInput(org=_ORG, namespace=_NS))
        return out.clusters[0].bulk_revision

    def shared(world: _Publication) -> None:
        world.listing = _SHARED

    def hidden(world: _Publication) -> None:
        world.markers.append((7, _SHADOW, 41, _THEIR_SHADOW_ROW))

    quiet = await _outcome(monkeypatch, bulk, _HOLDS, shared)
    assert quiet[0]
    assert await _outcome(monkeypatch, bulk, _HOLDS, shared, hidden) == quiet


# The callers that wait for every revision of their names, whatever their caller reads,
# by (file, function), with the reason.
_EVERY_REVISION = {
    ("server/memory/app/apply_everywhere.py", "_undo_tags"): (
        "an undo decides over every version of the key, read with the head's reach"
    ),
    ("server/memory/app/profile_schema.py", "handle_profile_structured"): (
        "the status compares a digest taken over the user's facts with no label condition"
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
    ("server/memory/app/past_time_records.py", "_history_start"): (
        "a record is judged by its writer's row, which hides the record only once published"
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
