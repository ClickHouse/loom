# ruff: noqa: F811 — the fixtures are imported and named in signatures
"""A live registration's row in `credentials.list`, against a real ClickHouse user on the
test's own server, through the real HTTP router in this process: its age is its stored
credential's token time, which a rotation restarts and a spec, an approval or a check
keeps; its last verification is its last passing check, which a failing one leaves as it
was; and its removal takes the row out of every list and leaves no credential in the
registration's head row."""

from __future__ import annotations

import asyncio
import uuid
from typing import Any

import pytest

from tests.integration._live_targets import (  # noqa: F401 — fixture reuse
    LiveTargets,
    head,
    live_targets,
    post,
    served,
    store,
    token,
)
from tests.integration._resources import unique_org

pytestmark = pytest.mark.lite_differs(
    "creates ClickHouse users; chDB runs every statement as its one user"
)

NS, NAME = "analytics", "events"


@pytest.fixture(autouse=True)
def every_replica_current(monkeypatch: pytest.MonkeyPatch) -> None:
    """This process sends no heartbeat: a replica a past run left in the fleet table does
    not hold a write back."""
    from server.auth import machines

    async def current(ch: Any, migration: int) -> bool | None:
        return True

    monkeypatch.setattr(machines, "fleet_state", current)


def _spec() -> dict[str, Any]:
    """One operation over the run database's events table."""
    return {
        "description": "Events counted by day.",
        "operations": [
            {
                "id": "daily",
                "title": "Events by day",
                "description": "The event count of each day, the latest first.",
                "sql": "SELECT day, n FROM events ORDER BY day DESC LIMIT 10",
                "params": [],
                "columns": [{"name": "day", "type": "Date"}, {"name": "n", "type": "UInt64"}],
                "golden_params": {},
            }
        ],
    }


async def _row(served: Any, bearer: str, org: str) -> dict[str, Any]:
    """The registration's one row in its admin's list."""
    listed = await post(served, bearer, "credentials.list", {"org": org})
    assert listed.status_code == 200, listed.text[:500]
    [row] = [c for c in listed.json()["credentials"] if c["kind"] == "live_registration"]
    return dict(row)


async def _stored(org: str) -> dict[str, Any]:
    row = await head(org, NS, NAME)
    assert row is not None
    return row


def _same_instant(listed: str | None, stored: Any) -> bool:
    """Whether a listed time is the stored one, which a naive column holds in UTC."""
    from datetime import datetime

    from server.core.datetimes import as_aware_utc

    return listed is not None and datetime.fromisoformat(listed) == as_aware_utc(stored)


async def test_a_live_registration_ages_from_its_credential_and_verifies_by_its_checks(
    served: Any, live_targets: LiveTargets, mint_test_token: Any
) -> None:
    """Fails when the row's age is not its credential's token time, when a rotation does
    not restart it or a spec, an approval or a check moves it, when the last verification
    is not the last passing check, or when a removed registration stays listed or keeps
    its credential."""
    from server.core.secrets_at_rest import sealed_at

    user = live_targets.user("live_cred")
    org = unique_org("cred-live")
    admin = token(mint_test_token, org, NS, "admin")
    where = {"org": org, "namespace": NS, "name": NAME}
    added = await post(served, admin, "live.source.add", {**where, **user})
    assert added.status_code == 200, added.text[:800]

    stored = await _stored(org)
    first = await _row(served, admin, org)
    sealed = sealed_at(stored["credential_enc"])
    assert _same_instant(first["sealed_at"], sealed) and first["age_days"] == 0
    assert _same_instant(first["verified_at"], stored["check_ok_at"])
    assert first["holder"] == {"kind": "registration", "namespace": NS, "name": NAME}

    # A passing check moves the verification and keeps the age.
    await asyncio.sleep(1.1)
    checked = await post(served, admin, "live.source.check", where)
    assert checked.status_code == 200, checked.text[:800]
    stored = await _stored(org)
    row = await _row(served, admin, org)
    assert row["sealed_at"] == first["sealed_at"]
    assert _same_instant(row["verified_at"], stored["check_ok_at"])
    assert row["verified_at"] != first["verified_at"]

    # A spec and its approval keep the age.
    set_ = await post(served, admin, "live.source.set_spec", {**where, "spec": _spec()})
    assert set_.status_code == 200, set_.text[:800]
    approved = await post(
        served, admin, "live.source.approve", {**where, "digest": set_.json()["digest"]}
    )
    assert approved.status_code == 200, approved.text[:800]
    assert (await _row(served, admin, org))["sealed_at"] == first["sealed_at"]

    # A failing check leaves the verification as it was.
    verified = (await _row(served, admin, org))["verified_at"]
    second = uuid.uuid4().hex
    live_targets.ch.command(f"ALTER USER {user['login']} IDENTIFIED BY '{second}'")
    failed = await post(served, admin, "live.source.check", where)
    assert failed.status_code == 200, failed.text[:800]
    assert failed.json()["check_state"] != "ready"
    row = await _row(served, admin, org)
    assert (row["sealed_at"], row["verified_at"]) == (first["sealed_at"], verified)

    # A rotation restarts the age.
    rotated = await post(served, admin, "live.source.rotate", {**where, "credential": second})
    assert rotated.status_code == 200, rotated.text[:800]
    row = await _row(served, admin, org)
    assert row["sealed_at"] > first["sealed_at"] and row["age_days"] == 0
    assert _same_instant(row["sealed_at"], sealed_at((await _stored(org))["credential_enc"]))

    # The removal takes the row out of every list, and the head keeps no credential.
    removed = await post(served, admin, "live.source.remove", {**where, "apply": True})
    assert removed.status_code == 200, removed.text[:800]
    org_admin = mint_test_token(
        org=org,
        namespaces=["*"],
        roles=["org_admin"],
        subject=f"owner-{org}@example.com",
        is_service_account=False,
    )
    for bearer in (admin, org_admin):
        listed = await post(served, bearer, "credentials.list", {"org": org})
        assert listed.status_code == 200, listed.text[:500]
        assert not any(c["kind"] == "live_registration" for c in listed.json()["credentials"])
    gone = await _stored(org)
    assert (gone["deleted"], gone["credential_enc"]) == (1, "")
