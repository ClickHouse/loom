"""Every mirror leg shares source freshness, strict permissions and failure policy."""

from __future__ import annotations

import asyncio
import gc
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest

from server.auth.jwt import AuthInfo
from server.auth.reader_identity import ReaderIdentity
from server.core import label_scope, per_item_scope, request_work
from server.core.label_scope import ItemRef, ItemsChecked
from server.knowledge.app import coverage_tally, item_check
from server.knowledge.app import source_access as app
from server.knowledge.domain.access_list import AccessList, to_json
from server.knowledge.domain.group_cap import CAP_GROUP
from server.knowledge.domain.serving import Serving
from server.knowledge.domain.source_bindings import WORKER_HISTORY
from server.knowledge.store.source_access import active_sources
from server.observability import degradations
from server.operations.base import Role
from tests.unit._group_read import answered

SID = "11111111-1111-4111-8111-111111111111"
MIRROR = "acl-" + "1" * 24
URI = "gdrive:file#" + SID
NOW = datetime(2026, 1, 1, tzinfo=UTC)


@pytest.fixture
def world(monkeypatch):
    token = request_work._current.set(None)
    bag = request_work.begin()
    auth = AuthInfo(
        subject="lee",
        org="acme",
        namespaces=("docs",),
        roles=(Role.VIEWER,),
        session_id="sid",
        is_service_account=False,
    )
    doc = {
        "org": "acme",
        "namespace": MIRROR,
        "source_uri": URI,
        "tags": ["source-id:" + SID],
        "version": 10,
        "revision": 0,
        "title": "checked title",
        "superseded_at": None,
        "access_json": to_json(AccessList(emails=("lee@example.com",))),
    }
    mocks = {
        "sources": AsyncMock(return_value=[{"namespace": "docs", "source_id": SID}]),
        "mirrors": AsyncMock(return_value={MIRROR: "docs"}),
        "listings": AsyncMock(
            return_value=[{"namespace": MIRROR, "source_id": SID, "started_at": NOW}]
        ),
        "metadata": AsyncMock(side_effect=lambda *_a, **_k: [dict(doc)]),
        "groups": AsyncMock(return_value=[]),
        "heads": AsyncMock(return_value={}),
        "reader": AsyncMock(
            return_value=ReaderIdentity("lee", frozenset({"lee@example.com"}), frozenset())
        ),
        "owner": AsyncMock(return_value="lee"),
        "gate": AsyncMock(),
        "bag": bag,
        "doc": doc,
    }
    monkeypatch.setattr(app, "current_auth", lambda: auth)
    monkeypatch.setattr(app.settings, "auth_required", True)
    monkeypatch.setattr(app.settings, "knowledge_source_acl_stale_seconds", 3600)
    monkeypatch.setattr(app, "now", lambda: NOW)
    monkeypatch.setattr(app, "check_authorized", mocks["gate"])
    monkeypatch.setattr(app, "resolve_reader", mocks["reader"])
    monkeypatch.setattr(app, "canonical_subject", mocks["owner"])
    monkeypatch.setattr(app.pg, "enabled", lambda: False)
    monkeypatch.setattr(app.store, "active_sources", mocks["sources"])
    monkeypatch.setattr(app.mirrors_repo, "mirrors_of", mocks["mirrors"])
    monkeypatch.setattr(app.store, "listings", mocks["listings"])
    monkeypatch.setattr(app.store, "metadata", mocks["metadata"])
    groups = mocks["groups"]

    async def group_members(org, asked, emails):
        return answered(await groups(org, asked, emails), emails)

    monkeypatch.setattr(app.store, "group_members", group_members)
    monkeypatch.setattr(app.store, "heads", mocks["heads"])
    yield mocks
    request_work._current.reset(token)


def candidate(**changes):
    return {"namespace": MIRROR, "source_uri": URI, "doc_version": 10, "revision": 0, **changes}


def _registry(marked: dict[str, bool]) -> AsyncMock:
    """A registry whose one shared source carries a worker marker once `marked["now"]`."""

    async def answer(statement, *, params):
        assert params == {"org": "acme", "names": ["docs"]}
        if marked["now"] and f"NOT {WORKER_HISTORY}" in statement:
            return []
        return [
            {"namespace": "docs", "name": "source", "credential_mode": "shared", "source_id": SID}
        ]

    ch = AsyncMock()
    ch.query_all.side_effect = answer
    return ch


async def test_a_source_marked_before_discovery_is_never_admitted(world, monkeypatch):
    ch = _registry({"now": True})
    monkeypatch.setattr(
        app.store, "active_sources", lambda org, ns, **kw: active_sources(org, ns, ch=ch, **kw)
    )
    plan = await app.prepare("acme", ["docs"])
    assert await plan.check([candidate()], chunks=True) == []
    assert not plan.marked


async def test_a_source_marked_after_discovery_is_refused_at_the_next_check(world, monkeypatch):
    marked = {"now": False}
    ch = _registry(marked)
    monkeypatch.setattr(
        app.store, "active_sources", lambda org, ns, **kw: active_sources(org, ns, ch=ch, **kw)
    )
    plan = await app.prepare("acme", ["docs"])
    assert len(await plan.check([candidate()], chunks=True)) == 1
    marked["now"] = True
    assert await plan.check([candidate()], chunks=True) == []
    assert plan.marked


async def test_owner_resolution_is_shared_within_one_batch_and_fresh_in_the_next(world):
    world["doc"]["access_json"] = to_json(AccessList(owner="owner@example.com"))
    plan = await app.prepare("acme", ["docs"])
    rows = [candidate(chunk_idx=i) for i in range(64)]
    assert len(await plan.check(rows, chunks=True)) == 64
    assert world["owner"].await_count == 1
    world["owner"].return_value = "somebody-else"
    assert await plan.check(rows, chunks=True) == []
    assert world["owner"].await_count == 2


async def test_active_source_marks_even_without_admitted_documents(world):
    plan = await app.prepare("acme", ["docs"])
    world["doc"]["access_json"] = to_json(AccessList(emails=("other@example.com",)))
    assert await plan.check([candidate()], chunks=True) == []
    assert plan.marked and not plan.unread and world["bag"].mirror_marked
    world["gate"].assert_awaited_once()


async def test_checked_document_retains_its_scope_and_metadata(world):
    plan = await app.prepare("acme", ["docs"])
    [admitted] = await plan.check([candidate()], chunks=True)
    assert admitted.namespace == "docs" and admitted.candidate == candidate()
    assert admitted.document == world["doc"]


@pytest.mark.parametrize("stage", ["sources", "mirrors", "listings", "reader"])
async def test_unconditional_read_failure_has_one_public_marker(world, stage):
    """The marker is the request's, read before any candidate: a query that matches a
    hidden document and one that matches nothing name it alike."""
    world[stage].side_effect = RuntimeError("private row or backend cause")
    world["doc"]["access_json"] = to_json(AccessList(emails=("other@example.com",)))
    answers = []
    for candidates in ([candidate()], []):
        degradations.begin()
        plan = await app.prepare("acme", ["docs"])
        assert await plan.check(candidates, chunks=True) == []
        assert plan.marked and plan.unread and world["bag"].mirror_marked
        answers.append(degradations.current())
    assert answers == [["knowledge: mirror_unread"]] * 2


@pytest.mark.parametrize("stage", ["metadata", "heads", "groups", "owner"])
async def test_a_failed_candidate_read_names_nothing_a_query_with_no_candidate_would_not(
    world, monkeypatch, stage
):
    """A list, members, heads or owner read runs only for a candidate, and candidates
    include documents the reader may not see: its failure leaves `degraded` as a query
    that matched nothing leaves it."""
    if stage == "heads":
        monkeypatch.setattr(app.pg, "enabled", lambda: True)
    world["doc"]["access_json"] = to_json(
        AccessList(groups=("team@example.com",))
        if stage == "groups"
        else AccessList(owner="alias@example.com")
        if stage == "owner"
        else AccessList(emails=("other@example.com",))
    )
    world[stage].side_effect = RuntimeError("private candidate error")
    answers = []
    for candidates in ([candidate()], []):
        degradations.begin()
        plan = await app.prepare("acme", ["docs"])
        assert await plan.check(candidates, chunks=True) == []
        assert not plan.unread
        answers.append(degradations.current())
    assert answers == [[], []]
    assert world[stage].await_count == 1  # the hidden candidate's read did fail


async def test_no_active_mirrored_source_runs_no_leg(world):
    world["sources"].return_value = []
    plan = await app.prepare("acme", ["docs"])
    assert not plan.marked and not world["bag"].mirror_marked
    world["mirrors"].assert_not_awaited()
    world["reader"].assert_not_awaited()


@pytest.mark.parametrize(
    "change", ["auth_off", "missing_binding", "stale_listing", "future_listing", "wrong_source"]
)
async def test_missing_scope_or_freshness_admits_nothing(world, monkeypatch, change):
    if change == "auth_off":
        monkeypatch.setattr(app.settings, "auth_required", False)
    elif change == "missing_binding":
        world["mirrors"].return_value = {}
    elif change in {"stale_listing", "future_listing"}:
        world["listings"].return_value[0]["started_at"] = NOW + timedelta(
            seconds=-3601 if change == "stale_listing" else 1
        )
    else:
        world["doc"]["tags"] = ["source-id:22222222-2222-4222-8222-222222222222"]
    plan = await app.prepare("acme", ["docs"])
    assert await plan.check([candidate()], chunks=True) == []
    assert not plan.unread


async def test_unbound_direct_helper_serves_no_mirror(world):
    request_work._current.set(None)
    plan = await app.prepare("acme", ["docs"])
    assert await plan.check([candidate()], chunks=True) == []
    world["metadata"].assert_not_awaited()


@pytest.mark.parametrize("stage", ["metadata", "heads", "groups", "owner"])
async def test_candidate_failure_discards_prior_results_without_read_marker(
    world, monkeypatch, stage
):
    plan = await app.prepare("acme", ["docs"])
    assert await plan.check([candidate()], chunks=True)
    if stage == "heads":
        monkeypatch.setattr(app.pg, "enabled", lambda: True)
    if stage == "groups":
        world["doc"]["access_json"] = to_json(AccessList(groups=("team@example.com",)))
    if stage == "owner":
        world["doc"]["access_json"] = to_json(AccessList(owner="alias@example.com"))
    world[stage].side_effect = RuntimeError("private candidate error")
    assert await plan.check([candidate()], chunks=True) == []
    assert plan.failed and not plan.unread
    assert await plan.check([candidate()], chunks=True) == []


@pytest.mark.parametrize(
    "state", ["missing", "deleted", "wrong_revision", "missing_chunk_state", "old_chunk_version"]
)
async def test_pg_requires_current_live_head_and_recorded_chunk_pair(world, monkeypatch, state):
    monkeypatch.setattr(app.pg, "enabled", lambda: True)
    head = app.store.ReadHead(dict(world["doc"]), Serving(False, 0, 0, 10))
    if state == "deleted":
        head = head._replace(serving=Serving(True, 0, 0, 10))
    elif state == "wrong_revision":
        head = head._replace(serving=Serving(False, 1, 1, 10))
    elif state == "missing_chunk_state":
        head = head._replace(serving=Serving(False, 0, None, None))
    elif state == "old_chunk_version":
        head = head._replace(serving=Serving(False, 0, 0, 11))
    world["heads"].return_value = {} if state == "missing" else {(MIRROR, URI): head}
    plan = await app.prepare("acme", ["docs"])
    assert await plan.check([candidate()], chunks=True) == []
    assert not plan.unread


async def test_pg_metadata_only_acl_uses_recorded_chunks_and_current_permission(world, monkeypatch):
    monkeypatch.setattr(app.pg, "enabled", lambda: True)
    world["doc"]["access_json"] = ""  # publication has not carried a widening yet
    head = {
        **world["doc"],
        "version": 11,
        "access_json": to_json(AccessList(emails=("lee@example.com",))),
    }
    world["heads"].return_value = {
        (MIRROR, URI): app.store.ReadHead(head, Serving(False, 0, 0, 10))
    }
    plan = await app.prepare("acme", ["docs"])
    assert len(await plan.check([candidate()], chunks=True)) == 1
    head["access_json"] = to_json(AccessList(emails=("other@example.com",)))
    assert await plan.check([candidate()], chunks=True) == []


async def test_pg_document_admission_retains_serving_state_for_checked_counts(world, monkeypatch):
    monkeypatch.setattr(app.pg, "enabled", lambda: True)
    serving = Serving(False, 0, 0, 9)
    world["heads"].return_value = {(MIRROR, URI): app.store.ReadHead(dict(world["doc"]), serving)}
    plan = await app.prepare("acme", ["docs"])
    [admitted] = await plan.check([candidate()])
    assert admitted.serving == serving


async def test_group_membership_is_current_and_bound_to_owning_source(world):
    world["doc"]["access_json"] = to_json(AccessList(groups=("team@example.com",)))
    row = {
        "namespace": MIRROR,
        "source_id": SID,
        "group": "team@example.com",
        "members": ["lee@example.com"],
        "read_at": NOW,
        "deleted": False,
    }
    world["groups"].return_value = [row]
    plan = await app.prepare("acme", ["docs"])
    assert len(await plan.check([candidate()], chunks=True)) == 1
    for changed in (
        {"source_id": "other"},
        {"namespace": "acl-" + "2" * 24},
        {"read_at": NOW - timedelta(seconds=3601)},
        {"deleted": True},
    ):
        world["groups"].return_value = [{**row, **changed}]
        assert await plan.check([candidate()], chunks=True) == []


async def test_registry_read_is_sequential_before_listing_evidence(world, monkeypatch):
    from contextlib import contextmanager

    held = []

    @contextmanager
    def sequential():
        held.append(True)
        try:
            yield
        finally:
            held.pop()

    async def sources(*_args, **_kwargs):
        assert held
        return [{"namespace": "docs", "source_id": SID}]

    monkeypatch.setattr(app, "sequential_reads", sequential)
    world["sources"].side_effect = sources
    plan = await app.prepare("acme", ["docs"])
    assert not plan.unread and plan.sources == {(MIRROR, SID): "docs"}


@pytest.mark.parametrize("authority", ["clickhouse", "postgres"])
async def test_wrong_tenant_document_metadata_cannot_authorize(world, monkeypatch, authority):
    world["doc"]["org"] = "another-org"
    if authority == "postgres":
        monkeypatch.setattr(app.pg, "enabled", lambda: True)
        world["heads"].return_value = {
            (MIRROR, URI): app.store.ReadHead(dict(world["doc"]), Serving(False, 0, 0, 10))
        }
    plan = await app.prepare("acme", ["docs"])
    assert await plan.check([candidate()], chunks=True) == []


@pytest.mark.parametrize("chunks", [False, True])
async def test_pg_head_must_be_live_and_match_requested_pair_and_serving_revision(
    world, monkeypatch, chunks
):
    """A listing admits with `chunks=False`, and its chunk count checks no head, so
    admission refuses a deleted head under either value."""
    monkeypatch.setattr(app.pg, "enabled", lambda: True)
    live, deleted = Serving(False, 0, 0, 10), Serving(True, 0, 0, 10)
    for change, serving in (
        ({"namespace": "other"}, live),
        ({"source_uri": "other"}, live),
        ({"revision": 1}, live),
        ({}, deleted),
    ):
        world["heads"].return_value = {
            (MIRROR, URI): app.store.ReadHead({**world["doc"], **change}, serving)
        }
        plan = await app.prepare("acme", ["docs"])
        assert await plan.check([candidate()], chunks=chunks) == []


async def test_listing_freshness_is_checked_when_each_batch_is_admitted(world, monkeypatch):
    plan = await app.prepare("acme", ["docs"])
    assert await plan.check([candidate()], chunks=True)
    monkeypatch.setattr(app, "now", lambda: NOW + timedelta(seconds=3601))
    assert await plan.check([candidate()], chunks=True) == []
    assert not plan.unread


async def test_ch_content_revision_must_match_current_metadata_without_requiring_metadata_version(
    world,
):
    world["doc"]["revision"] = 1
    plan = await app.prepare("acme", ["docs"])
    assert await plan.check([candidate(revision=0)], chunks=True) == []
    assert await plan.check([candidate(revision=2)], chunks=True) == []
    world["doc"]["version"] = 11
    assert len(await plan.check([candidate(revision=1, doc_version=10)], chunks=True)) == 1


@pytest.mark.parametrize("count", [65, 129])
@pytest.mark.parametrize("independent", ["none", "email", "owner", "domain", "anyone"])
async def test_final_pool_rechecks_group_expiry_without_removing_independent_grants(
    world, monkeypatch, count, independent
):
    from server.knowledge.app import source_search

    access = {"groups": ("team@example.com",)}
    if independent == "email":
        access["emails"] = ("lee@example.com",)
    elif independent == "owner":
        access["owner"] = "owner-alias"
    elif independent == "domain":
        access["domains"] = ("example.com",)
    elif independent == "anyone":
        access["anyone"] = True
    world["doc"]["access_json"] = to_json(AccessList(**access))
    world["reader"].return_value = ReaderIdentity(
        "lee", frozenset({"lee@example.com"}), frozenset({"example.com"})
    )
    calls = 0

    async def metadata(_org, pairs):
        nonlocal calls
        calls += 1
        if calls > 1:
            monkeypatch.setattr(app, "now", lambda: NOW + timedelta(seconds=10))
        return [{**world["doc"], "source_uri": uri} for _namespace, uri in pairs]

    world["metadata"].side_effect = metadata
    world["groups"].return_value = [
        {
            "namespace": MIRROR,
            "source_id": SID,
            "group": "team@example.com",
            "members": ["lee@example.com"],
            "read_at": NOW - timedelta(seconds=3599),
            "deleted": False,
        }
    ]
    plan = await app.prepare("acme", ["docs"])
    retained = [
        app.Admitted("docs", candidate(source_uri=f"gdrive:file-{i}#" + SID, chunk_idx=0), {})
        for i in range(count)
    ]
    # The permission recheck alone, as a read by address makes it: an org-wide copy's
    # discovery is `test_a_search_recheck_drops_a_copy_its_source_stops_showing`.
    out = await source_search.recheck(plan, {"semantic": retained}, discovery=False)
    assert len(out["semantic"]) == (0 if independent == "none" else count)
    assert not plan.failed and not plan.unread


@pytest.mark.parametrize("change", ["permission", "revision", "listing", "group"])
async def test_content_is_discarded_if_access_changes_during_hydration(world, monkeypatch, change):
    from server.knowledge.app import source_search

    if change == "group":
        world["doc"]["access_json"] = to_json(AccessList(groups=("team@example.com",)))
        world["groups"].return_value = [
            {
                "namespace": MIRROR,
                "source_id": SID,
                "group": "team@example.com",
                "members": ["lee@example.com"],
                "read_at": NOW - timedelta(seconds=3599),
                "deleted": False,
            }
        ]
    plan = await app.prepare("acme", ["docs"])
    [retained] = await plan.check([candidate(chunk_idx=0)], chunks=True)

    async def chunks(_org, _model, _keys, *, embedded_only=True):
        assert embedded_only
        if change == "permission":
            world["doc"]["access_json"] = to_json(AccessList())
        elif change == "revision":
            world["doc"]["revision"] = 1
        else:
            age = 3601 if change == "listing" else 10
            monkeypatch.setattr(app, "now", lambda: NOW + timedelta(seconds=age))
        return [{**retained.candidate, "content": "never returned"}]

    monkeypatch.setattr(source_search.store, "chunks", chunks)
    assert await source_search.hydrate(
        plan, {"semantic": [retained]}, model="fake", discovery=True
    ) == {"semantic": []}
    assert not plan.failed and not plan.unread


@pytest.mark.parametrize(
    "change", ["inactive", "missing_binding", "ambiguous_binding", "listing", "reader"]
)
async def test_each_batch_refreshes_current_source_and_reader_evidence(world, change):
    plan = await app.prepare("acme", ["docs"])
    assert await plan.check([candidate()], chunks=True)
    if change == "inactive":
        world["sources"].return_value = []
    elif change == "missing_binding":
        world["mirrors"].return_value = {}
    elif change == "ambiguous_binding":
        world["mirrors"].return_value = {MIRROR: "docs", "acl-" + "2" * 24: "docs"}
    elif change == "listing":
        world["listings"].return_value = []
    else:
        world["reader"].return_value = ReaderIdentity("lee", frozenset(), frozenset())
    assert await plan.check([candidate()], chunks=True) == []
    assert not plan.failed and not plan.unread


@pytest.mark.parametrize("stage", ["sources", "mirrors", "listings", "reader"])
async def test_scope_refresh_failures_are_conditional_without_unread(world, stage):
    plan = await app.prepare("acme", ["docs"])
    assert await plan.check([candidate()], chunks=True)
    world[stage].side_effect = RuntimeError("private refresh failure")
    assert await plan.check([candidate()], chunks=True) == []
    assert plan.failed and not plan.unread


async def test_refresh_never_adds_new_source_legs_or_rebinds_initial_sources(world):
    plan = await app.prepare("acme", ["docs"])
    second = "22222222-2222-4222-8222-222222222222"
    world["sources"].return_value.append({"namespace": "docs", "source_id": second})
    world["listings"].return_value.append(
        {"namespace": MIRROR, "source_id": second, "started_at": NOW}
    )
    assert await plan.check([candidate()], chunks=True)
    assert plan.sources == {(MIRROR, SID): "docs"}
    replacement = "acl-" + "2" * 24
    world["mirrors"].return_value = {replacement: "docs"}
    world["listings"].return_value = [
        {"namespace": replacement, "source_id": SID, "started_at": NOW}
    ]
    assert await plan.check([candidate()], chunks=True) == []
    assert not plan.sources and not plan.unread


@pytest.mark.parametrize("independent", ["owner", "anyone"])
async def test_reader_contact_loss_keeps_independent_permission_arms(world, independent):
    world["doc"]["access_json"] = to_json(
        AccessList(
            **{
                "emails": ("lee@example.com",),
                independent: "owner-alias" if independent == "owner" else True,
            }
        )
    )
    plan = await app.prepare("acme", ["docs"])
    assert await plan.check([candidate()], chunks=True)
    world["reader"].return_value = ReaderIdentity("lee", frozenset(), frozenset())
    assert await plan.check([candidate()], chunks=True)
    assert plan.reader.emails == frozenset()
    assert not plan.failed and not plan.unread


@pytest.mark.parametrize("independent", [False, True])
async def test_old_group_proof_cannot_follow_a_changed_verified_email_set(world, independent):
    world["doc"]["access_json"] = to_json(
        AccessList(groups=("group@example.com",), anyone=independent)
    )
    world["groups"].return_value = [
        {
            "namespace": MIRROR,
            "source_id": SID,
            "group": "group@example.com",
            "members": ["lee@example.com"],
            "read_at": NOW,
            "deleted": False,
        }
    ]
    plan = await app.prepare("acme", ["docs"])
    [earlier] = await plan.check([candidate()], chunks=True)
    world["reader"].return_value = ReaderIdentity(
        "lee", frozenset({"other@example.com"}), frozenset()
    )
    later = await plan.check([candidate()], chunks=True)
    assert bool(later) is independent
    assert plan.current(earlier) is independent
    assert not plan.failed and not plan.unread


async def test_overlapping_checks_cannot_restore_a_source_after_observing_its_removal(world):
    plan = await app.prepare("acme", ["docs"])
    started, release = asyncio.Event(), asyncio.Event()
    calls = 0

    async def active_sources(*_args, **_kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            snapshot = list(world["sources"].return_value)
            started.set()
            await release.wait()
            return snapshot
        return []

    world["sources"].side_effect = active_sources
    earlier = asyncio.create_task(plan.check([candidate()], chunks=True))
    await started.wait()
    later = asyncio.create_task(plan.check([candidate()], chunks=True))
    try:
        await asyncio.sleep(0)
        assert not later.done()
    finally:
        release.set()
        first, last = await asyncio.gather(earlier, later)
    assert first and not last and calls == 2
    assert not plan.current(first[0]) and not plan.sources
    assert not plan.failed and not plan.unread


async def test_a_queued_check_observes_an_earlier_checks_failure(world):
    plan = await app.prepare("acme", ["docs"])
    started, release = asyncio.Event(), asyncio.Event()

    async def failed_metadata(*_args):
        started.set()
        await release.wait()
        raise RuntimeError("private failed evidence")

    world["metadata"].side_effect = failed_metadata
    earlier = asyncio.create_task(plan.check([candidate()], chunks=True))
    await started.wait()
    later = asyncio.create_task(plan.check([candidate()], chunks=True))
    release.set()
    assert await asyncio.gather(earlier, later) == [[], []]
    assert world["metadata"].await_count == 1
    assert plan.failed and not plan.unread


async def test_conditional_refresh_preserves_discovery_sources_and_reader(world):
    plan = await app.prepare("acme", ["docs"])
    initial_reader = plan.discovery_reader
    world["sources"].return_value = []
    world["reader"].return_value = ReaderIdentity("lee", frozenset(), frozenset())
    assert await plan.check([candidate()], chunks=True) == []
    assert plan.discovery_sources == {(MIRROR, SID): "docs"}
    assert plan.discovery_reader is initial_reader
    assert initial_reader.emails == frozenset({"lee@example.com"})
    plan.discovery_sources.clear()
    assert plan.discovery_sources == {(MIRROR, SID): "docs"}


async def test_serves_matches_a_source_by_its_own_namespace_and_id(world):
    plan = await app.prepare("acme", ["docs"])
    assert plan.serves("docs", SID)
    # The same id under another namespace is another registration.
    assert not plan.serves("notes", SID)
    # The plan's keys carry the mirror's name, which no caller names a source by.
    assert not plan.serves(MIRROR, SID)
    assert not plan.serves("docs", "22222222-2222-4222-8222-222222222222")
    # A source whose listing aged out of the bound is dropped, so it is not served.
    world["listings"].return_value[0]["started_at"] = NOW - timedelta(seconds=3601)
    assert not (await app.prepare("acme", ["docs"])).serves("docs", SID)


# ---- who discovers a copy ----

DOMAIN_READER = ReaderIdentity("lee", frozenset({"lee@example.com"}), frozenset({"example.com"}))


def _bound(**columns):
    """The one bound source's registry row, with `columns`."""
    return [{"namespace": "docs", "source_id": SID, **columns}]


@pytest.mark.parametrize(
    ("access", "shown"),
    [
        (AccessList(domains=("example.com",)), False),
        (AccessList(domains=("example.com",), emails=("lee@example.com",)), True),
        (AccessList(domains=("example.com",), owner="lee"), True),
        (AccessList(anyone=True), True),
        (AccessList(anyone=True, discoverability="link"), False),
        (AccessList(domains=("example.com",), discoverability="public"), True),
        (AccessList(emails=("lee@example.com",), discoverability="org"), True),
    ],
)
async def test_an_org_wide_or_link_copy_is_discovered_only_by_a_reader_its_list_names(
    world, access, shown
):
    """`check`, as a fetch by address, admits each copy; `discoverable`, as search and
    listing, keeps an org-wide or link-shared one only for a reader an entry names.
    Fails when a domain or link admission is shown, or a named reader loses a copy."""
    world["reader"].return_value = DOMAIN_READER
    world["doc"]["access_json"] = to_json(access)
    plan = await app.prepare("acme", ["docs"])
    [admitted] = await plan.check([candidate()], chunks=True)
    assert plan.discoverable(admitted) is shown


async def test_a_source_that_opts_in_shows_each_copy_its_lists_admit(world):
    """Each batch reads the registry again, so turning the switch off hides the copy from
    the next batch of the same request."""
    world["reader"].return_value = DOMAIN_READER
    world["doc"]["access_json"] = to_json(AccessList(domains=("example.com",)))
    world["sources"].return_value = _bound(discover_org_wide=True)
    plan = await app.prepare("acme", ["docs"])
    [admitted] = await plan.check([candidate()], chunks=True)
    assert plan.discoverable(admitted)
    world["sources"].return_value = _bound(discover_org_wide=False)
    [admitted] = await plan.check([candidate()], chunks=True)
    assert not plan.discoverable(admitted)


async def test_a_search_recheck_drops_a_copy_its_source_stops_showing(world):
    """The check before content use applies the first check's rule to a search: a source
    that turns the switch off during the request loses the copy there, and a read by
    address keeps it."""
    from server.knowledge.app import source_search

    world["reader"].return_value = DOMAIN_READER
    world["doc"]["access_json"] = to_json(AccessList(domains=("example.com",)))
    world["sources"].return_value = _bound(discover_org_wide=True)
    plan = await app.prepare("acme", ["docs"])
    retained = await plan.check([candidate(chunk_idx=0)], chunks=True)
    assert [plan.discoverable(item) for item in retained] == [True]
    world["sources"].return_value = _bound(discover_org_wide=False)
    searched = await source_search.recheck(plan, {"semantic": retained}, discovery=True)
    assert searched == {"semantic": []}
    read = await source_search.recheck(plan, {"semantic": retained}, discovery=False)
    assert len(read["semantic"]) == 1 and not plan.failed


async def test_a_worker_copy_open_to_anyone_reads_as_shared_by_link(world, monkeypatch):
    """A worker classes its lists, so `anyone` stored with no class is a link share, which
    a reader no entry names does not discover; the same list from a source that keeps
    only findable shares is public."""
    monkeypatch.setattr(app, "_worker_copy_eligible", AsyncMock(return_value=True))
    world["doc"]["access_json"] = to_json(AccessList(anyone=True))
    world["sources"].return_value = _bound(credential_mode="worker", name="notes")
    plan = await app.prepare("acme", ["docs"])
    [admitted] = await plan.check([candidate()], chunks=True)
    assert not plan.discoverable(admitted)
    world["doc"]["access_json"] = to_json(AccessList(anyone=True, emails=("lee@example.com",)))
    [admitted] = await plan.check([candidate()], chunks=True)
    assert plan.discoverable(admitted)
    world["sources"].return_value = _bound()
    world["doc"]["access_json"] = to_json(AccessList(anyone=True))
    [admitted] = await plan.check([candidate()], chunks=True)
    assert plan.discoverable(admitted)


async def test_a_count_set_admits_a_reader_only_where_search_would_show_its_copies(world):
    """`admits` decides which count rows of a source a catalogue reader sees: an org-wide
    set admits a reader its domain alone admits only on a source that opts in, and one
    that names the reader always. Fails when a count moves with a copy search and listing
    leave out."""
    world["reader"].return_value = DOMAIN_READER
    org_wide = (MIRROR, SID, to_json(AccessList(domains=("example.com",))))
    named = (
        MIRROR,
        SID,
        to_json(AccessList(domains=("example.com",), emails=("lee@example.com",))),
    )
    plan = await app.prepare("acme", ["docs"])
    assert await plan.admits([org_wide, named]) == frozenset({named})
    world["sources"].return_value = _bound(discover_org_wide=True)
    assert await plan.admits([org_wide, named]) == frozenset({org_wide, named})
    assert not plan.failed


@pytest.mark.parametrize(
    ("access", "counted"),
    [
        (AccessList(domains=("example.com",)), {}),
        (AccessList(domains=("example.com",), emails=("lee@example.com",)), {"acl_stale": 1}),
    ],
)
async def test_a_copy_search_would_not_show_is_never_counted_stale(world, access, counted):
    """Fails when a count tells a reader of a hidden copy held back for a stale listing."""
    world["reader"].return_value = DOMAIN_READER
    world["doc"]["access_json"] = to_json(access)
    world["listings"].return_value[0]["started_at"] = NOW - timedelta(hours=2)
    with coverage_tally.collect() as tally:
        plan = await app.prepare("acme", ["docs"], keeps_stale=True)
        assert plan.stale_sources == {(MIRROR, SID): "docs"}
        await plan.count_stale([candidate()], chunks=True)
    assert tally.counts() == counted


async def test_a_failed_stale_count_fails_the_plan_and_counts_nothing(world):
    """Fails when a failed read of a stale listing's copies leaves a partial count or a
    plan that serves on."""
    world["reader"].return_value = DOMAIN_READER
    world["listings"].return_value[0]["started_at"] = NOW - timedelta(hours=2)
    with coverage_tally.collect() as tally:
        plan = await app.prepare("acme", ["docs"], keeps_stale=True)
        world["metadata"].side_effect = RuntimeError("private row")
        await plan.count_stale([candidate()], chunks=True)
    assert plan.failed and tally.counts() == {}


def _scope(items: per_item_scope.Items, *, counts: bool) -> per_item_scope.PerItemScope:
    return per_item_scope.PerItemScope(items, per_item_scope.Rows.NONE, counts=counts)


@pytest.mark.parametrize(
    ("counts", "counts_left_out"),
    [(False, True), (True, False)],
    ids=["scope-counts-nothing", "read-counts-nothing"],
)
async def test_a_scope_that_serves_no_item_reads_nothing_unless_the_read_counts(
    world, counts, counts_left_out
):
    """Fails when a document read that answers no count pays for the left-out plan."""
    with per_item_scope.bound(_scope(per_item_scope.Items.NONE, counts=counts)):
        plan = await app.prepare("acme", ["docs"], counts_left_out=counts_left_out)
    assert (plan.sources, plan.left_out_sources, plan.marked) == ({}, {}, False)
    world["sources"].assert_not_awaited()
    world["gate"].assert_not_awaited()


async def test_a_counting_scope_binds_what_it_would_serve_and_serves_none_of_it(world):
    with per_item_scope.bound(_scope(per_item_scope.Items.NONE, counts=True)):
        plan = await app.prepare("acme", ["docs"], keeps_stale=True, counts_left_out=True)
        assert plan.sources == {} and plan.discovery_sources == {}
        assert plan.left_out_sources == {(MIRROR, SID): "docs"}
        assert not plan.marked and not world["bag"].mirror_marked and not plan.keeps_stale
        assert await plan.check([candidate()], chunks=True) == []
        admitted = await plan.check_left_out(
            [candidate(chunk_idx=0), candidate(chunk_idx=1)], chunks=True
        )
    # Two chunks of one copy the reader's list admits, each checked for the count.
    assert [(item.namespace, item.candidate["chunk_idx"]) for item in admitted] == [
        ("docs", 0),
        ("docs", 1),
    ]
    assert not world["bag"].mirror_marked


async def test_an_item_check_for_a_count_admits_by_the_list_and_marks_no_mirror_read(
    world, monkeypatch
):
    """`item_check.check` for a count (`label_scope.counting_items`, a rendered plan's)
    admits an item its list admits through a plan that serves no copy, and leaves the
    request unmarked; the same check for a read that serves items marks it. Fails when a
    count flags the answer and the session of a caller who read no mirror."""
    item = ItemRef(MIRROR, URI)
    owners = AsyncMock(return_value={("acme", MIRROR): "docs"})
    monkeypatch.setattr(item_check.mirrors_repo, "owners_of", owners)
    monkeypatch.setattr(item_check.authz, "row_reach", AsyncMock(return_value=True))
    with label_scope.counting_items():
        assert await item_check.check("acme", [item]) == ItemsChecked(frozenset({item}))
    assert not world["bag"].mirror_marked
    serves = per_item_scope.PerItemScope(
        per_item_scope.Items.ADMITTED, per_item_scope.Rows.ADMITTED
    )
    with per_item_scope.bound(serves):
        assert await item_check.check("acme", [item]) == ItemsChecked(frozenset({item}))
    assert world["bag"].mirror_marked


@pytest.mark.parametrize(("recheck_after_s", "counted"), [(60, False), (600, True)])
async def test_an_item_check_for_a_count_admits_no_copy_past_its_recheck_age(
    world, monkeypatch, recheck_after_s, counted
):
    """A count asks no source live, so a copy whose source's listing is older than the
    source's recheck age, which only a live recheck serves, is not admitted, after the
    plan's scope refresh as before it. Fails when a count admits an item every serving
    read of it would refuse."""
    item = ItemRef(MIRROR, URI)
    world["sources"].return_value = [
        {"namespace": "docs", "source_id": SID, "recheck_after_s": recheck_after_s}
    ]
    world["listings"].return_value = [
        {"namespace": MIRROR, "source_id": SID, "started_at": NOW - timedelta(seconds=120)}
    ]
    asked = AsyncMock(side_effect=AssertionError("a count asks no source"))
    monkeypatch.setattr(app.documents, "page_documents", asked)
    owners = AsyncMock(return_value={("acme", MIRROR): "docs"})
    monkeypatch.setattr(item_check.mirrors_repo, "owners_of", owners)
    monkeypatch.setattr(item_check.authz, "row_reach", AsyncMock(return_value=True))
    with label_scope.counting_items():
        found = await item_check.check("acme", [item])
    assert found == ItemsChecked(frozenset({item}) if counted else frozenset())
    asked.assert_not_awaited()


async def test_a_left_out_copy_the_reader_cannot_read_is_not_counted(world):
    world["doc"]["access_json"] = to_json(AccessList(emails=("other@example.com",)))
    with per_item_scope.bound(_scope(per_item_scope.Items.NONE, counts=True)):
        plan = await app.prepare("acme", ["docs"], counts_left_out=True)
        assert await plan.check_left_out([candidate()], chunks=True) == []
    assert not plan.failed


async def test_a_failed_left_out_check_raises_and_leaves_the_plan_as_it_was(world):
    """The count it fed names no number and decides what the plan loses
    (`source_search.count_left_out`); a failed stale count still fails the plan."""
    with per_item_scope.bound(_scope(per_item_scope.Items.NONE, counts=True)):
        plan = await app.prepare("acme", ["docs"], counts_left_out=True)
        assert len(await plan.check_left_out([candidate(chunk_idx=0)], chunks=True)) == 1
        world["metadata"].side_effect = RuntimeError("private row")
        with pytest.raises(RuntimeError):
            await plan.check_left_out([candidate(chunk_idx=1)], chunks=True)
    assert not (plan.failed or plan.unread or world["bag"].mirror_marked)


async def test_a_failed_prepare_under_no_item_binds_nothing_and_names_no_count(world):
    """Nothing was to be served, so no mirror reads as unread, as a catalog would say."""
    world["mirrors"].side_effect = RuntimeError("private row")
    with per_item_scope.bound(_scope(per_item_scope.Items.NONE, counts=True)):
        plan = await app.prepare("acme", ["docs"], counts_left_out=True)
        with plan.counting():
            pass
        entry = per_item_scope.applied_entry()
    assert (plan.sources, plan.left_out_sources) == ({}, {})
    assert not (plan.failed or plan.unread or plan.marked or world["bag"].mirror_marked)
    assert entry is not None and entry.left_out is None


ITEM = ItemRef(MIRROR, URI)


@pytest.fixture
def label_items(world, monkeypatch):
    """`item_check.check` of `ITEM` for a count (`label_scope.counting_items`), as the check
    of a label set's items runs under a bulk read's default, which serves no item: its
    mirror copies `docs`, which the reader reaches, and the plan is the world's."""
    monkeypatch.setattr(
        item_check.mirrors_repo,
        "owners_of",
        AsyncMock(return_value={("acme", MIRROR): "docs"}),
    )
    monkeypatch.setattr(item_check.authz, "row_reach", AsyncMock(return_value=True))
    scope = per_item_scope.PerItemScope(
        per_item_scope.Items.NONE, per_item_scope.Rows.OWN, own_actor="lee", counts=True
    )

    async def check():
        with per_item_scope.bound(scope), label_scope.counting_items():
            return await item_check.check("acme", [ITEM])

    return check


async def test_the_check_of_a_label_sets_items_reads_its_evidence_once(world, label_items):
    """Fails when the check refreshes the plan it has just prepared before its first read:
    the registrations, mirrors, listings and reader would each be read twice."""
    assert await label_items() == ItemsChecked(frozenset({ITEM}))
    read = ("sources", "mirrors", "listings", "reader")
    assert [world[name].await_count for name in read] == [1, 1, 1, 1]


async def test_a_count_plans_refresh_keeps_the_recheck_ages_of_the_sources_it_counts(world):
    """Fails when a refresh drops the recheck ages of the sources a count reads, which no
    count asks: a later read would take a copy past its source's age as current."""
    world["sources"].return_value = _bound(recheck_after_s=600)
    world["listings"].return_value = [
        {"namespace": MIRROR, "source_id": SID, "started_at": NOW - timedelta(minutes=20)}
    ]
    with per_item_scope.bound(_scope(per_item_scope.Items.NONE, counts=True)):
        plan = await app.prepare("acme", ["docs"], counts_left_out=True)
        [counted] = await plan.check_left_out([candidate()])
    assert world["sources"].await_count == 2  # the read refreshed the plan
    assert plan.past_age(counted)


async def test_a_count_plan_that_could_not_be_prepared_leaves_the_items_unverified(
    world, label_items
):
    """Fails when the check answers its items as refused, a verified answer, though it
    read none of their lists: the request would not be marked unverified."""
    world["mirrors"].side_effect = RuntimeError("private row")
    assert await label_items() is None


async def test_only_a_plan_prepared_to_count_marks_the_request_counted(world):
    """Fails when a read whose plan bound none of what the scope left out answers 0."""
    scope = _scope(per_item_scope.Items.NONE, counts=True)
    with per_item_scope.bound(scope):
        plan = await app.prepare("acme", ["docs"], counts_left_out=True)
        with plan.counting():
            pass
        entry = per_item_scope.applied_entry()
    assert entry is not None and entry.left_out == 0
    with per_item_scope.bound(scope):
        plan = await app.prepare("acme", ["docs"])
        with plan.counting():
            pass
        assert per_item_scope.applied_entry() is None
        per_item_scope.note_left_out()  # another read of the request counts
        entry = per_item_scope.applied_entry()
    assert entry is not None and entry.left_out is None
    # A plan that serves the items leaves none out: it neither counts nor spoils a count.
    with per_item_scope.bound(_scope(per_item_scope.Items.ADMITTED, counts=True)):
        plan = await app.prepare("acme", ["docs"])
        per_item_scope.note_left_out()
        with plan.counting():
            pass
        entry = per_item_scope.applied_entry()
    assert entry is not None and entry.left_out == 0


async def test_a_plan_marks_the_count_when_its_read_starts(world):
    """Fails when building the read's context marks the request before the read runs."""
    with per_item_scope.bound(_scope(per_item_scope.Items.NONE, counts=True)):
        plan = await app.prepare("acme", ["docs"])
        per_item_scope.note_left_out()  # another read of the request counts
        reading = plan.counting()
        before = per_item_scope.applied_entry()
        with reading:
            pass
        entry = per_item_scope.applied_entry()
    assert before is not None and before.left_out == 0
    assert entry is not None and entry.left_out is None


@pytest.mark.parametrize("state", ["failed", "unread"])
async def test_a_plan_that_follows_a_failed_or_unread_one_serves_no_copy_and_names_0_or_no_count(
    world, state
):
    """A read that continues an earlier read of its request whose plan failed or could
    not be read: its plan is failed and its check admits nothing. The count of what the
    per-item scope leaves out names no number where the scope leaves a source out, and
    0 where it leaves none out."""
    earlier = app.ReadPlan("acme", **{state: True})
    with per_item_scope.bound(_scope(per_item_scope.Items.ADMITTED, counts=True)):
        plan = await app.prepare("acme", ["docs"], counts_left_out=True)
        assert plan.marked and len(await plan.check([candidate()], chunks=True)) == 1
        plan.left_out_sources = {(MIRROR, "left-out"): "docs"}
        plan.follow([app.ReadPlan("acme"), earlier])
        with plan.counting():
            pass
        entry = per_item_scope.applied_entry()
        assert await plan.check([candidate()], chunks=True) == []
    assert plan.failed and not plan.unread
    assert entry is not None and entry.left_out is None
    with per_item_scope.bound(_scope(per_item_scope.Items.ADMITTED, counts=True)):
        plan = await app.prepare("acme", ["docs"], counts_left_out=True)
        assert plan.marked and not plan.left_out_sources
        plan.follow([earlier])
        with plan.counting():
            pass
        entry = per_item_scope.applied_entry()
    assert plan.failed and not plan.unread
    assert entry is not None and entry.left_out == 0


async def test_a_plan_that_follows_read_plans_or_reads_no_mirror_stays_as_prepared(world):
    """A plan that follows plans that were read serves and counts as prepared, and a
    plan that reads no mirror stays as prepared whatever the earlier plans' state."""
    with per_item_scope.bound(_scope(per_item_scope.Items.ADMITTED, counts=True)):
        plan = await app.prepare("acme", ["docs"], counts_left_out=True)
        plan.left_out_sources = {(MIRROR, "left-out"): "docs"}
        plan.follow([app.ReadPlan("acme"), app.ReadPlan("acme")])
        with plan.counting():
            pass
        entry = per_item_scope.applied_entry()
        assert len(await plan.check([candidate()], chunks=True)) == 1
    assert not (plan.failed or plan.unread)
    assert entry is not None and entry.left_out == 0
    unmarked = app.ReadPlan("acme")
    unmarked.follow([app.ReadPlan("acme", failed=True), app.ReadPlan("acme", unread=True)])
    assert not (unmarked.failed or unmarked.unread)


async def test_a_scope_that_admits_items_serves_the_copy(world):
    with per_item_scope.bound(_scope(per_item_scope.Items.ADMITTED, counts=False)):
        plan = await app.prepare("acme", ["docs"])
    assert plan.left_out_sources == {} and plan.marked
    assert len(await plan.check([candidate()], chunks=True)) == 1


async def test_a_scope_that_checks_rows_items_alone_checks_the_copy_and_marks_nothing(world):
    """Fails when the item check of a profile render at `own` flags the call as one that
    served a mirrored copy (`profile._checked_scope`): it reads the copy's list alone."""
    scope = per_item_scope.PerItemScope(
        per_item_scope.Items.ADMITTED, per_item_scope.Rows.OWN, checks_rows=True
    )
    with per_item_scope.bound(scope):
        plan = await app.prepare("acme", ["docs"], clamps=False)
        assert len(await plan.check([candidate()], chunks=True)) == 1
    assert plan.sources and not plan.marked and not world["bag"].mirror_marked


async def test_a_counts_check_beside_a_read_that_serves_documents_marks_nothing(world):
    """Fails when the item check of a count beside a pack that serves documents (the kept
    count of a pack sent `include_per_item: true`) flags the call as one that served a
    mirrored copy: the count serves none of the rows it checks."""
    recall = per_item_scope.PerItemScope(
        per_item_scope.Items.ADMITTED, per_item_scope.Rows.ADMITTED, counts=True
    )
    with per_item_scope.bound(recall), per_item_scope.checking_rows(serves=False):
        plan = await app.prepare("acme", ["docs"], clamps=False)
        assert len(await plan.check([candidate()], chunks=True)) == 1
    assert plan.sources and not plan.marked and not request_work.mirror_marked()


def _clamped(caller_kind: per_item_scope.CallerKind = "other") -> per_item_scope.PerItemScope:
    """A recall read's scope that asks for per-item content: the recall limit clamps it."""
    facts = per_item_scope.RequestFacts(op="context.pack", transport="mcp", caller_kind=caller_kind)
    return per_item_scope.resolve(per_item_scope.CensusClass.RECALL, True, facts)


def _limits(monkeypatch, stored) -> AsyncMock:
    read = (
        AsyncMock(return_value=stored)
        if isinstance(stored, dict)
        else AsyncMock(side_effect=stored)
    )
    monkeypatch.setattr(app.per_item_limits.namespaces_repo, "per_item_limits", read)
    monkeypatch.setattr(app.settings, "knowledge_recall_per_item_default", "any")
    return read


async def test_a_limit_that_refuses_the_caller_leaves_its_collection_out_and_names_itself(
    world, monkeypatch
):
    read = _limits(monkeypatch, {"docs": {"recall_per_item": "people", "bulk_per_item": ""}})
    with per_item_scope.bound(_clamped()):
        plan = await app.prepare("acme", ["docs"], counts_left_out=True)
        assert plan.sources == {} and plan.discovery_sources == {}
        assert plan.left_out_sources == {(MIRROR, SID): "docs"}
        assert await plan.check([candidate()], chunks=True) == []
        with plan.counting():
            admitted = await plan.check_left_out([candidate()], chunks=True)
        entry = per_item_scope.applied_entry()
    read.assert_awaited_once_with("acme", ["docs"])
    # The copy the reader may open is what a count would name.
    assert [item.namespace for item in admitted] == ["docs"]
    assert entry is not None and (entry.reason, entry.setting) == ("clamped", "recall_per_item")


@pytest.mark.parametrize(
    ("caller_kind", "stored", "default"),
    [
        ("people", {"recall_per_item": "people"}, "off"),
        ("other", {"recall_per_item": ""}, "any"),
        ("other", {}, "any"),
    ],
    ids=["people-admitted", "deployment-default", "no-row"],
)
async def test_a_limit_that_admits_the_caller_serves_the_copy(
    world, monkeypatch, caller_kind, stored, default
):
    _limits(monkeypatch, {"docs": stored} if stored else {})
    monkeypatch.setattr(app.settings, "knowledge_recall_per_item_default", default)
    with per_item_scope.bound(_clamped(caller_kind)):
        plan = await app.prepare("acme", ["docs"], counts_left_out=True)
        assert plan.left_out_sources == {} and plan.marked
        assert len(await plan.check([candidate()], chunks=True)) == 1
        with plan.counting():
            pass
        entry = per_item_scope.applied_entry()
    assert entry is not None and (entry.reason, entry.setting, entry.left_out) == (
        "left_out",
        None,
        0,
    )


async def test_the_deployment_default_binds_a_collection_that_sets_none(world, monkeypatch):
    _limits(monkeypatch, {"docs": {"recall_per_item": "", "bulk_per_item": ""}})
    monkeypatch.setattr(app.settings, "knowledge_recall_per_item_default", "off")
    with per_item_scope.bound(_clamped("people")):
        plan = await app.prepare("acme", ["docs"], counts_left_out=True)
    assert plan.sources == {} and plan.left_out_sources == {(MIRROR, SID): "docs"}


async def test_a_read_that_counts_nothing_drops_a_refused_collection_and_names_no_entry(
    world, monkeypatch
):
    """A plan prepared without the count (`memory.stack`'s, a repository's document
    search) serves a refused collection's copies to no one and binds none of its sources
    to count, so its answer is the same as under a limit that admits the caller: no
    entry. Fails when the clamp leaves sources for such a read to count."""
    _limits(monkeypatch, {"docs": {"recall_per_item": "off"}})
    with per_item_scope.bound(_clamped()):
        plan = await app.prepare("acme", ["docs"])
        assert plan.sources == plan.discovery_sources == plan.left_out_sources == {}
        assert await plan.check([candidate()], chunks=True) == []
        with plan.counting():
            pass
        assert per_item_scope.applied_entry() is None
        per_item_scope.note_left_out()  # another read of the request counts
        entry = per_item_scope.applied_entry()
    assert entry is not None and (entry.reason, entry.setting, entry.left_out) == (
        "left_out",
        None,
        0,
    )


async def test_a_clamp_answers_alike_whether_or_not_a_hidden_copy_matched(world, monkeypatch):
    """Decided by the collection's limit, never by the copies a query found."""
    _limits(monkeypatch, {"docs": {"recall_per_item": "off"}})
    world["doc"]["access_json"] = to_json(AccessList(emails=("other@example.com",)))
    entries = []
    for candidates in ([candidate()], []):
        with per_item_scope.bound(_clamped()):
            plan = await app.prepare("acme", ["docs"], counts_left_out=True)
            with plan.counting():
                assert await plan.check_left_out(candidates, chunks=True) == []
            entries.append(per_item_scope.applied_entry())
    assert entries[0] == entries[1]
    assert entries[0] is not None and (entries[0].setting, entries[0].left_out) == (
        "recall_per_item",
        0,
    )


async def test_a_dashboard_session_is_never_clamped(world, monkeypatch):
    read = _limits(monkeypatch, {"docs": {"recall_per_item": "off"}})
    with per_item_scope.bound(_clamped("dashboard")):
        plan = await app.prepare("acme", ["docs"])
    assert plan.left_out_sources == {} and plan.sources == {(MIRROR, SID): "docs"}
    read.assert_not_awaited()


async def test_a_failed_limits_read_serves_no_copy_and_names_no_count(world, monkeypatch):
    """Fails when a read that never learned which collections a limit refuses answers a
    count of 0, which would read as exact."""
    _limits(monkeypatch, RuntimeError("private row"))
    degradations.begin()
    with per_item_scope.bound(_clamped()):
        plan = await app.prepare("acme", ["docs"], counts_left_out=True)
        assert await plan.check([candidate()], chunks=True) == []
        with plan.counting():
            pass
        entry = per_item_scope.applied_entry()
    assert plan.unread and degradations.current() == ["knowledge: mirror_unread"]
    assert entry is not None and entry.left_out is None


async def test_a_refused_collections_stale_sources_are_dropped(world, monkeypatch):
    _limits(monkeypatch, {"docs": {"recall_per_item": "off"}})
    world["listings"].return_value[0]["started_at"] = NOW - timedelta(seconds=3601)
    with per_item_scope.bound(_clamped()):
        plan = await app.prepare("acme", ["docs"], keeps_stale=True)
    assert plan.stale_sources == {} and plan.sources == {}


async def test_a_request_reads_each_collections_limits_once(world, monkeypatch):
    """Every plan of a request takes its one read of a collection's limits, and the next
    request reads again, so a limit an administrator narrowed binds it. Fails when each
    plan reads the limits, or when a read outlives its request."""
    read = _limits(monkeypatch, {"docs": {"recall_per_item": "off"}})
    # Each request binds its own scope, as the transport does; a block a request binds
    # inside it (`per_item_scope.bound`) shares the request's read.
    per_item_scope.bind(_clamped())
    plans = await asyncio.gather(*(app.prepare("acme", ["docs"]) for _ in range(2)))
    plans.append(await app.prepare("acme", ["docs"]))
    assert read.await_count == 1
    assert all(plan.sources == {} for plan in plans)
    per_item_scope.bind(_clamped())
    await app.prepare("acme", ["docs"])
    assert read.await_count == 2


async def test_a_failed_limits_read_fails_every_plan_of_the_request(world, monkeypatch):
    read = _limits(monkeypatch, RuntimeError("private row"))
    degradations.begin()
    with per_item_scope.bound(_clamped()):
        plans = [await app.prepare("acme", ["docs"]) for _ in range(2)]
    read.assert_awaited_once()
    assert all(plan.unread for plan in plans)
    assert [await plan.check([candidate()], chunks=True) for plan in plans] == [[], []]


async def test_a_cancelled_plan_leaves_the_shared_limits_read_to_the_others(world, monkeypatch):
    """A plan cancelled while it waits on the request's read of a collection's limits (a
    section past its deadline) leaves that read running for every other plan. Fails when
    the cancel reaches the shared read, which then fails each later plan with
    `CancelledError`, past its fail-closed handler."""
    release = asyncio.Event()

    async def stored(org, collections):
        await release.wait()
        return {"docs": {"recall_per_item": "off"}}

    read = _limits(monkeypatch, stored)
    limits_for = app.per_item_limits.limits_for
    with per_item_scope.bound(_clamped()):
        first = asyncio.ensure_future(limits_for("acme", ["docs"]))
        second = asyncio.ensure_future(limits_for("acme", ["docs"]))
        await asyncio.sleep(0)
        first.cancel()
        release.set()
        assert (await second)["docs"]["recall_per_item"] == "off"
        assert first.cancelled() and read.await_count == 1


async def test_a_read_no_plan_awaits_any_more_fails_unlogged(monkeypatch):
    """A request's read of a collection's limits whose every plan was cancelled while it
    waited, and that fails after, leaves no failure for the loop to log as never
    retrieved. Fails when only `asyncio.shield` watches the read: it stops once its
    awaiter is cancelled."""
    release = asyncio.Event()

    async def stored(org, collections):
        await release.wait()
        raise RuntimeError("private row")

    _limits(monkeypatch, stored)
    loop = asyncio.get_running_loop()
    previous, reported = loop.get_exception_handler(), []
    loop.set_exception_handler(lambda _loop, context: reported.append(context))
    try:
        with per_item_scope.bound(_clamped()):
            plan = asyncio.ensure_future(app.per_item_limits.limits_for("acme", ["docs"]))
            await asyncio.sleep(0)
            plan.cancel()
            with pytest.raises(asyncio.CancelledError):
                await plan
            reads = list(per_item_scope.limits_read().values())
            release.set()
            await asyncio.wait(reads)
        # The cancelled plan's frame holds the read too.
        del plan, reads
        gc.collect()
    finally:
        loop.set_exception_handler(previous)
    assert reported == []


def _member_row(group: str, **changes):
    return {
        "namespace": MIRROR,
        "source_id": SID,
        "group": group,
        "members": [] if group == "" else ["lee@example.com"],
        "read_at": NOW,
        "deleted": False,
        **changes,
    }


async def test_one_statement_reads_the_listed_groups_with_the_sources_over_cap_row(world):
    world["doc"]["access_json"] = to_json(AccessList(groups=("team@example.com",)))
    world["groups"].return_value = [_member_row("team@example.com")]
    plan = await app.prepare("acme", ["docs"])
    assert len(await plan.check([candidate()], chunks=True)) == 1
    (call,) = world["groups"].await_args_list
    org, asked, emails = call.args
    assert (org, emails) == ("acme", frozenset({"lee@example.com"}))
    assert asked == [(MIRROR, SID, ""), (MIRROR, SID, "team@example.com")]


@pytest.mark.parametrize(
    "cap",
    [
        {"holds": True},
        {"everyone": True},
        # A stale over-cap row leaves every group of its source stale.
        {"holds": False, "read_at": NOW - timedelta(seconds=3601)},
    ],
)
async def test_an_over_cap_row_drops_group_admission_and_keeps_named_entries(world, cap):
    world["doc"]["access_json"] = to_json(AccessList(groups=("team@example.com",)))
    world["groups"].return_value = [_member_row("team@example.com"), _member_row("", **cap)]
    plan = await app.prepare("acme", ["docs"])
    assert await plan.check([candidate()], chunks=True) == []
    world["doc"]["access_json"] = to_json(
        AccessList(groups=("team@example.com",), emails=("lee@example.com",))
    )
    assert len(await plan.check([candidate()], chunks=True)) == 1


@pytest.mark.parametrize(("capped", "counted"), [(False, {"acl_stale": 1}), (True, {})])
async def test_a_stale_over_cap_row_counts_a_members_copy_stale_unless_it_names_them(
    world, capped, counted
):
    """Fails when an over-cap row past the bound that names nobody keeps a group-listed
    copy out of its member's `acl_stale` count, or serves it, or when one that names the
    member counts the copy stale rather than holding it for the cap."""
    world["doc"]["access_json"] = to_json(AccessList(groups=("team@example.com",)))
    stale = NOW - timedelta(seconds=3601)
    world["groups"].return_value = [
        _member_row("team@example.com"),
        _member_row("", holds=capped, read_at=stale),
    ]
    with coverage_tally.collect() as tally:
        plan = await app.prepare("acme", ["docs"], keeps_stale=True)
        assert await plan.check([candidate()], chunks=True) == []
    assert tally.counts() == counted and not plan.failed


@pytest.mark.parametrize(
    "cap",
    [None, {"holds": False}, {"holds": True, "deleted": True}, {"everyone": True, "deleted": True}],
)
async def test_no_live_over_cap_row_naming_the_reader_caps_nothing(world, cap):
    world["doc"]["access_json"] = to_json(AccessList(groups=("team@example.com",)))
    rows = [_member_row("team@example.com")]
    if cap is not None:
        rows.append(_member_row("", **cap))
    world["groups"].return_value = rows
    plan = await app.prepare("acme", ["docs"])
    assert len(await plan.check([candidate()], chunks=True)) == 1


async def test_the_membership_statement_answers_whether_a_row_names_the_reader_and_no_member():
    """Fails when the group read moves a row's members out of ClickHouse, compares them
    with the reader's emails other than trimmed and lower-cased, or does not say whether
    an over-cap row names every reader."""
    from server.knowledge.store import source_access as store

    sent = []
    row = {
        "namespace": MIRROR,
        "source_id": SID,
        "group": "",
        "read_at": NOW,
        "deleted": False,
        "holds": 1,
        "everyone": 0,
    }

    class _Ch:
        async def query_all(self, sql, params=None, **_k):
            sent.append((sql, params))
            return [row]

    rows = await store.group_members(
        "acme", [(MIRROR, SID, "")], frozenset({"lee@example.com"}), ch=_Ch()
    )
    ((sql, params),) = sent
    # The selected columns: the members are read only inside the two tests.
    assert sql.startswith(
        "SELECT namespace, source_id, `group`, read_at, deleted, "
        "arrayExists(m -> lowerUTF8(trimBoth(m)) IN {emails:Array(String)}, members) AS holds, "
        "`group` = {cap_group:String} AND has(members, {all:String}) AS everyone FROM "
    )
    assert params["emails"] == ["lee@example.com"] and params["all"] == "*"
    assert params["cap_group"] == CAP_GROUP
    assert rows == [row]
