"""A narrowing under the Postgres authority: the kept decision's part that keeps its id is
the authority's memory head and record head in the mirror, at the key under its
document's copy, under the memory id it had in the collection, the copy of its other
document's part is a head of its own there, the collection keeps neither, and
ClickHouse's copies agree. When a version another source
supports stays, the collection's decision keeps its id with that version as its record
head, the version only the item supports is the head of a copy in the mirror, and the
authority's memory and record heads of both are what ClickHouse serves.

Documents, mining and reads run in-process with the fleet gates open, in the
`integration-postgres` job, whose server and this process share the authority. Skips
under the ClickHouse authority.
"""

from __future__ import annotations

from typing import Any

import pytest

from server.core import pg
from server.memory.domain.decision_schema import SCHEMA_NAME
from server.memory.domain.decision_scope import under_origin
from server.memory.domain.lineage import EXTRACTOR_AGENT
from tests.integration import _decision_moves as dm
from tests.integration import _lineage as lineage
from tests.integration import _versions as v
from tests.integration._eventually import eventually
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio


@pytest.fixture
async def org(ch_client: Any, monkeypatch: pytest.MonkeyPatch) -> str:
    """A fresh org under the Postgres authority, with this process's client connected,
    the fake model chosen on purpose and every live server past the lineage and scope
    marks."""
    from server.core.ch import get_client
    from server.settings import Settings, settings

    dm.open_gates(monkeypatch)
    pg.enabled() or pytest.skip("needs the Postgres authority")
    await get_client().connect()
    monkeypatch.setattr(settings, "llm_provider", "fake")
    monkeypatch.setattr(Settings, "llm_provider_inferred", lambda self: False)
    return unique_org("dcnarrowpg")


async def _record_keys(org: str, namespace: str) -> set[str]:
    """The keys the authority holds decision record heads of in `namespace`."""
    rows = await pg.fetch(
        "SELECT DISTINCT memory_key FROM loom.records WHERE org = $1 AND namespace = $2"
        " AND schema_name = $3",
        org,
        namespace,
        SCHEMA_NAME,
    )
    return {str(r["memory_key"]) for r in rows}


async def test_a_narrowed_decision_is_the_mirrors_in_the_authority(org: str) -> None:
    from server.memory.store import pg_memory

    w = await dm.narrowing_world(org)
    out = await dm.narrow(org)
    assert (out.retired, out.moved, out.left) == ([w.unreviewed], [w.kept], {})

    keys = await _record_keys(org, dm.STORE)
    assert keys == {under_origin(w.kept, dm.copy_of(i)) for i in w.items}
    assert w.kept not in await _record_keys(org, dm.COLLECTION)

    def ident(namespace: str, key: str) -> tuple[str, ...]:
        return (org, namespace, EXTRACTOR_AGENT, "-", "-", key)

    wanted = [ident(dm.COLLECTION, w.kept), *(ident(dm.STORE, k) for k in keys)]
    heads = await pg_memory.heads_by_keys(wanted, include_tombstoned=True)
    assert set(heads) == {ident(dm.STORE, k) for k in keys}
    (kept,) = [k for k in keys if str(heads[ident(dm.STORE, k)]["memory_id"]) == w.ids[w.kept]]
    (copy,) = keys - {kept}
    assert str(heads[ident(dm.STORE, copy)]["memory_id"]) != w.ids[w.kept]

    async def agreed() -> bool | None:
        rows = await lineage.rows(org, dm.STORE)
        same = set(rows) == keys and rows[kept]["memory_id"] == w.ids[w.kept]
        return True if same and w.kept not in await lineage.rows(org, dm.COLLECTION) else None

    assert await eventually(agreed, max_wait=30, description="ClickHouse to hold the split")


async def _record_head(org: str, namespace: str, key: str) -> set[str]:
    """The id of the record head the authority holds for the key in `namespace`."""
    rows = await pg.fetch(
        "SELECT record_id::text AS rid FROM loom.records WHERE org = $1 AND namespace = $2"
        " AND schema_name = $3 AND memory_key = $4",
        org,
        namespace,
        SCHEMA_NAME,
        key,
    )
    return {str(r["rid"]) for r in rows}


async def test_a_settled_split_agrees_with_clickhouse_in_the_authority(org: str) -> None:
    from server.memory.store import pg_memory

    key, (first, _second) = await dm.versioned(
        org,
        "retries",
        [
            ("We retry three times.", [(dm.OTHER, "wiki/retries.md")]),
            ("We retry five times.", [(dm.SOURCE, "items/retries.md")]),
        ],
    )
    memory_id = str((await lineage.rows(org, dm.COLLECTION))[key]["memory_id"])
    out = await dm.narrow(org)
    assert (out.moved, out.split, out.left) == ([], [key], {})

    (copy,) = await _record_keys(org, dm.STORE)
    decisions = {dm.COLLECTION: key, dm.STORE: copy}
    idents = {ns: (org, ns, EXTRACTOR_AGENT, "-", "-", k) for ns, k in decisions.items()}
    heads = await pg_memory.heads_by_keys(list(idents.values()))
    assert set(heads) == set(idents.values())
    assert str(heads[idents[dm.COLLECTION]]["memory_id"]) == memory_id
    assert str(heads[idents[dm.STORE]]["memory_id"]) != memory_id
    record_heads = {ns: await _record_head(org, ns, k) for ns, k in decisions.items()}
    assert record_heads[dm.COLLECTION] == {first}

    async def agreed() -> bool | None:
        for ns, k in decisions.items():
            row = (await lineage.rows(org, ns)).get(k)
            head = heads[idents[ns]]
            if row is None or (row["memory_id"], int(row["version"])) != (
                str(head["memory_id"]),
                int(head["version"]),
            ):
                return None
            records = await v.records_of(org, ns, k)
            if {rid for rid, r in records.items() if r["state"] == "active"} != record_heads[ns]:
                return None
        return True

    assert await eventually(agreed, max_wait=30, description="ClickHouse to hold the split")
