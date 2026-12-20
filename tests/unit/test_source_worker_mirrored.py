"""A source assigned to a worker subject with mirrored access: it is offered once every
live process stores access lists, its turn names its access and bound, each upload
carries its list and is stored in the namespace's mirror, and `stored` lists the mirror
copies with the time each list was read. The registry, the lease table, the mirrors and
the documents are in memory."""

from __future__ import annotations

import contextlib
import json
from collections.abc import AsyncIterator
from datetime import timedelta
from typing import Any

import pytest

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


class _Mirrors:
    """The namespace's mirror, made by the first upload that carries a list, and the
    spend each mirrored write filed under it."""

    def __init__(self) -> None:
        self.live = ""
        self.made = 0
        self.billed: list[tuple[str, str, str]] = []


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
    async def mirror_costs(org: str, home: str, worker: str) -> AsyncIterator[None]:
        fake.billed.append((org, home, worker))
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
    assert answer.server_features == ["budget_reservations", "access_lists"]


def test_an_upload_without_a_usable_list_stores_nothing(
    world: ops._World, library: ops._Library, mirror: _Mirrors, claims: Any
) -> None:
    """Fails when a mirrored source stores a copy without a list, with too many entries
    or with a list read ahead of the server's clock, or makes a mirror for one."""
    _mirrored(world)
    claim = ops._claim().claim
    writes = library.writes
    assert (ops._put(claim).status, ops._put(claim).reason) == ("access_missing", "absent")
    world_max = settings.knowledge_source_acl_max_entries
    settings.knowledge_source_acl_max_entries = 1
    try:
        many = ops._put(claim, ops._upload(access=_list(groups=["eng@example.com"])))
    finally:
        settings.knowledge_source_acl_max_entries = world_max
    assert (many.status, many.reason) == ("access_missing", "too_many_entries")
    ahead = ops._put(claim, ops._upload(access=_list(age=-timedelta(minutes=10))))
    assert (ahead.status, ahead.reason) == ("access_missing", "checked_at")
    assert library.writes == writes and mirror.made == 0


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
    assert (ops.ORG, MIRROR, "source_worker") in mirror.billed
    assert assigned_uri(src.source_id, "page-1") not in library.docs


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
