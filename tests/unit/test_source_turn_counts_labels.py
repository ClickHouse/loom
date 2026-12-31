"""What a caller is told of the copies of a source assigned to a worker subject with
namespace access follows the caller's labels. Such a copy is stored in the namespace with
its upload's label, which can carry a removal entry: once the entry's rule lapses, a
reader of the namespace who does not hold it is not served the copy. So the counts a turn
recorded once for every copy (the sync block's turn counts and held puts, the listing
progress and last good passes, a revocation's counts) go only to a caller whose scope of
the namespace leaves no row out, failing closed while the removals cannot be read, and
every count Loom can make again for the caller counts only the copies it is served
(`copies` of a removal and of a pause, a switch preview's `copies`). A removal withholds
the copies it leaves to the worker from such a caller, and its administrators' mail
withholds its counts wherever the org may hold a labelled row.

Each case runs two worlds: one where no copy carries a removal, and one where a copy
carries a removal entry the caller does not hold. A defect these fail on: a turn count,
a held put, a progress or pass count, a revocation count, a `copies` word or count or a
pending count that tells the second world from a world without that copy.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
from datetime import UTC, datetime
from typing import Any

import pytest

from server.core import label_scope
from server.core.label_scope import LabelScope
from server.knowledge.api.models_sources import (
    KnowledgeSourceInspectInput,
    KnowledgeSourceListInput,
)
from server.knowledge.app import sources as source_ops
from server.knowledge.domain import sources as domain
from server.knowledge.domain.assigned_source import assigned_prefix, assigned_uri
from server.knowledge.domain.sources import KnowledgeSource
from server.knowledge.store import revocation_queue
from tests.unit.principals import acting_as, principal
from tests.unit.test_assigned_source import (
    HOME,
    HOST,
    ORG,
    _assign,
    _Registry,
    _remove,
    _set_paused,
)
from tests.unit.test_assigned_source import registry as registry  # the fixture
from tests.unit.test_assigned_switch_plan import _preview, _World
from tests.unit.test_assigned_switch_plan import world as world  # the fixture

ENTRY = "ops#1:everyone"
SOURCE_ID = "11111111-2222-4333-8444-555555555555"
# The scope of a reader who does not hold ENTRY, where a copy carries it; of one where no
# copy carries a removal; and of one whose removals could not be read.
UNHELD = LabelScope(targets=(HOME,), unheld={HOME: (ENTRY,)})
EVERY = LabelScope(targets=(HOME,))
UNREAD = LabelScope(targets=(HOME,), summary_unread=True)
VIEWER = principal("viewer", subject="sa:reader", namespaces=(HOME,))
# A turn that listed 9 documents, uploaded 4, refused 2 for size and retired 3, held 5
# absent ones against 40 copies, and whose put of one document a required suite holds.
HELD_URI = "held-page"
DETAIL: dict[str, Any] = {
    "status": "ok",
    "turn_ended_at": "2026-03-01T12:00:00+00:00",
    "turn_done": True,
    "counts": {"listed": 9, "uploaded": 4, "too_large": 2},
    "retired": 3,
    "absent_held": 5,
    "copies": 40,
    "failed_reasons": {"timeout": 1},
    "listing": {
        "started_at": "2026-03-01T11:00:00+00:00",
        "ended_at": "2026-03-01T12:00:00+00:00",
        "base_pages": 3,
        "base_done": 9,
        "total_estimate": 12,
    },
    "checks_held": {
        HELD_URI: {
            "source_uri": HELD_URI,
            "suite": "style",
            "suite_revision": 1,
            "state": "failed",
            "content_sha256": "cd" * 32,
        }
    },
}


@dataclasses.dataclass
class _Worlds:
    """The copies' removal entries by address, and the scope the loader answers."""

    removed: dict[str, tuple[str, ...]] = dataclasses.field(default_factory=dict)
    scope: LabelScope = EVERY

    def enter(self, hidden: bool) -> None:
        """The world with a copy that carries ENTRY, which the caller does not hold
        (`hidden`), or the one where no copy carries a removal."""
        self.scope = UNHELD if hidden else EVERY


@pytest.fixture
def worlds(registry: _Registry, monkeypatch: pytest.MonkeyPatch) -> _Worlds:
    """A label scope loader that answers the world's scope, and a count of the assigned
    copies that leaves out, under a scope, each one whose removal entries it hides, as the
    store's statement does (`label_scope.removals_and`)."""
    state = _Worlds()

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return dataclasses.replace(state.scope, targets=targets)

    async def count(
        org: str,
        namespace: str,
        source_id: str,
        *,
        besides: str = "",
        labels: LabelScope | None = None,
    ) -> int:
        prefix = assigned_prefix(source_id)
        return sum(
            1
            for uri, (actor, _tags) in registry.documents.items()
            if uri.startswith(prefix)
            and uri != besides
            and actor == domain.SYNC_WORKER_ACTOR
            and (
                labels is None
                or label_scope.removals_admit(labels, namespace, state.removed.get(uri, ()))
            )
        )

    monkeypatch.setattr(label_scope, "_loader", load)
    monkeypatch.setattr(registry, "count_assigned_copies", count)
    return state


def _shown(registry: _Registry) -> list[Any]:
    """The source's entry in `knowledge.source.list` and its `knowledge.source.inspect`,
    as a reader of the namespace reads them."""

    async def read() -> list[Any]:
        with acting_as(VIEWER):
            listed = await source_ops.handle_knowledge_source_list(
                KnowledgeSourceListInput(org=ORG, namespace=HOME)
            )
            inspected = await source_ops.handle_knowledge_source_inspect(
                KnowledgeSourceInspectInput(org=ORG, namespace=HOME, name="notes")
            )
        return [listed.sources[0], inspected]

    return asyncio.run(read())


def _with_turn(registry: _Registry) -> str:
    """The source assigned, with DETAIL as its sync state and three copies, the third
    carrying ENTRY; its id."""
    source_id = _assign().source_id
    registry.states["notes"] = {"state_value": "", "detail": json.dumps(DETAIL)}
    registry.put(source_id, "page-1", "page-2", "page-3")
    return source_id


@pytest.mark.parametrize("hidden", [False, True], ids=["no_removal", "removal_unheld"])
def test_a_turns_counts_go_only_to_a_reader_every_copy_is_served(
    registry: _Registry, worlds: _Worlds, hidden: bool
) -> None:
    source_id = _with_turn(registry)
    worlds.removed[assigned_uri(source_id, "page-3")] = (ENTRY,)
    worlds.enter(hidden)
    for entry in _shown(registry):
        sync, progress = entry.sync, entry.progress
        counted = (
            sync.documents_seen,
            sync.changed,
            sync.removed,
            sync.unconverted,
            sync.unconverted_reasons,
            sync.failed_reasons,
            sync.absent_held,
            sync.copies,
            sync.checks_held_total,
            [h.source_uri for h in sync.checks_held],
            (progress.scope, progress.documents_done, progress.documents_total_estimate),
        )
        if hidden:
            assert counted == (0, 0, 0, 0, {}, {}, 0, 0, 0, [], ("admitted", None, None))
        else:
            assert counted == (
                9,
                4,
                3,
                2,
                {"too_large": 2},
                {"timeout": 1},
                5,
                40,
                1,
                [HELD_URI],
                ("all", 9, 12),
            )
        # What no copy decides is every reader's in both worlds.
        assert (sync.status, sync.last_synced_at) == ("ok", DETAIL["turn_ended_at"])


def test_a_turns_counts_go_to_no_reader_while_the_removals_are_unread(
    registry: _Registry, worlds: _Worlds
) -> None:
    _with_turn(registry)
    worlds.scope = UNREAD
    for entry in _shown(registry):
        assert (entry.sync.documents_seen, entry.sync.checks_held) == (0, [])
        assert entry.progress.scope == "admitted"
    # A caller the gate admits to the removed namespace holds the entry while it is unread,
    # but which copies carry what is unknown: the counts stay withheld.
    worlds.scope = dataclasses.replace(UNREAD, allowed=frozenset({"ops#1"}))
    assert all(entry.sync.documents_seen == 0 for entry in _shown(registry))


@pytest.mark.parametrize("hidden", [False, True], ids=["no_removal", "removal_unheld"])
def test_a_revocations_counts_go_to_a_reader_only_where_every_copy_is_served(
    registry: _Registry, worlds: _Worlds, monkeypatch: pytest.MonkeyPatch, hidden: bool
) -> None:
    source_id = _with_turn(registry)
    worlds.enter(hidden)
    at = datetime(2026, 3, 1, 12, 0, tzinfo=UTC)
    item = revocation_queue.Revocation(
        org=ORG,
        namespace=HOME,
        name="notes",
        source_id=source_id,
        kind="mcp",
        homes=(HOME,),
        tag="",
        prefix=assigned_prefix(source_id),
        cause="access_revoked",
        learned_at=at,
        due_by=at,
        removal_cause="credential_revoked",
        state="done",
        removed=3,
        purged=2,
        deferred=1,
        done_at=at,
    )

    async def of_sources(org: str, namespace: str, ids: list[str]) -> dict[str, Any]:
        return {source_id: item}

    monkeypatch.setattr(source_ops.revocation_queue, "of_sources", of_sources)
    for entry in _shown(registry):
        revocation = entry.sync.revocation
        counts = (revocation.removed, revocation.purged, revocation.deferred)
        assert (revocation.state, counts) == ("done", (0, 0, 0) if hidden else (3, 2, 1))


@pytest.mark.parametrize("hidden", [False, True], ids=["no_removal", "removal_unheld"])
def test_a_removal_answers_the_copies_its_caller_is_served(
    registry: _Registry, worlds: _Worlds, hidden: bool
) -> None:
    """Fails when the removal's `copies` says `retiring` for copies its caller is served
    none of, or when the copies it leaves to the worker are counted for a caller whose
    scope may hide one."""
    source_id = _assign().source_id
    registry.put(source_id, "page-1")
    worlds.removed[assigned_uri(source_id, "page-1")] = (ENTRY,) if hidden else ()
    worlds.enter(hidden)
    registry.turn_busy = True  # the worker retires the copies, so one is left
    out = _remove()
    assert (out.copies, out.documents_pending) == (("none", 0) if hidden else ("retiring", 1))


def test_a_removal_withholds_what_it_leaves_where_a_copy_is_hidden_from_its_caller(
    registry: _Registry, worlds: _Worlds
) -> None:
    source_id = _assign().source_id
    registry.put(source_id, "page-1", "page-2")
    worlds.removed[assigned_uri(source_id, "page-2")] = (ENTRY,)
    worlds.enter(True)
    registry.turn_busy = True
    out = _remove()
    # It still retires the copy the caller reads, and counts none it leaves.
    assert (out.copies, out.documents_pending) == ("retiring", 0)


@pytest.mark.parametrize("hidden", [False, True], ids=["no_removal", "removal_unheld"])
def test_a_pause_answers_the_copies_its_caller_is_served(
    registry: _Registry, worlds: _Worlds, hidden: bool
) -> None:
    source_id = _assign().source_id
    registry.put(source_id, "page-1")
    worlds.removed[assigned_uri(source_id, "page-1")] = (ENTRY,) if hidden else ()
    worlds.enter(hidden)
    out = _set_paused(True, principal("admin", subject=HOST, namespaces=(HOME,)))
    assert out.copies == ("none" if hidden else "expiring")
    assert bool(out.copies_delete_at) is not hidden


@pytest.mark.parametrize("hidden", [False, True], ids=["no_removal", "removal_unheld"])
def test_a_switch_preview_counts_the_copies_its_caller_is_served(
    registry: _Registry, world: _World, worlds: _Worlds, hidden: bool
) -> None:
    _assign()
    source_id = registry.rows["notes"].source_id
    registry.put(source_id, "page-1", "page-2")
    worlds.removed[assigned_uri(source_id, "page-2")] = (ENTRY,) if hidden else ()
    worlds.enter(hidden)
    assert _preview(access="mirrored").copies == (1 if hidden else 2)


@pytest.mark.parametrize("labelled", [False, True], ids=["no_label", "org_labelled"])
def test_a_removal_for_good_mails_its_counts_only_where_no_admin_can_be_hidden_a_copy(
    monkeypatch: pytest.MonkeyPatch, labelled: bool
) -> None:
    """The namespace's administrators are not the caller, and the request holds none of
    their scopes: the counts go to them only in an org that holds no labelled row."""
    from server.identity.app import admin_mail
    from server.knowledge.app import source_retirements
    from server.knowledge.domain import source_controls as controls_domain

    src = KnowledgeSource(
        org=ORG,
        namespace=HOME,
        name="notes",
        kind="mcp",
        source_id=SOURCE_ID,
        credential_mode="worker",
        worker_subject="sa:fleet:scout",
    )
    change = controls_domain.removal_change(
        SOURCE_ID,
        "pc_1",
        documents=4,
        reason="privacy",
        requester="",
        confirmed_by="",
        now=datetime(2026, 3, 1, tzinfo=UTC),
    )
    mailed: list[dict[str, Any]] = []

    async def removed(*_: Any, **__: Any) -> int:
        return 1

    async def tell(*_: Any, **kw: Any) -> None:
        mailed.append(kw)

    async def may_hold(org: str) -> bool:
        return labelled

    monkeypatch.setattr(source_retirements, "remove_removed", removed)
    monkeypatch.setattr(admin_mail, "tell_source_admins", tell)
    monkeypatch.setattr(label_scope, "may_hold_labelled_rows", may_hold)
    pending = asyncio.run(source_ops._finish_for_good(src, src, change, assigned=True, held=0))
    [mail] = mailed
    assert (pending, mail["documents"], mail["withheld"]) == (1, 4, labelled)


def test_no_scope_is_read_where_no_source_stores_a_labelled_copy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A native source's copies and a mirrored assignment's carry no upload label: their
    counts are every reader's, and no scope is read to decide it."""
    from server.knowledge.app import source_passes

    loads: list[tuple[str, ...] | None] = []

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        loads.append(targets)
        return dataclasses.replace(UNHELD, targets=targets)

    monkeypatch.setattr(label_scope, "_loader", load)
    native = KnowledgeSource(org=ORG, namespace=HOME, name="wiki", kind="notion", source_id="")
    mirrored = dataclasses.replace(
        native, credential_mode="worker", worker_subject="sa:w", access=domain.MIRRORED_ACCESS
    )
    served = source_passes.every_copy_served(ORG, HOME, [native, mirrored])
    assert asyncio.run(served) is True and loads == []
    assigned = dataclasses.replace(mirrored, access=domain.NAMESPACE_ACCESS)
    assert asyncio.run(source_passes.every_copy_served(ORG, HOME, [assigned])) is False
    assert loads == [(HOME,)]
