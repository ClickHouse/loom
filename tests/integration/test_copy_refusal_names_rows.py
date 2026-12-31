"""A namespace restore or rollback refused for the text of its rows names them, against a
running server of either storage authority: the 422 of a previous deletion and the 422
of a blacklist pattern list the refused rows by key, agent, user and session, serve no
value, and write no memory. The same restore or rollback goes through without the listed
rows, and a restore refused for a deleted text keeps its target and its caller's admin
grant, and records nothing.

Skips without LOOM_BASE_URL (tests/integration/conftest.py).
"""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest

from tests.integration._eventually import eventually
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio

EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
KEPT = "the deploy window is tuesday"
DELETED = "cedar falcon lands at noon"
ROW = {"memory_key": "refused", "agent": "a", "user_id": "-", "session_id": "-"}
# The subject `mint_test_token` mints for.
CALLER = "test-suite"


@pytest.fixture
async def call(control_plane_url: str, mint_test_token: Any) -> AsyncIterator[Any]:
    org = unique_org("copyrefusal")
    token = mint_test_token(org=org, namespaces=["*"], roles=["writer", "admin", "org_admin"])

    # The blacklist probe must check the worker that will serve the restore.
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=60.0) as c:

        async def _call(op: str, body: dict[str, Any]) -> httpx.Response:
            return await c.post(
                f"/v1/{op}",
                json={"org": org, **body},
                headers={"Authorization": f"Bearer {token}"},
            )

        yield _call


def _name(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:8]}"


async def _set(call: Any, ns: str, key: str, value: str) -> None:
    row = {"agent": "a", "memory_key": key, "memory_type": "semantic", "value": value}
    r = await call("memory.set", {"namespace": ns, **row})
    assert r.status_code == 200, r.text


async def _delete(call: Any, ns: str, key: str) -> None:
    r = await call("memory.delete", {"namespace": ns, "agent": "a", "memory_key": key})
    assert r.status_code == 200 and r.json()["tombstoned"] is True, r.text


async def _serves(call: Any, ns: str, key: str, value: str | None) -> None:
    """`key` reads `value`, or is not found when `value` is None."""

    async def _read() -> bool:
        r = await call("memory.get", {"namespace": ns, "agent": "a", "memory_key": key})
        assert r.status_code == 200, r.text
        got = r.json()
        return got.get("value") == value if value is not None else got["found"] is False

    await eventually(_read, description=f"{key} reads {value!r}")


async def _snapshot_of_two(call: Any) -> dict[str, Any]:
    """A snapshot of a namespace that holds `kept` and, under `refused`, DELETED."""
    source = _name("src")
    await _set(call, source, "kept", KEPT)
    await _set(call, source, "refused", DELETED)

    async def _taken() -> dict[str, Any] | None:
        r = await call("namespace.snapshot", {"namespace": source})
        assert r.status_code == 200, r.text
        return r.json() if r.json()["memory_count"] == 2 else None

    return await eventually(_taken, description="a snapshot of both rows")


async def _restores_recorded(call: Any, ns: str) -> list[dict[str, Any]]:
    """The subjects of the audit rows the restores into `ns` wrote for what they stored.
    The row the transport writes for an answered call carries the request and no counts."""
    r = await call("audit.list", {"namespace": ns, "event_type": "namespace.restore"})
    assert r.status_code == 200, r.text
    subjects = [json.loads(row["subject"]) for row in r.json()["rows"]]
    return [s for s in subjects if "counts" in s]


async def _admins(call: Any, ns: str) -> list[str]:
    r = await call("grants.list", {"namespace": ns})
    assert r.status_code == 200, r.text
    return [g["subject"] for g in r.json()["rows"] if g["role"] == "admin"]


def _named_alone(detail: dict[str, Any]) -> None:
    assert detail["refused_rows"] == [ROW] and detail["refused_rows_total"] == 1, detail
    assert detail["message"].startswith("'refused' (agent 'a'): "), detail
    assert "falcon" not in str(detail), detail


def _without_refused(snapshot: dict[str, Any]) -> dict[str, Any]:
    kept = [m for m in snapshot["memories"] if m["memory_key"] != "refused"]
    return {**snapshot, "memories": kept, "memory_count": len(kept)}


async def test_a_restore_names_the_row_a_previous_deletion_refuses(call: Any) -> None:
    """Fails when the restore of a payload that holds a text the target's writers deleted
    answers the write fence's 422, which names no row, or writes a row of the payload, or
    when the refused restore leaves no admin grant for its caller, records a restore, or
    keeps the same snapshot from being restored without the listed row."""
    snapshot = await _snapshot_of_two(call)
    target = _name("target")
    await _set(call, target, "gone", DELETED)
    await _delete(call, target, "gone")
    # A write under a token registers its namespace and grants nothing.
    assert await _admins(call, target) == []

    refused = await call("namespace.restore", {"target_namespace": target, "payload": snapshot})
    assert refused.status_code == 422, refused.text
    detail = refused.json()["detail"]
    assert detail["code"] == "VALIDATION_FAILED" and detail["reason"] == "forgotten", detail
    _named_alone(detail)
    # What the refused restore leaves: its target and its caller's admin grant, written
    # before the deleted texts are read, and no memory and no record of a restore.
    registered = await call("namespace.get", {"namespace": target})
    assert registered.status_code == 200, registered.text
    assert (registered.json()["found"], registered.json()["active"]) == (True, True)
    assert await _admins(call, target) == [CALLER]
    await _serves(call, target, "kept", None)
    await _serves(call, target, "refused", None)
    assert await _restores_recorded(call, target) == []

    # The same snapshot, less the listed row, is restored under its own id.
    restored = await call(
        "namespace.restore", {"target_namespace": target, "payload": _without_refused(snapshot)}
    )
    assert restored.status_code == 200 and restored.json()["restored"] is True, restored.text
    assert restored.json()["snapshot_id"] == snapshot["snapshot_id"], restored.text
    await _serves(call, target, "kept", KEPT)
    await _serves(call, target, "refused", None)
    (recorded,) = await _restores_recorded(call, target)
    assert recorded["snapshot_id"] == snapshot["snapshot_id"], recorded
    assert recorded["counts"]["memories"] == 1, recorded


async def test_a_restore_names_the_row_a_pattern_refuses(call: Any) -> None:
    """Fails when the restore of a payload that holds a blacklisted text answers the
    single write's 422, which names no row, or creates the rows that are not refused."""
    snapshot = await _snapshot_of_two(call)
    target = _name("target")
    await _set(call, target, "first", "the target exists before its pattern")
    added = await call("blacklist.add", {"namespace": target, "pattern": "falcon"})
    assert added.status_code == 200, added.text

    async def _in_force() -> bool:
        row = {"agent": "a", "memory_key": "probe", "memory_type": "semantic", "value": DELETED}
        r = await call("memory.set", {"namespace": target, **row})
        return r.status_code == 422 and r.json()["detail"]["code"] == "BLACKLISTED"

    await eventually(_in_force, description="the pattern refuses a write")

    refused = await call("namespace.restore", {"target_namespace": target, "payload": snapshot})
    assert refused.status_code == 422, refused.text
    detail = refused.json()["detail"]
    assert detail["code"] == "BLACKLISTED" and detail["scope"] == "namespace", detail
    _named_alone(detail)
    await _serves(call, target, "kept", None)

    restored = await call(
        "namespace.restore", {"target_namespace": target, "payload": _without_refused(snapshot)}
    )
    assert restored.status_code == 200 and restored.json()["restored"] is True, restored.text
    await _serves(call, target, "kept", KEPT)


async def test_a_rollback_names_the_row_a_previous_deletion_refuses(call: Any) -> None:
    """Fails when a rollback to an instant before a deletion, which would reinstate the
    deleted text, answers the write fence's 422, which names no row, or reinstates the
    other key of its plan."""
    ns = _name("rb")
    await _set(call, ns, "kept", KEPT)
    await _set(call, ns, "refused", DELETED)

    async def _first_versions() -> list[int] | None:
        stamps = []
        for key in ("kept", "refused"):
            r = await call("memory.history", {"namespace": ns, "agent": "a", "memory_key": key})
            assert r.status_code == 200, r.text
            stamps += [int(v["version"]) for v in r.json()["rows"]]
        return stamps if len(stamps) == 2 else None

    written = max(await eventually(_first_versions, description="both first versions"))
    # The recorded time of the later first version, rounded up to its microsecond.
    as_of = (EPOCH + timedelta(microseconds=written // 1_000 + 1)).isoformat()
    await _set(call, ns, "kept", "the deploy window moved to friday")
    await _delete(call, ns, "refused")

    async def _planned() -> bool:
        r = await call("namespace.rollback", {"namespace": ns, "as_of": as_of})
        assert r.status_code == 200, r.text
        return (r.json()["reinstate"], r.json()["remove"]) == (2, 0)

    await eventually(_planned, description="a plan that reinstates both keys")

    refused = await call("namespace.rollback", {"namespace": ns, "as_of": as_of, "dry_run": False})
    assert refused.status_code == 422, refused.text
    detail = refused.json()["detail"]
    assert detail["code"] == "VALIDATION_FAILED" and detail["reason"] == "forgotten", detail
    _named_alone(detail)
    await _serves(call, ns, "kept", "the deploy window moved to friday")

    # The other key alone is rolled back.
    rolled = await call(
        "namespace.rollback",
        {"namespace": ns, "as_of": as_of, "dry_run": False, "memory_keys": ["kept"]},
    )
    assert rolled.status_code == 200 and rolled.json()["reinstate"] == 1, rolled.text
    await _serves(call, ns, "kept", KEPT)
    await _serves(call, ns, "refused", None)
