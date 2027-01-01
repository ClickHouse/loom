"""An org's scheduled deletion (docs/architecture/cells.md, "Deleting an org"): who may call
org.delete, the org admin's call on the org's own cell, the job's due move through the
router, the receipt `org.get` and `/org/deletion` answer, and its mail. The directory's
writes are in tests/unit/test_org_deletion.py; the statements run against real stores in
tests/integration/test_org_directory_pg.py and
tests/integration/test_org_delete_schedule_ch.py."""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from server.auth import org_claims, tenancy
from server.core import cell
from server.core.errors import AuthInsufficientError, PreconditionFailedError, ValidationError
from server.erasure.app import org_delete
from server.erasure.store import org_deletions
from server.erasure.store.org_deletions import Deletion
from server.identity.api.models_org import (
    OrgCreateInput,
    OrgDeleteInput,
    OrgGetInput,
    OrgUpdateInput,
)
from server.identity.api.ops_org import OPERATIONS
from server.identity.app import mail
from server.identity.app import org_deletion_receipt as receipt_route
from server.identity.app import orgs as handlers
from server.operations.base import Role
from server.settings import settings
from server.transport import gates
from tests.unit.principals import acting_as, principal
from tests.unit.test_org_deletion import ADMIN, _Deleting
from tests.unit.test_org_deletion import first_cell as first_cell
from tests.unit.test_org_suspension import router_directory as router_directory

DELETE = next(op for op in OPERATIONS if op.name == "org.delete")
OWNER = principal(Role.ORG_ADMIN, org="acme", namespaces=())


def _target(org: str, namespace: str | None = None) -> gates.Target:
    return gates.Target(org=org, namespace=namespace, named_namespace=None, register_namespace=None)


# -- who may call org.delete --------------------------------------------------------------------


def test_the_gate_admits_an_org_admins_own_token_in_its_own_org_alone() -> None:
    assert gates._admits_own_org_admin(DELETE, OWNER, _target("acme"))
    refused = {
        "a third-party client's session": principal(
            Role.ORG_ADMIN, org="acme", session_id="s-1", first_party=False
        ),
        "a delegated token": principal(Role.ORG_ADMIN, org="acme", creator="sa:bot"),
        "a token made from another": principal(Role.ORG_ADMIN, org="acme", parents=("t-1",)),
        "a namespace admin": principal(Role.ADMIN, org="acme"),
        "a platform admin's role alone": principal(Role.PLATFORM_ADMIN, org="acme"),
    }
    for why, auth in refused.items():
        assert not gates._admits_own_org_admin(DELETE, auth, _target("acme")), why
    # Another org, a namespace, and an op that does not declare it.
    assert not gates._admits_own_org_admin(DELETE, OWNER, _target("beta"))
    assert not gates._admits_own_org_admin(DELETE, OWNER, _target("acme", "ns"))
    update = next(op for op in OPERATIONS if op.name == "org.update")
    assert DELETE.own_org_admin and not update.own_org_admin
    assert not gates._admits_own_org_admin(update, OWNER, _target("acme"))


@pytest.fixture
def gate(monkeypatch: pytest.MonkeyPatch) -> None:
    """The op gate with its tenancy and provisioning steps answered: the role step runs."""

    async def _nothing(*_a: Any, **_k: Any) -> None:
        return None

    monkeypatch.setattr(tenancy, "acted_for_and_held", _nothing)
    monkeypatch.setattr("server.auth.personal_namespace.ensure_personal_namespace_cached", _nothing)


async def test_the_op_gate_admits_org_delete_for_an_org_admin_and_a_platform_admin(
    gate: None,
) -> None:
    for auth in (OWNER, principal(Role.PLATFORM_ADMIN, org="ops")):
        target = gates.authz_target(DELETE, org=None, namespace=None, auth=auth)
        assert target.org == auth.org and target.namespace is None
        await gates.authorize(DELETE, auth, target, transport="http")
    for auth in (
        principal(Role.ADMIN, org="acme"),
        principal(Role.ORG_ADMIN, org="acme", creator="sa:bot"),
    ):
        target = gates.authz_target(DELETE, org=None, namespace=None, auth=auth)
        with pytest.raises(PermissionError):
            await gates.authorize(DELETE, auth, target, transport="http")


async def test_org_delete_refuses_an_org_admin_of_another_org_and_its_immediate(
    first_cell: _Deleting,
) -> None:
    with acting_as(ADMIN):
        await handlers.handle_create(OrgCreateInput(name="acme"))
    with acting_as(principal(Role.ORG_ADMIN, org="beta", namespaces=())):
        with pytest.raises(AuthInsufficientError):
            await handlers.handle_delete(OrgDeleteInput(name="acme"))
    with acting_as(principal(Role.ORG_ADMIN, org="acme", creator="sa:bot")):
        with pytest.raises(AuthInsufficientError):
            await handlers.handle_delete(OrgDeleteInput(name="acme"))
    with acting_as(OWNER), pytest.raises(ValidationError) as refused:
        await handlers.handle_delete(OrgDeleteInput(name="acme", immediate=True, reason="now"))
    assert refused.value.status_code == 422
    assert not first_cell.sent


async def test_a_platform_admin_does_not_delete_the_org_its_token_acts_in(
    first_cell: _Deleting,
) -> None:
    with acting_as(ADMIN):
        await handlers.handle_create(OrgCreateInput(name="ops"))
        with pytest.raises(ValidationError, match="token of another org"):
            await handlers.handle_delete(OrgDeleteInput(name="ops"))
    assert not first_cell.sent


async def test_the_orgs_own_org_admin_deletes_it_as_one_though_a_platform_admin_too(
    first_cell: _Deleting, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A sign-in that is both deletes its own org as its org admin: with the grace, at least
    a day of it whatever the setting says, and never at once. A platform admin's call from
    another org takes the setting as it is."""
    monkeypatch.setattr(settings, "org_delete_grace_days", 0)
    both = principal(Role.PLATFORM_ADMIN, Role.ORG_ADMIN, org="acme", namespaces=())
    with acting_as(ADMIN):
        await handlers.handle_create(OrgCreateInput(name="acme"))
        await handlers.handle_create(OrgCreateInput(name="beta"))
    with acting_as(both):
        with pytest.raises(ValidationError, match="immediate is a platform admin's alone"):
            await handlers.handle_delete(OrgDeleteInput(name="acme", immediate=True, reason="x"))
        row = await handlers.handle_delete(OrgDeleteInput(name="acme"))
    assert row.state == "suspended" and row.delete_requested_by.endswith(both.subject)
    assert len(row.receipt) == 64
    assert first_cell.sent[-1]["grace_s"] == 86400 and first_cell.sent[-1]["immediate"] is False
    with acting_as(ADMIN):
        await handlers.handle_delete(OrgDeleteInput(name="beta"))
    assert first_cell.sent[-1]["grace_s"] == 0


async def test_a_platform_admins_call_schedules_and_its_immediate_deletes_an_active_org(
    first_cell: _Deleting, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "org_delete_grace_days", 30)
    with acting_as(ADMIN):
        await handlers.handle_create(OrgCreateInput(name="acme"))
        await handlers.handle_create(OrgCreateInput(name="beta"))
        row = await handlers.handle_delete(OrgDeleteInput(name="acme", reason=" moving off "))
        assert row.state == "suspended" and row.delete_after and row.suspended_at
        assert row.delete_requested_by.endswith(ADMIN.subject) and row.delete_reason == "moving off"
        assert len(row.receipt) == 64 and row.receipt_url == "/org/deletion"
        assert row.legal_holds == []
        sent = first_cell.sent[-1]
        assert sent["grace_s"] == 30 * 86400 and sent["due"] is False
        assert sent["delete_receipt_sha256"] == hashlib.sha256(row.receipt.encode()).hexdigest()
        # A resend answers the schedule with no receipt and keeps the first one.
        again = await handlers.handle_delete(OrgDeleteInput(name="acme"))
        assert again.delete_after == row.delete_after and again.receipt == ""
        assert first_cell.rows["acme"]["delete_receipt_sha256"] == sent["delete_receipt_sha256"]
        # An asked reissue answers a new one in its place, how a lost receipt is had again.
        # The first call's facts stay.
        new = await handlers.handle_delete(OrgDeleteInput(name="acme", reissue_receipt=True))
        assert new.delete_after == row.delete_after and new.delete_reason == "moving off"
        assert len(new.receipt) == 64 and new.receipt != row.receipt
        kept = first_cell.rows["acme"]["delete_receipt_sha256"]
        assert kept == hashlib.sha256(new.receipt.encode()).hexdigest()
        now = await handlers.handle_delete(
            OrgDeleteInput(name="beta", immediate=True, reason="legal request")
        )
        assert now.state == "deleting" and now.delete_after is None


async def test_a_start_at_the_version_the_caller_read_never_deletes_an_org_changed_since(
    first_cell: _Deleting,
) -> None:
    """The dashboard's "Start deletion now" names the version its row showed: an org another
    platform admin reactivated since is refused, and nothing is written."""
    with acting_as(ADMIN):
        await handlers.handle_create(OrgCreateInput(name="acme"))
        await handlers.handle_delete(OrgDeleteInput(name="acme"))
        assert first_cell.sent[-1]["version"] is None
        await handlers.handle_update(OrgUpdateInput(name="acme", version=2, state="active"))
        read = OrgDeleteInput(name="acme", immediate=True, reason="legal request", version=2)
        with pytest.raises(PreconditionFailedError) as refused:
            await handlers.handle_delete(read)
        assert refused.value.extra["reason"] == "version"
        assert first_cell.sent[-1]["version"] == 2
        row = first_cell.rows["acme"]
        assert (row["state"], row["version"], row["delete_after"]) == ("active", 3, None)
        started = await handlers.handle_delete(read.model_copy(update={"version": 3}))
        assert (started.state, started.version) == ("deleting", 4) and started.receipt
        # A resend of the call that landed answers the deletion under way.
        again = await handlers.handle_delete(read.model_copy(update={"version": 3}))
        assert (again.state, again.version, again.receipt) == ("deleting", 4, "")


# -- the org admin's call, on the org's own cell -------------------------------------------------


async def test_an_org_admins_delete_is_served_by_the_orgs_own_cell(
    first_cell: _Deleting, monkeypatch: pytest.MonkeyPatch
) -> None:
    first_cell.place_on = ("eu-2", "eu-2.loom.example.com")
    with acting_as(ADMIN):
        await handlers.handle_create(OrgCreateInput(name="acme"))
    # The first cell holds none of the org's admins: it says where to send the deletion.
    with acting_as(OWNER), pytest.raises(PreconditionFailedError) as refused:
        await handlers.handle_delete(OrgDeleteInput(name="acme"))
    assert refused.value.extra["reason"] == "cell" and "eu-2.loom.example.com" in str(refused.value)
    monkeypatch.setattr(settings, "cell", "eu-2")
    monkeypatch.setattr(cell, "is_first", lambda: False)
    paths: list[str] = []
    asked = tenancy.ask_router

    async def _ask(org: str, what: str, method: str, path: str, **kw: Any) -> dict[str, Any]:
        paths.append(path)
        return await asked(org, what, method, path, **kw)

    monkeypatch.setattr(tenancy, "ask_router", _ask)
    with acting_as(OWNER):
        row = await handlers.handle_delete(OrgDeleteInput(name="acme", reason="done with it"))
    assert row.state == "suspended" and row.delete_requested_by.endswith(OWNER.subject)
    assert row.receipt_url == "https://eu-2.loom.example.com/org/deletion"
    assert paths[-1] == "/cells/v1/cells/eu-2/orgs/delete"
    assert first_cell.sent[-1]["immediate"] is False


async def test_with_no_directory_an_org_admins_delete_answers_503(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.core.errors import OrgRegistryUnavailableError

    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)
    monkeypatch.setattr(settings, "cell", "")
    monkeypatch.setattr(settings, "storage_authority", "postgres")
    monkeypatch.setattr(settings, "pg_dsn", "postgresql:///loom")
    with acting_as(OWNER), pytest.raises(OrgRegistryUnavailableError):
        await handlers.handle_delete(OrgDeleteInput(name="acme"))


async def test_the_receipt_is_mailed_to_the_callers_own_address(
    first_cell: _Deleting, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.identity.app import invites

    sent: list[dict[str, Any]] = []

    async def _to(org: str, maker: Any, subjects: list[str], **_: Any) -> list[str]:
        assert subjects == [ADMIN.subject]
        return ["ann@example.com"]

    async def _send(to: str, **kw: Any) -> bool:
        sent.append({"to": to, **kw})
        return True

    monkeypatch.setattr(mail, "can_send", lambda: True)
    monkeypatch.setattr(invites, "admins_to_mail", _to)
    monkeypatch.setattr(invites, "mail_maker", lambda org: None)
    monkeypatch.setattr(mail, "send_deletion_receipt", _send)
    with acting_as(ADMIN):
        await handlers.handle_create(OrgCreateInput(name="acme"))
        row = await handlers.handle_delete(OrgDeleteInput(name="acme"))
        assert row.emailed
        # A resend mails nothing; a reissue mails its new receipt.
        again = await handlers.handle_delete(OrgDeleteInput(name="acme"))
        assert not again.emailed
        new = await handlers.handle_delete(OrgDeleteInput(name="acme", reissue_receipt=True))
        assert new.emailed
    assert sent == [
        {"to": "ann@example.com", "org": "acme", "receipt": r, "url": "/org/deletion"}
        for r in (row.receipt, new.receipt)
    ]


# -- the job's due move through the router -------------------------------------------------------


async def test_on_a_cell_the_job_moves_its_due_orgs_through_the_routers_delete(
    first_cell: _Deleting, monkeypatch: pytest.MonkeyPatch
) -> None:
    first_cell.place_on = ("eu-2", "")
    with acting_as(ADMIN):
        for name in ("acme", "beta"):
            await handlers.handle_create(OrgCreateInput(name=name))
            await handlers.handle_delete(OrgDeleteInput(name=name))
    monkeypatch.setattr(settings, "cell", "eu-2")
    monkeypatch.setattr(cell, "is_first", lambda: False)
    first_cell.rows["acme"]["delete_after"] = (datetime.now(UTC) - timedelta(seconds=1)).isoformat()
    listed: list[dict[str, Any]] = []
    asked = first_cell.ask

    async def _ask(org: str, what: str, method: str, path: str, **kw: Any) -> dict[str, Any]:
        if path == "/cells/v1/cells/eu-2/orgs":
            listed.append(kw["params"])
            due = [
                first_cell._answer(r)
                for r in first_cell.rows.values()
                if r["state"] == "suspended"
                and datetime.fromisoformat(r["delete_after"]) <= datetime.now(UTC)
            ]
            return {"orgs": due}
        return await asked(org, what, method, path, **kw)

    monkeypatch.setattr(tenancy, "ask_router", _ask)
    await org_delete._start_due()
    assert listed == [
        {"after": "", "limit": str(org_delete.DUE_PAGE), "cell": "eu-2", "due": "true"}
    ]
    assert (
        first_cell.sent[-1]["due"] is True and first_cell.sent[-1]["actor"] == "worker:org_delete"
    )
    assert first_cell.rows["acme"]["state"] == "deleting"
    assert first_cell.rows["beta"]["state"] == "suspended"  # its grace has not passed


# -- the receipt ---------------------------------------------------------------------------------


def _row(**over: Any) -> dict[str, Any]:
    return {
        "org": "acme",
        "state": "suspended",
        "cell": "",
        "delete_after": "2026-02-01T00:00:00+00:00",
        "deleting_at": None,
        "deleted_at": None,
        "delete_receipt_sha256": hashlib.sha256(b"secret").hexdigest(),
        **over,
    }


STOP_FROM = datetime(2026, 2, 1, tzinfo=UTC)


@pytest.fixture
def records(monkeypatch: pytest.MonkeyPatch) -> dict[str, Deletion]:
    kept: dict[str, Deletion] = {}

    async def _record(org: str) -> Deletion | None:
        return kept.get(org)

    monkeypatch.setattr(org_deletions, "record", _record)
    monkeypatch.setattr(settings, "jwt_revocation_max_stale_seconds", 600.0)
    return kept


async def test_the_receipt_answers_the_schedule_then_the_progress_then_the_counts(
    records: dict[str, Deletion],
) -> None:
    assert await org_delete.receipt(_row(state="active", delete_after=None)) is None
    scheduled = await org_delete.receipt(_row())
    assert scheduled is not None
    assert (scheduled.state, scheduled.delete_after, scheduled.step) == (
        "suspended",
        "2026-02-01T00:00:00+00:00",
        None,
    )
    assert scheduled.wait_ends_at is None and scheduled.counts is None
    records["acme"] = Deletion(org="acme", stop_from=STOP_FROM, d_s=3600.0, step="wait")
    deleting = await org_delete.receipt(_row(state="deleting", deleting_at="2026-02-01T00:00:00"))
    assert deleting is not None and deleting.step == "wait"
    assert deleting.wait_ends_at == (STOP_FROM + timedelta(seconds=4200)).isoformat()
    assert deleting.counts is None and deleting.verified_at is None
    assert deleting.unreadable_at is None and deleting.backups_expire_at is None
    done = records["acme"]
    # On a cell, the content key step's commit and the shard step's drops.
    done.unreadable_at = STOP_FROM + timedelta(hours=1)
    done.backups_expire_at = STOP_FROM + timedelta(days=14)
    done.step, done.counts = "done", {"clickhouse": 0, "objects": 0}
    done.final_sums = {"2026-01-01": {"requests.write": 3}}
    done.verified_at = STOP_FROM + timedelta(hours=2)
    deleted = await org_delete.receipt(_row(state="deleted", delete_after=None))
    assert deleted is not None and deleted.step == "done"
    assert deleted.counts == {"clickhouse": 0, "objects": 0}
    assert deleted.final_sums == {"2026-01-01": {"requests.write": 3}}
    assert deleted.verified_at == done.verified_at.isoformat()
    assert deleted.unreadable_at == done.unreadable_at.isoformat()
    assert deleted.backups_expire_at == done.backups_expire_at.isoformat()
    # A cancelled record is no deletion's progress.
    done.step = "cancelled"
    cancelled = await org_delete.receipt(_row(state="deleting"))
    assert cancelled is not None and cancelled.step is None and cancelled.counts is None


async def test_org_get_answers_the_receipt(
    first_cell: _Deleting, records: dict[str, Deletion]
) -> None:
    with acting_as(ADMIN):
        await handlers.handle_create(OrgCreateInput(name="acme"))
        assert (await handlers.handle_get(OrgGetInput(name="acme"))).deletion is None
        await handlers.handle_delete(OrgDeleteInput(name="acme"))
        got = await handlers.handle_get(OrgGetInput(name="acme"))
    assert got.deletion is not None and got.deletion.delete_after == got.delete_after


async def test_another_cell_refuses_org_get_for_an_org_placed_elsewhere(
    first_cell: _Deleting, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The router reads an org placed on another cell to a later cell as missing: the cell
    answers that it is not the first cell, as for any org op, never 404."""
    from server.core.errors import NotFoundError, OrgRegistryUnavailableError

    first_cell.place_on = ("eu-2", "")
    with acting_as(ADMIN):
        await handlers.handle_create(OrgCreateInput(name="acme"))
    monkeypatch.setattr(settings, "cell", "eu-2")
    monkeypatch.setattr(cell, "is_first", lambda: False)
    with acting_as(ADMIN):
        assert (await handlers.handle_get(OrgGetInput(name="acme"))).name == "acme"
        with pytest.raises(OrgRegistryUnavailableError, match="not the first cell"):
            await handlers.handle_get(OrgGetInput(name="beta"))
    monkeypatch.setattr(cell, "is_first", lambda: True)
    with acting_as(ADMIN), pytest.raises(NotFoundError):
        await handlers.handle_get(OrgGetInput(name="beta"))


class _NoLimit:
    def __init__(self) -> None:
        self.failed = 0

    async def blocked(self, key: str) -> bool:
        return False

    async def record(self, key: str) -> None:
        self.failed += 1


@pytest.fixture
def link(records: dict[str, Deletion], monkeypatch: pytest.MonkeyPatch) -> Any:
    """The receipt route with no router, the directory's row on a dict."""
    rows = {"acme": _row()}

    async def _directory_row(org: str) -> dict[str, Any]:
        from server.core.errors import NotFoundError

        if org not in rows:
            raise NotFoundError("no org")
        return rows[org]

    async def _held(org: str, **_: Any) -> bool:
        return True

    monkeypatch.setattr(settings, "cell", "")
    monkeypatch.setattr(settings, "storage_authority", "clickhouse")
    monkeypatch.setattr(org_claims, "directory_row", _directory_row)
    monkeypatch.setattr(tenancy, "is_held", _held)
    limit = _NoLimit()
    monkeypatch.setattr(receipt_route, "_failed_by_address", limit)
    app = FastAPI()
    receipt_route.attach(app)
    return TestClient(app), rows, limit


def test_the_receipt_link_answers_where_the_deletion_is_and_404_for_an_unknown_one(
    link: Any, records: dict[str, Deletion]
) -> None:
    client, rows, limit = link
    assert client.get("/org/deletion").status_code == 200
    answered = client.post("/org/deletion", json={"org": "acme", "receipt": "secret"})
    assert (
        answered.status_code == 200
        and answered.json()["delete_after"] == rows["acme"]["delete_after"]
    )
    # The form posts the same fields and is answered a page; a refusal shows the form again.
    form = client.post("/org/deletion", data={"org": "acme", "receipt": "secret"})
    assert form.status_code == 200 and form.headers["content-type"].startswith("text/html")
    assert "suspended" in form.text and rows["acme"]["delete_after"] in form.text
    unknown = client.post("/org/deletion", data={"org": "acme", "receipt": "guess"})
    assert unknown.status_code == 404 and "this receipt" in unknown.text
    assert 'name="receipt"' in unknown.text
    limit.failed = 0
    rows["acme"] = _row(state="deleting")
    unreadable = STOP_FROM + timedelta(hours=1)
    records["acme"] = Deletion(
        org="acme", stop_from=STOP_FROM, d_s=0.0, step="erase", unreadable_at=unreadable
    )
    progress = client.post("/org/deletion", json={"org": "acme", "receipt": "secret"}).json()
    assert (progress["step"], progress["unreadable_at"]) == ("erase", unreadable.isoformat())
    page = client.post("/org/deletion", data={"org": "acme", "receipt": "secret"}).text
    assert "Sealed content unreadable" in page and unreadable.isoformat() in page
    for bad in ({"org": "acme", "receipt": "guess"}, {"org": "beta", "receipt": "secret"}, {}):
        assert client.post("/org/deletion", json=bad).status_code == 404
    assert limit.failed == 3
    # A row of another cell is that cell's to answer.
    rows["acme"] = _row(cell="eu-2")
    assert (
        client.post("/org/deletion", json={"org": "acme", "receipt": "secret"}).status_code == 404
    )
    # A reactivated org's deletion is gone, and with it the receipt's hash.
    rows["acme"] = _row(state="active", delete_after=None, delete_receipt_sha256=None)
    assert (
        client.post("/org/deletion", json={"org": "acme", "receipt": "secret"}).status_code == 404
    )


def test_too_many_unknown_receipts_answer_429_with_when_to_try_again(
    link: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, _, _ = link

    class _Blocked(_NoLimit):
        window_s = 900

        async def blocked(self, key: str) -> bool:
            return True

    monkeypatch.setattr(receipt_route, "_failed_by_address", _Blocked())
    posted = {"org": "acme", "receipt": "secret"}
    for answered in (
        client.post("/org/deletion", json=posted),
        client.post("/org/deletion", data=posted),
    ):
        assert answered.status_code == 429 and answered.headers["retry-after"] == "900"


def test_where_no_directory_is_kept_the_receipt_link_answers_404(
    link: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, _, _ = link
    monkeypatch.setattr(settings, "storage_authority", "postgres")
    monkeypatch.setattr(settings, "pg_dsn", "postgresql:///loom")
    assert (
        client.post("/org/deletion", json={"org": "acme", "receipt": "secret"}).status_code == 404
    )
