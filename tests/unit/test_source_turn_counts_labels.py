"""What a caller is told of the copies of a source assigned to a worker subject with
namespace access follows the caller's labels. Such a copy is stored in the namespace with
its upload's label, which can carry a removal entry: once the entry's rule lapses, a
reader of the namespace who does not hold it is not served the copy. So the counts a turn
recorded once for every copy (the sync block's turn counts and held puts, the listing
progress and last good passes), and the times the age pass writes only where the source
holds a copy, go only to a caller whose label scope keeps every row of the namespace
(`served_counts.counts_whole`), failing closed while the removals or the scope cannot be
read, and every count Loom can make again for the caller counts only the copies it is
served (a pause's `copies`, a switch preview's `copies`, an acknowledgement's count). A
namespace admin is no exception, for the turn's access counts too. A removal answers such
a caller `retiring` and no count (`served_counts.counts_whole`), since which copies its
bounded retirement reaches depends on the hidden ones.

Each case runs two worlds: one where no copy carries a removal, and one where a copy
carries a removal entry the caller does not hold. The cases under a fixed scope compare a
world with that copy to one without it. A defect these fail on: a turn count, a held put,
a progress or pass count, an expiry or full-listing time, a revocation count, a `copies`
word or count or a pending count that tells a world with the hidden copy from a world
without it.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import types
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from server.auth.context import current_auth
from server.core import instances, label_scope
from server.core.label_scope import LabelScope
from server.knowledge.api.models_sources import (
    KnowledgeSourceInspectInput,
    KnowledgeSourceListInput,
    KnowledgeSourceUpdateInput,
)
from server.knowledge.app import decision_mining, mining_view, served_counts
from server.knowledge.app import sources as source_ops
from server.knowledge.domain import mining
from server.knowledge.domain import sources as domain
from server.knowledge.domain.assigned_source import (
    assigned_prefix,
    assigned_uri,
    decode_assigned_source,
)
from server.knowledge.domain.source_unread import REASONS
from server.knowledge.domain.sources import KnowledgeSource
from server.knowledge.store import decision_mining as mining_store
from server.knowledge.store import revocation_queue
from server.observability import degradations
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
# The scope of a reader who does not hold ENTRY, where a copy carries it; of one where no
# copy carries a removal; and of one whose removals could not be read.
UNHELD = LabelScope(targets=(HOME,), unheld={HOME: (ENTRY,)})
EVERY = LabelScope(targets=(HOME,))
UNREAD = LabelScope(targets=(HOME,), summary_unread=True)
VIEWER = principal("viewer", subject="sa:reader", namespaces=(HOME,))
OP = "knowledge.source.list"
# The time list and inspect compare with, through the `clock` fixture. The age pass retired
# the source's copies three hours before it; the turn below, which ended an hour before it,
# then completed a full listing, so both times are set and the expiry falls in the list's
# week.
NOW = datetime(2026, 3, 1, 13, 0, tzinfo=UTC)
EXPIRED_AT = (NOW - timedelta(hours=3)).isoformat()
TURN_ENDED_AT = (NOW - timedelta(hours=1)).isoformat()
# A turn that listed 9 documents, uploaded 4, refused 2 for size and retired 3, held 5
# absent ones against 40 copies, and whose put of one document a required suite holds.
HELD_URI = "held-page"
DETAIL: dict[str, Any] = {
    "status": "ok",
    "turn_ended_at": TURN_ENDED_AT,
    "copies_expired_at": EXPIRED_AT,
    "last_full_at": TURN_ENDED_AT,
    "turn_done": True,
    "counts": {"listed": 9, "uploaded": 4, "too_large": 2},
    "retired": 3,
    "absent_held": 5,
    "copies": 40,
    "failed_reasons": {"timeout": 1},
    # The field profile changed, and the share guard's hold keeps the mark set.
    "profile_changed": {"from": "", "at": (NOW - timedelta(hours=2)).isoformat()},
    "listing": {
        "started_at": (NOW - timedelta(hours=2)).isoformat(),
        "ended_at": TURN_ENDED_AT,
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


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> datetime:
    """List and inspect read the time as NOW."""
    monkeypatch.setattr(source_ops, "utc_now", lambda: NOW)
    return NOW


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
def test_a_turns_counts_go_only_to_a_reader_whose_labels_hide_no_document(
    registry: _Registry, worlds: _Worlds, clock: datetime, hidden: bool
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
            sync.profile_changed,
            (sync.copies_expired_at, sync.last_full_at),
            (progress.scope, progress.documents_done, progress.documents_total_estimate),
        )
        if hidden:
            assert counted == (
                *(0, 0, 0, 0, {}, {}, 0, 0, 0, [], False),
                ("", ""),
                ("admitted", None, None),
            )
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
                True,
                (EXPIRED_AT, DETAIL["last_full_at"]),
                ("all", 9, 12),
            )
        # The zeros are marked as no count.
        assert bool(entry.counts_withheld) is hidden
        # What no copy decides is every reader's in both worlds.
        assert (sync.status, sync.last_synced_at) == ("ok", DETAIL["turn_ended_at"])
    # The list counts the source's expiry only where it shows it.
    assert asyncio.run(_listed(VIEWER)).copy_counts.expired_sources_week == int(not hidden)


def test_a_mirrored_assignments_turn_marks_and_times_go_to_no_reader(
    registry: _Registry, worlds: _Worlds, clock: datetime
) -> None:
    """Fails when a reader of a mirrored assignment, its registrant and the namespace's
    admin included, is shown `profile_changed`, when its copies were last retired for
    their age, or when its last full listing completed, or the list counts its expiry: the
    share guard's hold over every copy keeps the mark set, and the age pass stamps the one
    and clears the other only where the source holds a copy in the mirror, which only the
    readers its list admits may know of."""
    _with_turn(registry)
    registry.rows["notes"] = dataclasses.replace(
        registry.rows["notes"], access=domain.MIRRORED_ACCESS
    )
    host = principal("admin", subject=HOST, namespaces=(HOME,))
    for caller in (VIEWER, ADMIN, host):
        for entry in _shown(registry, caller):
            sync = entry.sync
            assert (sync.profile_changed, sync.copies_expired_at, sync.last_full_at) == (
                False,
                "",
                "",
            )
            assert (sync.status, sync.last_synced_at) == ("ok", DETAIL["turn_ended_at"])
        assert asyncio.run(_listed(caller)).copy_counts.expired_sources_week == 0


def test_an_unread_label_scope_withholds_the_counts_and_is_noted(
    registry: _Registry, worlds: _Worlds, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when list or inspect fails, or answers a turn's counts, where the caller's
    label scope cannot be read: the counts decision (`served_counts.counts_whole`)
    withholds them, marks the entry `counts_withheld` and notes `label_scope_unread`."""
    _with_turn(registry)

    async def unread(*_: Any, **__: Any) -> Any:
        raise RuntimeError("the label state did not answer")

    # The decision's scope alone: the reads' own scopes still answer.
    monkeypatch.setattr(
        served_counts,
        "label_scope",
        types.SimpleNamespace(scope=unread, keeps_every_row=label_scope.keeps_every_row),
    )

    async def noted() -> tuple[list[Any], list[str]]:
        degradations.begin()
        with acting_as(VIEWER):
            listed = await source_ops.handle_knowledge_source_list(
                KnowledgeSourceListInput(org=ORG, namespace=HOME)
            )
            inspected = await source_ops.handle_knowledge_source_inspect(
                KnowledgeSourceInspectInput(org=ORG, namespace=HOME, name="notes")
            )
        return [listed.sources[0], inspected], degradations.current()

    entries, notes = asyncio.run(noted())
    for entry in entries:
        shown = (entry.sync.documents_seen, entry.sync.copies, entry.sync.checks_held)
        assert (shown, entry.progress.scope, entry.counts_withheld) == (
            (0, 0, []),
            "admitted",
            True,
        )
    assert sorted(n.split(":")[0] for n in notes if "label_scope_unread" in n) == [
        "knowledge.source.inspect",
        "knowledge.source.list",
    ]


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


GOOD_PASS: dict[str, Any] = {
    "namespace": HOME,
    "engine": "worker",
    "pass_id": "pass-1",
    "trigger": "schedule",
    "full": True,
    "started_at": datetime(2026, 3, 1, 11, 0, tzinfo=UTC),
    "last_ended_at": datetime(2026, 3, 1, 12, 0, tzinfo=UTC),
    "listed": 9,
    "written": 4,
    "unchanged": 5,
    "retired": 3,
    "failed": 1,
    "withheld": 2,
}


def _passes_recorded(monkeypatch: pytest.MonkeyPatch, source_id: str) -> None:
    """Pass records every live replica writes: one good pass of the source, and 7
    documents written in the last hour."""
    from server.knowledge.app import source_passes

    async def recorded(_migration: int) -> bool:
        return True

    async def last_good(org: str, nss: Any, ids: Any, since: Any) -> list[dict[str, Any]]:
        return [{**GOOD_PASS, "source_id": source_id}] if source_id in ids else []

    async def written_since(org: str, nss: Any, ids: Any, since: Any) -> dict[Any, int]:
        return {(source_id, HOME): 7} if source_id in ids else {}

    monkeypatch.setattr(source_passes.instances, "fleet_at_cached", recorded)
    monkeypatch.setattr(source_passes.store, "last_good", last_good)
    monkeypatch.setattr(source_passes.store, "written_since", written_since)


@pytest.mark.parametrize("hidden", [False, True], ids=["no_removal", "removal_unheld"])
def test_a_passes_counts_and_rate_go_only_to_a_reader_whose_labels_hide_no_document(
    registry: _Registry, worlds: _Worlds, monkeypatch: pytest.MonkeyPatch, hidden: bool
) -> None:
    """Fails when a reader whose labels may hide a document of the namespace is answered
    the counts of the source's last good pass or its write rate: a pass counted every copy
    once."""
    source_id = _with_turn(registry)
    worlds.removed[assigned_uri(source_id, "page-3")] = (ENTRY,)
    worlds.enter(hidden)
    _passes_recorded(monkeypatch, source_id)
    for entry in _shown(registry):
        [good] = entry.last_good_pass
        counts = (good.listed, good.written, good.unchanged, good.retired, good.failed)
        shown = (counts, good.withheld, entry.progress.rate_per_hour)
        assert good.pass_id == "pass-1"
        assert shown == (((0, 0, 0, 0, 0), 0, None) if hidden else ((9, 4, 5, 3, 1), 2, 7))


@pytest.mark.parametrize("hidden", [False, True], ids=["no_removal", "removal_unheld"])
def test_an_assigned_source_s_mining_goes_only_to_a_reader_every_copy_is_served(
    registry: _Registry, worlds: _Worlds, monkeypatch: pytest.MonkeyPatch, hidden: bool
) -> None:
    """The mining worker counts every copy of an assigned source once, for every reader,
    and spends on them. Fails when a reader whose scope may hide a copy is answered the
    source's mining counts, the day's spend or its backfill, or they are read for it; or
    a reader every copy is served is not answered them."""
    source_id = _with_turn(registry)
    worlds.removed[assigned_uri(source_id, "page-3")] = (ENTRY,)
    worlds.enter(hidden)
    asked: list[list[str]] = []
    fleet = instances.fleet_at_cached

    async def at(migration: int) -> bool:
        return migration == mining.DECISION_MINING_MIGRATION or await fleet(migration)

    async def kept(org: str, srcs: Any) -> dict[str, mining_store.Counts]:
        asked.append([s.source_id for s in srcs])
        return {s.source_id: mining_store.Counts(pending=3, mined=2, queued=1) for s in srcs}

    async def spend(org: str, srcs: Any, day: Any, **_: Any) -> dict[str, float]:
        asked.append([sid for _, sid in srcs])
        return {sid: 1.5 for _, sid in srcs}

    async def backfilling(org: str, ids: Any) -> set[str]:
        asked.append(list(ids))
        return set(ids)

    def mines(src: KnowledgeSource, mining_json: str, *, windowed: bool = False) -> bool:
        return True

    monkeypatch.setattr(instances, "fleet_at_cached", at)
    monkeypatch.setattr(mining, "mines", mines)
    monkeypatch.setattr(decision_mining, "kept_counts", kept)
    monkeypatch.setattr(mining_view.mining_spend, "for_day", spend)
    monkeypatch.setattr(decision_mining, "backfilling", backfilling)

    async def listed() -> Any:
        with acting_as(VIEWER):
            out = await source_ops.handle_knowledge_source_list(
                KnowledgeSourceListInput(org=ORG, namespace=HOME)
            )
        return out.sources[0]

    entry = asyncio.run(listed())
    view = entry.mining
    assert view is not None
    shown = (entry.sync.pending_extract, entry.sync.extracted, entry.sync.mining_queued)
    figures = (view.pending, view.queued, view.spent_today_usd, view.discovering)
    if hidden:
        assert (asked, shown, figures) == ([], (0, 0, 0), (0, 0, 0.0, False))
    else:
        assert asked == [[source_id]] * 3
        # The view's `pending` leaves out the queued rows the kept count includes.
        assert (shown, figures) == ((3, 2, 1), (2, 1, 1.5, True))


def _unread(registry: _Registry, too_large: int = 2) -> dict[str, Any]:
    """The record of the source's last complete full listing, as a worker turn stores it."""
    from server.knowledge.app import source_unread

    counts = {"too_large": too_large, "over_cap": 1, "over_budget": 4, "acl_stale": 3}
    summary = source_unread.counted(registry.rows["notes"], listing_id="turn-1", counts=counts)
    return {"unread": summary.stored()}


@pytest.mark.parametrize("hidden", [False, True], ids=["no_removal", "removal_unheld"])
def test_a_listings_unread_counts_go_to_an_admin_whose_labels_hide_no_document(
    registry: _Registry, worlds: _Worlds, monkeypatch: pytest.MonkeyPatch, hidden: bool
) -> None:
    """The items a full listing could not read are turn counts too: a namespace admin
    whose labels may hide a document of the namespace is answered the listing with none
    of them, every reason uncounted, which no client reads as nothing unread."""
    source_id = _with_turn(registry)
    registry.states["notes"] = {"state_value": "", "detail": json.dumps(DETAIL | _unread(registry))}
    worlds.removed[assigned_uri(source_id, "page-3")] = (ENTRY,)
    worlds.enter(hidden)
    _roles_from_tokens(monkeypatch)
    for entry in _shown(registry, ADMIN):
        unread = entry.unread
        assert unread is not None and unread.listing_id == "turn-1"
        counted = (unread.counts, unread.uncounted, unread.items)
        if hidden:
            assert counted == ({}, list(REASONS), [])
        else:
            assert {k: unread.counts.get(k) for k in ("too_large", "acl_stale")} == {
                "too_large": 2,
                "acl_stale": 3,
            }
    # A reader who is no admin is answered none, in both worlds.
    assert all(entry.unread is None for entry in _shown(registry))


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


@pytest.mark.parametrize("hidden", [False, True], ids=["no_removal", "removal_unheld"])
def test_a_turns_access_counts_go_to_an_admin_whose_labels_hide_no_document(
    registry: _Registry, worlds: _Worlds, monkeypatch: pytest.MonkeyPatch, hidden: bool
) -> None:
    """The documents a turn could not store for want of an access list, and those its
    worker kept back, are turn counts: a namespace admin whose labels may hide a document
    of the namespace is answered none of them."""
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
def test_a_removal_answers_no_count_to_a_caller_whose_scope_may_hide_a_copy(
    registry: _Registry, worlds: _Worlds, hidden: bool
) -> None:
    """Fails when a removal answers a caller whose labels may hide a document of the
    namespace a count of the copies it leaves, or `none` for copies it is served none of."""
    source_id = _assign().source_id
    registry.put(source_id, "page-1")
    worlds.removed[assigned_uri(source_id, "page-1")] = (ENTRY,) if hidden else ()
    worlds.enter(hidden)
    registry.turn_busy = True  # the worker retires the copies, so one is left
    out = _remove()
    answered = (out.copies, out.documents_pending, out.documents_withheld)
    assert answered == (("retiring", None, True) if hidden else ("retiring", 1, False))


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
    assert (out.copies, out.documents_pending, out.documents_withheld) == ("retiring", None, True)


@pytest.mark.parametrize("hidden", [False, True], ids=["no_removal", "removal_unheld"])
def test_a_pause_answers_the_copies_its_caller_is_served(
    registry: _Registry, worlds: _Worlds, hidden: bool
) -> None:
    """Fails when a pause tells a caller whose labels may hide a document of the namespace
    whether the source holds a copy it is served: such a caller is answered `expiring`
    with the two times and no count read, marked `counts_withheld`, whatever it is served;
    a caller they hide none of is answered by the copies it is served."""
    source_id = _assign().source_id
    registry.put(source_id, "page-1")
    worlds.removed[assigned_uri(source_id, "page-1")] = (ENTRY,) if hidden else ()
    worlds.enter(hidden)
    out = _set_paused(True, principal("admin", subject=HOST, namespaces=(HOME,)))
    assert (out.copies, out.counts_withheld, bool(out.copies_delete_at)) == (
        "expiring",
        hidden,
        True,
    )
    # With no copy, a caller they hide none of is answered `none`; the pause again writes
    # nothing and answers as the first did.
    registry.documents.clear()
    again = _set_paused(True, principal("admin", subject=HOST, namespaces=(HOME,)))
    assert (again.copies, again.counts_withheld) == (
        ("expiring", True) if hidden else ("none", False)
    )


def test_a_pause_whose_label_scope_cannot_be_read_is_stored_and_answers_no_count(
    registry: _Registry, worlds: _Worlds, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a pause whose caller's label scope cannot be read refuses, or answers an
    error once it is stored, so that a retry, which writes nothing, fails again: it decides
    before the insert (`served_counts.counts_whole`) and answers `expiring` with the two
    times and no count, marked `counts_withheld`, noting `label_scope_unread`."""
    source_id = _assign().source_id
    registry.put(source_id, "page-1")

    async def unread(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        raise RuntimeError("the label state did not answer")

    monkeypatch.setattr(label_scope, "_loader", unread)
    host = principal("admin", subject=HOST, namespaces=(HOME,))

    async def pause() -> tuple[Any, list[str]]:
        degradations.begin()
        with acting_as(host):
            out = await source_ops.handle_knowledge_source_update(
                KnowledgeSourceUpdateInput(org=ORG, namespace=HOME, name="notes", paused=True)
            )
        return out, degradations.current()

    # The pause, then its retry, which writes nothing.
    for _ in range(2):
        out, notes = asyncio.run(pause())
        assert (out.copies, out.counts_withheld, bool(out.copies_delete_at)) == (
            "expiring",
            True,
            True,
        )
        assert [n.split(":")[0] for n in notes if "label_scope_unread" in n] == [
            "knowledge.source.update"
        ]
        config, _items = decode_assigned_source(registry.rows["notes"])
        assert config.paused is True


def test_a_pause_whose_count_cannot_load_its_scope_refuses_with_nothing_stored(
    registry: _Registry, worlds: _Worlds, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a pause the counts decision answers true for is stored before it counts
    the copies its caller is served: where that count's own scope load then fails, the
    pause refuses with nothing written, so the pause a retry makes is its first."""
    source_id = _assign().source_id
    registry.put(source_id, "page-1")
    decided: list[bool] = []
    decide = served_counts.counts_whole

    async def deciding(org: str, namespace: str, *, op: str) -> bool:
        decided.append(await decide(org, namespace, op=op))
        return decided[-1]

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        if decided:
            raise RuntimeError("the label state did not answer")
        return dataclasses.replace(EVERY, targets=targets)

    monkeypatch.setattr(served_counts, "counts_whole", deciding)
    monkeypatch.setattr(label_scope, "_loader", load)
    with pytest.raises(RuntimeError, match="the label state did not answer"):
        _set_paused(True, principal("admin", subject=HOST, namespaces=(HOME,)))
    assert decided == [True]
    config, _items = decode_assigned_source(registry.rows["notes"])
    assert config.paused is False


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


def test_no_scope_is_read_where_every_source_s_copies_live_in_a_mirror(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A mirrored assignment's copies are counted for each reader from the copies that admit
    it: no scope is read to decide its counts. A shared source's documents can carry a
    removal entry and an assigned one's copies their upload's label, each counted once for
    every reader, so the scope decides theirs."""
    from server.knowledge.app import source_passes

    loads: list[tuple[str, ...] | None] = []

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        loads.append(targets)
        return dataclasses.replace(UNHELD, targets=targets)

    monkeypatch.setattr(label_scope, "_loader", load)
    shared = KnowledgeSource(org=ORG, namespace=HOME, name="wiki", kind="notion", source_id="")
    mirrored = dataclasses.replace(
        shared, credential_mode="worker", worker_subject="sa:w", access=domain.MIRRORED_ACCESS
    )
    served = source_passes.counts_decided(ORG, HOME, [mirrored], op=OP)
    assert asyncio.run(served) is True and loads == []
    assigned = dataclasses.replace(mirrored, access=domain.NAMESPACE_ACCESS)
    for src in (shared, assigned):
        loads.clear()
        assert asyncio.run(source_passes.counts_decided(ORG, HOME, [src, mirrored], op=OP)) is False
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
    # A confirmation by an admin of another scope, which counts the copies another way,
    # still matches.
    assert exposure.ack_hash(found, 3) == exposure.ack_hash(
        dataclasses.replace(found, counted=7, other=7), 3
    )


@pytest.mark.parametrize("copy", ["absent", "hidden"])
def test_the_catalogues_progress_names_no_figure_where_a_copy_may_be_hidden(
    registry: _Registry, worlds: _Worlds, monkeypatch: pytest.MonkeyPatch, copy: str
) -> None:
    """Fails when a caller whose labels may hide a document of the namespace is answered
    the card's count of an assigned source's copies, which counts every copy, as its
    admitted figure."""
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
                counted=await source_passes.counts_decided(
                    ORG, HOME, [src], op="knowledge.catalog"
                ),
                admitted={"notes": card_count},
            )

    progress = asyncio.run(covered())["notes"].progress
    assert (progress.scope, progress.documents_done) == ("admitted", None)
    worlds.scope = EVERY
    assert asyncio.run(covered())["notes"].progress.scope == "all"


@pytest.mark.parametrize("copy", ["absent", "hidden"])
def test_under_one_scope_a_hidden_copy_changes_no_answer(
    registry: _Registry,
    worlds: _Worlds,
    monkeypatch: pytest.MonkeyPatch,
    clock: datetime,
    copy: str,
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
    # And its full listing found it too large to read again.
    # And the age pass, which finds a copy only in its world, retired the copies there:
    # it stamped when and cleared the last full listing's time.
    detail = {
        **DETAIL,
        "counts": counts,
        "copies": DETAIL["copies"] + hidden,
        "absent_held": 5 + hidden,
        "copies_expired_at": EXPIRED_AT if hidden else "",
        "last_full_at": "" if hidden else DETAIL["last_full_at"],
        **_unread(registry, too_large=2 + hidden),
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
                    (entry.unread.counts, entry.unread.uncounted) if entry.unread else None,
                    entry.counts_withheld,
                    (sync.copies_expired_at, sync.last_full_at),
                )
            )
        answers.append(asyncio.run(_listed(caller)).copy_counts.expired_sources_week)

    async def exposed() -> Any:
        with acting_as(ADMIN):
            return await collection_wide_ack.exposure_of(registry.rows["notes"], adding=False)

    shown = (0, 0, 0, 0, (None, None, None), None, (None, None, None), ("admitted", None))
    # The admin alone is answered the listing, with no count of it. The list counts no
    # expiry it does not show.
    assert answers == [
        *[(*shown, None, True, ("", ""))] * 2,
        0,
        *[(*shown, ({}, list(REASONS)), True, ("", ""))] * 2,
        0,
    ]
    assert asyncio.run(exposed()).counted == 1
    paused = _set_paused(True, principal("admin", subject=HOST, namespaces=(HOME,)))
    assert (paused.copies, paused.counts_withheld) == ("expiring", True)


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
