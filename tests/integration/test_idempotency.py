"""Server-side idempotency cache (loom.idempotency, ReplacingMergeTree with TTL).

Walks `Idempotency-Key` through the transport middleware:
  - same key + same body → replay (no double-execution)
  - same key + different body → 409 IDEMPOTENT_CONFLICT
  - different keys → both execute
  - no key → bypass (always executes)
  - cache hit short-circuits handler (verified by deleting underlying state)
  - cross-operation isolation (same key different op = miss; different body)
  - expired entry → miss
"""

from __future__ import annotations

import os
import sys
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "sdk" / "python"))
sys.path.insert(0, str(ROOT))

from tests.integration._eventually import acl_change_adopted_async, eventually  # noqa: E402

# ch_client fixture comes from tests/conftest.py (env-aware so Cloud runs work)

# No flaky marker: loom.idempotency is ReplacingMergeTree FINAL, so the read-side
# point-read can briefly miss a just-written cache row under load. Every cache
# read-after-write below is bridged by _wait_cached()/eventually() — polling a
# same-body replay (idempotent: a hit replays, a miss harmlessly re-runs the same
# set) until the row is visible, then asserting once.


async def _wait_cached(base_url, path, body, idem_key):
    """Poll until the idempotency row for (key, body) is visible to check().

    Probe with the SAME body so a hit replays and a miss harmlessly re-runs the
    same idempotent operation — never poll a different body (that would cache the
    wrong row permanently). Returns the confirmed replay response."""

    async def probe():
        r = await _post(base_url, path, body, idem_key)
        return r if r.headers.get("X-Idempotent-Replay") == "true" else None

    return await eventually(probe, description=f"idempotency row for {idem_key} to be cached")


async def _post(
    base_url: str, path: str, body: dict[str, Any], idem_key: str | None = None
) -> httpx.Response:
    headers: dict[str, str] = {}
    if idem_key:
        headers["Idempotency-Key"] = idem_key
    tok = os.environ.get("LOOM_API_KEY")
    if tok:
        headers["Authorization"] = f"Bearer {tok}"
    async with httpx.AsyncClient(base_url=base_url, timeout=5.0) as c:
        return await c.post(path, json=body, headers=headers)


@pytest.mark.asyncio
async def test_same_key_same_body_replays(control_plane_url: str) -> None:
    """Two POSTs with identical key + body — second returns cached response."""
    ns = f"idem-{uuid.uuid4().hex[:8]}"
    body = {
        "org": "test",
        "namespace": ns,
        "agent": "t",
        "memory_key": "k",
        "memory_type": "semantic",
        "value": {"x": 1},
    }
    k = str(uuid.uuid4())

    r1 = await _post(control_plane_url, "/v1/memory.set", body, k)
    assert r1.status_code == 200
    v1 = r1.json()["version"]
    assert r1.headers.get("X-Idempotent-Replay") != "true"  # first call ran the handler

    r2 = await _wait_cached(control_plane_url, "/v1/memory.set", body, k)
    assert r2.status_code == 200
    assert r2.headers.get("X-Idempotent-Replay") == "true"  # second call replayed
    assert r2.json()["version"] == v1, "replay must return the same version"


@pytest.mark.asyncio
async def test_same_key_different_body_returns_409(control_plane_url: str) -> None:
    """Reuse of an idempotency key with different body is a contract violation."""
    ns = f"idem-{uuid.uuid4().hex[:8]}"
    body_a = {
        "org": "test",
        "namespace": ns,
        "agent": "t",
        "memory_key": "k",
        "memory_type": "semantic",
        "value": 1,
    }
    body_b = {**body_a, "value": 42}
    k = str(uuid.uuid4())

    r1 = await _post(control_plane_url, "/v1/memory.set", body_a, k)
    assert r1.status_code == 200

    # Precondition (not the assertion): body_a must be the visible cached row
    # before we send body_b. If body_a's row hasn't landed, body_b's handler
    # runs and stores body_b, which then wins under ReplacingMergeTree FINAL and
    # replays 200 forever — the 409 never recovers. Confirm body_a cached, THEN
    # fire body_b exactly once.
    await _wait_cached(control_plane_url, "/v1/memory.set", body_a, k)
    r2 = await _post(control_plane_url, "/v1/memory.set", body_b, k)
    assert r2.status_code == 409
    assert r2.json()["detail"]["code"] == "IDEMPOTENT_CONFLICT"


@pytest.mark.asyncio
async def test_different_keys_both_execute(control_plane_url: str) -> None:
    """Distinct idempotency keys → independent executions, distinct versions."""
    ns = f"idem-{uuid.uuid4().hex[:8]}"
    body = {
        "org": "test",
        "namespace": ns,
        "agent": "t",
        "memory_key": "k",
        "memory_type": "semantic",
        "value": 1,
    }

    r1 = await _post(control_plane_url, "/v1/memory.set", body, str(uuid.uuid4()))
    r2 = await _post(control_plane_url, "/v1/memory.set", body, str(uuid.uuid4()))
    assert r1.status_code == 200 and r2.status_code == 200
    assert r1.json()["version"] != r2.json()["version"]


@pytest.mark.asyncio
async def test_missing_key_bypasses_cache(control_plane_url: str) -> None:
    """No Idempotency-Key → handler always runs; no replay header."""
    ns = f"idem-{uuid.uuid4().hex[:8]}"
    body = {
        "org": "test",
        "namespace": ns,
        "agent": "t",
        "memory_key": "k",
        "memory_type": "semantic",
        "value": 1,
    }
    r1 = await _post(control_plane_url, "/v1/memory.set", body)
    r2 = await _post(control_plane_url, "/v1/memory.set", body)
    assert r1.status_code == 200 and r2.status_code == 200
    assert r1.headers.get("X-Idempotent-Replay") != "true"
    assert r2.headers.get("X-Idempotent-Replay") != "true"
    assert r1.json()["version"] != r2.json()["version"]  # handler ran twice


@pytest.mark.asyncio
async def test_cache_hit_short_circuits_handler(control_plane_url: str, ch_client) -> None:
    """If the cache replays, the underlying memory row is irrelevant —
    deleting it doesn't change the replayed response."""
    ns = f"idem-{uuid.uuid4().hex[:8]}"
    body = {
        "org": "test",
        "namespace": ns,
        "agent": "t",
        "memory_key": "k",
        "memory_type": "semantic",
        "value": 1,
    }
    k = str(uuid.uuid4())

    r1 = await _post(control_plane_url, "/v1/memory.set", body, k)
    assert r1.status_code == 200
    v1 = r1.json()["version"]

    # Confirm the replay is cached & visible BEFORE wiping the underlying row.
    # If the cache read missed while the memory row is gone, the handler would
    # re-execute on an absent row → new (higher) version → store() overwrites the
    # cache with the wrong version, permanently corrupting the replay.
    await _wait_cached(control_plane_url, "/v1/memory.set", body, k)

    # Wipe the underlying memory row
    ch_client.command(
        "ALTER TABLE loom.memory DELETE WHERE org='test' AND namespace=%(ns)s",
        parameters={"ns": ns},
    )

    # Cache should still replay
    r2 = await _post(control_plane_url, "/v1/memory.set", body, k)
    assert r2.status_code == 200
    assert r2.headers.get("X-Idempotent-Replay") == "true"
    assert r2.json()["version"] == v1


@pytest.mark.asyncio
async def test_reads_are_not_replayed(control_plane_url: str) -> None:
    """A read-only op runs every time, whatever Idempotency-Key it carries: a replay
    would serve a stale answer and its claim would cost every read a Keeper write."""
    ns = f"idem-{uuid.uuid4().hex[:8]}"
    set_body = {
        "org": "test",
        "namespace": ns,
        "agent": "t",
        "memory_key": "k",
        "memory_type": "semantic",
        "value": 1,
    }
    await _post(control_plane_url, "/v1/memory.set", set_body)
    get_body = {"org": "test", "namespace": ns, "agent": "t", "memory_key": "k"}
    k = str(uuid.uuid4())
    for _ in range(2):
        r = await _post(control_plane_url, "/v1/memory.get", get_body, k)
        assert r.status_code == 200
        assert r.headers.get("X-Idempotent-Replay") is None


@pytest.mark.asyncio
async def test_expired_entry_treated_as_miss(control_plane_url: str, ch_client) -> None:
    """Idempotency rows past `expires_at` are treated as cache miss
    (sweep job will eventually delete them)."""
    body = {
        "org": "test",
        "namespace": f"idem-{uuid.uuid4().hex[:8]}",
        "agent": "t",
        "memory_key": "k",
        "memory_type": "semantic",
        "value": 1,
    }
    k = str(uuid.uuid4())

    # Pre-seed an EXPIRED cache row for this key (intentionally past expires_at)
    past = datetime.now(UTC) - timedelta(hours=1)  # aware: the driver reads naive as local
    from server.core.idempotency import hash_body

    h = hash_body(body)
    ch_client.insert(
        "loom.idempotency",
        [[k, h, "memory.set", 200, '{"version": 999}', "{}", past, past]],
        column_names=[
            "idempotency_key",
            "body_hash",
            "operation",
            "status_code",
            "response_body",
            "response_headers",
            "created_at",
            "expires_at",
        ],
    )

    # Request should bypass the expired row and re-execute
    r = await _post(control_plane_url, "/v1/memory.set", body, k)
    assert r.status_code == 200
    assert r.headers.get("X-Idempotent-Replay") != "true"
    # The new response's version is real (not the bogus 999 we seeded)
    assert r.json()["version"] != 999


@pytest.mark.asyncio
async def test_loom_idempotency_uses_cloud_compatible_engine(ch_client) -> None:
    """CH Cloud's Shared database rejects on-disk engines such as
    EmbeddedRocksDB, so the table is ReplacingMergeTree(created_at) with
    native TTL. On Cloud, this gets
    auto-rewritten to SharedReplacingMergeTree behind the scenes."""
    result = ch_client.query(
        "SELECT engine FROM system.tables WHERE database='loom' AND name='idempotency'"
    )
    engine = result.result_rows[0][0]
    # Local CH returns ReplacingMergeTree; CH Cloud returns SharedReplacingMergeTree
    assert engine in (
        "ReplacingMergeTree",
        "SharedReplacingMergeTree",
    ), f"unexpected idempotency engine: {engine!r}"


@pytest.mark.asyncio
async def test_a_stored_answer_by_id_is_served_while_its_caller_holds_the_grant(
    control_plane_url: str, mint_test_token: Any, ch_client: Any
) -> None:
    """Fails when `memory.update_by_id` sent again with one key is answered from the
    stored answer after the caller's grant on the namespace that holds the row is
    revoked, or is not answered from it once the grant is back; or when the stored
    ClickHouse row does not record that namespace. Without the grant the repeat runs its
    handler, which answers `updated: false` as for an id no namespace holds, with no
    replay marker, and leaves the stored answer as it is."""
    from loom import Agent

    from server.settings import settings
    from tests.integration._resources import unique_org

    org = unique_org("idem-by-id")
    ns, own = f"team-{uuid.uuid4().hex[:6]}", f"own-{uuid.uuid4().hex[:6]}"
    admin_tok = mint_test_token(
        org=org, namespaces=[ns], roles=["admin", "writer"], subject="admin@x"
    )
    # A person whose token names another namespace: `ns` is reached through a grant alone.
    writer_tok = mint_test_token(
        org=org, namespaces=[own], roles=["writer"], subject="bob@x", is_service_account=False
    )
    key = str(uuid.uuid4())
    headers = {"Authorization": f"Bearer {writer_tok}", "Idempotency-Key": key}

    async def _update() -> httpx.Response:
        async with httpx.AsyncClient(base_url=control_plane_url, timeout=10.0) as c:
            return await c.post("/v1/memory.update_by_id", json=body, headers=headers)

    async def _answered(replayed: bool, updated: bool) -> httpx.Response | None:
        r = await _update()
        assert r.status_code == 200, r.text
        is_replay = r.headers.get("X-Idempotent-Replay") == "true"
        return r if (is_replay, r.json()["updated"]) == (replayed, updated) else None

    async with Agent(
        org=org, namespace=ns, agent="adm", base_url=control_plane_url, api_key=admin_tok
    ) as adm:
        await adm.grants.create("bob@x", "writer", granted_by="admin@x")
        written = await adm.memory.set("k", "v1", memory_type="semantic")
        body = {"org": org, "memory_id": written["memory_id"], "value": "v2"}

        await acl_change_adopted_async()  # the grant binds every server process
        first = await _update()
        assert first.status_code == 200, first.text
        assert first.json()["updated"] is True and "X-Idempotent-Replay" not in first.headers
        replay = await eventually(
            lambda: _answered(True, True), description="the stored answer to be served"
        )
        assert replay.json() == first.json()
        # Under the Postgres authority the answer is kept in Postgres, where
        # test_pg_authority.py reads the record.
        if settings.storage_authority != "postgres":

            async def _recorded() -> Any:
                return ch_client.query(
                    "SELECT row_namespace FROM loom.idempotency FINAL "
                    "WHERE org = {org:String} AND operation = 'memory.update_by_id'",
                    parameters={"org": org},
                ).result_rows

            # The replay shows the server reads the row; this connection may read it later.
            stored = await eventually(_recorded, description="the stored row to be readable")
            assert stored == [(ns,)]

        assert (await adm.grants.revoke("bob@x"))["revoked"] is True
        refused = await eventually(
            lambda: _answered(False, False), description="the revoked grant to bind"
        )
        assert refused.json()["new_version"] == 0

        await adm.grants.create("bob@x", "writer", granted_by="admin@x")
        back = await eventually(
            lambda: _answered(True, True), description="the grant to admit the repeat again"
        )
        assert back.json() == first.json()


@pytest.mark.asyncio
async def test_a_stored_answer_is_served_while_its_caller_holds_what_its_handler_checked(
    control_plane_url: str, mint_test_token: Any, ch_client: Any
) -> None:
    """Fails when `blacklist.sweep` with another namespace's pattern, sent again with one
    key, is answered from the stored answer after the caller's grant on the pattern's
    namespace is revoked, or is not answered from it once the grant is back; or when the
    stored ClickHouse row does not record that namespace with the role the handler asked.
    Without the grant the repeat runs its handler, which answers 404 as for a pattern id
    nobody holds, and leaves the stored answer as it is."""
    from loom import Agent

    from server.settings import settings
    from tests.integration._resources import unique_org

    org = unique_org("idem-checks")
    held, own = f"team-{uuid.uuid4().hex[:6]}", f"own-{uuid.uuid4().hex[:6]}"
    admin_tok = mint_test_token(
        org=org, namespaces=[held], roles=["admin", "writer"], subject="admin@x"
    )
    # A person whose token names another namespace: `held` is reached through a grant alone.
    writer_tok = mint_test_token(
        org=org, namespaces=[own], roles=["writer"], subject="bob@x", is_service_account=False
    )
    headers = {"Authorization": f"Bearer {writer_tok}", "Idempotency-Key": str(uuid.uuid4())}

    async def _sweep() -> httpx.Response:
        async with httpx.AsyncClient(base_url=control_plane_url, timeout=10.0) as c:
            return await c.post("/v1/blacklist.sweep", json=body, headers=headers)

    async def _answered(status: int, replayed: bool) -> httpx.Response | None:
        r = await _sweep()
        is_replay = r.headers.get("X-Idempotent-Replay") == "true"
        return r if (r.status_code, is_replay) == (status, replayed) else None

    async with Agent(
        org=org, namespace=held, agent="adm", base_url=control_plane_url, api_key=admin_tok
    ) as adm:
        await adm.grants.create("bob@x", "writer", granted_by="admin@x")
        async with httpx.AsyncClient(base_url=control_plane_url, timeout=10.0) as c:
            added = await c.post(
                "/v1/blacklist.add",
                json={"org": org, "namespace": held, "pattern": f"never-{uuid.uuid4().hex}"},
                headers={"Authorization": f"Bearer {admin_tok}"},
            )
        assert added.status_code == 200, added.text
        # The call names the caller's own namespace; the pattern is another namespace's.
        body = {"org": org, "namespace": own, "pattern_id": added.json()["pattern_id"]}

        await acl_change_adopted_async()  # the grant binds every server process
        first = await _sweep()
        assert first.status_code == 200, first.text
        assert "X-Idempotent-Replay" not in first.headers
        replay = await eventually(
            lambda: _answered(200, True), description="the stored answer to be served"
        )
        assert replay.json() == first.json()
        # Under the Postgres authority the answer is kept in Postgres, where
        # test_pg_authority.py reads the record.
        if settings.storage_authority != "postgres":

            async def _recorded() -> Any:
                return ch_client.query(
                    "SELECT handler_checks FROM loom.idempotency FINAL "
                    "WHERE org = {org:String} AND operation = 'blacklist.sweep'",
                    parameters={"org": org},
                ).result_rows

            # The replay shows the server reads the row; this connection may read it later.
            stored = await eventually(_recorded, description="the stored row to be readable")
            assert stored == [({held: "WRITER"},)]

        assert (await adm.grants.revoke("bob@x"))["revoked"] is True
        refused = await eventually(
            lambda: _answered(404, False), description="the revoked grant to bind"
        )
        assert refused.json()["detail"]["code"] == "NOT_FOUND"

        await adm.grants.create("bob@x", "writer", granted_by="admin@x")
        back = await eventually(
            lambda: _answered(200, True), description="the grant to admit the repeat again"
        )
        assert back.json() == first.json()
