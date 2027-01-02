"""`POST /v1/compliance/pack` around the pack itself: the org's lease (409 while another
export holds it, given back on every refusal, and neither read nor told to a caller the
org refuses or to a fleet short of the export table), the probe of every section before
the first byte, the lease renewed once the steps before the stream are done, a pack sent
whole counted `ok` once with the bytes sent, a client that leaves mid-stream recorded as
`client_gone`, a stream cancelled as `cancelled` and one that fails on an error of its own
as `stream_failed`, and the org's exports left `running` by a stopped process written
`failed` with a version above their own."""

from __future__ import annotations

import asyncio
import contextlib
import io
import json
import time
import zipfile
from collections.abc import AsyncIterator, Sequence
from datetime import UTC, datetime
from typing import Any

import pytest
from fastapi import HTTPException
from starlette.requests import ClientDisconnect

from server.auth.jwt import AuthInfo
from server.core import leases, tenant_pool
from server.core.errors import BackendUnavailableError, OverloadedError, PreconditionFailedError
from server.insights.api.models_compliance import CompliancePackBody
from server.insights.app import admin_routes
from server.insights.app import compliance_routes as routes
from server.insights.store import compliance as store
from server.operations.base import Role
from tests.unit._audit_key_fake import fake_audit_key
from tests.unit._evidence_pack import SINCE, UNTIL, capture, plan_of
from tests.unit.served_routes import route_bodies

AUDIT = [{"ts": "2026-01-02T00:00:00.000Z", "event_type": "memory.set", "org": "acme"}]
real_prepare = routes.pack.prepare


class FakeLease:
    """A lease that records its renewals and its release."""

    name = "compliance.export:acme"

    def __init__(self, ours: bool = True) -> None:
        self.ours = ours
        self.renewals = 0
        self.released = False

    async def renew(self) -> bool:
        self.renewals += 1
        return self.ours

    async def release(self) -> None:
        self.released = True

    @contextlib.asynccontextmanager
    async def renewed(self) -> AsyncIterator[FakeLease]:
        try:
            yield self
        finally:
            self.released = True


class Reader:
    """A section reader over fixed pages; `fails` raises at the probe."""

    def __init__(self, pages: Sequence[list[dict[str, Any]]], fails: bool = False) -> None:
        self.page_list, self.fails = list(pages), fails

    async def pages(self, org: str, window: Any) -> AsyncIterator[list[dict[str, Any]]]:
        if self.fails:
            raise RuntimeError("store down")
        for page in self.page_list or [[]]:
            yield page


class Request:
    headers = {"X-Request-Id": "r-1"}


class World:
    def __init__(self, monkeypatch: pytest.MonkeyPatch, sections: Sequence[str]) -> None:
        self.lease: FakeLease | None = FakeLease()
        self.takes = 0
        self.metrics: list[str] = []
        self.abandoned: list[str] = []
        self.got = capture(monkeypatch)
        self.readers: dict[str, Reader] = {s: Reader([AUDIT]) for s in sections}
        plan = plan_of(sections)

        async def admit_org(info: Any, org: str, doing: str, *, platform: bool) -> None:
            return None

        async def prepare(input: Any, *, now: Any) -> Any:
            return plan

        async def take(name: str, *, ttl_s: float, raise_busy: bool) -> Any:
            assert name == "compliance.export:acme" and raise_busy
            self.takes += 1
            if self.lease is None:
                raise leases.LeaseBusy(name, "another-process")
            return self.lease

        async def fail_running(org: str, *, reason: str) -> int:
            self.abandoned.append(reason)
            return 0

        monkeypatch.setattr(routes, "admit_org", admit_org)
        monkeypatch.setattr(routes.pack, "prepare", prepare)
        monkeypatch.setattr(routes.leases, "take", take)
        monkeypatch.setattr(routes.store, "fail_running", fail_running)
        monkeypatch.setattr(routes.pack, "READERS", self.readers)
        monkeypatch.setattr(routes, "writer_actor", lambda: "human:ana@example.com")
        monkeypatch.setattr(
            routes, "record_compliance_export", lambda result, *_: self.metrics.append(result)
        )
        fake_audit_key(monkeypatch)

    async def post(self, info: AuthInfo | None = None) -> Any:
        body = CompliancePackBody(org="acme", since=SINCE, until=UNTIL)
        return await routes.compliance_pack(Request(), body, info)  # type: ignore[arg-type]


def test_the_stream_route_declares_the_body_that_takes_no_unknown_key() -> None:
    """Fails when the route declares the op's input, which reads past an unknown key: the
    route would then drop one, with no `ignored_args` to name it."""
    assert route_bodies()["POST /v1/compliance/pack"].annotation is CompliancePackBody


async def test_a_second_export_of_the_org_is_refused_while_one_runs(monkeypatch) -> None:
    world = World(monkeypatch, ["audit"])
    world.lease = None
    with pytest.raises(PreconditionFailedError) as running:
        await world.post()
    assert running.value.to_detail()["reason"] == "export_running"
    assert world.got.rows == [] and world.got.audit == []
    assert world.metrics == ["refused"]


async def test_another_orgs_admin_is_refused_before_the_lease_is_read(monkeypatch) -> None:
    """While an export of the org runs, an admin of another org gets the 403 it gets when
    none runs, never the 409 that would tell it one does, and the lease is not read. The
    refused caller takes no tenant key."""
    world = World(monkeypatch, ["audit"])
    world.lease = None  # another export holds it
    monkeypatch.setattr(routes, "admit_org", admin_routes.admit_org)
    other = AuthInfo(
        subject="bo",
        org="globex",
        namespaces=("*",),
        roles=(Role.ORG_ADMIN,),
        is_service_account=False,
    )
    with pytest.raises(HTTPException) as refused:
        await world.post(other)
    assert refused.value.status_code == 403
    assert refused.value.detail["code"] == "AUTH_INSUFFICIENT"
    assert "running" not in str(refused.value.detail)
    assert world.takes == 0 and world.abandoned == []
    assert world.got.rows == [] and world.got.audit == []
    assert tenant_pool.current_key() == tenant_pool.OUTSIDE


async def test_a_fleet_short_of_the_table_refuses_before_the_lease(monkeypatch) -> None:
    """The route runs the plan's checks: a live process below the export table's migration
    answers 503 `rollout_incomplete` with a wait, and the lease is never taken."""
    world = World(monkeypatch, ["audit"])

    async def behind(ch: Any, migration: int) -> bool:
        return False

    monkeypatch.setattr(routes.pack, "prepare", real_prepare)
    monkeypatch.setattr(routes.pack.machines, "fleet_at", behind)
    monkeypatch.setattr(routes.pack, "get_client", lambda: None)
    with pytest.raises(OverloadedError) as rollout:
        await world.post()
    detail = rollout.value.to_detail()
    assert (detail["reason"], detail["retry_after_s"]) == ("rollout_incomplete", 30)
    assert world.takes == 0 and world.metrics == ["failed"]


async def test_a_section_the_probe_cannot_read_gives_the_lease_back(monkeypatch) -> None:
    world = World(monkeypatch, ["audit", "erasures"])
    world.readers["erasures"].fails = True
    with pytest.raises(BackendUnavailableError) as down:
        await world.post()
    detail = down.value.to_detail()
    assert (detail["reason"], detail["section"]) == ("evidence_unavailable", "erasures")
    assert world.lease is not None and world.lease.released
    # Refused before anything was written: no export row, no audit row.
    assert world.got.rows == [] and world.got.audit == []
    assert world.abandoned == ["abandoned"] and world.metrics == ["failed"]


async def test_the_lease_is_renewed_once_the_steps_before_the_stream_are_done(
    monkeypatch,
) -> None:
    world = World(monkeypatch, ["audit"])
    response = await world.post()
    assert world.lease is not None and world.lease.renewals == 1
    assert not world.lease.released
    assert [e for e, _ in world.got.audit] == ["compliance.export"]
    assert [r["state"] for r in world.got.rows] == ["running"]
    await response.hold.close_reads()


async def test_a_lease_lost_before_the_stream_refuses_and_records_why(monkeypatch) -> None:
    world = World(monkeypatch, ["audit"])
    world.lease = FakeLease(ours=False)
    with pytest.raises(BackendUnavailableError) as lost:
        await world.post()
    assert lost.value.to_detail()["reason"] == "evidence_unavailable"
    assert world.lease.released
    assert [(r["state"], r["error"]) for r in world.got.rows] == [
        ("running", ""),
        ("failed", "lease_lost"),
    ]
    assert [e for e, _ in world.got.audit] == ["compliance.export", "compliance.export_failed"]
    assert world.got.audit[1][1]["reason"] == "lease_lost"
    assert world.metrics == ["failed"]


async def test_an_export_that_cannot_be_audited_is_written_failed(monkeypatch) -> None:
    """The `compliance.export` row is not written: the export's row, `running` by then,
    is written `failed` with the `compliance.export_failed` row, and the lease given back."""
    world = World(monkeypatch, ["audit"])
    world.got = capture(monkeypatch, audit_fails=True)
    with pytest.raises(BackendUnavailableError) as refused:
        await world.post()
    assert refused.value.message == routes.pack.AUDIT_TEXT
    assert [(r["state"], r["error"]) for r in world.got.rows] == [
        ("running", ""),
        ("failed", "audit_failed"),
    ]
    assert [e for e, _ in world.got.audit] == ["compliance.export_failed"]
    assert world.lease is not None and world.lease.released
    assert world.metrics == ["failed"]


async def test_steps_that_run_out_of_time_leave_the_export_failed(monkeypatch) -> None:
    """The prepare timeout cancels the renewal after the `compliance.export` row: the
    export's row and the trail say it failed before the timeout's 503 is answered."""

    class Hung(FakeLease):
        async def renew(self) -> bool:
            await asyncio.Event().wait()  # a renewal that never answers
            return True

    world = World(monkeypatch, ["audit"])
    world.lease = Hung()
    monkeypatch.setattr(routes, "PREPARE_TIMEOUT_S", 0.05)
    with pytest.raises(BackendUnavailableError) as late:
        await world.post()
    assert late.value.message == routes.TIMEOUT_TEXT
    assert [(r["state"], r["error"]) for r in world.got.rows] == [
        ("running", ""),
        ("failed", "prepare_timeout"),
    ]
    assert [e for e, _ in world.got.audit] == ["compliance.export", "compliance.export_failed"]
    assert world.got.audit[1][1]["reason"] == "prepare_timeout"
    assert world.lease.released and world.metrics == ["failed"]


async def test_a_cancel_that_is_not_the_timeout_is_recorded_as_cancelled(monkeypatch) -> None:
    """A server that shuts down cancels the request during the steps: the export's row and
    the trail say `cancelled`, never `prepare_timeout`."""
    renewing = asyncio.Event()

    class Hung(FakeLease):
        async def renew(self) -> bool:
            renewing.set()
            await asyncio.Event().wait()  # a renewal that never answers
            return True

    world = World(monkeypatch, ["audit"])
    world.lease = Hung()
    request = asyncio.create_task(world.post())
    await renewing.wait()
    request.cancel()
    with pytest.raises(asyncio.CancelledError):
        await request
    assert [(r["state"], r["error"]) for r in world.got.rows] == [
        ("running", ""),
        ("failed", "cancelled"),
    ]
    assert [e for e, _ in world.got.audit] == ["compliance.export", "compliance.export_failed"]
    assert world.got.audit[1][1]["reason"] == "cancelled"
    assert world.lease.released


async def test_a_lease_taken_long_before_the_stream_starts_it_with_a_whole_half_ttl(
    monkeypatch,
) -> None:
    """A probe that takes most of the lease's first half-TTL: the stream's renewal then
    starts from a renewal at the end of the steps, not from the take."""

    class Lease(leases.Lease):
        async def _try_take(self) -> bool:
            return True

        async def _try_renew(self) -> bool:
            return True

    world = World(monkeypatch, ["audit"])
    lease = Lease("compliance.export:acme", ttl_s=routes.EXPORT_LEASE_TTL_S, ch=object())
    assert await lease.attempt()
    lease._renewed -= 45.0  # taken 45 s ago: the probes took that long
    world.lease = lease  # type: ignore[assignment]
    response = await world.post()
    left = lease.renewed_at + lease.ttl_s / 2 - time.monotonic()
    assert left > lease.ttl_s / 2 - 5
    await response.hold.close_reads()


async def test_a_pack_sent_whole_is_counted_ok_once_with_the_bytes_sent(monkeypatch) -> None:
    world = World(monkeypatch, ["audit"])
    counted: list[tuple[str, int]] = []
    monkeypatch.setattr(
        routes, "record_compliance_export", lambda result, sent, _s: counted.append((result, sent))
    )
    response = await world.post()
    body = bytearray()

    async def send(message: dict[str, Any]) -> None:
        body.extend(message.get("body", b""))

    async def receive() -> dict[str, Any]:
        return {"type": "http.request", "body": b"", "more_body": False}

    await response({"type": "http", "asgi": {"spec_version": "2.4"}}, receive, send)
    assert body and counted == [("ok", len(body))]
    assert [r["state"] for r in world.got.rows] == ["running", "done"]


async def test_a_grants_file_whose_last_activity_is_unjudged_is_sent_with_it_withheld(
    monkeypatch,
) -> None:
    """Fails when the activity read of the grants file raises inside the probe, which every
    resend would answer alike with a 503. The real reader and activity read run over audit
    rows that carry more label lists than one read judges: the pack is sent, and each grant
    row has a null `last_active` marked withheld."""
    from server.identity.app import admin_users
    from server.insights.app import compliance_sections as sections
    from tests.unit._compliance_world import World as Listings

    world = World(monkeypatch, ["grants"])
    world.readers["grants"] = sections.READERS["grants"]  # type: ignore[assignment]
    activity = admin_users.last_active_by_subject
    listings = Listings().install(monkeypatch)
    monkeypatch.setattr(admin_users, "last_active_by_subject", activity)
    listings.namespaces["acme"] = ["team"]
    listings.serve(
        "grants.list", "acme", "team", {"rows": [{"subject": "ana@example.com", "role": "admin"}]}
    )
    sent: list[str] = []

    class Audit:
        async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[Any]:
            sent.append(sql)
            return [{"labels": ""}, {"labels": "[]"}]

    monkeypatch.setattr(admin_users, "get_client", Audit)
    monkeypatch.setattr(admin_users, "ACTIVITY_LABEL_LISTS_MAX", 1)
    response = await world.post()
    body = bytearray()

    async def send(message: dict[str, Any]) -> None:
        body.extend(message.get("body", b""))

    async def receive() -> dict[str, Any]:
        return {"type": "http.request", "body": b"", "more_body": False}

    await response({"type": "http", "asgi": {"spec_version": "2.4"}}, receive, send)
    with zipfile.ZipFile(io.BytesIO(bytes(body))) as z:
        rows = [json.loads(line) for line in z.read("grants.jsonl").splitlines()]
    assert [(r["subject"], r["last_active"], r["last_active_withheld"]) for r in rows] == [
        ("ana@example.com", None, True)
    ]
    # Past the bound no label is judged and no last event read.
    assert len(sent) == 1 and "SELECT DISTINCT" in sent[0]
    assert [r["state"] for r in world.got.rows] == ["running", "done"]


@pytest.mark.parametrize("spec_version", ["2.4", "2.3"])
async def test_the_pack_reads_under_the_tenant_key_of_its_org(
    monkeypatch, spec_version: str
) -> None:
    """The route holds no tenant slot and makes the pack's org its tenant key: the plan is
    prepared, and a section's first page, read before the stream, and a page asked for
    while the body is sent are read, under that key, in the request's task and, on an ASGI
    server before spec 2.4, in the task the response starts for it."""
    world = World(monkeypatch, ["audit"])
    keys: list[str] = []
    prepared = routes.pack.prepare

    async def prepare(input: Any, *, now: Any) -> Any:
        keys.append(tenant_pool.current_key())  # its estimates are pooled reads
        return await prepared(input, now=now)

    monkeypatch.setattr(routes.pack, "prepare", prepare)

    class Keyed(Reader):
        """Notes the tenant key each page is pulled under, as a streamed read takes it."""

        async def pages(self, org: str, window: Any) -> AsyncIterator[list[dict[str, Any]]]:
            for page in self.page_list:
                keys.append(tenant_pool.current_key())
                yield page

    world.readers["audit"] = Keyed([AUDIT, AUDIT])

    async def send(message: dict[str, Any]) -> None:
        return None

    async def receive() -> dict[str, Any]:
        await asyncio.Event().wait()  # a client that stays and sends nothing more
        return {"type": "http.disconnect"}

    before = tenant_pool.current_key()
    try:
        response = await world.post()
        probed = len(keys)  # the plan, then the first page, read before the stream
        await response({"type": "http", "asgi": {"spec_version": spec_version}}, receive, send)
    finally:
        tenant_pool.set_key(before)  # the handler ran in this case's own task
    assert before == tenant_pool.OUTSIDE and probed == 2
    assert keys == ["acme", "acme", "acme"]


async def test_a_client_that_leaves_mid_stream_leaves_the_export_failed(monkeypatch) -> None:
    world = World(monkeypatch, ["audit"])
    response = await world.post()
    sent: list[str] = []

    async def send(message: dict[str, Any]) -> None:
        sent.append(message["type"])
        if message["type"] == "http.response.body":
            raise OSError("connection reset by peer")

    async def receive() -> dict[str, Any]:
        return {"type": "http.request", "body": b"", "more_body": False}

    scope = {"type": "http", "asgi": {"spec_version": "2.4"}}
    with pytest.raises(ClientDisconnect):
        await response(scope, receive, send)
    assert sent[0] == "http.response.start"
    assert world.lease is not None and world.lease.released
    assert [(r["state"], r["error"]) for r in world.got.rows] == [
        ("running", ""),
        ("failed", "client_gone"),
    ]
    assert [e for e, _ in world.got.audit] == ["compliance.export", "compliance.export_failed"]
    assert world.got.audit[1][1]["reason"] == "client_gone"
    assert world.metrics == ["failed"]
    # The body stopped inside a file was closed first, so the zip closed whole.
    assert response.hold.sink._zip.fp is None


async def _a_request() -> dict[str, Any]:
    return {"type": "http.request", "body": b"", "more_body": False}


async def _a_client_that_never_drains(message: dict[str, Any]) -> None:
    if message["type"] == "http.response.body":
        await asyncio.Event().wait()


def _failed_as(world: World) -> tuple[str, str]:
    """The failed row's reason and the `compliance.export_failed` row's."""
    assert [e for e, _ in world.got.audit] == ["compliance.export", "compliance.export_failed"]
    assert world.metrics == ["failed"]
    return world.got.rows[-1]["error"], world.got.audit[1][1]["reason"]


async def test_a_client_that_leaves_on_an_older_asgi_server_leaves_client_gone(
    monkeypatch,
) -> None:
    """An ASGI server before spec 2.4 tells a disconnect through `receive`: the response
    then cancels its body and returns, with no error."""
    world = World(monkeypatch, ["audit"])
    response = await world.post()

    async def receive() -> dict[str, Any]:
        return {"type": "http.disconnect"}

    await response(
        {"type": "http", "asgi": {"spec_version": "2.3"}}, receive, _a_client_that_never_drains
    )
    assert _failed_as(world) == ("client_gone", "client_gone")
    assert world.lease is not None and world.lease.released


async def test_a_stream_cancelled_mid_body_is_recorded_cancelled(monkeypatch) -> None:
    """A server that shuts down cancels the response: the trail says `cancelled`, never a
    client that left."""
    world = World(monkeypatch, ["audit"])
    response = await world.post()
    body_sent = asyncio.Event()

    async def send(message: dict[str, Any]) -> None:
        if message["type"] == "http.response.body":
            body_sent.set()
            await asyncio.Event().wait()  # a slow client: the chunk never drains

    scope = {"type": "http", "asgi": {"spec_version": "2.4"}}
    sending = asyncio.create_task(response(scope, _a_request, send))
    await body_sent.wait()
    sending.cancel()
    with pytest.raises(asyncio.CancelledError):
        await sending
    assert _failed_as(world) == ("cancelled", "cancelled")


async def test_a_stream_that_fails_on_its_own_error_is_recorded_stream_failed(
    monkeypatch,
) -> None:
    """A row that is no JSON raises in the body, an error neither a read nor the client:
    the trail names it as the stream's own failure."""
    world = World(monkeypatch, ["audit"])
    world.readers["audit"] = Reader([[{"ts": datetime(2026, 1, 2, tzinfo=UTC)}]])
    response = await world.post()

    async def send(message: dict[str, Any]) -> None:
        return None

    with pytest.raises(TypeError):
        await response({"type": "http", "asgi": {"spec_version": "2.4"}}, _a_request, send)
    assert _failed_as(world) == ("stream_failed", "stream_failed")


async def test_an_abandoned_running_export_is_written_failed_above_its_version() -> None:
    """A `running` row another replica wrote with a clock ahead of this one's still gets a
    newer version, so FINAL reads it failed."""
    ahead = time.time_ns() + 10**12
    rows = [
        {"org": "acme", "export_id": "e-1", "state": "running", "error": "", "version": 7},
        {"org": "acme", "export_id": "e-2", "state": "running", "error": "", "version": ahead},
    ]
    inserted: list[dict[str, Any]] = []

    class CH:
        async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
            assert "state = 'running'" in sql and "FINAL" in sql and params == {"org": "acme"}
            return rows

        async def insert(self, table: str, new: list[dict[str, Any]]) -> None:
            assert table == store.TABLE
            inserted.extend(new)

    assert await store.fail_running("acme", reason="abandoned", ch=CH()) == 2  # type: ignore[arg-type]
    assert [(r["export_id"], r["state"], r["error"]) for r in inserted] == [
        ("e-1", "failed", "abandoned"),
        ("e-2", "failed", "abandoned"),
    ]
    assert inserted[0]["version"] > 7
    assert inserted[1]["version"] == ahead + 1
