"""What a caller is told of the copies of a source assigned to a worker subject with
namespace access follows the caller's labels. Such a copy is stored in the namespace with
its upload's label, which can carry a removal entry: once the entry's rule lapses, a
reader of the namespace who does not hold it is not served the copy. So the counts a turn
recorded once for every copy (the sync block's turn counts and held puts, the listing
progress and last good passes, a revocation's counts) go only to a caller whose scope of
the namespace leaves no row out, failing closed while the removals cannot be read, and
every count Loom can make again for the caller counts only the copies it is served
(`copies` of a removal and of a pause, a switch preview's `copies`, an acknowledgement's
count). A namespace admin is no exception, for a revocation's holds and the turn's access
counts too. A removal withholds what it leaves from such a caller, since which copies its
bounded retirement reaches depends on the hidden ones, and a removal for good's audit row
and administrators' mail withhold its counts wherever the org may hold a labelled row.

Each case runs two worlds: one where no copy carries a removal, and one where a copy
carries a removal entry the caller does not hold. The cases under a fixed scope compare a
world with that copy to one without it. A defect these fail on: a turn count, a held put,
a progress or pass count, a revocation count, a `copies` word or count or a pending count
that tells a world with the hidden copy from a world without it.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
from datetime import UTC, datetime
from typing import Any

import pytest

from server.auth.context import current_auth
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


ADMIN = principal("admin", subject="user:ns-admin", namespaces=(HOME,))


def _shown(registry: _Registry, caller: Any = VIEWER) -> list[Any]:
    """The source's entry in `knowledge.source.list` and its `knowledge.source.inspect`,
    as `caller`, a reader of the namespace unless named, reads them."""

    async def read() -> list[Any]:
        with acting_as(caller):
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


def _revocation(
    source_id: str,
    name: str = "notes",
    removed: int = 3,
    deferred: int = 1,
    holds: tuple[str, ...] = ("hold-1",),
) -> Any:
    """A done revocation purge of the assigned source `source_id` that removed `removed`
    copies, purging all but the `deferred` ones the legal holds `holds` keep."""
    at = datetime(2026, 3, 1, 12, 0, tzinfo=UTC)
    return revocation_queue.Revocation(
        org=ORG,
        namespace=HOME,
        name=name,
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
        removed=removed,
        purged=removed - deferred,
        deferred=deferred,
        done_at=at,
        hold_ids=holds,
    )


def _revocations(monkeypatch: pytest.MonkeyPatch, *items: Any) -> None:
    """The revocation queue holding `items`: the first of the listed source, the rest of
    sources the list no longer shows. A caller's admin role is the one its token names."""

    async def of_sources(org: str, namespace: str, ids: list[str]) -> dict[str, Any]:
        return {items[0].source_id: items[0]}

    async def pending_in(org: str, namespace: str, *, listed: list[str]) -> list[Any]:
        return [i for i in items[1:] if i.source_id not in listed]

    monkeypatch.setattr(source_ops.revocation_queue, "of_sources", of_sources)
    monkeypatch.setattr(source_ops.revocation_queue, "pending_in", pending_in)
    _roles_from_tokens(monkeypatch)


def _roles_from_tokens(monkeypatch: pytest.MonkeyPatch) -> None:
    """A caller's role on the namespace is the one its token names."""

    async def held(org: str, namespace: str, role: Any = None, **_: Any) -> bool:
        auth = current_auth()
        return auth is not None and role in auth.roles

    monkeypatch.setattr(source_ops.authz, "row_in_scope", held)


@pytest.mark.parametrize("caller", [VIEWER, ADMIN], ids=["reader", "namespace_admin"])
@pytest.mark.parametrize("hidden", [False, True], ids=["no_removal", "removal_unheld"])
def test_a_revocations_counts_go_to_a_reader_only_where_every_copy_is_served(
    registry: _Registry,
    worlds: _Worlds,
    monkeypatch: pytest.MonkeyPatch,
    hidden: bool,
    caller: Any,
) -> None:
    """A namespace admin's role holds no removal entry: an admin whose scope may hide a
    copy is answered as any other such reader, for a listed source and for one the list
    no longer shows."""
    source_id = _with_turn(registry)
    worlds.enter(hidden)
    gone = _revocation(SOURCE_ID, name="gone", removed=5)
    _revocations(monkeypatch, _revocation(source_id), gone)
    told = caller is ADMIN and not hidden
    for entry in _shown(registry, caller):
        revocation = entry.sync.revocation
        counts = (revocation.removed, revocation.purged, revocation.deferred)
        assert (revocation.state, counts) == ("done", (0, 0, 0) if hidden else (3, 2, 1))
        assert revocation.hold_ids == ([source_ops.hold_label("hold-1")] if told else None)
    [unlisted] = asyncio.run(_listed(caller)).revoked_sources
    counted = (unlisted.revocation.removed, unlisted.revocation.purged)
    assert counted == ((5, 4) if told else (0, 0))
    assert unlisted.revocation.hold_ids == ([source_ops.hold_label("hold-1")] if told else None)


@pytest.mark.parametrize("hidden", [False, True], ids=["no_removal", "removal_unheld"])
def test_a_turns_access_counts_go_to_an_admin_only_where_every_copy_is_served(
    registry: _Registry, worlds: _Worlds, monkeypatch: pytest.MonkeyPatch, hidden: bool
) -> None:
    """The documents a turn could not store for want of an access list, and those its
    worker kept back, are turn counts: a namespace admin whose scope may hide a copy is
    answered none of them."""
    _assign()
    counts = {**DETAIL["counts"], "access_missing": 2, "acl_stale": 1, "withheld_n1": 3}
    registry.states["notes"] = {
        "state_value": "",
        "detail": json.dumps({**DETAIL, "counts": counts}),
    }
    worlds.enter(hidden)
    _roles_from_tokens(monkeypatch)
    for entry in _shown(registry, ADMIN):
        access = (entry.access_missing, entry.access_stale, entry.withheld_n1)
        assert access == ((None, None, None) if hidden else (3, 0, 3))


async def _listed(caller: Any) -> Any:
    with acting_as(caller):
        return await source_ops.handle_knowledge_source_list(
            KnowledgeSourceListInput(org=ORG, namespace=HOME)
        )


@pytest.mark.parametrize("hidden", [False, True], ids=["no_removal", "removal_unheld"])
def test_a_removal_answers_the_copies_its_caller_is_served(
    registry: _Registry, worlds: _Worlds, hidden: bool
) -> None:
    """Fails when the removal's `copies` says `retiring` for copies its caller is served
    none of, or when it answers a count of the copies it leaves to a caller whose scope
    may hide one."""
    source_id = _assign().source_id
    registry.put(source_id, "page-1")
    worlds.removed[assigned_uri(source_id, "page-1")] = (ENTRY,) if hidden else ()
    worlds.enter(hidden)
    registry.turn_busy = True  # the worker retires the copies, so one is left
    out = _remove()
    answered = (out.copies, out.documents_pending, out.documents_withheld)
    assert answered == (("none", 0, True) if hidden else ("retiring", 1, False))


@pytest.mark.parametrize("copy", ["absent", "hidden"])
def test_a_restorable_removal_withholds_what_its_bounded_retirement_leaves(
    registry: _Registry, worlds: _Worlds, monkeypatch: pytest.MonkeyPatch, copy: str
) -> None:
    """The retirement stops at its bound between pages, in address order, hidden copies
    included: with the hidden copy first, the page it fills leaves the served copy live,
    where a world without it retires that copy. Fails when such a caller is answered the
    copies left (1 in one world, 0 in the other) rather than no count in both."""
    from server.knowledge.app import source_retirements

    monkeypatch.setattr(source_retirements, "ASSIGNED_PAGE", 1)
    monkeypatch.setattr(source_retirements, "REQUEST_SECONDS", 0.0)  # spent after a page
    source_id = _assign().source_id
    # The hidden copy is the one whose address the retirement reaches first.
    hidden, served = sorted(["page-a", "page-b"], key=lambda key: assigned_uri(source_id, key))
    registry.put(source_id, *([hidden] if copy == "hidden" else []), served)
    worlds.removed[assigned_uri(source_id, hidden)] = (ENTRY,)
    worlds.scope = UNHELD
    out = _remove()
    retired = hidden if copy == "hidden" else served
    assert registry.pages == [[assigned_uri(source_id, retired)]]
    assert (out.copies, out.documents_pending, out.documents_withheld) == ("retiring", 0, True)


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

    monkeypatch.setattr(source_retirements, "remove_removed", removed)
    monkeypatch.setattr(admin_mail, "tell_source_admins", tell)
    finish = source_ops._finish_for_good(src, src, change, assigned=True, held=0, labelled=labelled)
    assert asyncio.run(finish) == 1
    [mail] = mailed
    assert (mail["documents"], mail["withheld"]) == (4, labelled)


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


@pytest.mark.parametrize("hidden", [False, True], ids=["no_removal", "removal_unheld"])
def test_an_acknowledgements_count_is_of_the_copies_its_caller_is_served(
    registry: _Registry, worlds: _Worlds, hidden: bool
) -> None:
    """Fails when the exposure a dry run of the acknowledgement answers, and the summary it
    keeps, count a copy its caller's labels hide. The count is never hashed, so a
    confirmation by an admin of another scope still matches."""
    from server.knowledge.app import collection_wide_ack
    from server.knowledge.domain import exposure

    source_id = _assign().source_id
    registry.put(source_id, "page-1", "page-2")
    worlds.removed[assigned_uri(source_id, "page-2")] = (ENTRY,)
    worlds.enter(hidden)

    async def exposed() -> Any:
        with acting_as(ADMIN):
            return await collection_wide_ack.exposure_of(registry.rows["notes"], adding=False)

    found = asyncio.run(exposed())
    assert (found.counted, found.other) == ((1, 1) if hidden else (2, 2))
    assert exposure.ack_hash(found, 3) == exposure.ack_hash(
        dataclasses.replace(found, counted=2), 3
    )


def _for_good(
    registry: _Registry, monkeypatch: pytest.MonkeyPatch, *, labelled: bool
) -> tuple[Any, dict[str, Any], list[dict[str, Any]]]:
    """A removal for good of `notes` by an org admin served every copy, in an org that may
    hold a labelled row when `labelled`, with every copy left to the worker: its answer,
    the subject of the audit row the HTTP transport writes for it (`_audited`) and the
    mail sent. MCP refuses `delete_documents`."""
    from server.identity.app import admin_mail
    from server.knowledge.api.models_sources import KnowledgeSourceRemoveInput
    from server.knowledge.app import legal_holds, source_retirements, source_rules
    from server.knowledge.domain import source_controls as controls_domain

    mailed: list[dict[str, Any]] = []

    async def nothing(*_: Any, **__: Any) -> None:
        return None

    async def no_hold(*_: Any) -> int:
        return 0

    async def change(src: Any, *_: Any) -> tuple[Any, Any]:
        found = sum(
            1 for uri in registry.documents if uri.startswith(assigned_prefix(src.source_id))
        )
        now = datetime(2026, 3, 1, tzinfo=UTC)
        return src, controls_domain.removal_change(
            src.source_id,
            "pc_1",
            documents=found,
            reason="privacy",
            requester="",
            confirmed_by="",
            now=now,
        )

    async def left(src: Any, change: Any, **_: Any) -> int:
        return change.documents

    async def tell(*_: Any, **kw: Any) -> None:
        mailed.append(kw)

    async def may_hold(org: str) -> bool:
        return labelled

    monkeypatch.setattr(source_rules, "require_privacy_fleet", nothing)
    monkeypatch.setattr(legal_holds, "held_count_of_source", no_hold)
    monkeypatch.setattr(source_ops, "_write_removal_change", change)
    monkeypatch.setattr(source_retirements, "remove_removed", left)
    monkeypatch.setattr(admin_mail, "tell_source_admins", tell)
    monkeypatch.setattr(label_scope, "may_hold_labelled_rows", may_hold)
    body = KnowledgeSourceRemoveInput(
        org=ORG, namespace=HOME, name="notes", confirm="notes", delete_documents=True
    )

    async def call() -> Any:
        with acting_as(principal("admin", subject=HOST, namespaces=(HOME,))):
            return await source_ops.handle_knowledge_source_remove(body)

    out = asyncio.run(call())
    return out, _audited(monkeypatch, body, out.model_dump()), mailed


def _audited(monkeypatch: pytest.MonkeyPatch, body: Any, answer: dict[str, Any]) -> Any:
    """The subject of the op audit row the HTTP transport writes once the removal `body`
    answered `answer`, from the input object the handler was given."""
    from server.operations.registry import OPERATIONS_BY_NAME
    from server.transport import post_rows

    rows: list[dict[str, Any]] = []

    async def emit(**row: Any) -> None:
        rows.append(row)

    monkeypatch.setattr("server.transport._common.emit_op_audit", emit)
    written = post_rows.post_handler_rows(
        OPERATIONS_BY_NAME["knowledge.source.remove"],
        transport="http",
        request_id="r",
        org=ORG,
        namespace=HOME,
        agent="-",
        actor=HOST,
        input_obj=body,
        elapsed_ms=0,
        response_body=answer,
        idem=(None, None),
        replay_headers={},
    )
    asyncio.run(written)
    [row] = rows
    return row["subject"]


def test_an_audit_row_the_handler_did_not_clear_records_no_count(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The audit row records the copies left only where the handler cleared the input's
    mark: an input no handler saw, or a path that skips the decision, records none."""
    from server.knowledge.api.models_sources import KnowledgeSourceRemoveInput

    body = KnowledgeSourceRemoveInput(
        org=ORG, namespace=HOME, name="notes", confirm="notes", delete_documents=True
    )
    answer = {"name": "notes", "documents_pending": 2, "documents_on_hold": 0, "change_id": "c"}
    assert _audited(monkeypatch, body, answer)["documents_pending"] is None
    body._pending_withheld = False
    assert _audited(monkeypatch, body, answer)["documents_pending"] == 2


@pytest.mark.parametrize("copy", ["absent", "hidden"])
def test_a_removal_for_goods_audit_row_counts_nothing_where_a_reader_may_be_hidden_a_copy(
    registry: _Registry, worlds: _Worlds, monkeypatch: pytest.MonkeyPatch, copy: str
) -> None:
    """Fails when the audit row, which every reader of the namespace reads, records the
    copies left of an assigned source in an org that may hold a labelled row: a reader who
    does not hold the removal a copy carries would read 2 where a world without it reads 1.
    The caller, served every copy, is still answered the count."""
    source_id = _assign().source_id
    registry.put(source_id, "page-1", *(["page-2"] if copy == "hidden" else []))
    worlds.removed[assigned_uri(source_id, "page-2")] = (ENTRY,)
    worlds.scope = EVERY  # the caller holds the entry
    out, audited, [mail] = _for_good(registry, monkeypatch, labelled=True)
    assert (out.documents_pending, out.documents_withheld) == (2 if copy == "hidden" else 1, False)
    assert audited["documents_pending"] is None and mail["withheld"] is True


def test_a_removal_for_goods_audit_row_counts_where_no_row_is_labelled(
    registry: _Registry, worlds: _Worlds, monkeypatch: pytest.MonkeyPatch
) -> None:
    registry.put(_assign().source_id, "page-1")
    out, audited, [mail] = _for_good(registry, monkeypatch, labelled=False)
    assert (out.documents_pending, audited["documents_pending"], mail["withheld"]) == (1, 1, False)


def test_a_removal_for_good_withholds_what_it_leaves_where_a_copy_is_hidden_from_its_caller(
    registry: _Registry, worlds: _Worlds, monkeypatch: pytest.MonkeyPatch
) -> None:
    source_id = _assign().source_id
    registry.put(source_id, "page-1", "page-2")
    worlds.removed[assigned_uri(source_id, "page-2")] = (ENTRY,)
    worlds.scope = UNHELD
    out, audited, _ = _for_good(registry, monkeypatch, labelled=True)
    assert (out.documents_pending, out.documents_withheld) == (0, True)
    assert audited["documents_pending"] is None


@pytest.mark.parametrize("copy", ["absent", "hidden"])
def test_the_catalogues_progress_names_no_figure_where_a_copy_may_be_hidden(
    registry: _Registry, worlds: _Worlds, monkeypatch: pytest.MonkeyPatch, copy: str
) -> None:
    """Fails when a caller whose scope may hide a copy is answered the card's count of an
    assigned source's copies, which counts every copy, as its admitted figure."""
    from server.knowledge.app import source_passes

    async def no_records(_migration: int) -> bool:
        return False

    monkeypatch.setattr(source_passes.instances, "fleet_at_cached", no_records)
    worlds.scope = UNHELD
    _assign()
    src = registry.rows["notes"]
    card_count = 2 if copy == "hidden" else 1

    async def covered() -> Any:
        with acting_as(VIEWER):
            return await source_passes.coverage(
                ORG,
                HOME,
                [src],
                {},
                op="knowledge.catalog",
                sync_block_shown=(),
                admitted={"notes": card_count},
            )

    progress = asyncio.run(covered())["notes"].progress
    assert (progress.scope, progress.documents_done) == ("admitted", None)
    worlds.scope = EVERY
    assert asyncio.run(covered())["notes"].progress.scope == "all"


@pytest.mark.parametrize("copy", ["absent", "hidden"])
def test_under_one_scope_a_hidden_copy_changes_no_answer(
    registry: _Registry, worlds: _Worlds, monkeypatch: pytest.MonkeyPatch, copy: str
) -> None:
    """The property itself: a reader whose labels hide a copy (UNHELD) is answered the same
    in a world with that copy as in one without it. The turn and the purge counted the
    hidden copy in its world, so their records differ, and the answers do not."""
    from server.knowledge.app import collection_wide_ack

    hidden = copy == "hidden"
    source_id = _assign().source_id
    # In its world, the turn counted the hidden copy and the document whose put failed for
    # want of an access list, and the purge deferred it under a legal hold.
    counts = {**DETAIL["counts"], "access_missing": int(hidden), "withheld_n1": int(hidden)}
    detail = {
        **DETAIL,
        "counts": counts,
        "copies": DETAIL["copies"] + hidden,
        "absent_held": 5 + hidden,
    }
    registry.states["notes"] = {"state_value": "", "detail": json.dumps(detail)}
    registry.put(source_id, "page-1", *(["page-2"] if hidden else []))
    worlds.removed[assigned_uri(source_id, "page-2")] = (ENTRY,)
    worlds.scope = UNHELD
    purge = _revocation(
        source_id, removed=3 + hidden, deferred=int(hidden), holds=("hold-1",) if hidden else ()
    )
    _revocations(monkeypatch, purge)
    answers: list[Any] = []
    for caller in (VIEWER, ADMIN):
        for entry in _shown(registry, caller):
            sync, revocation = entry.sync, entry.sync.revocation
            answers.append(
                (
                    sync.documents_seen,
                    sync.copies,
                    sync.absent_held,
                    sync.checks_held_total,
                    (revocation.removed, revocation.purged, revocation.deferred),
                    revocation.hold_ids,
                    (entry.access_missing, entry.access_stale, entry.withheld_n1),
                    (entry.progress.scope, entry.progress.documents_done),
                )
            )

    async def exposed() -> Any:
        with acting_as(ADMIN):
            return await collection_wide_ack.exposure_of(registry.rows["notes"], adding=False)

    shown = (0, 0, 0, 0, (0, 0, 0), None, (None, None, None), ("admitted", None))
    assert answers == [shown] * 4
    assert asyncio.run(exposed()).counted == 1
    paused = _set_paused(True, principal("admin", subject=HOST, namespaces=(HOME,)))
    assert paused.copies == "expiring"


@pytest.mark.parametrize("copy", ["absent", "hidden"])
def test_under_one_scope_a_hidden_copy_changes_no_switch_preview(
    registry: _Registry, world: _World, worlds: _Worlds, copy: str
) -> None:
    _assign()
    source_id = registry.rows["notes"].source_id
    registry.put(source_id, "page-1", *(["page-2"] if copy == "hidden" else []))
    worlds.removed[assigned_uri(source_id, "page-2")] = (ENTRY,)
    worlds.scope = UNHELD
    assert _preview(access="mirrored").copies == 1
