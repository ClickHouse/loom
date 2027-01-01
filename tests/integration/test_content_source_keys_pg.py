"""The keys content shards seal under, on a Postgres database of the test's own (LOOM_PG_DSN,
and LOOM_CH_* for the shard case) (storage-authority.md, "Content shard keys"): the writer's
statement makes a source key only for a writable namespace and a live source, numbered one
past the address's last row; the read statement answers keys by number and makes none; a
deleted key leaves its rows unopenable, never opened by a newer key; the org's wrap
retirement re-wraps the source keys, the speaker key and every table of
`RETIRED_KEY_TABLES` before it deletes the wrap; the org's deletion takes the key rows
before the wraps; a name is in use while its namespace holds a key; and a shard's speaker
keys are HMACs that match only under their own org's key."""

from __future__ import annotations

import asyncio
import itertools
import json
import os
import uuid
from collections import Counter
from collections.abc import AsyncIterator
from typing import Any

import asyncpg
import pytest

from server.core import (
    content_directory,
    content_keys,
    content_placement,
    mode_steps,
    pg,
    pg_code_repos,
)
from server.core.content_keys import RetiredKeyTable
from server.erasure.store import key_retirement, org_scope, steps_pg
from server.erasure.workers import content_key_retire
from server.knowledge.domain import content_seal as cs
from server.knowledge.domain.content_seal import DIRECT, SealBroken, SourceKey, SpeakerKey
from server.knowledge.store import source_keys
from server.settings import settings
from tests.integration._content_shards import Shards, own_shards
from tests.integration._pg_database import own_database
from tests.integration._pg_plans import explained_nodes, rolled_back
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio

_NS_IDS = itertools.count(1)
DOC = bytes(range(16))
VERSION = 1_700_000_000_000_000_000


@pytest.fixture
async def cell(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[str]:
    """The cell's Postgres: a database of the test's own, the process's pool on it."""
    os.environ.get("LOOM_PG_DSN") or pytest.skip("LOOM_PG_DSN not set")
    async with own_database(owner=True) as dsn:
        monkeypatch.setattr(settings, "pg_dsn", dsn)
        monkeypatch.setattr(settings, "storage_authority", "postgres")
        try:
            yield dsn
        finally:
            await pg.close_pool()


async def _org(org: str) -> int:
    """The org's directory row, made as a first namespace makes it: its speaker key too."""
    async with pg.transaction() as conn:
        org_id, _ = await content_directory._org_id(conn, org)
    return org_id


async def _namespace(org: str, namespace: str, state: str = "active") -> int:
    await _org(org)
    ns_id = next(_NS_IDS)
    target = [{"first": 0, "last": 0, "shard": 2}] if state == "moving" else []
    await pg.execute_in_transaction(
        "INSERT INTO loom.content_namespaces (org, namespace, ns_id, shard, state, target) "
        'VALUES ($1, $2, $3, \'[{"first": 0, "last": 0, "shard": 1}]\', $4, $5::jsonb)',
        org,
        namespace,
        ns_id,
        state,
        target,
    )
    return ns_id


async def _source(org: str, namespace: str, *, live: bool = True) -> uuid.UUID:
    source_id = uuid.uuid4()
    await pg.execute_in_transaction(
        "INSERT INTO loom.knowledge_sources "
        "(org, namespace, name, source_id, version, org_cursor, active, pending_delete) "
        "VALUES ($1, $2, $3, $4, 1, 'X', $5, $6)",
        org,
        namespace,
        f"src-{source_id.hex[:6]}",
        source_id,
        live,
        not live,
    )
    return source_id


async def _writer(org: str, *addresses: tuple[str, uuid.UUID]) -> dict[Any, tuple[int, SourceKey]]:
    async with pg.transaction() as conn:
        return await source_keys.writer_keys(conn, org, addresses)


async def _read(org: str, *refs: tuple[str, uuid.UUID, int]) -> dict[Any, SourceKey]:
    async with pg.transaction() as conn:
        return await source_keys.read_keys(conn, org, refs)


async def _rows(org: str) -> list[tuple[str, uuid.UUID, int, int | None]]:
    found = await pg.fetch(
        "SELECT namespace, source_id, key_no, generation FROM loom.content_source_keys "
        "WHERE org = $1 ORDER BY namespace, source_id, key_no",
        org,
    )
    return [(r["namespace"], r["source_id"], r["key_no"], r["generation"]) for r in found]


def _sealed(key: SourceKey, org_id: int, ns_id: int) -> tuple[bytes, bytes]:
    """A version's wrapped document key and a segment sealed under it, as a writer stores
    them under the source key `key`."""
    wrap_key, _ = cs.subkeys(key)
    document = cs.new_document_key()
    at = cs.place("segments", "enc", org_id, ns_id, DOC, VERSION, 0)
    return cs.wrap(wrap_key, document), cs.seal_bytes("the quarterly numbers", document, at)


def _opened(key: SourceKey, org_id: int, ns_id: int, wrapped: bytes, sealed: bytes) -> Any:
    wrap_key, _ = cs.subkeys(key)
    at = cs.place("segments", "enc", org_id, ns_id, DOC, VERSION, 0)
    return cs.unseal_bytes(sealed, cs.unwrap(wrap_key, wrapped), at)


async def test_the_writer_makes_a_key_only_for_a_writable_namespace_and_a_live_source(
    cell: str,
) -> None:
    org = unique_org("keys-writer")
    await _namespace(org, "team")
    await _namespace(org, "moving", "moving")
    await _namespace(org, "dropping", "dropping")
    await _namespace(org, "restoring", "restoring")
    live = await _source(org, "team")
    removed = await _source(org, "team", live=False)
    moved = await _source(org, "moving")
    asked = [
        ("team", DIRECT),
        ("team", live),
        ("team", removed),
        ("moving", DIRECT),
        ("moving", moved),  # a source's first write during a move
        ("dropping", DIRECT),
        ("restoring", DIRECT),
        ("absent", DIRECT),
    ]
    made = await _writer(org, *asked)
    assert set(made) == {("team", DIRECT), ("team", live), ("moving", DIRECT), ("moving", moved)}
    assert {n for n, _ in made.values()} == {1}
    assert len({k for _, k in made.values()}) == 4
    # A second batch gets the same keys and makes none.
    assert await _writer(org, *asked) == made
    assert len(await _rows(org)) == 4
    # The read answers by number and makes nothing.
    key_no, key = made[("team", live)]
    assert await _read(org, ("team", live, 1), ("team", live, 2), ("dropping", DIRECT, 1)) == {
        ("team", live, 1): key
    }
    assert len(await _rows(org)) == 4


async def test_a_deleted_source_key_opens_nothing_and_the_next_key_takes_the_next_number(
    cell: str,
) -> None:
    org = unique_org("keys-delete")
    org_id = await _org(org)
    ns_id = await _namespace(org, "team")
    await _namespace(org, "mirror")
    source = await _source(org, "team")
    made = await _writer(org, ("team", DIRECT), ("team", source), ("mirror", source))
    (_, direct_key), (_, source_key) = made[("team", DIRECT)], made[("team", source)]
    direct_row = _sealed(direct_key, org_id, ns_id)
    source_row = _sealed(source_key, org_id, ns_id)

    # A source's keys go in every namespace that holds them: its own and its mirror's.
    async with pg.transaction() as conn:
        assert await source_keys.delete_source_keys(conn, org, [source]) == 2
    owed = "SELECT owed_since IS NOT NULL FROM loom.content_key_retirements WHERE org = $1"
    assert await pg.fetchval(owed, org)
    # The read finds no key for the deleted number, and makes none.
    assert await _read(org, ("team", source, 1), ("mirror", source, 1)) == {}
    assert ("team", source, 1, None) in await _rows(org)
    # The direct writes' rows still open.
    assert _opened(direct_key, org_id, ns_id, *direct_row) == "the quarterly numbers"
    # The source's next key is number 2; a row sealed under number 1 asks for 1 and finds
    # none, so it answers as missing, never opened or broken under key 2.
    again = await _writer(org, ("team", source))
    assert again[("team", source)][0] == 2
    assert await _read(org, ("team", source, 1)) == {}
    new_key = again[("team", source)][1]
    assert new_key != source_key
    with pytest.raises(SealBroken):
        _opened(new_key, org_id, ns_id, *source_row)

    async with pg.transaction() as conn:
        assert await source_keys.delete_namespace_keys(conn, org, ["team"]) == 2
        assert await source_keys.delete_namespace_keys(conn, org, ["team"]) == 0
    assert await _read(org, ("team", DIRECT, 1), ("team", source, 2)) == {}
    # Each address keeps only its last row, keyless, as its count, and the next direct
    # write's key takes one past it.
    team = [r for r in await _rows(org) if r[0] == "team"]
    assert team == sorted([("team", DIRECT, 1, None), ("team", source, 2, None)])
    assert (await _writer(org, ("team", DIRECT)))[("team", DIRECT)][0] == 2


async def test_a_name_is_in_use_while_its_namespace_holds_a_source_key(
    cell: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The in-use check reads the keys a content namespace's documents are sealed under, in
    place of the cell's document tables: a name with a key is held, and its org, and the
    name is free again once the namespace's erasure deleted its keys, though its directory
    row and the address's keyless row stay. That keyless row still holds the org: the org
    check counts any row."""
    monkeypatch.setattr(mode_steps, "_passed", {pg_code_repos.STEP})
    org = unique_org("keys-in-use")
    await _namespace(org, "team")
    assert not await steps_pg.pg_holds_namespace(org, "team")
    assert not await steps_pg.pg_holds_org(org)
    await _writer(org, ("team", DIRECT))
    assert await steps_pg.pg_holds_namespace(org, "team")
    assert not await steps_pg.pg_holds_namespace(org, "other")
    assert await steps_pg.pg_holds_org(org)
    async with pg.transaction() as conn:
        assert await source_keys.delete_namespace_keys(conn, org, ["team"]) == 1
    assert [r[0] for r in await _rows(org)] == ["team"]
    assert not await steps_pg.pg_holds_namespace(org, "team")
    assert await steps_pg.pg_holds_org(org)


async def test_a_key_row_whose_wrap_is_gone_is_an_error_not_an_erased_key(cell: str) -> None:
    """A source key or the speaker key that still holds its bytes but whose wrap is gone,
    as after a retirement that missed its table, raises: never left out as if erased, nor
    as a namespace that takes no writes."""
    org = unique_org("keys-no-wrap")
    await _namespace(org, "team")
    await _writer(org, ("team", DIRECT))
    await pg.execute_in_transaction("DELETE FROM loom.content_key_wraps WHERE org = $1", org)
    with pytest.raises(RuntimeError, match="wrap is gone"):
        await _read(org, ("team", DIRECT, 1))
    with pytest.raises(RuntimeError, match="wrap is gone"):
        await _writer(org, ("team", DIRECT))
    with pytest.raises(RuntimeError, match="wrap is gone"):
        await _speaker(org)


async def test_a_new_key_takes_one_past_a_keyless_row_the_reconcile_wrote(cell: str) -> None:
    org = unique_org("keys-reconcile")
    await _namespace(org, "team")
    made = await _writer(org, ("team", DIRECT))
    assert made[("team", DIRECT)][0] == 1
    # A restored Postgres lost keys 2 to 5, which shard heads name.
    async with pg.transaction() as conn:
        await source_keys.advance_key_numbers(conn, org, {("team", DIRECT): 5})
        await source_keys.advance_key_numbers(conn, org, {("team", DIRECT): 3})
    assert [r[2:] for r in await _rows(org)] == [(1, 1), (5, None)]
    after = await _writer(org, ("team", DIRECT))
    assert after[("team", DIRECT)][0] == 6
    # Key 1 still opens what it sealed; no number at or below 5 reads a new key.
    assert set(await _read(org, *(("team", DIRECT, n) for n in range(1, 7)))) == {
        ("team", DIRECT, 1),
        ("team", DIRECT, 6),
    }


async def _owe(org: str) -> None:
    await pg.execute_in_transaction(
        "UPDATE loom.content_key_retirements SET owed_since = now() WHERE org = $1", org
    )


async def _retire(org: str) -> Counter[str]:
    """Claim `org`'s retirement and step it to its end, as the worker's turns do."""
    outcome: Counter[str] = Counter()
    heap, _ = await key_retirement.heap_order(org)
    assert await key_retirement.claim(org, heap)
    while (r := await key_retirement.next_in_progress([])) is not None:
        await content_key_retire._step(r, outcome, set())
    return outcome


async def _generations(org: str) -> list[int]:
    found = await pg.fetchval(
        "SELECT array_agg(generation ORDER BY generation) FROM loom.content_key_wraps "
        "WHERE org = $1",
        org,
    )
    return list(found or [])


async def _speaker(org: str) -> tuple[SpeakerKey | None, int | None]:
    async with pg.transaction() as conn:
        key = await source_keys.speaker_key(conn, org)
    wrap = await pg.fetchval("SELECT generation FROM loom.content_speaker_keys WHERE org = $1", org)
    return key, wrap


async def test_a_retirement_rewraps_the_source_keys_and_the_speaker_key_then_deletes_the_wrap(
    cell: str,
) -> None:
    org = unique_org("keys-retire")
    await _namespace(org, "team")
    source = await _source(org, "team")
    made = await _writer(org, ("team", DIRECT), ("team", source))
    speaker, wrap = await _speaker(org)
    assert speaker is not None and wrap == 1
    async with pg.transaction() as conn:
        await source_keys.delete_source_keys(conn, org, [source])
    assert await _generations(org) == [1]

    heap, _ = await key_retirement.heap_order(org)
    assert await key_retirement.claim(org, heap)
    # A key made after the claim is under the new generation.
    await _namespace(org, "later")
    later = await _writer(org, ("later", DIRECT))
    rows = await _rows(org)
    assert ("later", DIRECT, 1, 2) in rows and ("team", DIRECT, 1, 1) in rows
    outcome: Counter[str] = Counter()
    while (r := await key_retirement.next_in_progress([])) is not None:
        await content_key_retire._step(r, outcome, set())
    assert outcome["retired"] == 1 and outcome["table_pages"] >= 2
    assert await _generations(org) == [2]
    assert {r[3] for r in await _rows(org) if r[3] is not None} == {2}
    # The keys open as they did: the same bytes, under the new wrap.
    assert await _read(org, ("team", DIRECT, 1), ("later", DIRECT, 1)) == {
        ("team", DIRECT, 1): made[("team", DIRECT)][1],
        ("later", DIRECT, 1): later[("later", DIRECT)][1],
    }
    assert await _speaker(org) == (speaker, 2)


async def test_the_table_pass_pages_each_table_past_the_cursor_the_page_before_stored(
    cell: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """In pages of 2 rows the table pass re-wraps an org's 5 source keys in 3 pages, each
    past the row the page before stored, then the speaker key, and the keys still open."""
    monkeypatch.setattr(key_retirement, "KEY_PAGE_ROWS", 2)
    org = unique_org("keys-pages")
    for ns in "abcde":
        await _namespace(org, ns)
    made = await _writer(org, *((ns, DIRECT) for ns in "abcde"))
    await _owe(org)
    heap, _ = await key_retirement.heap_order(org)
    assert await key_retirement.claim(org, heap)
    cursor = "SELECT cursor_table, cursor_row FROM loom.content_key_retirements WHERE org = $1"
    cursors = []
    outcome: Counter[str] = Counter()
    while (r := await key_retirement.next_in_progress([])) is not None:
        await content_key_retire._step(r, outcome, set())
        cursors.append(tuple(await pg.fetchrow(cursor, org)))
    keys = "loom.content_source_keys"
    assert cursors == [
        (keys, ["b", str(DIRECT), 1]),
        (keys, ["d", str(DIRECT), 1]),
        (keys, ["e", str(DIRECT), 1]),
        ("loom.content_speaker_keys", []),
        (None, None),
    ]
    assert outcome["table_pages"] == 4 and outcome["retired"] == 1
    assert await _generations(org) == [2] and {row[3] for row in await _rows(org)} == {2}
    assert await _read(org, *((ns, DIRECT, 1) for ns in "abcde")) == {
        (ns, DIRECT, 1): made[(ns, DIRECT)][1] for ns in "abcde"
    }
    assert (await _speaker(org))[1] == 2


async def test_a_stand_in_table_in_the_list_is_rewrapped_and_its_keys_still_open(
    cell: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A table of `RETIRED_KEY_TABLES` standing in for a hold key's: its row under wrap g
    is re-wrapped under g + 1, wrap g is deleted, and a document key wrapped under it still
    unwraps."""
    org = unique_org("keys-stand-in")
    await _namespace(org, "team")
    await _writer(org, ("team", DIRECT))
    await pg.execute_in_transaction(
        'CREATE TABLE loom.content_stand_in_keys (org text COLLATE "C" NOT NULL, '
        "hold_no integer NOT NULL, generation integer, wrapped bytea, "
        "PRIMARY KEY (org, hold_no))"
    )
    await pg.execute_in_transaction(
        "INSERT INTO loom.content_stand_in_keys (org, hold_no, generation, wrapped) "
        "SELECT $1, 1, w.generation, encrypt(gen_random_bytes(32), w.key, 'aes-cbc/pad:none') "
        f"FROM {content_keys.newest_wrap_sql('$1')} AS w",
        org,
    )
    stand_in = RetiredKeyTable("loom.content_stand_in_keys", ("hold_no",))
    monkeypatch.setattr(
        content_keys, "RETIRED_KEY_TABLES", (*content_keys.RETIRED_KEY_TABLES, stand_in)
    )
    read = (
        "SELECT k.generation, decrypt(k.wrapped, (SELECT w.key FROM loom.content_key_wraps w "
        "WHERE w.org = k.org AND w.generation = k.generation), 'aes-cbc/pad:none') AS key "
        "FROM loom.content_stand_in_keys k WHERE k.org = $1"
    )
    before = await pg.fetchrow(read, org)
    assert before["generation"] == 1
    hold_key = bytes(before["key"])
    wrap_key, _ = cs.subkeys(SourceKey(hold_key))
    document = cs.new_document_key()
    wrapped = cs.wrap(wrap_key, document)
    await _owe(org)
    assert (await _retire(org))["retired"] == 1
    assert await _generations(org) == [2]
    after = await pg.fetchrow(read, org)
    assert after["generation"] == 2 and bytes(after["key"]) == hold_key
    assert cs.unwrap(cs.subkeys(SourceKey(bytes(after["key"])))[0], wrapped) == document


async def test_a_refused_orgs_retirement_stops_before_and_during_its_table_pass(
    cell: str,
) -> None:
    """A deleting org's retirement stops, as main's does: once claimed, a turn that refuses
    the org pages none of it, before its table pass or partway through it, so the keys it
    has not re-wrapped stay under the old wrap and that wrap stays."""
    org = unique_org("keys-refused")
    await _namespace(org, "team")
    await _writer(org, ("team", DIRECT))
    await _owe(org)
    heap, _ = await key_retirement.heap_order(org)
    assert await key_retirement.claim(org, heap)

    async def refused_turns() -> Counter[str]:
        outcome: Counter[str] = Counter()
        while await content_key_retire._turn(0, [org], outcome, set()):
            pass
        return outcome

    assert await key_retirement.next_in_progress([org]) is None
    assert not await refused_turns()
    assert await _generations(org) == [1, 2]
    assert {row[3] for row in await _rows(org)} == {1}
    assert (await _speaker(org))[1] == 1
    # One page of the table pass re-wraps the source keys; refused, the speaker key waits.
    r = await key_retirement.next_in_progress([])
    assert r is not None and r.org == org
    outcome: Counter[str] = Counter()
    await content_key_retire._step(r, outcome, set())
    assert outcome["table_pages"] == 1 and {row[3] for row in await _rows(org)} == {2}
    assert not await refused_turns()
    assert (await _speaker(org))[1] == 1
    assert await _generations(org) == [1, 2]


async def test_a_table_page_reads_the_orgs_two_wraps_once_not_once_a_row(cell: str) -> None:
    """A table page of 1,000 source keys, its held rows skipped or waited for, reads the
    org's wraps of the retired generation and the next once and re-wraps nothing when the
    next is missing; the retirement re-wraps every key, and each opens as before."""
    org = unique_org("keys-one-join")
    await _namespace(org, "team")
    sources = await pg.fetch(
        "INSERT INTO loom.knowledge_sources "
        "(org, namespace, name, source_id, version, org_cursor, active, pending_delete) "
        "SELECT $1, 'team', 'src-' || i, gen_random_uuid(), 1, 'X', true, false "
        "FROM generate_series(1, 1000) AS i RETURNING source_id",
        org,
    )
    addresses = [("team", s["source_id"]) for s in sources]
    made = await _writer(org, *addresses)
    assert len(made) == 1000
    await _owe(org)
    heap, _ = await key_retirement.heap_order(org)
    assert await key_retirement.claim(org, heap)
    t = content_keys.RETIRED_KEY_TABLES[0]
    conn = await asyncpg.connect(cell)
    try:
        async with rolled_back(conn):
            await conn.execute(key_retirement._table_page_end(t, None), org)
            end = await conn.fetchrow(key_retirement._PAGE_END)
        assert int(end["rows"]) == 1000
        args = (org, 1, *json.loads(end["last"]))
        # Each statement runs, so each runs in a transaction rolled back.
        for lock in (key_retirement._SKIP_HELD, key_retirement._WAIT_HELD):
            explain = key_retirement._EXPLAIN + key_retirement._table_rewrap(t, None, lock)
            async with rolled_back(conn):
                nodes = explained_nodes(await conn.fetchval(explain, *args))
            wraps = [n for n in nodes if n.get("Relation Name") == "content_key_wraps"]
            assert wraps and {n["Actual Loops"] for n in wraps} == {1}, lock
        async with rolled_back(conn):
            await conn.execute(
                "DELETE FROM loom.content_key_wraps WHERE org = $1 AND generation = 2", org
            )
            page = key_retirement._table_rewrap(t, None, key_retirement._SKIP_HELD)
            assert await conn.execute(page, *args) == "UPDATE 0"
    finally:
        await conn.close()
    outcome: Counter[str] = Counter()
    while (r := await key_retirement.next_in_progress([])) is not None:
        await content_key_retire._step(r, outcome, set())
    assert outcome["retired"] == 1 and await _generations(org) == [2]
    assert {row[3] for row in await _rows(org)} == {2}
    opened = await _read(org, *((ns, s, 1) for ns, s in addresses))
    assert opened == {(ns, s, 1): made[(ns, s)][1] for ns, s in addresses}


async def test_a_held_row_of_a_key_table_is_waited_for_then_rewrapped(cell: str) -> None:
    """A table page leaves a row another transaction holds; the wait for it gives up past
    its lock timeout and leaves the org to the next pass, and once the holder ends the row
    is re-wrapped and the retirement ends."""
    org = unique_org("keys-held")
    await _namespace(org, "team")
    made = await _writer(org, ("team", DIRECT))
    await _owe(org)
    heap, _ = await key_retirement.heap_order(org)
    assert await key_retirement.claim(org, heap)
    holder = await asyncpg.connect(cell)
    try:
        held = holder.transaction()
        await held.start()
        await holder.execute(
            "SELECT 1 FROM loom.content_source_keys WHERE org = $1 FOR UPDATE", org
        )
        outcome: Counter[str] = Counter()
        skipped: set[str] = set()
        r = await key_retirement.next_in_progress([])
        assert r is not None
        await content_key_retire._step(r, outcome, skipped)
        assert outcome == {"table_pages": 1, "rows_waited": 1} and skipped == {org}
        assert {row[3] for row in await _rows(org)} == {1}

        async def release() -> None:
            await asyncio.sleep(0.2)
            await held.rollback()

        released = asyncio.create_task(release())
        await content_key_retire._step(r, outcome, set())
        await released
        assert outcome == {"table_pages": 2, "rows_waited": 1}
        assert {row[3] for row in await _rows(org)} == {2}
    finally:
        await holder.close()
    while (r := await key_retirement.next_in_progress([])) is not None:
        await content_key_retire._step(r, outcome, set())
    assert outcome["retired"] == 1 and await _generations(org) == [2]
    assert await _read(org, ("team", DIRECT, 1)) == {("team", DIRECT, 1): made[("team", DIRECT)][1]}


async def test_an_org_deletion_deletes_the_key_rows_before_the_wraps(cell: str) -> None:
    """The org's deletion takes its source keys at its content key step, then its speaker
    key before its wraps, so no key row is left to open as other bytes under a first wrap a
    later statement makes."""
    org = unique_org("keys-org-delete")
    await _namespace(org, "team")
    await _writer(org, ("team", DIRECT))
    async with pg.transaction() as conn:
        assert await org_scope.delete_content_keys(conn, org) >= 1
    tables = ("loom.content_speaker_keys", "loom.content_key_retirements")
    for batch in [b for b in org_scope.PG_ORG_BATCHES if b.table in tables]:
        after = None
        while True:
            async with pg.transaction() as conn:
                _, _, after = await org_scope.delete_pg_batch(conn, org, batch, after, 1)
            if after is None:
                break
    assert await _rows(org) == [] and await _generations(org) == []
    async with pg.transaction() as conn:
        await content_keys.lock_for_keys(conn, [org])
    assert await _generations(org) == [1]
    assert await _read(org, ("team", DIRECT, 1)) == {}
    assert await _speaker(org) == (None, None)


# -- the speaker keys on a shard ----------------------------------------------------------


@pytest.fixture
async def shards(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Shards]:
    async with own_shards(monkeypatch) as found:
        yield found


async def _place(org: str, namespace: str, shard: int) -> content_directory.Entry:
    async with pg.transaction() as conn:
        made = await content_directory.place(conn, org, [namespace], shard=shard)
    await content_placement.insert_placement(made)
    return made[0]


async def test_a_shards_speaker_keys_match_only_under_their_own_orgs_key(shards: Shards) -> None:
    """`discussion_turns` holds no plain speaker key: a preview finds a turn by the HMAC of
    the asked key under its org's key, and the same key under another org's matches
    nothing."""
    shard = shards.pooled[0]
    a, b = unique_org("speaker-a"), unique_org("speaker-b")
    entries = {org: await _place(org, "meetings", shard) for org in (a, b)}
    keys = {}
    for org in (a, b):
        key, _ = await _speaker(org)
        assert key is not None
        keys[org] = key
    assert keys[a] != keys[b]
    client = await content_directory.writer_client(shard)
    for org, e in entries.items():
        await client.execute(
            "INSERT INTO discussion_turns (org_id, ns_id, doc_key, content_version, org, "
            "namespace, source_uri, revision, doc_id, kind, item_type, time_precision, "
            "speaker_keys, version) VALUES ({org_id:UInt64}, {ns_id:UInt64}, "
            "unhex({doc:String}), 1, {org:String}, 'meetings', 'mtg://1', 1, generateUUIDv4(), "
            "'meeting', 'meeting', 'minute', {keys:Array(String)}, 1)",
            {
                "org_id": e.org_id,
                "ns_id": e.ns_id,
                "doc": DOC.hex(),
                "org": org,
                "keys": cs.speaker_hmacs(keys[org], ["name:alice"]),
            },
        )

    async def found(org: str, asked: list[str]) -> int:
        e = entries[org]
        rows = await client.query_all(
            "SELECT count() AS n FROM discussion_turns WHERE org_id = {org_id:UInt64} "
            "AND ns_id = {ns_id:UInt64} AND hasAny(speaker_keys, {keys:Array(String)})",
            {"org_id": e.org_id, "ns_id": e.ns_id, "keys": asked},
        )
        return int(rows[0]["n"])

    assert await found(a, cs.speaker_hmacs(keys[a], ["name:alice"])) == 1
    assert await found(a, cs.speaker_hmacs(keys[b], ["name:alice"])) == 0
    assert await found(a, ["name:alice"]) == 0
    assert await found(b, cs.speaker_hmacs(keys[b], ["name:alice"])) == 1
