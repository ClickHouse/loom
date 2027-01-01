"""An org's scheduled deletion with no router, against a real ClickHouse (LOOM_CELL unset,
the ClickHouse authority, ClickHouse migration 424), with the grace and its floor shortened
in the test: an org admin deletes its own org, which is refused from then on; the receipt
link answers the schedule, then the org_delete job's wait, whose bound leaves out the
repository workers for an org with no repository, then the count that found nothing in any
store. An org that held a repository counts them in its wait, a platform admin's resend
keeps the receipt and an asked reissue replaces it, an operator's reactivation cancels a
schedule, a suspension of an active org leaves none, a start naming a version the org has
left writes nothing, and the job's close of an org that is not deleting is refused for its
state. Under the Postgres authority with no router, org.delete answers 503. Needs
LOOM_CH_HOST."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from datetime import timedelta
from typing import Any

import httpx
import pytest
from fastapi import FastAPI

from server.auth import local_orgs, org_claims, revocation, tenancy
from server.core import instances, org_admins, org_registry, pg
from server.core.ch import get_client, sequential_reads
from server.core.errors import (
    OrgRegistryUnavailableError,
    OrgSuspendedError,
    PreconditionFailedError,
)
from server.erasure.app import org_delete
from server.erasure.store import org_deletions
from server.identity.api.models_org import (
    OrgCreateInput,
    OrgDeleteInput,
    OrgGetInput,
    OrgUpdateInput,
)
from server.identity.app import org_deletion_receipt
from server.identity.app import orgs as handlers
from server.operations.base import Role
from server.settings import settings
from server.workers import registry, status_store
from tests.integration._resources import unique_org
from tests.unit.principals import acting_as, principal

pytestmark = pytest.mark.asyncio

ADMIN = principal(Role.PLATFORM_ADMIN)


@pytest.fixture
async def ch(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Any]:
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)
    monkeypatch.setattr(settings, "cell", "")
    monkeypatch.setattr(settings, "storage_authority", "clickhouse")
    # Every worker that picks an org's items is enabled, and none ran a pass under a
    # deadline of its own: D is the registry's deadlines alone.
    monkeypatch.setattr(registry, "enabled_worker_names", lambda: list(registry.ORG_PICKS))

    async def _no_passes(**_: Any) -> list[dict[str, Any]]:
        return []

    monkeypatch.setattr(status_store, "latest_rows", _no_passes)
    client = get_client()
    await client.connect()
    await revocation.refresh()
    assert org_admins.local()
    # A live replica beats, and this process reads it as the workers child does.
    monkeypatch.setattr(settings, "serves_traffic", False)  # counts in no replica's share
    monkeypatch.setattr(instances, "_live", None)
    await instances.beat(client)
    reads = await instances.start_live_reads(client)
    yield client
    reads.cancel()
    await asyncio.gather(reads, return_exceptions=True)
    await instances.beat(client, stopped=True)
    await client.disconnect()


def _bound(*, code: bool) -> float:
    """D as the registry's deadlines give it, with or without the repository workers."""
    names = set(registry.ORG_PICKS)
    if not code:
        names -= registry.REPOSITORY_WORKERS
    return max(registry.pass_deadline_seconds(n) for n in names)


async def _created(org: str) -> Any:
    with acting_as(ADMIN):
        return await handlers.handle_create(OrgCreateInput(name=org))


async def _link(org: str, receipt: str) -> httpx.Response:
    """The receipt link's answer, posted as a client posts it."""
    app = FastAPI()
    org_deletion_receipt.attach(app)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        return await client.post("/org/deletion", json={"org": org, "receipt": receipt})


async def _passes_until(org: str, step: str, monkeypatch: pytest.MonkeyPatch) -> Any:
    """org_delete passes with S = 0 for the job alone, until org `org`'s record is at
    `step`; its record."""
    record = None
    for _ in range(5):
        with monkeypatch.context() as no_wait:
            no_wait.setattr(settings, "jwt_revocation_max_stale_seconds", 0)
            await org_delete.run(300)
        record = await org_deletions.record(org)
        if record is not None and record.step == step:
            break
    return record


async def test_an_org_admin_deletes_its_org_and_the_receipt_follows_it_to_nothing_left(
    ch: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    org, other = unique_org("bye"), unique_org("stay")
    await _created(org)
    await _created(other)
    await ch.insert(
        "loom.namespace_visits",
        [{"org": n, "namespace": "ns", "subject": "s"} for n in (org, other)],
    )
    monkeypatch.setattr(settings, "org_delete_grace_days", 0)
    monkeypatch.setattr(handlers, "ORG_ADMIN_GRACE_FLOOR_DAYS", 0)
    owner = principal(Role.ORG_ADMIN, org=org, namespaces=())
    with acting_as(owner):
        row = await handlers.handle_delete(OrgDeleteInput(name=org, reason="moving off"))
    assert row.state == "suspended" and row.delete_after and len(row.receipt) == 64
    assert row.legal_holds == []
    with acting_as(ADMIN):
        got = await handlers.handle_get(OrgGetInput(name=org))
    assert (got.delete_reason, got.delete_after) == ("moving off", row.delete_after)
    assert got.delete_requested_by.endswith(owner.subject)
    # The org's own tokens are refused from the call on.
    with pytest.raises(OrgSuspendedError):
        await tenancy.ensure_held(org, None)
    scheduled = await _link(org, row.receipt)
    assert scheduled.status_code == 200
    assert (scheduled.json()["state"], scheduled.json()["step"]) == ("suspended", None)
    assert (await _link(org, "0" * 64)).status_code == 404
    # The job's first pass moves it, past its `delete_after`, and starts its stop wait.
    record = await _passes_until(org, org_deletions.WAIT, monkeypatch)
    assert record is not None and record.step == org_deletions.WAIT
    assert record.d_s == _bound(code=False) < _bound(code=True)
    waiting = (await _link(org, row.receipt)).json()
    assert (waiting["state"], waiting["step"]) == ("deleting", "wait")
    assert waiting["wait_ends_at"] and waiting["counts"] is None
    # The test cannot wait out D: the record's bound is set to none, and so is the job's.
    record.d_s = 0.0
    await org_deletions.save(record)

    async def _no_deadline(org: str, deadlines: dict[str, float]) -> float:
        return 0.0

    monkeypatch.setattr(org_delete, "stop_bound_s", _no_deadline)
    monkeypatch.setattr(settings, "ch_timeout_write_s", 0)
    record = await _passes_until(org, org_deletions.DONE, monkeypatch)
    assert record is not None and record.step == org_deletions.DONE
    done = (await _link(org, row.receipt)).json()
    assert done["state"] == "deleted" and done["verified_at"]
    assert done["counts"] and set(done["counts"].values()) == {0}
    assert "clickhouse" in done["counts"] and "objects" in done["counts"]
    with sequential_reads():
        held = await ch.query_all(
            "SELECT DISTINCT org FROM loom.namespace_visits WHERE org IN {orgs:Array(String)}",
            params={"orgs": [org, other]},
        )
    assert [r["org"] for r in held] == [other]
    # The tombstone keeps the receipt's hash, not who asked or why.
    with acting_as(ADMIN):
        gone = await handlers.handle_get(OrgGetInput(name=org))
    assert (gone.delete_requested_by, gone.delete_reason) == ("", "")
    assert gone.deletion is not None and gone.deletion.counts == done["counts"]


async def test_an_org_that_held_a_repository_counts_the_code_workers_in_its_wait(
    ch: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    org = unique_org("repo")
    await _created(org)
    # A repository the org removed: the registry keeps its row, inactive.
    await ch.insert(
        "loom.code_repos",
        [
            {
                "org": org,
                "namespace": f"code-{org}",
                "repo": "app",
                "git_remote": "https://example.test/app.git",
                "git_branch": "main",
                "active": False,
            }
        ],
    )
    deadlines = await org_delete.worker_deadlines()
    assert await org_delete.stop_bound_s(org, deadlines) == _bound(code=True)
    with acting_as(ADMIN):
        await handlers.handle_delete(OrgDeleteInput(name=org, immediate=True, reason="test"))
    record = await _passes_until(org, org_deletions.WAIT, monkeypatch)
    assert record is not None and record.d_s == _bound(code=True)


async def test_the_operator_cancels_a_scheduled_deletion_and_the_orgs_tokens_work_again(
    ch: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    org = unique_org("undo")
    await _created(org)
    monkeypatch.setattr(settings, "org_delete_grace_days", 30)
    with acting_as(principal(Role.ORG_ADMIN, org=org, namespaces=())):
        first = await handlers.handle_delete(OrgDeleteInput(name=org))
    with pytest.raises(OrgSuspendedError):
        await tenancy.ensure_held(org, None)
    # A platform admin's plain call answers the deletion under way: the org admin's receipt
    # keeps working.
    with acting_as(ADMIN):
        resent = await handlers.handle_delete(OrgDeleteInput(name=org))
    assert resent.receipt == "" and resent.version == first.version
    assert (await _link(org, first.receipt)).status_code == 200
    # The org admin's receipt was lost: a platform admin's reissue answers a new one, in
    # place of the first.
    with acting_as(ADMIN):
        row = await handlers.handle_delete(OrgDeleteInput(name=org, reissue_receipt=True))
    assert len(row.receipt) == 64 and row.delete_after == first.delete_after
    assert (await _link(org, row.receipt)).status_code == 200
    assert (await _link(org, first.receipt)).status_code == 404
    with acting_as(ADMIN):
        back = await handlers.handle_update(
            OrgUpdateInput(name=org, version=row.version, state="active")
        )
    assert back.state == "active" and back.delete_after is None and back.delete_requested_by == ""
    await tenancy.ensure_held(org, None)
    assert org not in await org_registry._read_local_states()
    assert (await org_claims.directory_row(org))["delete_receipt_sha256"] is None
    # The receipt answers no deletion.
    assert (await _link(org, row.receipt)).status_code == 404
    # A suspension leaves no schedule, whatever the active row held: the org is not due.
    active = await local_orgs._read(org)
    assert active is not None
    stale = {
        "version": back.version + 1,
        "delete_after": local_orgs._now() - timedelta(days=1),
        "delete_requested_by": "ann",
        "delete_reason": "moving off",
        "delete_receipt_sha256": "ab" * 32,
    }
    await ch.insert(local_orgs.TABLE, [{**active, **stale}])
    with acting_as(ADMIN):
        held = await handlers.handle_update(
            OrgUpdateInput(name=org, version=back.version + 1, state="suspended")
        )
    assert held.state == "suspended" and held.delete_after is None and held.delete_reason == ""
    # The job starts no deletion.
    await org_delete.run(300)
    assert await org_deletions.record(org) is None


async def test_a_start_naming_the_version_it_read_never_deletes_an_org_reactivated_since(
    ch: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    org = unique_org("stale")
    await _created(org)
    monkeypatch.setattr(settings, "org_delete_grace_days", 30)
    with acting_as(ADMIN):
        scheduled = await handlers.handle_delete(OrgDeleteInput(name=org))
        back = await handlers.handle_update(
            OrgUpdateInput(name=org, version=scheduled.version, state="active")
        )
    before = await org_claims.directory_row(org)
    start = OrgDeleteInput(
        name=org, immediate=True, reason="legal request", version=scheduled.version
    )
    with acting_as(ADMIN), pytest.raises(PreconditionFailedError) as refused:
        await handlers.handle_delete(start)
    assert refused.value.extra["reason"] == "version"
    assert await org_claims.directory_row(org) == before
    assert before["state"] == "active" and before["version"] == back.version
    at = start.model_copy(update={"version": back.version})
    with acting_as(ADMIN):
        started = await handlers.handle_delete(at)
        assert (started.state, started.version) == ("deleting", back.version + 1)
        assert started.delete_reason == "legal request" and len(started.receipt) == 64
        # A resend of the call that landed answers the deletion under way.
        again = await handlers.handle_delete(at)
    assert (again.state, again.version, again.receipt) == ("deleting", started.version, "")


async def test_the_close_of_an_org_not_deleting_is_refused_for_its_state(ch: Any) -> None:
    org = unique_org("close")
    await _created(org)
    before = await org_claims.directory_row(org)
    with pytest.raises(PreconditionFailedError, match="is active, not deleting") as refused:
        await local_orgs.mark_deleted(org)
    assert refused.value.extra["reason"] == "state"  # no retry at another version helps
    assert await org_claims.directory_row(org) == before


async def test_on_postgres_with_no_router_org_delete_answers_503(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pg.enabled() or pytest.skip("needs LOOM_STORAGE_AUTHORITY=postgres")
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)
    monkeypatch.setattr(settings, "cell", "")
    for caller in (ADMIN, principal(Role.ORG_ADMIN, org="acme", namespaces=())):
        with acting_as(caller), pytest.raises(OrgRegistryUnavailableError) as refused:
            await handlers.handle_delete(OrgDeleteInput(name="acme"))
        assert refused.value.status_code == 503
