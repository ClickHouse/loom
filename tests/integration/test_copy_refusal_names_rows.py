"""A namespace restore or rollback refused for the text of its rows names them, against a
running server of either storage authority: the 422 of a previous deletion and the 422
of a blacklist pattern list the refused rows by key and agent, serve no value, and write
no memory. The same restore or rollback goes through without the listed rows.

Skips without LOOM_BASE_URL (tests/integration/conftest.py).
"""

from __future__ import annotations

import uuid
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
ROW = {"memory_key": "refused", "agent": "a"}


@pytest.fixture
def call(control_plane_url: str, mint_test_token: Any) -> Any:
    org = unique_org("copyrefusal")
    token = mint_test_token(org=org, namespaces=["*"], roles=["writer", "admin", "org_admin"])

    async def _call(op: str, body: dict[str, Any]) -> httpx.Response:
        async with httpx.AsyncClient(base_url=control_plane_url, timeout=60.0) as c:
            return await c.post(
                f"/v1/{op}",
                json={"org": org, **body},
                headers={"Authorization": f"Bearer {token}"},
            )

    return _call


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


def _named_alone(detail: dict[str, Any]) -> None:
    assert detail["refused_rows"] == [ROW] and detail["refused_rows_total"] == 1, detail
    assert detail["message"].startswith("'refused' (agent 'a'): "), detail
    assert "falcon" not in str(detail), detail


def _without_refused(snapshot: dict[str, Any]) -> dict[str, Any]:
    kept = [m for m in snapshot["memories"] if m["memory_key"] != "refused"]
    return {**snapshot, "memories": kept, "memory_count": len(kept)}


async def test_a_restore_names_the_row_a_previous_deletion_refuses(call: Any) -> None:
    """Fails when the restore of a payload that holds a text the target's writers deleted
    answers the write fence's 422, which names no row, or writes a row of the payload."""
    snapshot = await _snapshot_of_two(call)
    target = _name("target")
    await _set(call, target, "gone", DELETED)
    await _delete(call, target, "gone")

    refused = await call("namespace.restore", {"target_namespace": target, "payload": snapshot})
    assert refused.status_code == 422, refused.text
    detail = refused.json()["detail"]
    assert detail["code"] == "VALIDATION_FAILED" and detail["reason"] == "forgotten", detail
    _named_alone(detail)
    await _serves(call, target, "kept", None)

    # The same snapshot, less the listed row, is restored: the refusal recorded nothing.
    restored = await call(
        "namespace.restore", {"target_namespace": target, "payload": _without_refused(snapshot)}
    )
    assert restored.status_code == 200 and restored.json()["restored"] is True, restored.text
    await _serves(call, target, "kept", KEPT)
    await _serves(call, target, "refused", None)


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
