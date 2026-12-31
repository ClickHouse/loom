"""loom.org_embedding_endpoints: each org's embedding route (`server.llm.embedding_route`).

One row per (org, role). Under ClickHouse a ReplacingMergeTree(version), the newest
version winning; under the Postgres authority a Postgres table of the same columns
(`pg_embedding_routes`). The key column holds the sealed key (`secrets_at_rest`, purpose
`KEY_PURPOSE`); nothing here unseals it.
"""

from __future__ import annotations

import time
from collections.abc import Sequence
from datetime import datetime
from typing import Any

from server.core import pg, pg_embedding_routes

TABLE = "loom.org_embedding_endpoints"
KEY_PURPOSE = "org_embedding_endpoints.key"
COLUMNS = pg_embedding_routes.COLUMNS
_SELECT = ", ".join(COLUMNS)


def empty(org: str, role: str) -> dict[str, Any]:
    """The row of an org that never set a route: no URL, no admission, no hold."""
    return {
        "org": org,
        "role": role,
        "base_url": "",
        "key_enc": "",
        "fallback": 0,
        "concurrency": 0,
        "spaces": "[]",
        "generation": 0,
        "last_error": "",
        "admitted_host": "",
        "admitted_private": 0,
        "admitted_ranges": [],
        "held": 0,
        "platform_by": "",
        "updated_by": "",
        "updated_at": datetime(1970, 1, 1),
    }


async def write(row: dict[str, Any]) -> None:
    """Store one (org, role)'s row, committed before it returns: the next read must see it."""
    if pg.enabled():
        await pg_embedding_routes.write(row)
        return
    from server.core.ch import get_client

    await get_client().insert(
        TABLE,
        [{**row, "version": time.time_ns()}],
        settings={"async_insert": 0, "wait_for_async_insert": 1},
    )


async def get(org: str, role: str) -> dict[str, Any] | None:
    """The (org, role)'s row as last written; None when none was."""
    if pg.enabled():
        return await pg_embedding_routes.row(org, role)
    from server.core.ch import get_client, own_write_reads

    with own_write_reads():  # read right after a change, on any replica
        row: dict[str, Any] | None = await get_client().query_one(
            f"SELECT {_SELECT} FROM loom.org_embedding_endpoints FINAL "
            "WHERE org = {org:String} AND role = {role:String} LIMIT 1",
            params={"org": org, "role": role},
        )
    return row


async def all_rows() -> list[dict[str, Any]]:
    """Every org's rows that name a route or hold an admission: what each process copies
    (`embedding_route`), and what an admission checks its ranges against. Never cut short:
    a route left out would be served by no one's rules."""
    if pg.enabled():
        return await pg_embedding_routes.routes()
    from server.core.ch import get_client, own_write_reads

    with own_write_reads():  # every process's read sees the newest change on any replica
        rows: list[dict[str, Any]] = await get_client().query_all(
            f"SELECT {_SELECT} FROM loom.org_embedding_endpoints FINAL "
            "WHERE base_url != '' OR admitted_host != ''"
        )
    return rows


async def opted_in_of(orgs: Sequence[str]) -> dict[str, dict[str, str]]:
    """The namespaces of each of `orgs` whose own admin opted them in to the org's
    embedding routes, each with the endpoint host it consented to (the namespace setting
    `embedding_route_host`), in one statement that forces no consistency: for a copy whose
    own refresh interval bounds its staleness."""
    if pg.enabled():
        from server.core import pg_registry

        rows = await pg_registry.select(
            ("org", "namespace", "embedding_route_host"),
            "org = ANY($1::text[]) AND active AND embedding_route_host <> ''",
            list(orgs),
        )
    else:
        from server.core.ch import get_client

        rows = await get_client().query_all(
            "SELECT org, namespace, embedding_route_host FROM loom.namespaces FINAL "
            "WHERE org IN {orgs:Array(String)} AND active AND embedding_route_host != ''",
            params={"orgs": list(orgs)},
        )
    found: dict[str, dict[str, str]] = {org: {} for org in orgs}
    for r in rows:
        found[str(r["org"])][str(r["namespace"])] = str(r["embedding_route_host"])
    return found
