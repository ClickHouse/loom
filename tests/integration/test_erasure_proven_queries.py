# ruff: noqa: F811 — the fixtures are imported and named in signatures
"""A user erasure on the real schema removes the shared proven-query records the user
alone wrote, one kept under another case of their name too, from ClickHouse's rows and
history and, under the Postgres authority, from the heads and the journal. A record
another writer revised after them stays, with the versions the user wrote rewritten to
`human:<erased>`; another writer's records stay and are still offered; and the
erasure's residue counts none of the user's.

The records are kept in this process as an answer's deferred task keeps them, against
the stores of the server under test, which revises one and runs the erasure over HTTP.
Runs under both authorities (the `integration-postgres` job names the file). Skips
without LOOM_BASE_URL and LOOM_CH_HOST.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import httpx

from tests.integration import _in_process
from tests.integration._eventually import eventually
from tests.integration._proven import (  # noqa: F401 — fixture reuse
    EVENTS,
    NAME,
    Sources,
    held_sources,
    keep,
    key,
    records,
    signed_in,
    source,
)
from tests.integration._resources import past_rate_limit, unique_org

NS = "shop"
ANA, BO = "ana@example.com", "bo@example.com"
OWN = [
    "SELECT count() AS n FROM db.events WHERE kind = 'ana-1'",
    "SELECT max(n) FROM db.events WHERE kind = 'ana-2'",
]
# Kept by an answer of Ana's under another case of her name.
CASED = "SELECT min(n) FROM db.events WHERE kind = 'ana-3'"
# Ana's, which Bo revises.
REVISED = "SELECT sum(n) FROM db.events WHERE kind = 'ana-4'"
BOS = [
    "SELECT avg(n) FROM db.events WHERE kind = 'bo-1'",
    "SELECT day FROM db.events WHERE kind = 'bo-2'",
]


async def _call(url: str, token: str, op: str, body: dict[str, Any]) -> dict[str, Any]:
    async with httpx.AsyncClient(base_url=url, timeout=600.0) as client:
        r = await past_rate_limit(
            lambda: client.post(
                f"/v1/{op}", json=body, headers={"Authorization": f"Bearer {token}"}
            )
        )
    assert r.status_code == 200, f"{op}: {r.status_code} {r.text[:800]}"
    return dict(r.json())


async def _history(ch: Any, org: str, keys: list[str]) -> dict[str, set[str]]:
    """Each key's writers across ClickHouse's current rows and history."""
    out: dict[str, set[str]] = {}
    for table in ("loom.memory", "loom.memory_versions"):
        rows = await ch.query_all(
            f"SELECT memory_key, actor FROM {table}"
            " WHERE org = {org:String} AND namespace = {ns:String}"
            " AND memory_key IN {keys:Array(String)}"
            " SETTINGS select_sequential_consistency = 1",
            params={"org": org, "ns": NS, "keys": keys},
        )
        for r in rows:
            out.setdefault(str(r["memory_key"]), set()).add(str(r["actor"]))
    return out


async def _postgres(org: str, keys: list[str]) -> dict[str, set[str]]:
    """Under the Postgres authority, each key's writers across its head and journal rows,
    the journal's writer column and its payload's."""
    from server.core import pg

    out: dict[str, set[str]] = {}
    async with pg.connection() as conn:
        heads = await conn.fetch(
            "SELECT memory_key, row->>'actor' AS actor FROM loom.memory_current"
            " WHERE org = $1 AND memory_key = ANY($2::text[])",
            org,
            keys,
        )
        journal = await conn.fetch(
            "SELECT memory_key, actor AS writer, payload->'row'->>'actor' AS actor"
            " FROM loom.memory_journal WHERE org = $1 AND memory_key = ANY($2::text[])",
            org,
            keys,
        )
    for r in heads:
        out.setdefault(r["memory_key"], set()).add(r["actor"])
    for r in journal:
        out.setdefault(r["memory_key"], set()).update((r["writer"], r["actor"]))
    return out


def _names_ana(writers: set[str]) -> bool:
    return ANA in str(writers).lower()


async def test_a_users_erasure_removes_the_records_they_alone_wrote(
    control_plane_url: str, mint_test_token: Callable[..., str], held_sources: Sources
) -> None:
    """Fails when a user erasure leaves a record the user alone wrote, under any case of
    their name, in either table or store; deletes a record another writer revised, or
    leaves the user's name on it; removes another writer's records; or counts a record
    of the user's as residue."""
    from server.core import pg
    from server.live.app import proven

    org = unique_org("erasure-proven")
    held_sources[(org, NS, NAME)] = source(org, NS)
    admin = mint_test_token(
        org=org,
        namespaces=["*"],
        roles=["org_admin", "admin", "writer"],
        subject="ops@example.com",
        is_service_account=False,
    )
    bo = mint_test_token(
        org=org, namespaces=[NS], roles=["writer"], subject=BO, is_service_account=False
    )

    async with _in_process.stores() as ch:
        runs = {sql: await keep(org, ANA, NS, [sql]) for sql in (*OWN, REVISED)}
        runs[CASED] = await keep(org, "Ana@Example.com", NS, [CASED])
        theirs = await keep(org, BO, NS, BOS)
        own = [key(sql, runs[sql]) for sql in (*OWN, CASED)]
        revised = key(REVISED, runs[REVISED])
        bos = [key(sql, theirs) for sql in BOS]

        async def held() -> dict[str, Any]:
            kept = {r["memory_key"]: r for r in await records(ch, org)}
            return kept if set(kept) == {*own, revised, *bos} else {}

        # Under the Postgres authority ClickHouse's rows follow the commit.
        kept = await eventually(held, max_wait=60, description="the records in ClickHouse")
        await _call(
            control_plane_url,
            bo,
            "memory.update_by_id",
            {"org": org, "memory_id": kept[revised]["memory_id"], "tags": ["reviewed"]},
        )

        async def revised_by_bo() -> bool:
            writers = (await _history(ch, org, [revised])).get(revised, set())
            return f"human:{BO}" in writers

        await eventually(revised_by_bo, max_wait=60, description="Bo's version in ClickHouse")

        out = await _call(
            control_plane_url,
            admin,
            "erasure.request",
            {"org": org, "scope_type": "user_id", "scope_value": ANA, "requester": "ops"},
        )
        assert out["status"] == "completed", out
        assert not {k: n for k, n in out["residue"].items() if k.startswith("proven_query:")}

        after = await _history(ch, org, [*own, revised, *bos])
        assert not set(own) & set(after), after
        assert after[revised] and not _names_ana(after[revised]), after
        assert f"human:{BO}" in after[revised] and "human:<erased>" in after[revised], after
        assert all(after[k] == {f"human:{BO}"} for k in bos), after

        if pg.enabled():
            stored = await _postgres(org, [*own, revised, *bos])
            assert not set(own) & set(stored), stored
            assert stored[revised] and not _names_ana(stored[revised]), stored
            assert all(stored[k] == {f"human:{BO}"} for k in bos), stored

        # Bo's records are still offered.
        with signed_in(org, BO, [NS]):
            offered = await proven.examples(source(org, NS), [EVENTS])
        assert set(bos) <= {q.memory_key for q in offered}, offered
