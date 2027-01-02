"""A source assigned to a worker subject with mirrored access: it is offered once every
live process stores access lists, its turn names its access and bound, each upload
carries its list and is stored in the namespace's mirror, and `stored` lists the mirror
copies with the time each list was read. The registry, the lease table, the mirrors and
the documents are in memory."""

from __future__ import annotations

import asyncio
import contextlib
import json
import time
from collections.abc import AsyncIterator
from datetime import timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from server.core import instances
from server.core.errors import BackendUnavailableError, ModelEndpointInsecure
from server.knowledge.app import mirrors
from server.knowledge.app import source_worker_turns as turns
from server.knowledge.domain import access_list
from server.knowledge.domain.assigned_source import assigned_uri
from server.knowledge.domain.sources import (
    ACCESS_LISTS_MIGRATION,
    MIRRORED_ACCESS,
    mirror_uri_suffix,
)
from server.settings import settings
from tests.unit import test_source_worker_ops as ops
from tests.unit.source_claims_fake import claims as claims  # the fixture
from tests.unit.test_source_worker_ops import library as library  # the fixture
from tests.unit.test_source_worker_ops import world as world  # the fixture

MIRROR = "acl-0123456789abcdef01234567"
# The real fleet gates, kept before the world fixture replaces them with its fakes.
_REAL_FLEET_STATE = instances.fleet_state
_REAL_FLEET_STATE_CACHED = instances.fleet_state_cached


class _Mirrors:
    """The namespace's mirror, made by the first upload that carries a list, and the
    spend each mirrored write filed under it."""

    def __init__(self) -> None:
        self.live = ""
        self.made = 0
        self.billed: list[tuple[str, str, str, str]] = []


@pytest.fixture
def mirror(monkeypatch: pytest.MonkeyPatch, world: ops._World) -> _Mirrors:
    fake = _Mirrors()

    async def live_mirror(org: str, namespace: str) -> str:
        return fake.live

    async def ensure_mirror(org: str, namespace: str, *, still_current: Any) -> str:
        if not fake.live:
            await still_current()
            fake.live, fake.made = MIRROR, fake.made + 1
        return fake.live

    @contextlib.asynccontextmanager
    async def mirror_costs(
        org: str, home: str, worker: str, *, source_id: str
    ) -> AsyncIterator[None]:
        fake.billed.append((org, home, worker, source_id))
        yield

    monkeypatch.setattr(mirrors, "live_mirror", live_mirror)
    monkeypatch.setattr(mirrors, "ensure_mirror", ensure_mirror)
    monkeypatch.setattr(turns.private_sync, "mirror_costs", mirror_costs)
    world.fleet.add(ACCESS_LISTS_MIGRATION)
    return fake


def _list(age: timedelta = timedelta(minutes=1), **fields: Any) -> dict[str, Any]:
    checked = (ops.START - age).isoformat()
    return {"emails": ["ann@example.com"], "checked_at": checked, **fields}


def _mirrored(world: ops._World, bound: int = 7200) -> Any:
    return world.assign(access=MIRRORED_ACCESS, permission_lag_bound_s=bound)


def test_a_mirrored_source_waits_for_every_process_to_store_lists(world: ops._World) -> None:
    """Fails when a mirrored source is offered, or counted as waiting for a person,
    while a process that drops lists may run, or when the claim names `access_lists`
    before every process stores them."""
    world.assign("guide")
    _mirrored(world)
    answer = ops._claim()
    assert answer.status == "claimed" and answer.source.name == "guide"
    assert answer.source.access == "namespace" and answer.source.permission_lag_bound_s == 0
    assert "access_lists" not in answer.server_features
    assert ops._claim().status == "none"  # `guide` is held; `notes` is not offered
    assert ops._claim().attention == []


def test_the_claim_names_the_access_its_bound_and_a_full_listing(
    world: ops._World, mirror: _Mirrors
) -> None:
    """Fails when a mirrored turn does not say who reads its copies, how long a list is
    trusted, or asks for less than every document: each list must be read again."""
    _mirrored(world)
    answer = ops._claim()
    assert answer.status == "claimed"
    assert answer.source.access == MIRRORED_ACCESS
    assert answer.source.permission_lag_bound_s == 7200
    assert answer.source.full is True
    assert answer.server_features == [
        "budget_reservations",
        "contract_v2",
        "put_dates",
        "contract_declared",
        "link_patterns",
        "put_batch",
        "push_contract",
        "api_version_hold",
        "partitions",
        "access_lists",
    ]


def test_an_upload_without_a_usable_list_stores_nothing(
    world: ops._World,
    library: ops._Library,
    mirror: _Mirrors,
    claims: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a mirrored source stores a copy without a list, with too many entries
    or with a list read ahead of the server's clock, or makes a mirror for one."""
    _mirrored(world)
    claim = ops._claim().claim
    writes = library.writes
    absent = ops._put(claim)
    assert (absent.status, absent.reason) == ("access_missing", "absent")
    monkeypatch.setattr(settings, "knowledge_source_acl_max_entries", 1)
    many = ops._put(claim, ops._upload(access=_list(groups=["eng@example.com"])))
    assert (many.status, many.reason) == ("access_missing", "too_many_entries")
    ahead = ops._put(claim, ops._upload(access=_list(age=-timedelta(minutes=10))))
    assert (ahead.status, ahead.reason) == ("access_missing", "checked_at")
    assert library.writes == writes and mirror.made == 0


def test_a_first_upload_whose_mirror_latch_cannot_be_set_answers_503(
    world: ops._World,
    library: ops._Library,
    claims: Any,
    monkeypatch: pytest.MonkeyPatch,
    mirror_latch_world: Any,
) -> None:
    """Fails when a mirrored source's first upload makes the namespace's mirror, or stores
    a copy, while the deployment's mirror latch cannot be set, or answers that as a 500
    rather than a 503 a resend may pass."""
    from server.core import leases

    made: list[str] = []

    async def no_mirror(*a: Any, **kw: Any) -> dict[str, str]:
        return {}

    async def add_mirror(org: str, namespace: str, mirror: str, **kw: Any) -> None:
        made.append(mirror)

    @contextlib.asynccontextmanager
    async def holding(name: str, **kw: Any) -> AsyncIterator[bool]:
        yield True

    monkeypatch.setattr(mirrors, "mirrors_of", no_mirror)
    monkeypatch.setattr(mirrors, "add_mirror", add_mirror)
    monkeypatch.setattr(leases, "holding", holding)
    world.fleet.add(ACCESS_LISTS_MIGRATION)
    mirror_latch_world.fault = "wrong_engine"
    _mirrored(world)
    claim = ops._claim().claim
    writes = library.writes
    with pytest.raises(BackendUnavailableError) as refused:
        ops._put(claim, ops._upload(access=_list()))
    assert (refused.value.status_code, refused.value.extra["retry_after_s"]) == (503, 5)
    assert library.writes == writes and made == [] and not mirror_latch_world.enabled


def test_an_upload_into_a_live_mirror_sets_the_latch_before_it_writes(
    world: ops._World, library: ops._Library, mirror: _Mirrors, mirror_latch_world: Any
) -> None:
    """Fails when an upload into a mirror the namespace already has (one a build that sets
    no latch made, or whose latch a restore took back) stores its copy without setting the
    deployment's mirror latch first, or stores it when the latch cannot be set."""
    mirror.live = MIRROR
    _mirrored(world)
    claim = ops._claim().claim
    writes = library.writes
    mirror_latch_world.fault = "wrong_engine"
    with pytest.raises(BackendUnavailableError) as refused:
        ops._put(claim, ops._upload(access=_list()))
    assert (refused.value.status_code, refused.value.extra["retry_after_s"]) == (503, 5)
    assert library.writes == writes and not mirror_latch_world.enabled
    mirror_latch_world.fault = ""
    assert ops._put(claim, ops._upload(access=_list())).status == "stored"
    assert mirror_latch_world.enabled and mirror.made == 0


def test_a_whole_upload_with_a_list_past_the_bound_is_counted_and_a_refused_one_is_not(
    world: ops._World,
    library: ops._Library,
    mirror: _Mirrors,
    claims: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when an upload sent with a list already past the source's bound is stored
    without being counted `acl_stale`, or when one its payload check refuses is counted."""
    counted: list[tuple[str, int]] = []
    monkeypatch.setattr(
        turns.metrics, "record_access_withheld", lambda reason, n: counted.append((reason, n))
    )
    _mirrored(world, bound=7200)
    claim = ops._claim().claim
    stale = ops._upload(access=_list(age=timedelta(hours=3)))
    ops._refused(lambda: ops._put(claim, {**stale, "text_sha256": "0" * 64}), "VALIDATION_FAILED")
    assert counted == []
    assert ops._put(claim, stale).status == "stored"
    assert counted == [("acl_stale", 1)]


def test_a_list_sent_to_a_namespace_source_is_refused(
    world: ops._World, library: ops._Library, claims: Any
) -> None:
    """Fails when a list beside an upload to a source every reader of its namespace
    reads is stored, ignored, or refused without naming the field."""
    world.assign()
    claim = ops._claim().claim
    refused = ops._refused(
        lambda: ops._put(claim, ops._upload(access=_list())), "VALIDATION_FAILED"
    )
    detail = refused.to_detail()
    assert (detail["field"], detail["reason"]) == ("access", "namespace_source")
    assert "ann@example.com" not in json.dumps(detail)
    assert library.docs == {}


def test_an_upload_is_stored_in_the_mirror_with_its_list(
    world: ops._World, library: ops._Library, mirror: _Mirrors, claims: Any
) -> None:
    """Fails when a mirrored copy lands in the namespace, at an address without the
    source's mark, without its list, or outside the mirror's own spend."""
    src = _mirrored(world)
    claim = ops._claim().claim
    put = ops._put(claim, ops._upload(access=_list()))
    uri = assigned_uri(src.source_id, "page-1") + mirror_uri_suffix(src.source_id)
    assert (put.status, put.source_uri) == ("stored", uri)
    row = library.docs[uri]
    assert row["namespace"] == MIRROR and mirror.made == 1
    stored = access_list.from_json(row["access_json"])
    assert stored.emails == ("ann@example.com",)
    assert stored.checked_at == (ops.START - timedelta(minutes=1)).isoformat()
    assert f"source-id:{src.source_id}" in row["tags"]
    assert (ops.ORG, MIRROR, "source_worker", src.source_id) in mirror.billed
    assert assigned_uri(src.source_id, "page-1") not in library.docs


def test_a_mirrored_upload_whose_embedding_call_was_not_sent_raises_that_error(
    world: ops._World, library: ops._Library, mirror: _Mirrors, claims: Any
) -> None:
    """Fails when a mirrored source's put whose embedding call was not sent, for an
    endpoint the mirror's posture refuses, answers `over_budget` or stores a copy: the
    put raises MODEL_ENDPOINT_INSECURE."""
    _mirrored(world)
    claim = ops._claim().claim

    def held() -> None:
        raise ModelEndpointInsecure("the embedding endpoint is plain HTTP", hold_s=300.0)

    library.embedder.during = held
    ops._refused(lambda: ops._put(claim, ops._upload(access=_list())), "MODEL_ENDPOINT_INSECURE")
    assert library.embedder.calls == 1 and library.docs == {} and library.audits == []


def test_an_unchanged_upload_rewrites_only_a_changed_or_aging_list(
    world: ops._World, library: ops._Library, mirror: _Mirrors, claims: Any
) -> None:
    """Fails when the same list at the same revision writes again, or a list that names
    other readers, or one past half the bound, is left on the copy: a reader would be
    judged by a list the upstream no longer holds."""
    # A bound shorter than the turn lease, so half of it passes inside one turn.
    src = _mirrored(world, bound=ops.BOUND)
    claim = ops._claim().claim
    uri = assigned_uri(src.source_id, "page-1") + mirror_uri_suffix(src.source_id)
    assert ops._put(claim, ops._upload(access=_list())).status == "stored"
    writes = library.writes
    assert ops._put(claim, ops._upload(access=_list())).status == "unchanged"
    assert library.writes == writes
    narrowed = ops._put(claim, ops._upload(access=_list(emails=["bob@example.com"])))
    assert narrowed.status == "unchanged" and library.writes == writes + 1
    assert access_list.from_json(library.docs[uri]["access_json"]).emails == ("bob@example.com",)
    # The same list read again past half the bound: the copy takes the new time.
    world.tick(ops.BOUND // 2 + 60)
    again = _list(age=timedelta(seconds=0), emails=["bob@example.com"])
    again["checked_at"] = world.now.isoformat()
    assert ops._put(claim, ops._upload(access=again)).status == "unchanged"
    assert library.writes == writes + 2
    assert access_list.from_json(library.docs[uri]["access_json"]).checked_at == (
        world.now.isoformat()
    )


def test_a_lists_class_is_stored_once_every_process_reads_it(
    world: ops._World, library: ops._Library, mirror: _Mirrors, claims: Any
) -> None:
    """Fails when a class reaches a stored list before every live process reads one, so an
    older build reads the copy's list as unread, or is not stored after: the next upload
    of the same document rewrites the list alone. The claim names `discoverability` only
    then."""
    src = _mirrored(world)
    first = ops._claim()
    claim = first.claim
    assert "discoverability" not in first.server_features
    uri = assigned_uri(src.source_id, "page-1") + mirror_uri_suffix(src.source_id)
    classed = _list(discoverability="link")
    assert ops._put(claim, ops._upload(access=classed)).status == "stored"
    assert access_list.from_json(library.docs[uri]["access_json"]).discoverability == ""
    writes = library.writes
    world.fleet.add(access_list.DISCOVERABILITY_MIGRATION)
    # The claim tells a worker the class is read: an older build refuses the key.
    assert ops._claim().server_features == [
        "budget_reservations",
        "contract_v2",
        "put_dates",
        "contract_declared",
        "link_patterns",
        "put_batch",
        "push_contract",
        "api_version_hold",
        "partitions",
        "access_lists",
        "discoverability",
    ]
    assert ops._put(claim, ops._upload(access=classed)).status == "unchanged"
    assert library.writes == writes + 1
    stored = access_list.from_json(library.docs[uri]["access_json"])
    assert (stored.discoverability, stored.emails) == ("link", ("ann@example.com",))


def test_stored_lists_the_mirror_copies_with_each_lists_time(
    world: ops._World, library: ops._Library, mirror: _Mirrors, claims: Any
) -> None:
    """Fails when `stored` of a mirrored source reads the namespace, names a cursor with
    the mirror's mark, or leaves out when each copy's list was read."""
    src = _mirrored(world)
    claim = ops._claim().claim
    assert ops._stored(claim).items == []  # before the first upload: no mirror, no copy
    for page in ("page-1", "page-2"):
        assert ops._put(claim, ops._upload(page, access=_list())).status == "stored"
    first = ops._stored(claim, limit=1)
    assert [item.document_id for item in first.items] == [
        min(("page-1", "page-2"), key=lambda d: assigned_uri(src.source_id, d))
    ]
    assert first.items[0].access_checked_at == (ops.START - timedelta(minutes=1)).isoformat()
    assert len(first.next) == 64
    rest = ops._stored(claim, after=first.next)
    assert len(rest.items) == 1 and rest.next == ""
    named = ops._stored(claim, document_ids=["page-2"])
    assert [item.document_id for item in named.items] == ["page-2"]


def test_a_mirrored_sources_copies_are_withheld_by_its_list_bound_and_never_counted(
    world: ops._World,
) -> None:
    """Fails when a mirrored source's list entry counts its copies, or says they are
    withheld at another time than the last verified turn plus the source's bound, which
    no list outlives."""
    from server.knowledge.app import sources

    src = _mirrored(world, bound=7200)
    detail = {"verified_at": ops.START.isoformat()}
    late = ops.START + timedelta(hours=3)
    shown = sources._assigned_sync(src, detail, late)
    withheld_at = (ops.START + timedelta(seconds=7200)).replace(microsecond=0)
    assert shown.copies_withheld_at == withheld_at.isoformat()
    assert shown.copies_withheld is None
    assert shown.copies_delete_at > shown.copies_withheld_at


def test_a_mirrored_sync_block_shows_no_count_of_its_copies(world: ops._World) -> None:
    """Fails when every reader of the namespace is shown how many documents a mirrored
    source listed, uploaded, retired, refused, failed or holds, or how many of their links
    and facet values were not stored: each copy is for the readers its list admits, as a
    native mirrored source's counts are shown to none."""
    from server.knowledge.app import sources

    src = _mirrored(world)
    counts = {
        "listed": 7,
        "uploaded": 5,
        "too_large": 1,
        "links_invalid": 1,
        "links_capped": 4,
        "links_refused": {"relation_unknown": 2},
        "facets_dropped": 3,
    }
    detail = {
        "verified_at": ops.START.isoformat(),
        "counts": counts,
        "retired": 2,
        "absent_held": 3,
        "copies": 9,
        "reader_stats": {"pages": 4},
        "failed_reasons": {"timeout": 2},
    }
    shown = sources._assigned_sync(src, detail, ops.START)
    assert (shown.documents_seen, shown.changed, shown.removed) == (0, 0, 0)
    assert (shown.unconverted, shown.unconverted_reasons) == (0, {})
    assert (shown.absent_held, shown.copies, shown.reader_stats) == (0, 0, {})
    assert (shown.links_invalid, shown.links_capped, shown.links_refused) == (0, 0, {})
    assert shown.facets_dropped == 0
    assert shown.failed_reasons == {}
    plain = sources._assigned_sync(world.assign("guide"), detail, ops.START)
    assert (plain.documents_seen, plain.changed, plain.removed) == (7, 5, 2)
    assert (plain.links_invalid, plain.links_capped, plain.links_refused) == (
        1,
        4,
        {"relation_unknown": 2},
    )
    assert plain.facets_dropped == 3
    assert plain.failed_reasons == {"timeout": 2}


def test_a_bound_left_out_outlives_the_turn_that_reads_each_list_again(
    world: ops._World, mirror: _Mirrors, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a mirrored source assigned without a bound trusts a list for less than
    twice the sync interval: each list would expire before the next turn reads it, and
    its copy would be withheld between turns. The ceiling still bounds it."""
    from server.knowledge.domain.assigned_source import assigned_bound_s, default_bound_s

    monkeypatch.setattr(settings, "knowledge_source_sync_interval_seconds", 3600)
    monkeypatch.setattr(settings, "knowledge_source_acl_stale_seconds", 3600)
    src = world.assign(access=MIRRORED_ACCESS)
    assert default_bound_s() == 7200
    assert ops._claim().source.permission_lag_bound_s == 7200
    config = turns.decode_assigned_source(src)[0]
    monkeypatch.setattr(settings, "knowledge_source_permission_lag_max_seconds", 5400)
    assert default_bound_s() == assigned_bound_s(config) == 5400


def test_the_fleet_is_read_once_for_the_claims_and_capabilities_of_a_period(
    world: ops._World, mirror: _Mirrors, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when every claim, or every ops.capabilities call, reads the live fleet
    again: each asks whether every process stores access lists, which a process reads
    once per cache period."""
    import asyncio

    from server.insights.api.models_ops import OpsCapabilitiesInput
    from server.insights.app.ops import handle_ops_capabilities

    reads: list[Any] = []

    async def fleet_schema_version(ch: Any) -> int:
        reads.append(ch)
        return instances.schema_version()

    monkeypatch.setattr(instances, "fleet_state", _REAL_FLEET_STATE)
    monkeypatch.setattr(instances, "fleet_state_cached", _REAL_FLEET_STATE_CACHED)
    monkeypatch.setattr(instances, "fleet_schema_version", fleet_schema_version)
    monkeypatch.setattr(settings, "knowledge_mirrored_sources_enabled", True)
    _mirrored(world)
    assert ops._claim().status == "claimed"
    caps = asyncio.run(handle_ops_capabilities(OpsCapabilitiesInput()))
    assert (caps.access_lists, caps.mirrored_sources) == ("enforced", True)
    read = len(reads)
    assert read
    assert ops._claim().status == "none"
    caps = asyncio.run(handle_ops_capabilities(OpsCapabilitiesInput()))
    assert (caps.access_lists, caps.mirrored_sources) == ("enforced", True)
    assert len(reads) == read
    # With mirrored sources off a new mirrored assignment is refused, whatever the fleet.
    monkeypatch.setattr(settings, "knowledge_mirrored_sources_enabled", False)
    caps = asyncio.run(handle_ops_capabilities(OpsCapabilitiesInput()))
    assert (caps.access_lists, caps.mirrored_sources) == ("enforced", False)


def test_the_namespaces_keep_out_holds_a_mirrored_upload(
    world: ops._World,
    library: ops._Library,
    mirror: _Mirrors,
    claims: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the keep-out of a mirrored source's upload is read from the mirror,
    where no erasure writes an entry, or under the copy's mirror address: an erasure
    that removed the document from the namespace whole would see its words stored again
    beside a list."""
    from server.erasure.app import speaker_entries
    from server.knowledge.app.removal_audit import address_sha256
    from tests.unit import test_keep_out_content as kept

    src = _mirrored(world)
    address = assigned_uri(src.source_id, "page-1")
    entry = kept._worker_entry(src, "page-1")
    reads: list[tuple[str, str]] = []

    async def erased_whole_at(org: str, ns: str, at: str) -> tuple[Any, ...]:
        reads.append((ns, at))
        return (entry,) if at in entry.added else ()

    monkeypatch.setattr(speaker_entries, "erased_whole_at", erased_whole_at)
    claim = ops._claim().claim
    named = ops._upload(revision="r2", text="Questions go to ana@acme.com", access=_list())
    put = ops._put(claim, named)
    assert put.status == "unchanged"
    assert put.source_uri == address + mirror_uri_suffix(src.source_id)
    assert reads == [(ops.HOME, address_sha256(address))]
    assert library.docs == {}


def test_a_mirrored_assignments_retirement_outlives_a_sync_turn(
    world: ops._World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the entry of a mirrored assignment's removal is cleared as soon as its
    mirror holds no copy: an upload in flight at the removal, a request of its own that
    the turn's lease does not hold, can land after the retirement, and nothing would
    retire it. A native mirrored source's entry, whose writes the sync turn holds,
    clears at once."""
    import asyncio
    import dataclasses

    from server.knowledge.app import source_retirements as retirements
    from server.knowledge.store import source_retirements as queue

    src = dataclasses.replace(_mirrored(world), active=False, pending_delete=True)
    item = queue.Retirement(
        ops.ORG,
        ops.HOME,
        src.name,
        src.source_id,
        src.kind,
        MIRROR,
        queued_at=ops.START.isoformat(),
    )
    now = [ops.START + timedelta(seconds=1)]

    async def nothing(*_: Any, **__: Any) -> int:
        return 0

    monkeypatch.setattr(retirements, "store", SimpleNamespace(count_documents=nothing))
    monkeypatch.setattr(retirements.documents, "publications_owed", nothing)
    monkeypatch.setattr(retirements, "utc_now", lambda: now[0])
    assert not asyncio.run(retirements._settled(item, src))
    assert asyncio.run(retirements._settled(item, None))
    turn = settings.knowledge_source_sync_max_pass_seconds + retirements.CLEAR_MARGIN_SECONDS
    now[0] = ops.START + timedelta(seconds=turn + 1)
    assert asyncio.run(retirements._settled(item, src))


class _Upkeep:
    """The mirror upkeeps a turn ran, each with whether the turn lease was held and the
    seconds left until the lease lapses, and the work each last commit left beside it."""

    def __init__(self, world: ops._World, monkeypatch: pytest.MonkeyPatch) -> None:
        self.kept: list[tuple[str, str, str, bool]] = []
        self.left_s: list[float] = []
        self.beside: list[Any] = []

        async def upkeep(org: str, home: str, source_id: str, *, lapses_at: float) -> None:
            self.kept.append((org, home, source_id, bool(world.leases)))
            self.left_s.append(lapses_at - time.monotonic())

        monkeypatch.setattr(turns.mirror_access_sets, "upkeep", upkeep)
        monkeypatch.setattr(
            turns, "create_deferred_task", lambda work, **_: self.beside.append(work)
        )


def test_a_turns_last_commit_keeps_its_mirrors_sets_under_its_lease(
    world: ops._World, mirror: _Mirrors, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the last commit of a mirrored turn leaves its mirror's access sets
    unkept, so copies its uploads left in set 0 or in an old set stay there; when it
    gives the turn's lease up before their upkeep ends, so a new turn's moves could run
    beside the audit's, or keeps it after; when the upkeep is not told when that lease,
    never renewed, lapses; when a commit before the last, or a source whose namespace
    has no mirror, runs it; or when the commit waits for it."""
    ran = _Upkeep(world, monkeypatch)
    src = _mirrored(world)
    claim = ops._claim().claim
    ops._done(claim)  # no mirror yet: the source holds no copy
    assert ran.beside == [] and world.leases == {}

    mirror.live = MIRROR
    world.tick(ops.INTERVAL)
    claim = ops._claim().claim
    ops._commit(claim, 1)
    assert ran.beside == []
    world.tick(100)
    ops._done(claim, 2)
    # The commit answers first; the lease stays with the turn for the upkeep beside it.
    [work] = ran.beside
    assert ran.kept == [] and world.leases
    asyncio.run(work)
    assert ran.kept == [(ops.ORG, MIRROR, src.source_id, True)] and world.leases == {}
    [left_s] = ran.left_s
    assert left_s == pytest.approx(settings.knowledge_source_sync_max_pass_seconds - 100, abs=5)


def test_a_retried_last_commit_leaves_the_lease_to_the_upkeep(
    world: ops._World, mirror: _Mirrors, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a retry of a mirrored turn's last commit, whose answer was lost, gives
    the turn's lease up while the upkeep the first one started still runs under it, so
    a new turn's moves could run beside the audit's, or starts an upkeep of its own."""
    ran = _Upkeep(world, monkeypatch)
    _mirrored(world)
    mirror.live = MIRROR
    claim = ops._claim().claim
    ops._done(claim)
    [work] = ran.beside
    assert ops._done(claim).status == "ok"
    assert world.leases and len(ran.beside) == 1
    asyncio.run(work)
    assert len(ran.kept) == 1 and world.leases == {}
    # A retry after the upkeep gave the lease up is still answered.
    assert ops._done(claim).status == "ok" and world.leases == {}


@pytest.mark.parametrize("cut", ["leaving the sources lease", "recording the pass"])
def test_a_cancelled_last_commit_leaves_no_lease_without_its_upkeep(
    world: ops._World, mirror: _Mirrors, monkeypatch: pytest.MonkeyPatch, cut: str
) -> None:
    """Fails when a mirrored turn's last commit, cancelled after it kept the turn's lease
    for the upkeep, leaves that lease held with no upkeep to give it up, so the source's
    next turn waits out its TTL: one cut before the upkeep starts gives it up itself, and
    one cut after leaves it to the upkeep, which gives it up when it ends."""
    ran = _Upkeep(world, monkeypatch)
    _mirrored(world)
    mirror.live = MIRROR
    claim = ops._claim().claim
    if cut == "leaving the sources lease":
        held = ops.source_ops.sources_lease

        @contextlib.asynccontextmanager
        async def cancelled_on_exit(org: str, namespace: str, **kw: Any) -> AsyncIterator[None]:
            async with held(org, namespace, **kw):
                yield
            raise asyncio.CancelledError

        monkeypatch.setattr(ops.source_ops, "sources_lease", cancelled_on_exit)
    else:

        async def cancelled(*_a: Any, **_k: Any) -> None:
            raise asyncio.CancelledError

        monkeypatch.setattr(turns.source_passes, "record", cancelled)

    with pytest.raises(asyncio.CancelledError):
        ops._done(claim)
    if cut == "leaving the sources lease":
        assert ran.beside == [] and world.leases == {}
    else:
        [work] = ran.beside
        assert world.leases
        asyncio.run(work)
        assert len(ran.kept) == 1 and world.leases == {}


def _booked(call: Any) -> tuple[Any, bool, dict[str, str]]:
    """`call()`'s answer inside a request, whether the request is marked, and what its
    ledger row books to."""
    from server.core import request_work, source_context
    from tests.unit.principals import acting_as

    async def run() -> tuple[Any, bool, dict[str, str]]:
        request_work.begin()
        with acting_as(ops._worker()):
            answer = await call()
        return answer, request_work.mirror_marked(), source_context.ledger_args()

    return asyncio.run(run())


@pytest.mark.parametrize("mirrored", [True, False], ids=["mirrored", "namespace"])
def test_each_call_of_a_mirrored_source_s_turn_is_marked(
    world: ops._World, library: ops._Library, mirror: _Mirrors, claims: Any, mirrored: bool
) -> None:
    """Fails when a call that proves a turn of a mirrored source, whose copies each list
    lets only some readers read, is left unmarked, so every reader of the namespace's
    spend reads its row, with its timing and reads of the mirror; an upload refused before
    it reaches the mirror included. A namespace source's calls stay unmarked; every call
    books to the source whose turn it proved."""
    from server.knowledge.api.models_source_worker import (
        KnowledgeSourceWorkerClaimInput,
        KnowledgeSourceWorkerCommitInput,
        KnowledgeSourceWorkerPutInput,
        KnowledgeSourceWorkerRenewInput,
        KnowledgeSourceWorkerStoredInput,
    )

    src = _mirrored(world) if mirrored else world.assign()
    org, ns, name = ops.ORG, ops.HOME, src.name
    claimed, marked, args = _booked(
        lambda: turns.handle_knowledge_source_worker_claim(
            KnowledgeSourceWorkerClaimInput(
                org=ops.ORG, readers=["pages"], profile_digests=[ops.DIGEST]
            )
        )
    )
    assert claimed.status == "claimed"
    assert (marked, args) == (mirrored, {"source_id": src.source_id})
    calls = {
        "stored": lambda: turns.handle_knowledge_source_worker_stored(
            KnowledgeSourceWorkerStoredInput(org=org, namespace=ns, name=name, claim=claimed.claim)
        ),
        # With no list, a mirrored source's upload is refused before its mirror is made.
        "put": lambda: turns.handle_knowledge_source_worker_put(
            KnowledgeSourceWorkerPutInput.model_validate(
                {"org": org, "namespace": ns, "name": name, "claim": claimed.claim, **ops._upload()}
            )
        ),
        "renew": lambda: turns.handle_knowledge_source_worker_renew(
            KnowledgeSourceWorkerRenewInput(
                org=org, namespace=ns, name=name, claim=claimed.claim, budget_want_rps=1.0
            )
        ),
        "commit": lambda: turns.handle_knowledge_source_worker_commit(
            KnowledgeSourceWorkerCommitInput(
                org=org, namespace=ns, name=name, claim=claimed.claim, seq=1
            )
        ),
    }
    for op, call in calls.items():
        answer, marked, args = _booked(call)
        assert (op, marked, args) == (op, mirrored, {"source_id": src.source_id})
        if op == "put":
            assert answer.status == ("access_missing" if mirrored else "stored")
    assert mirror.made == 0


def test_a_batch_of_a_mirrored_source_s_turn_is_marked(
    world: ops._World, library: ops._Library, mirror: _Mirrors, claims: Any
) -> None:
    """Fails when a `put_batch` that proves a turn of a mirrored source is left unmarked,
    one sent before the mirror exists included, so every reader of the namespace's spend
    reads its row, with its timing and the size of its answer; it books to the source
    whose turn it proved."""
    from server.knowledge.api.models_source_worker import (
        KnowledgeSourceWorkerClaimInput,
        KnowledgeSourceWorkerPutBatchInput,
    )
    from server.knowledge.app import ingest_lane

    src = _mirrored(world)
    claimed, _, _ = _booked(
        lambda: turns.handle_knowledge_source_worker_claim(
            KnowledgeSourceWorkerClaimInput(
                org=ops.ORG, readers=["pages"], profile_digests=[ops.DIGEST]
            )
        )
    )
    body = {
        "org": ops.ORG,
        "namespace": ops.HOME,
        "name": src.name,
        "claim": claimed.claim,
        "entries": [ops._upload()],
    }
    _, marked, args = _booked(
        lambda: ingest_lane.handle_knowledge_source_worker_put_batch(
            KnowledgeSourceWorkerPutBatchInput(**body)
        )
    )
    assert (marked, args) == (True, {"source_id": src.source_id})
    assert mirror.live == ""  # sent before the namespace's mirror exists


def test_a_marked_claim_whose_ledger_row_fails_leaves_no_lease_or_share(
    world: ops._World, library: ops._Library, mirror: _Mirrors, claims: Any, upstream_budgets: Any
) -> None:
    """Fails when a claim of a mirrored source's turn, whose answer waits on its marked
    ledger row's required write, holds the turn lease and the turn's budget share after
    that write fails: nobody was told the claim, no idempotency key replays it, and the
    source's turns would wait until the lease lapses."""
    from server.core import request_tail, request_work
    from server.core.upstream_budget import BudgetKey
    from server.knowledge.api.models_source_worker import KnowledgeSourceWorkerClaimInput
    from server.knowledge.app import source_draw
    from tests.unit.principals import acting_as

    src = _mirrored(world)
    credential, upstream = source_draw.key_parts(world.rows[src.name])
    key = BudgetKey(ops.ORG, credential, upstream)

    async def failed() -> None:
        raise RuntimeError("the private ledger did not answer")

    async def run() -> Any:
        request_work.begin()
        tail = request_tail._Tail(ends_response=True)
        token = request_tail._tail.set(tail)
        try:
            with acting_as(ops._worker()):
                claimed = await turns.handle_knowledge_source_worker_claim(
                    KnowledgeSourceWorkerClaimInput(
                        org=ops.ORG,
                        readers=["pages"],
                        profile_digests=[ops.DIGEST],
                        budget_want_rps=1.0,
                    )
                )
            assert request_work.mirror_marked()
            assert world.leases and upstream_budgets.holds(key)
            # The marked row's commit, a required step of the response, fails.
            assert request_tail.defer_required(failed)
            with pytest.raises(request_tail.RequiredTailError):
                await request_tail.settle(tail)
        finally:
            request_tail._tail.reset(token)
        await request_tail._response_ended(tail, False)
        return claimed

    claimed = asyncio.run(run())
    assert claimed.status == "claimed" and claimed.budget is not None
    assert world.leases == {} and not upstream_budgets.holds(key)


def test_a_delivered_claim_keeps_its_lease_and_share(
    world: ops._World, library: ops._Library, mirror: _Mirrors, claims: Any, upstream_budgets: Any
) -> None:
    """Fails when a claim whose answer was delivered gives its lease or its share back."""
    from server.core import request_tail, request_work
    from server.core.upstream_budget import BudgetKey
    from server.knowledge.api.models_source_worker import KnowledgeSourceWorkerClaimInput
    from server.knowledge.app import source_draw
    from tests.unit.principals import acting_as

    src = _mirrored(world)
    credential, upstream = source_draw.key_parts(world.rows[src.name])
    key = BudgetKey(ops.ORG, credential, upstream)

    async def run() -> Any:
        request_work.begin()
        tail = request_tail._Tail(ends_response=True)
        token = request_tail._tail.set(tail)
        try:
            with acting_as(ops._worker()):
                claimed = await turns.handle_knowledge_source_worker_claim(
                    KnowledgeSourceWorkerClaimInput(
                        org=ops.ORG,
                        readers=["pages"],
                        profile_digests=[ops.DIGEST],
                        budget_want_rps=1.0,
                    )
                )
            await request_tail.settle(tail)
        finally:
            request_tail._tail.reset(token)
        await request_tail._response_ended(tail, True)
        return claimed

    assert asyncio.run(run()).status == "claimed"
    assert world.leases and upstream_budgets.holds(key)


def test_a_per_item_claim_that_starts_no_turn_leaves_the_request_marked(
    world: ops._World, mirror: _Mirrors, claims: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a claim that took a per-item source's lease, worked on its copies and
    started no turn of it, then started a shared source's turn, files an ordinary row booked
    to the shared source: the row keeps the per-item attempt's timing and reads."""
    from server.core import request_work
    from server.knowledge.api.models_source_worker import KnowledgeSourceWorkerClaimInput
    from server.knowledge.domain.source_controls import ControlsUnreadable
    from tests.unit.principals import acting_as

    world.assign("alpha", access=MIRRORED_ACCESS, permission_lag_bound_s=7200)
    world.assign("wiki")
    tried: list[str] = []

    async def item_floor(src: Any) -> str:
        tried.append(src.name)
        if src.access == MIRRORED_ACCESS:
            raise ControlsUnreadable("bad row")
        return ""

    monkeypatch.setattr(turns, "_item_floor", item_floor)

    async def run() -> tuple[Any, bool]:
        request_work.begin()
        with acting_as(ops._worker()):
            claimed = await turns.handle_knowledge_source_worker_claim(
                KnowledgeSourceWorkerClaimInput(
                    org=ops.ORG, readers=["pages"], profile_digests=[ops.DIGEST]
                )
            )
        return claimed, request_work.mirror_marked()

    claimed, marked = asyncio.run(run())
    assert tried == ["alpha", "wiki"]
    assert (claimed.status, claimed.source.name) == ("claimed", "wiki")
    assert marked


def test_a_claim_answered_as_a_tool_error_over_mcp_keeps_its_lease_until_it_lapses(
    world: ops._World, claims: Any, upstream_budgets: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Over the MCP tool channel a handler error is answered as a JSON-RPC error in a
    response of status 200, which reads as delivered: a claim that started a turn and then
    failed keeps its turn lease and its budget share until they lapse, and the source's
    next claim finds it busy. Over the HTTP route the same failure answers 503, which gives
    both back. Fails when either channel's claim does otherwise."""
    from unittest.mock import AsyncMock

    from server.core.upstream_budget import BudgetKey
    from server.knowledge.api.ops_source_worker import knowledge_source_worker_claim as op
    from server.knowledge.app import source_draw
    from server.transport import mcp
    from tests.unit.nesting_transports import wire

    src = world.assign()
    credential, upstream = source_draw.key_parts(world.rows[src.name])
    key = BudgetKey(ops.ORG, credential, upstream)
    wired = wire(monkeypatch, [op], tail=True)
    monkeypatch.setattr(mcp, "_verify_bearer", AsyncMock(return_value=ops._worker()))
    monkeypatch.setattr(
        "server.auth.bearer.authenticate_token", AsyncMock(return_value=ops._worker())
    )

    def failed(*_a: Any, **_k: Any) -> Any:
        raise BackendUnavailableError("the answer could not be built")

    monkeypatch.setattr(turns, "_claimed", failed)
    body = {
        "org": ops.ORG,
        "readers": ["pages"],
        "profile_digests": [ops.DIGEST],
        "budget_want_rps": 1.0,
    }
    answered = wired.frames(op, body, batch=False)
    # A JSON-RPC error frame, in a response of status 200.
    assert answered.status_code == 200, answered.text
    assert answered.json()["error"]["data"]["status"] == 503
    ((name, (holder, _, ttl_s)),) = world.leases.items()
    assert list(upstream_budgets.holds(key)) == [holder]
    # The source is busy for the next claim, over either channel, until the lease lapses.
    assert wired.frames(op, body, batch=False).status_code == 200
    assert world.leases[name][0] == holder
    world.tick(ttl_s + 1)
    refused = wired.post(op, body)
    assert refused.status_code == 503, refused.text
    assert world.leases == {}
    assert list(upstream_budgets.holds(key)) == [holder]


def test_a_marked_claim_over_mcp_whose_ledger_row_fails_gives_its_lease_and_share_back(
    world: ops._World,
    library: ops._Library,
    mirror: _Mirrors,
    claims: Any,
    upstream_budgets: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Over the MCP tool channel a marked claim's answer waits on its ledger row's
    required write as over HTTP: when that write fails no result is sent, and the claim
    gives its turn lease and budget share back. Fails when it keeps either."""
    from unittest.mock import AsyncMock

    import httpx

    from server.core.upstream_budget import BudgetKey
    from server.knowledge.api.ops_source_worker import knowledge_source_worker_claim as op
    from server.knowledge.app import source_draw
    from server.observability import events, ledger
    from server.transport import mcp
    from tests.unit.nesting_transports import tool, wire

    src = _mirrored(world)
    credential, upstream = source_draw.key_parts(world.rows[src.name])
    key = BudgetKey(ops.ORG, credential, upstream)
    dispatch = ledger._dispatch_event
    wired = wire(monkeypatch, [op], [], tail=True)
    # The marked row goes where it goes in service; the stand-in drops every other row.
    monkeypatch.setattr(
        ledger, "_dispatch_event", lambda event: event.mirror_marked and dispatch(event)
    )
    monkeypatch.setattr(mcp, "_verify_bearer", AsyncMock(return_value=ops._worker()))
    written: list[Any] = []

    async def failed(event: Any) -> None:
        written.append(event.operation)
        raise RuntimeError("the private ledger did not answer")

    monkeypatch.setattr(events, "write_marked_request_event", failed)
    body = {
        "org": ops.ORG,
        "readers": ["pages"],
        "profile_digests": [ops.DIGEST],
        "budget_want_rps": 1.0,
    }
    frame = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": tool(op), "arguments": body},
    }

    async def post() -> httpx.Response:
        transport = httpx.ASGITransport(app=wired.app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport) as client:
            return await client.post("http://test/mcp", json=frame)

    answered = asyncio.run(post())
    assert written == [op.name]
    assert answered.status_code >= 500, answered.text
    assert "claim" not in answered.text
    assert world.leases == {} and not upstream_budgets.holds(key)


def test_a_claim_in_an_mcp_batch_is_refused_before_it_takes_a_lease(
    world: ops._World,
    library: ops._Library,
    mirror: _Mirrors,
    claims: Any,
    upstream_budgets: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The MCP transport withholds the result of a marked call in a batch of more than one
    entry, but refuses a claim there before it runs, as every call that retains no payload
    is: a claim of a per-item source in such a batch takes no turn lease and no budget
    share, so none waits for the transport to give it back. Fails when the claim runs, or
    when its result goes out."""
    from unittest.mock import AsyncMock

    from server.core.upstream_budget import BudgetKey
    from server.knowledge.api.ops_source_worker import knowledge_source_worker_claim as op
    from server.knowledge.app import source_draw
    from server.observability import events, ledger
    from server.transport import mcp
    from tests.unit.nesting_transports import wire

    src = _mirrored(world)
    credential, upstream = source_draw.key_parts(world.rows[src.name])
    key = BudgetKey(ops.ORG, credential, upstream)
    dispatch = ledger._dispatch_event
    wired = wire(monkeypatch, [op], [], tail=True)
    # The marked row goes where it goes in service; the stand-in drops every other row.
    monkeypatch.setattr(
        ledger, "_dispatch_event", lambda event: event.mirror_marked and dispatch(event)
    )
    monkeypatch.setattr(mcp, "_verify_bearer", AsyncMock(return_value=ops._worker()))
    written: list[str] = []

    async def write(event: Any) -> None:
        written.append(event.operation)

    monkeypatch.setattr(events, "write_marked_request_event", write)
    # The sources whose turn lease a claim tried to take.
    ran: list[str] = []
    take = turns._take

    async def took(src: Any, kind: Any) -> str:
        ran.append(src.name)
        return await take(src, kind)

    monkeypatch.setattr(turns, "_take", took)
    body = {
        "org": ops.ORG,
        "readers": ["pages"],
        "profile_digests": [ops.DIGEST],
        "budget_want_rps": 1.0,
    }
    answered = wired.frames(op, body, batch=True)
    assert answered.status_code == 200, answered.text
    claim, ping = answered.json()
    assert claim["error"]["message"] == mcp._SEND_ALONE and "result" not in claim
    assert ping["result"] == {}
    assert ran == written == [] and world.leases == {} and not upstream_budgets.holds(key)
    # Sent alone, the same claim runs, marked, and takes both.
    alone = wired.frames(op, body, batch=False)
    assert alone.status_code == 200 and "error" not in alone.json(), alone.text
    assert (ran, written) == ([src.name], [op.name])
    assert world.leases and upstream_budgets.holds(key)


@pytest.mark.parametrize("loom_op", [False, True], ids=["tool", "loom_op"])
@pytest.mark.parametrize("call", ["commit", "renew", "stored"])
def test_a_turn_s_call_in_an_mcp_batch_is_refused_before_it_runs(
    world: ops._World,
    library: ops._Library,
    mirror: _Mirrors,
    claims: Any,
    monkeypatch: pytest.MonkeyPatch,
    call: str,
    loom_op: bool,
) -> None:
    """A `commit`, `renew` or `stored` of a per-item source's turn is marked once it proves
    the turn, and an MCP batch of more than one entry never sends a marked entry's result:
    each is refused there before it runs (`Operation.sent_alone`), called by its own tool
    or through `loom_op`, so nothing of it lands and the call sent again alone writes once.
    Fails when the call reaches the turn in the batch, or is answered to be sent alone
    after it ran; sent alone, it runs, marked, and succeeds."""
    from unittest.mock import AsyncMock

    from server.knowledge.api import ops_source_worker
    from server.knowledge.api.models_source_worker import KnowledgeSourceWorkerClaimInput
    from server.observability import events, ledger
    from server.transport import mcp
    from tests.unit.nesting_transports import wire

    src = _mirrored(world)
    claimed, _, _ = _booked(
        lambda: turns.handle_knowledge_source_worker_claim(
            KnowledgeSourceWorkerClaimInput(
                org=ops.ORG, readers=["pages"], profile_digests=[ops.DIGEST]
            )
        )
    )
    op = getattr(ops_source_worker, f"knowledge_source_worker_{call}")
    extra = {"commit": {"seq": 1}, "renew": {"budget_want_rps": 1.0}, "stored": {}}[call]
    body = {"org": ops.ORG, "namespace": ops.HOME, "name": src.name, "claim": claimed.claim}
    dispatch = ledger._dispatch_event
    wired = wire(monkeypatch, [op], [], tail=True)
    # The marked row goes where it goes in service; the stand-in drops every other row.
    monkeypatch.setattr(
        ledger, "_dispatch_event", lambda event: event.mirror_marked and dispatch(event)
    )
    monkeypatch.setattr(mcp, "_verify_bearer", AsyncMock(return_value=ops._worker()))
    written: list[str] = []

    async def write(event: Any) -> None:
        written.append(event.operation)

    monkeypatch.setattr(events, "write_marked_request_event", write)
    # The calls that reached the turn's proof, where a call of a per-item source is marked.
    proved: list[str] = []
    prove = turns.current

    async def proving(*a: Any, **k: Any) -> Any:
        proved.append(call)
        return await prove(*a, **k)

    monkeypatch.setattr(turns, "current", proving)
    answered = wired.frames(op, {**body, **extra}, batch=True, loom_op=loom_op)
    assert answered.status_code == 200, answered.text
    entry, ping = answered.json()
    assert entry["error"]["message"] == mcp._SEND_ALONE and "result" not in entry
    assert ping["result"] == {}
    assert proved == written == []
    alone = wired.frames(op, {**body, **extra}, batch=False, loom_op=loom_op)
    assert alone.status_code == 200 and "error" not in alone.json(), alone.text
    assert not alone.json()["result"].get("isError"), alone.text
    assert (proved, written) == ([call], [op.name])
