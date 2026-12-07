"""The `by_fact` projection of the row-link tables against ClickHouse: a read that
asks which rows link a fact reads the projection, parts stored before the migration
carry it once the migration ran, without the links deleted from them before it, and
a delete or an erasure of links leaves none of them in it."""

from __future__ import annotations

import asyncio
import secrets
from collections.abc import AsyncIterator
from typing import Any

import pytest

from server.core.ch import query_tag
from server.core.ch_names import database
from server.core.paths import MIGRATIONS_DIR
from server.core.schema.journal import split_statements
from tests.integration._resources import unique_org
from tests.integration.same_key._rows import NS, _mentions, _stated, _today

# What the triple writer stores for "favourite_city".
PARIS = ("user", "favourit_city", "paris")
PAIR = ("alice", "bob")
_FACTS = {"entity_triple_rows": PARIS, "entity_edge_rows": PAIR}
_FACT_COLUMNS = {
    "entity_triple_rows": ("subject", "relation", "object"),
    "entity_edge_rows": ("entity_a", "entity_b"),
}
# The namespace's other links: four index granules of them, and the table's fact
# linked by one row in every `_EVERY`. Row ids are random, so those links lie in every
# granule of the table's own order, where the skip index excludes none, and side by
# side in the projection's: ClickHouse reads the projection when it costs fewer marks.
_FILLER = 4 * 8192
_EVERY = 1024
_FILL = {
    "entity_triple_rows": """
        INSERT INTO {table}
            (org, namespace, memory_id, user_id, content_sha256, subject, relation, object)
        SELECT {{org:String}}, {{ns:String}}, generateUUIDv4(), 'filler',
               hex(SHA256(toString(number))),
               if(number % {{every:UInt32}} = 0, {{fact:Array(String)}}[1],
                  concat('s', toString(number))),
               if(number % {{every:UInt32}} = 0, {{fact:Array(String)}}[2], 'near'),
               if(number % {{every:UInt32}} = 0, {{fact:Array(String)}}[3],
                  concat('o', toString(number)))
        FROM numbers({{n:UInt32}})
    """,
    "entity_edge_rows": """
        INSERT INTO {table}
            (org, namespace, memory_id, user_id, content_sha256, entity_a, entity_b)
        SELECT {{org:String}}, {{ns:String}}, generateUUIDv4(), 'filler',
               hex(SHA256(toString(number))),
               if(number % {{every:UInt32}} = 0, {{fact:Array(String)}}[1],
                  concat('a', toString(number))),
               if(number % {{every:UInt32}} = 0, {{fact:Array(String)}}[2],
                  concat('b', toString(number)))
        FROM numbers({{n:UInt32}})
    """,
}


@pytest.fixture
async def ch() -> Any:
    from server.core.ch import get_client

    c = get_client()
    await c.connect()
    yield c
    await c.disconnect()


@pytest.fixture
def org() -> str:
    return unique_org("by-fact")


@pytest.fixture
async def before(ch: Any) -> AsyncIterator[str]:
    """A database holding both link tables as they were before the migration: no
    projection, neither projection setting."""
    db = f"it_by_fact_{secrets.token_hex(4)}"
    await ch.execute(f"CREATE DATABASE {db}")
    try:
        for table in _FACT_COLUMNS:
            await ch.execute(f"CREATE TABLE {db}.{table} AS loom.{table}")
            await ch.execute(
                f"ALTER TABLE {db}.{table} DROP PROJECTION by_fact", settings={"mutations_sync": 2}
            )
            await ch.execute(
                f"ALTER TABLE {db}.{table} RESET SETTING deduplicate_merge_projection_mode,"
                " lightweight_mutation_projection_mode"
            )
        yield db
    finally:
        await ch.execute(f"DROP DATABASE IF EXISTS {db} SYNC")


def _migration(db: str) -> list[str]:
    """The migration's statements, addressed to the tables of `db`."""
    (path,) = MIGRATIONS_DIR.glob("*_graph_links_by_fact.sql")
    return [s.replace("loom.", f"{db}.") for s in split_statements(path.read_text())]


async def _migrate(ch: Any, statements: list[str]) -> None:
    for statement in statements:
        await ch.execute(statement, settings={"mutations_sync": 2})


async def _fill(ch: Any, org: str, table: str, db: str = "loom", n: int = _FILLER) -> None:
    await ch.execute(
        _FILL[table].format(table=f"{db}.{table}"),
        params={"org": org, "ns": NS, "n": n, "every": _EVERY, "fact": list(_FACTS[table])},
    )


async def _projections_used(ch: Any, tag: str, fragment: str) -> list[list[str]]:
    """The projections read by each statement tagged `tag` whose text holds `fragment`.
    ClickHouse logs a statement after it answers, so the log is read until it has one."""
    for _ in range(50):
        await ch.execute("SYSTEM FLUSH LOGS query_log")
        rows = await ch.query_all(
            """
            SELECT projections FROM system.query_log
            WHERE type = 'QueryFinish' AND event_date >= yesterday()
              AND (log_comment = {tag:String} OR startsWith(log_comment, {tag_sp:String}))
              AND position(query, {fragment:String}) > 0
            """,
            # A statement digest may follow the tag.
            params={"tag": tag, "tag_sp": f"{tag} ", "fragment": fragment},
        )
        if rows:
            return [[str(p) for p in r["projections"]] for r in rows]
        await asyncio.sleep(0.1)
    return []


async def _in_projection(ch: Any, db: str, table: str, org: str, fact: tuple | None = None) -> int:
    """How many of the org's links the projection's own parts hold, of `fact` or of any."""
    columns = ", ".join(_FACT_COLUMNS[table])
    of_fact = (
        f"AND ({columns}) = {{fact:Tuple({', '.join(['String'] * len(fact))})}}" if fact else ""
    )
    rows = await ch.query_all(
        f"""
        SELECT count() AS n FROM mergeTreeProjection({db}, {table}, by_fact)
        WHERE org = {{org:String}} {of_fact}
        """,
        params={"org": org, "fact": fact},
    )
    return int(rows[0]["n"])


async def _by_fact(ch: Any, db: str, table: str, org: str, fact: tuple) -> list[str]:
    """The ids of the rows linking `fact`, read through the projection: the statement
    is refused when ClickHouse answers it from the table's own order."""
    columns = ", ".join(_FACT_COLUMNS[table])
    rows = await ch.query_all(
        f"""
        SELECT toString(memory_id) AS id FROM {db}.{table}
        WHERE org = {{org:String}} AND namespace = {{ns:String}}
          AND ({columns}) IN ({{fact:Tuple({", ".join(["String"] * len(fact))})}})
        SETTINGS force_optimize_projection = 1, force_optimize_projection_name = 'by_fact'
        """,
        params={"org": org, "ns": NS, "fact": fact},
    )
    return sorted(str(r["id"]) for r in rows)


async def _delete_some(ch: Any, db: str, table: str, org: str) -> tuple[int, list[str]]:
    """Delete about half of the org's links, some of the fact's among them, with the
    lightweight delete the server issues on `entity_edge_rows`: the rows stay in their
    part behind a mask. Returns how many links are left and the ids of the rows still
    linking the table's fact."""
    fact = _FACTS[table]
    params = {"org": org, "ns": NS, "fact": fact}
    await ch.execute(
        f"""
        DELETE FROM {db}.{table}
        WHERE org = {{org:String}} AND namespace = {{ns:String}}
          AND cityHash64(content_sha256) % 2 = 0
        """,
        params=params,
    )
    masked = await ch.query_all(
        "SELECT count() AS n FROM system.parts WHERE database = {db:String}"
        " AND table = {table:String} AND active AND has_lightweight_delete",
        params={"db": db, "table": table},
    )
    assert masked[0]["n"] > 0
    left = await ch.query_all(
        f"""
        SELECT count() AS n,
               groupArrayIf(
                   toString(memory_id),
                   ({", ".join(_FACT_COLUMNS[table])})
                       = {{fact:Tuple({", ".join(["String"] * len(fact))})}}
               ) AS ids
        FROM {db}.{table}
        WHERE org = {{org:String}} AND namespace = {{ns:String}}
        """,
        params=params,
    )
    return int(left[0]["n"]), sorted(str(i) for i in left[0]["ids"])


async def _holders_of_a_triple(ch: Any, org: str) -> None:
    from server.memory.app import graph_holders

    await graph_holders.live_holders(org, NS, [PARIS], ch=ch)


async def _unlinked_holders_of_a_triple(ch: Any, org: str) -> None:
    from server.memory.app import graph_holders

    await graph_holders.held_by_unlinked_rows(org, NS, [PARIS], ch=ch)


async def _holders_of_a_pair(ch: Any, org: str) -> None:
    from server.memory.app import projections

    await projections.end_edges(ch, org=org, namespace=NS, ends=[(*PAIR, _today())])


# Each read of the write path that asks a link table by fact, with a fragment of the
# statement that makes it.
_READS = {
    "the links of a triple": ("entity_triple_rows", _holders_of_a_triple, "links AS"),
    "the rows of a key that link a triple": (
        "entity_triple_rows",
        _unlinked_holders_of_a_triple,
        "linked AS",
    ),
    "the links of a pair": ("entity_edge_rows", _holders_of_a_pair, "rowed AS"),
}


@pytest.mark.parametrize("read", sorted(_READS))
async def test_a_read_of_links_by_fact_uses_the_projection(ch: Any, org: str, read: str) -> None:
    # Fails when the table has no projection sorted by the fact, or when the read's
    # filter or settings keep ClickHouse on the table's own order.
    table, call, fragment = _READS[read]
    await _fill(ch, org, table)
    row = await _stated(ch, org, "s1", "My favourite city is Paris")
    await _mentions(ch, org, row, *PAIR)
    tag = f"it.by_fact.{secrets.token_hex(4)}"
    with query_tag(tag):
        await call(ch, org)
    used = await _projections_used(ch, tag, fragment)
    assert used and all(u == [f"{database()}.{table}.by_fact"] for u in used), used


@pytest.mark.parametrize("table", sorted(_FACT_COLUMNS))
async def test_links_written_before_the_migration_are_read_through_the_projection(
    ch: Any, org: str, before: str, table: str
) -> None:
    # Fails when the migration adds the projection and leaves the stored parts
    # without it: a read by fact would then scan them in the table's order. Fails too
    # when the projection written into a part holds the links a lightweight delete
    # masked there: a read by fact would then answer links that were deleted.
    await _fill(ch, org, table, db=before)
    left, linking = await _delete_some(ch, before, table, org)
    assert 0 < len(linking) < _FILLER // _EVERY and len(linking) < left < _FILLER
    assert not await ch.query_all(
        "SELECT name FROM system.projections"
        " WHERE database = {db:String} AND table = {table:String} AND name = 'by_fact'",
        params={"db": before, "table": table},
    )
    await _migrate(ch, _migration(before))
    assert await _in_projection(ch, before, table, org) == left
    assert await _by_fact(ch, before, table, org, _FACTS[table]) == linking


async def test_the_migration_can_be_run_twice(ch: Any, org: str, before: str) -> None:
    # Fails when a statement of the migration is refused on a table that already has
    # the settings or the projection, or when a run that stopped before a
    # MATERIALIZE leaves the parts stored until then outside the projection for good.
    statements = _migration(before)
    stopped = [s for s in statements if "MATERIALIZE" not in s]
    for table in _FACT_COLUMNS:
        await _fill(ch, org, table, db=before, n=100)
    await _migrate(ch, stopped)
    for table in _FACT_COLUMNS:
        await _fill(ch, org, table, db=before, n=50)
    await _migrate(ch, statements)
    await _migrate(ch, statements)
    for table in _FACT_COLUMNS:
        # The second fill repeats the first 50 links' facts under other row ids.
        assert await _in_projection(ch, before, table, org) == 150
        created = await ch.query_all(f"SHOW CREATE TABLE {before}.{table}")
        assert str(next(iter(created[0].values()))).count("PROJECTION by_fact") == 1


async def test_a_link_delete_still_runs_and_is_gone_from_the_projection(ch: Any, org: str) -> None:
    # Fails when a lightweight delete is refused on a table with a projection, or
    # when it hides the link in the table's parts and leaves it in the projection's.
    from server.memory.store import edge_row_links

    row = await _stated(ch, org, "s1", "My favourite city is Paris")
    await _mentions(ch, org, row, "alice", "bob", "carol")
    assert await _in_projection(ch, database(), "entity_edge_rows", org) == 3
    await edge_row_links.delete_links(
        ch,
        org=org,
        namespace=NS,
        links=[(str(row["memory_id"]), str(row["content_sha256"]), *PAIR)],
    )
    assert await _in_projection(ch, database(), "entity_edge_rows", org, PAIR) == 0
    assert await _in_projection(ch, database(), "entity_edge_rows", org) == 2


async def test_an_erasure_removes_a_rows_links_from_the_projection(ch: Any, org: str) -> None:
    # Fails when the erasure's delete of link rows is refused on a table with a
    # projection, or removes the rows and leaves their copies in the projection.
    from server.erasure.store.steps_graph import delete_graph_links_by_namespace

    row = await _stated(ch, org, "s1", "My favourite city is Paris")
    await _mentions(ch, org, row, *PAIR)
    for table in _FACT_COLUMNS:
        assert await _in_projection(ch, database(), table, org) == 1
    await delete_graph_links_by_namespace(org, NS, ch=ch)
    for table in _FACT_COLUMNS:
        assert await _in_projection(ch, database(), table, org) == 0
        rows = await ch.query_all(
            f"SELECT count() AS n FROM loom.{table} WHERE org = {{org:String}}"
            " SETTINGS select_sequential_consistency = 1",
            params={"org": org},
        )
        assert rows[0]["n"] == 0
