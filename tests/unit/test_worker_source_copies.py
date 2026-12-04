"""An owner-only worker source's private copy: the sync turn that copies and checks each
selected resource, the mirror read gate that serves the copies to their owner alone, and
the retirement every removal path queues."""

from __future__ import annotations

import dataclasses
import hashlib
import time
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest

from server.auth.jwt import AuthInfo
from server.code.app.index.pass_budget import PassBudget
from server.knowledge.app import (
    connected_accounts,
    mcp_worker_runtime,
    source_access,
    source_sync,
    source_sync_worker,
)
from server.knowledge.app.mcp_worker_authority import CurrentConnection
from server.knowledge.app.mcp_worker_protected import LiveSourceDirectory
from server.knowledge.app.mcp_worker_read import (
    WorkerAccess,
    WorkerDocument,
    WorkerReading,
    WorkerReadRefused,
)
from server.knowledge.domain.access_list import AccessList
from server.knowledge.domain.mcp_identity import ResourceIdentity, resource_digest, resource_uri
from server.knowledge.domain.mcp_worker_source import (
    ReaderConnection,
    WorkerSourceConfig,
    encode_worker_source,
    worker_copied,
)
from server.operations.base import Role
from server.settings import settings

_WORKER = UUID(int=3)
_CONNECTION = UUID(int=4)
_SOURCE = UUID(int=5)
_DIGEST = "b" * 64
_MIRROR = "acl-" + "1" * 24
_IDS = ("doc:one", "doc:two")


def _config(**fields: Any) -> WorkerSourceConfig:
    values: dict[str, Any] = {
        "version": 1,
        "worker_id": _WORKER,
        "profile_digest": _DIGEST,
        "approval_generation": 7,
        "owner_connection_id": _CONNECTION,
        "owner_connection_generation": 9,
        "selection_generation": 1,
        "mode": "snapshot",
        "reader_policy": "owner_only",
    }
    return WorkerSourceConfig(**(values | fields))


def _source(**fields: Any) -> Any:
    row = encode_worker_source(
        org="org",
        namespace="team",
        name="handbook",
        source_id=_SOURCE,
        owner="alice",
        config=_config(**fields),
        selection=tuple(ResourceIdentity(type="resource", id=i) for i in _IDS),
    )
    return dataclasses.replace(row, mirror=_MIRROR)


def _uri(resource: str) -> str:
    return resource_uri(str(_SOURCE), resource)


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


@pytest.fixture(autouse=True)
def _copies_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "knowledge_source_worker_copies_enabled", True)
    monkeypatch.setattr(settings, "knowledge_source_acl_stale_seconds", 3600)


def test_only_an_active_owner_only_stored_registration_is_copied(monkeypatch) -> None:
    assert worker_copied(_source())
    assert worker_copied(_source(mode="selected_refresh", interval_seconds=600))
    assert not worker_copied(_source(mode="live"))
    assert not worker_copied(_source(paused=True))
    assert not worker_copied(_source(reader_policy="current_team_access"))
    assert not worker_copied(dataclasses.replace(_source(), active=False))
    assert not worker_copied(dataclasses.replace(_source(), pending_delete=True))
    monkeypatch.setattr(settings, "knowledge_source_worker_copies_enabled", False)
    assert not worker_copied(_source())


def test_the_sync_routes_a_copied_worker_source_to_its_mirror_turn(monkeypatch) -> None:
    src = _source()
    assert source_sync._mirrored(src)
    assert source_sync._turn_of(src) is source_sync_worker.turn
    monkeypatch.setattr(settings, "knowledge_source_worker_copies_enabled", False)
    assert not source_sync._mirrored(src)


class _Worker:
    """A worker channel: each resource's text, or the refusal it answers."""

    def __init__(self) -> None:
        self.texts = {i: f"text of {i}" for i in _IDS}
        self.refusals: dict[str, str] = {}
        self.calls: list[tuple[str, str]] = []

    async def _answer(self, op: str, scope: Any, require_current: Any) -> str:
        assert await require_current() == scope
        assert (scope.requester, scope.source_id) == ("alice", _SOURCE)
        self.calls.append((op, scope.resource_id))
        if scope.resource_id in self.refusals:
            raise WorkerReadRefused(self.refusals[scope.resource_id])
        return self.texts[scope.resource_id]

    async def copy(self, scope: Any, *, require_current: Any) -> WorkerReading:
        text = await self._answer("copy", scope, require_current)
        document = WorkerDocument(
            resource_id=scope.resource_id,
            title=f"title {scope.resource_id}",
            text=text,
            revision="r1",
            source_link=None,
            mime_type="text/plain",
        )
        return WorkerReading(
            status="ok",
            request_id=uuid4(),
            fetched_at=int(time.time()),
            content_sha256=_sha(text),
            document=document,
        )

    async def check_access(self, scope: Any, *, require_current: Any) -> WorkerAccess:
        text = await self._answer("check", scope, require_current)
        return WorkerAccess(
            status="ok",
            request_id=uuid4(),
            fetched_at=int(time.time()),
            content_sha256=_sha(text),
            document=None,
        )


class _World:
    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.src = _source()
        self.worker = _Worker()
        self.stored: set[str] = set()
        self.written: list[dict[str, Any]] = []
        self.retired: list[str] = []
        self.listings: list[datetime] = []
        self.role: Role | None = Role.WRITER
        self.approval: int | None = 7
        self.account_active = True
        self.directory: LiveSourceDirectory | None = LiveSourceDirectory(
            source=self._get_source,
            connection=self._connection,
            enrollment=AsyncMock(return_value=None),
            worker=lambda worker: self.worker if worker == _WORKER else None,
            worker_approval=self._approval,
            fence_delivery=AsyncMock(),
        )
        w = source_sync_worker
        monkeypatch.setattr(w, "current_directory", lambda: self.directory)
        monkeypatch.setattr(w.source_store, "get_source", self._get_source)
        monkeypatch.setattr(w.source_store, "source_documents", self._documents)
        monkeypatch.setattr(w.connected_accounts, "_standing", AsyncMock())
        monkeypatch.setattr(w.aliases, "verified_spellings", AsyncMock(return_value=["alice"]))
        monkeypatch.setattr(w.aliases, "invalidate", lambda *_: None)
        monkeypatch.setattr(w.authz, "grant_role_for", self._grant)
        monkeypatch.setattr(w.sync, "write_document", self._write)
        monkeypatch.setattr(w.sync, "retire", self._retire)
        monkeypatch.setattr(w.documents, "publications_owed", AsyncMock(return_value=""))
        monkeypatch.setattr(w.mirror_store, "record_listing", self._listing)

    async def _get_source(self, org: str, namespace: str, name: str) -> Any:
        return self.src if (org, namespace, name) == ("org", "team", "handbook") else None

    async def _documents(self, org: str, namespace: str, tag: str) -> list[dict[str, Any]]:
        assert (org, namespace, tag) == ("org", _MIRROR, f"source-id:{_SOURCE}")
        return [{"source_uri": uri} for uri in sorted(self.stored)]

    async def _grant(self, org: str, namespace: str, subject: str) -> Role | None:
        return self.role

    async def _approval(self, org, namespace, worker, digest, mode, team) -> int | None:
        assert (worker, digest, team) == (_WORKER, _DIGEST, False)
        return self.approval

    async def _connection(self, org, namespace, owner, worker, connection) -> Any:
        binding = ReaderConnection(owner, worker, connection, 9, _DIGEST)
        return CurrentConnection(binding, self.account_active)

    async def _write(self, src, item, uri, text, **kw: Any) -> bool:
        self.written.append({"item": item, "uri": uri, "text": text, **kw})
        self.stored.add(uri)
        return True

    async def _retire(self, src, uri: str) -> bool:
        self.retired.append(uri)
        self.stored.discard(uri)
        return True

    async def _listing(self, org, mirror, source_id, name, started) -> None:
        assert (org, mirror, source_id, name) == ("org", _MIRROR, str(_SOURCE), "handbook")
        self.listings.append(started)

    async def turn(
        self, detail: dict[str, Any] | None = None, *, left: int = 40
    ) -> tuple[source_sync.TurnResult, source_sync.Pass]:
        started = time.monotonic()
        run = source_sync.Pass(PassBudget(started, started + 60), left)
        result = source_sync.TurnResult(mirror=_MIRROR)
        await source_sync_worker._sync_copies(self.src, detail or {}, run, result)
        return result, run


def _detail(verified: datetime, *, copied: datetime | None = None, listed: str = "") -> dict:
    entries = {
        resource_digest(i): {
            "sha": _sha(f"text of {i}"),
            "copied_at": (copied or verified).isoformat(),
            "verified_at": verified.isoformat(),
        }
        for i in _IDS
    }
    return {source_sync_worker._COPIES: entries, source_sync_worker._LISTED: listed}


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> _World:
    return _World(monkeypatch)


@pytest.mark.asyncio
async def test_a_first_turn_copies_every_resource_for_the_owner_alone(world) -> None:
    before = datetime.now(UTC)
    result, run = await world.turn()
    assert world.worker.calls == [("copy", "doc:one"), ("copy", "doc:two")]
    assert [w["uri"] for w in world.written] == [_uri("doc:one"), _uri("doc:two")]
    first = world.written[0]
    assert first["permissions"] == AccessList(owner="alice")
    assert first["extra_metadata"]["content_sha256"] == _sha("text of doc:one")
    assert first["item"] == {
        "id": resource_digest("doc:one"),
        "name": "title doc:one",
        "modifiedTime": "r1",
    }
    assert (result.status, result.changed, run.left) == ("ok", 2, 38)
    # The listing vouches for the oldest confirmation, which came after the turn began.
    [listed] = world.listings
    assert listed >= before
    assert result.kind_state[source_sync_worker._LISTED] == listed.isoformat()
    copies = result.kind_state[source_sync_worker._COPIES]
    assert set(copies) == {resource_digest(i) for i in _IDS}


@pytest.mark.asyncio
async def test_a_refresh_with_an_unchanged_digest_writes_nothing(world) -> None:
    world.src = _source(mode="selected_refresh", interval_seconds=600)
    world.stored = {_uri(i) for i in _IDS}
    old = datetime.now(UTC) - timedelta(seconds=900)
    world.worker.texts["doc:two"] = "new text"
    result, _ = await world.turn(_detail(old))
    assert world.worker.calls == [("copy", "doc:one"), ("copy", "doc:two")]
    assert [w["uri"] for w in world.written] == [_uri("doc:two")]
    assert result.changed == 1 and len(world.listings) == 1


@pytest.mark.asyncio
async def test_a_snapshot_copy_has_its_access_checked_without_its_content(world) -> None:
    world.stored = {_uri(i) for i in _IDS}
    old = datetime.now(UTC) - timedelta(seconds=2000)
    result, run = await world.turn(_detail(old))
    assert world.worker.calls == [("check", "doc:one"), ("check", "doc:two")]
    assert not world.written and run.left == 40
    [listed] = world.listings
    assert listed > old


@pytest.mark.asyncio
async def test_recently_confirmed_copies_skip_the_turn(world) -> None:
    world.stored = {_uri(i) for i in _IDS}
    recent = datetime.now(UTC) - timedelta(seconds=60)
    world.role = None  # nothing is read, the standing included
    result, _ = await world.turn(_detail(recent, listed=recent.isoformat()))
    assert result.status == "ok" and not world.worker.calls and not world.listings


@pytest.mark.asyncio
async def test_a_denied_resource_loses_its_copy_and_the_rest_are_vouched(world) -> None:
    world.stored = {_uri(i) for i in _IDS}
    old = datetime.now(UTC) - timedelta(seconds=2000)
    world.worker.refusals["doc:one"] = "denied"
    result, _ = await world.turn(_detail(old))
    assert world.retired == [_uri("doc:one")] and result.removed == 1
    assert set(result.kind_state[source_sync_worker._COPIES]) == {resource_digest("doc:two")}
    [listed] = world.listings
    assert listed > old


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["reconnect", "unavailable", "overloaded"])
async def test_a_turn_wide_refusal_keeps_the_copies_and_vouches_for_none(world, reason) -> None:
    world.stored = {_uri(i) for i in _IDS}
    old = datetime.now(UTC) - timedelta(seconds=2000)
    world.worker.refusals = dict.fromkeys(_IDS, reason)
    result, _ = await world.turn(_detail(old))
    assert world.worker.calls == [("check", "doc:one")]
    assert not world.retired and not world.listings and not result.complete
    entries = result.kind_state[source_sync_worker._COPIES]
    assert {e["verified_at"] for e in entries.values()} == {old.isoformat()}


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["timeout", "unsupported"])
async def test_one_resources_failure_keeps_its_copy_unconfirmed(world, reason) -> None:
    world.stored = {_uri(i) for i in _IDS}
    old = datetime.now(UTC) - timedelta(seconds=2000)
    world.worker.refusals["doc:one"] = reason
    result, _ = await world.turn(_detail(old, listed=old.isoformat()))
    # The other resource is still checked, but the unconfirmed copy holds the listing back.
    assert world.worker.calls == [("check", "doc:one"), ("check", "doc:two")]
    assert not world.retired and not world.listings and not result.complete


@pytest.mark.asyncio
async def test_the_document_bound_stops_copies_but_not_checks(world) -> None:
    world.stored = {_uri("doc:two")}
    old = datetime.now(UTC) - timedelta(seconds=2000)
    result, run = await world.turn(_detail(old), left=0)
    assert world.worker.calls == [("check", "doc:two")]
    assert not world.written and run.left == 0
    assert source_sync.TurnMark.PASS_BOUND in result.marks


@pytest.mark.asyncio
async def test_an_unselected_copy_is_retired(world) -> None:
    stray = resource_uri(str(_SOURCE), "doc:gone")
    world.stored = {_uri(i) for i in _IDS} | {stray}
    recent = datetime.now(UTC) - timedelta(seconds=60)
    await world.turn(_detail(recent, listed=recent.isoformat()))
    assert world.retired == [stray]


@pytest.mark.asyncio
@pytest.mark.parametrize("lost", ["directory", "writer", "approval", "account"])
async def test_without_the_owners_authority_nothing_is_read_or_retired(world, lost) -> None:
    world.stored = {_uri(i) for i in _IDS}
    old = datetime.now(UTC) - timedelta(seconds=2000)
    if lost == "directory":
        world.directory = None
    elif lost == "writer":
        world.role = Role.VIEWER
    elif lost == "approval":
        world.approval = 8
    else:
        world.account_active = False
    result, _ = await world.turn(_detail(old))
    assert result.status in ("unavailable", "owner_unavailable") and not result.complete
    assert not world.worker.calls and not world.retired and not world.listings


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["replaced", "rewritten", "paused", "removed"])
async def test_a_changed_registration_stops_the_turn(world, change) -> None:
    read = world.src
    if change == "replaced":
        world.src = dataclasses.replace(read, source_id=str(UUID(int=6)))
    elif change == "rewritten":
        world.src = _source(approval_generation=8)
    elif change == "paused":
        world.src = _source(paused=True)
    else:
        world.src = None
    with pytest.raises(source_sync.SourceGone):
        await source_sync_worker.require_current(read)


# The read gate.


def _auth() -> AuthInfo:
    return AuthInfo(
        subject="alice",
        org="org",
        namespaces=("team",),
        roles=(Role.VIEWER,),
        is_service_account=False,
        session_id="session",
    )


@pytest.fixture
def gate(monkeypatch: pytest.MonkeyPatch, world: _World) -> Any:
    auth = _auth()
    state = SimpleNamespace(auth=auth, subject="alice", latest=world.src, world=world)
    monkeypatch.setattr(source_access, "current_auth", lambda: state.auth)
    monkeypatch.setattr(source_access, "check_authorized", AsyncMock())
    monkeypatch.setattr(mcp_worker_runtime, "current_directory", lambda: world.directory)
    monkeypatch.setattr(connected_accounts, "own_subject", lambda _auth: _subject(state.subject))
    from server.knowledge.store import sources as source_store

    async def latest(org: str, namespace: str, name: str) -> Any:
        return state.latest

    monkeypatch.setattr(source_store, "latest_source", latest)
    return state


async def _subject(subject: str) -> tuple[str, str]:
    return "org", subject


def _plan(state: Any) -> source_access.ReadPlan:
    plan = source_access.ReadPlan("org")
    plan._auth = state.auth
    return plan


_ROW = {"namespace": "team", "name": "handbook", "source_id": str(_SOURCE)}


@pytest.mark.asyncio
async def test_the_owner_is_admitted_to_the_copies_and_pinned(gate) -> None:
    plan = _plan(gate)
    rows = [dict(_ROW, credential_mode="worker")]
    eligible, _ = await source_access._eligible_sources(plan, rows)
    assert eligible == rows
    assert plan._worker_pins[("team", str(_SOURCE))] == gate.latest


@pytest.mark.asyncio
async def test_another_reader_is_refused_the_copies(gate) -> None:
    gate.subject = "bob"
    assert not await source_access._worker_copy_eligible(_plan(gate), _ROW)


@pytest.mark.asyncio
async def test_with_copies_off_no_worker_row_is_admitted(gate, monkeypatch) -> None:
    monkeypatch.setattr(settings, "knowledge_source_worker_copies_enabled", False)
    assert not await source_access._worker_copy_eligible(_plan(gate), _ROW)


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["live", "approval", "account", "replaced", "directory"])
async def test_a_changed_registration_or_authority_is_refused(gate, change) -> None:
    world = gate.world
    if change == "live":
        gate.latest = _source(mode="live")
    elif change == "approval":
        world.approval = 8
    elif change == "account":
        world.account_active = False
    elif change == "replaced":
        gate.latest = dataclasses.replace(gate.latest, source_id=str(UUID(int=6)))
    else:
        world.directory = None
    assert not await source_access._worker_copy_eligible(_plan(gate), _ROW)


@pytest.mark.asyncio
async def test_a_frozen_plan_refuses_a_registration_changed_since_it_was_pinned(gate) -> None:
    plan = _plan(gate)
    assert await source_access._worker_copy_eligible(plan, _ROW)
    frozen = _plan(gate)
    frozen._scope_frozen = True
    frozen._worker_pins = plan._worker_pins
    assert await source_access._worker_copy_eligible(frozen, _ROW)
    gate.latest = _source(approval_generation=8)
    gate.world.approval = 8
    assert not await source_access._worker_copy_eligible(frozen, _ROW)
    # A row the request never pinned is not added to a frozen plan.
    assert not await source_access._worker_copy_eligible(
        frozen, dict(_ROW, source_id=str(UUID(int=6)))
    )


# Owner erasure.


@pytest.mark.asyncio
async def test_owner_erasure_queues_the_copies_before_the_rows_go(monkeypatch) -> None:
    from contextlib import asynccontextmanager

    from server.knowledge.app import sources as source_ops

    events: list[tuple[str, ...]] = []
    store = connected_accounts.source_store

    @asynccontextmanager
    async def lease(org: str, namespace: str):
        events.append(("lease", namespace))
        yield

    async def namespaces(org, owner, *, before):
        return ["team"]

    async def owned(org, namespace, owner, *, before):
        assert (org, namespace, owner, before) == ("org", "team", "alice", 100)
        return [dataclasses.replace(_source(), active=False)]

    async def queue(src) -> bool:
        events.append(("queue", src.source_id))
        return True

    async def erase(org, namespace, owner, *, before):
        events.append(("erase", namespace))

    monkeypatch.setattr(source_ops, "sources_lease", lease)
    monkeypatch.setattr(source_ops, "_queue_retirement", queue)
    monkeypatch.setattr(store, "worker_owner_namespaces", namespaces)
    monkeypatch.setattr(store, "worker_owner_sources", owned)
    monkeypatch.setattr(store, "erase_worker_owner", erase)
    from server.erasure.app import connected_accounts as erasure_accounts

    monkeypatch.setattr(erasure_accounts, "require_worker_sources_erased", AsyncMock())
    await connected_accounts._erase_worker_sources("org", "alice", 100)
    assert events == [("lease", "team"), ("queue", str(_SOURCE)), ("erase", "team")]
