"""The instant of `namespace.rollback`, against a live Loom + ClickHouse. It is inclusive
to the microsecond: a rollback to the recorded time of a version keeps that version. A key
an `anonymize` expiry rewrote after it goes back to the version the expiry wrote, and a key
whose version then such an expiry covers under the key's other name is not put back. In
these cases its head under the name planned is the delete a labelled write left, which
stays, and the head removed is the other name's, of a key created there since."""

from __future__ import annotations

import json
import time
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest

from tests.integration._eventually import eventually
from tests.integration._resources import unique_org
from tests.integration._rollback_moved_key import (
    assert_left,
    assert_put_back,
    assert_removed,
    rolled_back_over_later_writes,
    rolled_back_to_before_the_move,
)

pytestmark = pytest.mark.asyncio

ORG = unique_org("rollback-boundary")
EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


async def _insert_first_version(ns: str, key: str, value: str, version: int) -> None:
    """Agent a's first version of `key` at `version`, through the memory insert funnel."""
    from server.core.ch import get_client
    from server.core.hashing import sha256_value
    from server.memory import store

    row = store.build_first_version_row(
        {
            "org": ORG,
            "namespace": ns,
            "agent": "a",
            "user_id": "-",
            "session_id": "-",
            "memory_key": key,
            "memory_type": "semantic",
            "value": json.dumps(value),
            "value_json": "{}",
            "content_sha256": sha256_value(value),
            "confidence": 1.0,
            "actor": "process:itest",
            "source_class": "asserted",
            "version": version,
        },
        now=datetime.now(UTC).replace(tzinfo=None),
    )
    ch = get_client()
    await ch.connect()
    try:
        await store.insert_memory_versions([row], ch=ch)
    finally:
        await ch.disconnect()


async def test_rollback_keeps_version_at_its_recorded_time(
    control_plane_url: str, mint_test_token: Any
) -> None:
    """Two versions of a key. A rollback whose `as_of` is the recorded time of the first,
    to the microsecond, keeps the first and drops the second; one microsecond earlier
    the key did not exist yet. Fails when the threshold is floored to the microsecond:
    the first version, stamped inside it, is then above the threshold and dropped."""
    ns = f"rb-{uuid.uuid4().hex[:8]}"
    token = mint_test_token(org=ORG, namespaces=[ns], roles=["admin"])
    headers = {"Authorization": f"Bearer {token}"}

    async with httpx.AsyncClient(base_url=control_plane_url, timeout=60.0) as client:

        async def call(op: str, **body: Any) -> dict[str, Any]:
            r = await client.post(
                f"/v1/{op}", json={"org": ORG, "namespace": ns, **body}, headers=headers
            )
            assert r.status_code == 200, f"{op}: {r.status_code} {r.text[:400]}"
            return dict(r.json())

        async def put(key: str, value: str) -> None:
            await call("memory.set", agent="a", memory_key=key, memory_type="semantic", value=value)

        async def versions(key: str, n: int) -> list[int]:
            async def _held() -> list[int] | None:
                rows = (await call("memory.history", agent="a", memory_key=key))["rows"]
                return [int(r["version"]) for r in rows] if len(rows) >= n else None

            return await eventually(_held, description=f"{n} versions of {key}")

        # An older key, so an instant before the key under test is inside the history.
        await put("older", "written before the key under test")
        await versions("older", 1)

        # A stamp is epoch nanoseconds; one on a whole microsecond would not tell an
        # inclusive bound from a floored one, and a clock that counts microseconds (macOS)
        # draws only those. The first version is written with a sub-microsecond part.
        key = "fact"
        first = time.time_ns() // 1_000 * 1_000 + 500
        await _insert_first_version(ns, key, "the first value", first)
        assert await versions(key, 1) == [first]
        await put(key, "the second value")
        second, held_first = await versions(key, 2)
        assert held_first == first and second > first

        recorded_at = EPOCH + timedelta(microseconds=first // 1_000)
        plan = await call("namespace.rollback", as_of=recorded_at.isoformat(), memory_keys=[key])
        assert first <= plan["version_at"] < second, plan
        assert (plan["reinstate"], plan["remove"]) == (1, 0), plan
        assert plan["sample"] == [
            {
                "memory_key": key,
                "agent": "a",
                "action": "reinstate",
                "version_from": second,
                "version_to": first,
            }
        ], plan

        earlier = recorded_at - timedelta(microseconds=1)
        before = await call("namespace.rollback", as_of=earlier.isoformat(), memory_keys=[key])
        assert before["version_at"] < first, before
        assert (before["reinstate"], before["remove"]) == (0, 1), before
        assert before["sample"][0]["action"] == "remove", before

        applied = await call(
            "namespace.rollback", as_of=recorded_at.isoformat(), memory_keys=[key], dry_run=False
        )
        assert (applied["reinstate"], applied["remove"]) == (1, 0), applied

        async def _reinstated() -> dict[str, Any] | None:
            got = await call("memory.get", agent="a", memory_key=key)
            return got if got.get("value") == "the first value" else None

        got = await eventually(_reinstated, description="the first value as the head")
        assert got["found"] is True, got
        untouched = await call("memory.get", agent="a", memory_key="older")
        assert untouched["value"] == "written before the key under test", untouched


async def test_rollback_to_before_an_anonymize_expiry_writes_the_expirys_version(
    control_plane_url: str, mint_test_token: Any
) -> None:
    """A key under an `anonymize` expiry, written again once the expiry fired. A rollback
    to the recorded time of the key's first version writes the version the expiry wrote
    as the head, and `memory.history` serves no text of the key."""
    ns = f"rb-{uuid.uuid4().hex[:8]}"
    token = mint_test_token(org=ORG, namespaces=[ns], roles=["admin"])
    headers = {"Authorization": f"Bearer {token}"}
    key = "fact"

    async with httpx.AsyncClient(base_url=control_plane_url, timeout=60.0) as client:

        async def call(op: str, **body: Any) -> dict[str, Any]:
            r = await client.post(
                f"/v1/{op}", json={"org": ORG, "namespace": ns, **body}, headers=headers
            )
            assert r.status_code == 200, f"{op}: {r.status_code} {r.text[:400]}"
            return dict(r.json())

        async def put(value: str, **timer: Any) -> dict[str, Any]:
            body = {"memory_key": key, "memory_type": "semantic", "value": value, **timer}
            return await call("memory.set", agent="a", **body)

        async def history(n: int) -> list[dict[str, Any]]:
            async def _held() -> list[dict[str, Any]] | None:
                rows = (await call("memory.history", agent="a", memory_key=key))["rows"]
                return list(rows) if len(rows) >= n else None

            return await eventually(_held, description=f"{n} versions of {key}")

        # The version comes from the write's answer: the key leaves the reads with its timer.
        timer = {"ttl_seconds": 1, "on_expire": "anonymize", "expire_reason": "retention"}
        first = int((await put("a private note", **timer))["version"])
        as_of = (EPOCH + timedelta(microseconds=first // 1_000)).isoformat()

        async def _anonymized() -> int | None:
            # The sweep takes the key once its expiry has passed and its scan sees the row.
            await call("memory.sweep_expired")
            rows = (await call("memory.history", agent="a", memory_key=key))["rows"]
            marked = [r for r in rows if r["redaction_reason"] == "expired:anonymize|retention"]
            return int(marked[0]["version"]) if marked else None

        expired = await eventually(
            _anonymized, max_wait=30.0, interval=1.0, description="the expiry anonymized the key"
        )
        left = await call("namespace.rollback", as_of=as_of, memory_keys=[key])
        assert first <= left["version_at"] < expired, left
        assert (left["reinstate"], left["remove"], left["sample"]) == (0, 0, []), left

        await put("the note, written again")
        second = int((await history(3))[0]["version"])
        plan = await call("namespace.rollback", as_of=as_of, memory_keys=[key])
        assert (plan["reinstate"], plan["remove"]) == (1, 0), plan
        assert plan["sample"] == [
            {
                "memory_key": key,
                "agent": "a",
                "action": "reinstate",
                "version_from": second,
                "version_to": expired,
            }
        ], plan
        applied = await call("namespace.rollback", as_of=as_of, memory_keys=[key], dry_run=False)
        assert (applied["reinstate"], applied["remove"]) == (1, 0), applied

        async def _set_back() -> dict[str, Any] | None:
            got = await call("memory.get", agent="a", memory_key=key)
            return got if got.get("value") == "[EXPIRED]" else None

        head = await eventually(_set_back, description="the expiry's version as the head")
        assert head["found"] is True and int(head["version"]) > second, head
        rows = await history(4)
        assert {int(r["version"]) for r in rows} >= {first, expired, second}, rows
        assert [r["value"] for r in rows] == [None] * len(rows), rows
        served = json.dumps(rows)
        assert "a private note" not in served and "written again" not in served, rows
        again = await call("namespace.rollback", as_of=as_of, memory_keys=[key])
        assert (again["reinstate"], again["remove"], again["sample"]) == (0, 0, []), again


async def test_a_rollback_leaves_a_key_an_expiry_under_its_other_name_covers(
    monkeypatch: pytest.MonkeyPatch, mint_test_token: Any
) -> None:
    """A key written in a namespace, then stored in the namespace's derived shadow by a
    labelled write and anonymized there by its timer: a rollback to the recorded time of
    the first version puts that version back under neither name, and `memory.history`
    serves no text of the key (`_rollback_moved_key`)."""
    assert_left(await rolled_back_to_before_the_move(monkeypatch, mint_test_token))


async def test_a_rollback_over_an_expired_key_written_again_puts_back_only_what_no_expiry_covers(
    monkeypatch: pytest.MonkeyPatch, mint_test_token: Any
) -> None:
    """The same key, written twice more after its expiry: both values are stored in the
    shadow, over the expiry's version. A rollback to the recorded time of the first of
    those writes puts that value back, above the expiry's version, which covers nothing of
    it. A rollback to the recorded time of the key's first version then puts no version
    back: the namespace's head stays the delete the labelled write left, and the shadow's
    head, of a key created there since, is removed (`_rollback_moved_key`)."""
    later, first = await rolled_back_over_later_writes(monkeypatch, mint_test_token)
    assert_put_back(later)
    assert_removed(first)
