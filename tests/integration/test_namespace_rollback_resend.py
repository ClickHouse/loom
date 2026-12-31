"""`namespace.rollback` sent again after `truncated` goes on past the keys an earlier call
returned, against a live Loom: under the Postgres authority too, where a reinstated head
reaches ClickHouse through its commit and publication and the change read compares it
with the version it went back to."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest

from tests.integration._eventually import eventually
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio

ORG = unique_org("rollback-resend")
EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
KEYS = ("k1", "k2", "k3")


async def test_a_rollback_sent_again_goes_on_past_the_keys_it_returned(
    control_plane_url: str, mint_test_token: Any
) -> None:
    """Three keys, each written again after an instant. A rollback to the instant applied
    with a bound of one key, then sent again twice. Fails when a call sent again plans a
    key an earlier one returned, so the keys past the first are never reached, or when a
    dry run after the last call still counts a change."""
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

        for key in KEYS:
            await put(key, f"{key} as of the instant")
        first = [(await versions(key, 1))[0] for key in KEYS]
        # Inclusive to the microsecond: the instant of the newest first version.
        as_of = (EPOCH + timedelta(microseconds=max(first) // 1_000)).isoformat()
        for key in KEYS:
            await put(key, f"{key} written since")
        for key in KEYS:
            await versions(key, 2)

        returned: list[str] = []
        for left in (True, True, False):
            out = await call("namespace.rollback", as_of=as_of, max_keys=1, dry_run=False)
            assert (out["reinstate"], out["remove"], out["truncated"]) == (1, 0, left), out
            returned += [m["memory_key"] for m in out["sample"]]
        assert sorted(returned) == list(KEYS), returned

        plan = await call("namespace.rollback", as_of=as_of)
        assert (plan["reinstate"], plan["remove"], plan["truncated"]) == (0, 0, False), plan
        for key in KEYS:
            got = await call("memory.get", agent="a", memory_key=key)
            assert got["value"] == f"{key} as of the instant", got
