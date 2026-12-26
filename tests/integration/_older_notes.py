"""Seeds for the reads of `memory.set`'s `older`, which lists no memory written within the
hour: `make_older` stores a memory again as if its last write were hours ago, and
`lapsed_removal` names a namespace that a memory's label dropped and no longer may."""

from __future__ import annotations

from typing import Any

from server.core import pg
from tests.integration._eventually import wait_until
from tests.integration._resources import in_postgres
from tests.integration.test_label_lapse_reads import _ENTRY, _PG_REMOVAL, _removals

_WHERE = "org = {org:String} AND namespace = {ns:String} AND has({keys:Array(String)}, memory_key)"


def make_older(ch_client: Any, org: str, namespace: str, *keys: str, removed: str = "") -> None:
    """The memories of `keys` as last written two hours earlier than they were, each carrying
    the removal entry `removed` when it is set: a newer version in ClickHouse, and under the
    Postgres authority the head in place. `created_at` stays: a read by id finds a memory by
    the one its versions share. Waits for their vectors, which under Postgres reach ClickHouse
    after the write answers and an older memory has long had."""
    where = {"org": org, "ns": namespace, "keys": list(keys)}
    vectors = f"SELECT uniqExact(memory_key) FROM loom.memory_embeddings WHERE {_WHERE}"
    wait_until(
        lambda: ch_client.query(vectors, parameters=where).result_rows[0][0] == len(keys),
        max_wait=30,
        description=f"the vectors of {keys}",
    )
    entries = [removed] if removed else []
    if not pg.enabled():
        ch_client.command(
            "INSERT INTO loom.memory SELECT * REPLACE (version + 1 AS version,"
            " updated_at - INTERVAL 2 HOUR AS updated_at,"
            " {entries:Array(String)} AS reach_removed)"
            f" FROM loom.memory FINAL WHERE {_WHERE}",
            parameters=where | {"entries": entries},
        )
        return

    async def moved(conn: Any) -> str:
        return str(
            await conn.execute(
                "UPDATE loom.memory_current SET row = row || jsonb_build_object("
                "'updated_at', (row->>'updated_at')::timestamp - interval '2 hours',"
                " 'reach_removed', to_jsonb($4::text[]))"
                " WHERE org = $1 AND namespace = $2 AND memory_key = ANY($3::text[])",
                org,
                namespace,
                list(keys),
                entries,
            )
        )

    assert in_postgres(moved) == f"UPDATE {len(keys)}"


def lapsed_removal(ch_client: Any, org: str, target: str, removed: str) -> str:
    """The entry of `removed`, dropped from the labels of `target` for a default label that
    `target` does not have, so it has lapsed: a memory that carries it is hidden from a
    reader who does not hold `removed`."""
    if pg.enabled():
        in_postgres(lambda conn: conn.execute(_PG_REMOVAL, org, target, removed))
    else:
        _removals(ch_client, org, target, removed)
    return _ENTRY.format(removed=removed)
