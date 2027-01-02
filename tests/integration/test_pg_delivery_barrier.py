"""The reads of the owed memory deliveries and their partial index, a search's gap read of
them and of the revisions unconfirmed markers name, and the staged vectors a marker keeps,
on a Postgres database of the test's own."""

from __future__ import annotations

import contextlib
import hashlib
import json
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from server.core import content_keys, label_scope, naming, pg, unconfirmed
from server.memory.store import pg_memory
from tests.integration._pg_database import own_connection, own_database
from tests.integration._stored_memory import seal_as_boot

pytestmark = pytest.mark.asyncio


async def _point_at_journal(conn: Any) -> None:
    """Point every delivery at its revision's journal row, as a commit stamps its own."""
    await conn.execute(
        "UPDATE loom.memory_deliveries d SET committed_at = j.committed_at "
        "FROM loom.memory_journal j WHERE d.committed_at IS NULL "
        "AND (d.org, d.namespace, d.seq) = (j.org, j.namespace, j.seq)"
    )


# The database is the test's own, so fixed org names cannot meet another test's rows.
ORG, OTHER = "acme", "other"
# Per org and namespace: (settled, parked, owed targets): the settled and parked rows are
# what the barrier and the admission reads skip. The other org owes other namespaces, at
# other generations, so a read that lost an org filter would answer differently.
_DELIVERIES = {
    ORG: {
        "a": (400, 40, [pg_memory.MEMORY_ROW, pg_memory.SEARCH_DOC]),
        "b": (400, 40, [pg_memory.AUDIT_ROW]),
        "c": (400, 40, [pg_memory.SEARCH_DOC]),
    },
    OTHER: {
        "a": (300, 20, [pg_memory.AUDIT_ROW]),
        "b": (300, 20, [pg_memory.SEARCH_DOC]),
        "c": (300, 20, [pg_memory.AUDIT_ROW]),
    },
}


async def _journal_rows(conn: Any, org: str, namespace: str, seqs: str, *args: Any) -> None:
    """The journal rows of `seqs` (a set-returning expression over `args` from $3),
    committed now."""
    await conn.execute(
        f"INSERT INTO loom.memory_journal ({pg_memory.JOURNAL_COLUMNS}) "
        "SELECT $1, $2, s, now(), '-', '', '', '', gen_random_uuid(), 1, 'x', 'a', 'derived', "
        f"""'', '{{"row": {{}}, "audit": {{}}}}' FROM {seqs} s""",
        org,
        namespace,
        *args,
    )


async def _seed(conn: Any) -> dict[tuple[str, str], int]:
    generations = {}
    for org, namespaces in _DELIVERIES.items():
        for namespace, (settled, parked, owed) in namespaces.items():
            total = settled + parked + len(owed)
            await _journal_rows(conn, org, namespace, "generate_series(1, $3::bigint)", total)
            # Settled: taken over, waiting for the sweep. Parked: an endless lease.
            await conn.execute(
                "INSERT INTO loom.memory_deliveries (org, namespace, seq, targets, lease_token, "
                "lease_until, fenced_until) "
                "SELECT $1, $2, s, 0, 2, now(), NULL FROM generate_series(1, $3::bigint) s "
                "UNION ALL SELECT $1, $2, s, 3, 1, 'infinity', now() "
                "FROM generate_series($3::bigint + 1, $3::bigint + $4) s",
                org,
                namespace,
                settled,
                parked,
            )
            for i, targets in enumerate(owed, start=settled + parked + 1):
                await conn.execute(
                    "INSERT INTO loom.memory_deliveries (org, namespace, seq, targets, "
                    "lease_until) VALUES ($1, $2, $3, $4, now() + interval '30 seconds')",
                    org,
                    namespace,
                    i,
                    targets,
                )
            await _point_at_journal(conn)
            await conn.execute(
                "INSERT INTO loom.scope_generations (org, scope, generation) VALUES ($1, $2, $3)",
                org,
                namespace,
                total,
            )
            generations[org, namespace] = total
    await conn.execute("ANALYZE loom.memory_deliveries")
    await conn.execute("ANALYZE loom.scope_generations")
    return generations


@pytest.fixture(scope="module")
async def seeded() -> AsyncIterator[tuple[Any, dict[tuple[str, str], int]]]:
    """A connection to the seeded database, and each namespace's generation."""
    import asyncpg

    async with own_database() as dsn:
        conn = await asyncpg.connect(dsn)
        try:
            await pg.init_connection(conn)  # jsonb as the server's pool decodes it
            generations = await _seed(conn)
            # asyncpg prepares each statement, and Postgres may serve it with the generic
            # plan; EXPLAIN (GENERIC_PLAN) shows that plan, run on the statement's text
            # through a function because the statement carries $n placeholders.
            await conn.execute(
                "CREATE FUNCTION pg_temp.generic_plan(q text) RETURNS SETOF text "
                "LANGUAGE plpgsql AS $f$ BEGIN "
                "RETURN QUERY EXECUTE 'EXPLAIN (GENERIC_PLAN) ' || q; END $f$"
            )
            yield conn, generations
        finally:
            await conn.close()


@pytest.fixture
def sent(seeded: tuple[Any, Any], monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The statements the reads send, run on the seeded database."""
    conn, _ = seeded
    statements: list[str] = []

    async def fetch(sql: str, *args: Any) -> list[Any]:
        statements.append(sql)
        rows = await conn.fetch(sql, *args)
        # One row per scope: another org's generation would add a second.
        scopes = [(r.get("org"), r["scope"]) for r in rows if "scope" in r.keys()]
        assert len(set(scopes)) == len(scopes), rows
        return rows

    async def fetchval(sql: str, *args: Any) -> Any:
        statements.append(sql)
        return await conn.fetchval(sql, *args)

    monkeypatch.setattr(pg, "fetch", fetch)
    monkeypatch.setattr(pg, "fetchval", fetchval)
    return statements


async def _read_through_the_index(
    conn: Any, sent: list[str], indexes: tuple[str, ...] = ("memory_deliveries_owed",)
) -> None:
    """Each statement sent reads each of `indexes` under its generic plan."""
    assert sent
    for sql in sent:
        plan = await conn.fetch("SELECT * FROM pg_temp.generic_plan($1)", sql)
        text = "\n".join(r[0] for r in plan)
        assert all(index in text for index in indexes), text


async def test_the_barrier_reads_the_owed_deliveries_through_their_index(
    seeded: tuple[Any, dict[tuple[str, str], int]], sent: list[str]
) -> None:
    conn, generations = seeded
    searched = pg_memory.SEARCHED

    async def behind(org: str, namespaces: Any, owed: int = searched) -> dict[str, int]:
        # With the markers, so the statement carries their clause too.
        seen = await pg_memory.barrier(org, namespaces, owed, marked=True)
        assert not seen.marked  # no namespace holds a marker
        return seen.behind

    assert await behind(ORG, None) == {"a": generations[ORG, "a"], "c": generations[ORG, "c"]}
    assert await behind(ORG, ["a", "b"]) == {"a": generations[ORG, "a"]}
    assert await behind(ORG, None, pg_memory.MEMORY_ROW) == {"a": generations[ORG, "a"]}
    assert await behind(OTHER, None) == {"b": generations[OTHER, "b"]}
    await _read_through_the_index(conn, sent)


async def test_the_watermark_capture_reads_the_owed_deliveries_through_their_index(
    seeded: tuple[Any, dict[tuple[str, str], int]], sent: list[str]
) -> None:
    conn, generations = seeded
    # The watermark stops below the first owed revision; "b" owes only its audit row.
    settled, parked, _ = _DELIVERIES[ORG]["a"]
    assert (await pg_memory.capture(ORG, "a"))[0][ORG, "a"] == settled + parked
    assert (await pg_memory.capture(ORG, "b"))[0][ORG, "b"] == generations[ORG, "b"]
    await _read_through_the_index(conn, sent)


async def test_the_search_backlog_reads_the_owed_deliveries_through_their_index(
    seeded: tuple[Any, dict[tuple[str, str], int]], sent: list[str]
) -> None:
    conn, generations = seeded
    settled, parked, _ = _DELIVERIES[ORG]["a"]
    assert await pg_memory.search_backlog(ORG, "a", generations[ORG, "a"])
    assert not await pg_memory.search_backlog(ORG, "a", settled + parked)
    assert not await pg_memory.search_backlog(ORG, "b", generations[ORG, "b"])
    await _read_through_the_index(conn, sent)


async def test_no_wait_waits_for_a_document_whose_vectors_follow(
    seeded: tuple[Any, dict[tuple[str, str], int]], sent: list[str]
) -> None:
    """Namespace "c" owes only a search document with no vectors staged. Marked
    `vectors_follow`, as the commit of a memory.set that answers before its embed marks it,
    it is passed by the admission's watermark, the barrier and a wait; unmarked, as when a
    crash lost its stage after the commit, each waits for it. Marked but still owing its
    memory row, each waits for the row, a key's wait for its memory row too."""
    conn, generations = seeded
    settled, parked, _ = _DELIVERIES[ORG]["c"]
    through = generations[ORG, "c"]

    async def behind(owed: int = pg_memory.SEARCHED) -> dict[str, int]:
        return (await pg_memory.barrier(ORG, ["c"], owed)).behind

    async def waited_for() -> bool:
        captured = (await pg_memory.capture(ORG, "c"))[0][ORG, "c"]
        waits = [captured == settled + parked, await behind() == {"c": through}]
        waits.append(await pg_memory.search_backlog(ORG, "c", through))
        assert len(set(waits)) == 1, waits
        return waits[0]

    owe = (
        "UPDATE loom.memory_deliveries SET targets = $3, vectors_follow = $4 "
        "WHERE (org, namespace, seq) = ($1, 'c', $2)"
    )
    assert await waited_for()
    try:
        await conn.execute(owe, ORG, through, pg_memory.SEARCH_DOC, True)
        assert not await waited_for()
        await conn.execute(owe, ORG, through, pg_memory.SEARCHED, True)
        assert await waited_for()
        assert await behind(pg_memory.MEMORY_ROW) == {"c": through}
    finally:
        await conn.execute(owe, ORG, through, pg_memory.SEARCH_DOC, False)
    await _read_through_the_index(conn, sent)


async def test_a_document_that_follows_its_answer_times_the_lanes_by_its_memory_row(
    seeded: tuple[Any, dict[tuple[str, str], int]],
) -> None:
    """A delivery marked `vectors_follow` records its projection lag when its memory row
    clears, and none when its search document, its step's, clears later. Fails with the lag
    taken at the last search target, as for a delivery whose vectors are staged."""
    conn, generations = seeded
    seqs = [(ORG, "c", generations[ORG, "c"])]
    tx = conn.transaction()
    await tx.start()
    try:
        await conn.execute(
            "UPDATE loom.memory_deliveries SET targets = $4, vectors_follow = true "
            "WHERE (org, namespace, seq) = ($1, $2, $3)",
            *seqs[0],
            pg_memory.SEARCHED,
        )
        token = await conn.fetchval(
            "SELECT lease_token FROM loom.memory_deliveries "
            "WHERE (org, namespace, seq) = ($1, $2, $3)",
            *seqs[0],
        )
        [(lag_ms, _)] = await pg_memory._complete_in(conn, seqs, pg_memory.MEMORY_ROW, token)
        assert lag_ms >= 0
        assert await pg_memory._complete_in(conn, seqs, pg_memory.SEARCH_DOC, token) == []
    finally:
        await tx.rollback()


async def test_a_keys_owed_revisions_are_read_through_the_index_once(
    seeded: tuple[Any, dict[tuple[str, str], int]], sent: list[str]
) -> None:
    """Namespace "a" owes one memory row, at version 1, and one search document. The lookup
    finds the first by its key, and a help claim for its seq takes it alone, though the
    other is due too; rolled back, so the other tests see the seeded rows."""
    conn, generations = seeded
    settled, parked, _ = _DELIVERIES[ORG]["a"]
    owing = settled + parked + 1
    key, through, owed = ("ag", "us", "se", "k"), generations[ORG, "a"], pg_memory.MEMORY_ROW
    transaction = conn.transaction()
    await transaction.start()
    try:
        # A distinct value per identity field, so a field read against another's
        # placeholder finds nothing.
        await conn.execute(
            "UPDATE loom.memory_journal SET user_id = 'us', agent = 'ag', session_id = 'se', "
            "memory_key = 'k' "
            "WHERE org = $1 AND namespace = 'a' AND seq IN ($2::bigint, $2::bigint + 1)",
            ORG,
            owing,
        )
        assert await pg_memory.owed_seqs(ORG, "a", through, owed, key) == [owing]
        assert await pg_memory.owed_seqs(ORG, "a", through, owed, key, except_version=1) == []
        assert await pg_memory.owed_seqs(ORG, "a", through, owed, ("se", "us", "ag", "k")) == []
        assert await pg_memory.owed_seqs(ORG, "a", through, owed, ("ag", "us", "se", "x")) == []
        assert await pg_memory.owed_seqs(ORG, "b", generations[ORG, "b"], owed, key) == []
        assert await pg_memory.search_backlog(ORG, "a", through, owed, seqs=[owing])
        assert not await pg_memory.search_backlog(ORG, "a", through, owed, seqs=[owing + 1])
        assert not await pg_memory.search_backlog(ORG, "a", through, owed, seqs=[1])
        await conn.execute(
            "UPDATE loom.memory_deliveries SET lease_until = now() - interval '1 second' "
            "WHERE org = $1 AND namespace = 'a' AND seq IN ($2::bigint, $2::bigint + 1)",
            ORG,
            owing,
        )
        await seal_as_boot(conn)
        claims = await pg_memory.claim_due(10, scope=(ORG, "a"), seqs=[owing], refused=[])
    finally:
        await transaction.rollback()
    assert [(c.org, c.namespace, c.seq) for c in claims] == [(ORG, "a", owing)], claims
    await _read_through_the_index(conn, sent)


async def test_a_wait_over_the_revisions_its_caller_reads_reads_and_confirms_those_alone(
    seeded: tuple[Any, dict[tuple[str, str], int]],
    sent: list[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A rollback's wait (`pg_validation.admit_readable`). Of namespace "a"'s two owed
    revisions, the first's journal row carries a removal the caller does not hold; a third
    owed revision points at no journal row; its derived shadow owes one revision of a label
    set the caller holds and one of a set it does not; "c", no target of the caller's,
    owes one too. Fails when Postgres refuses the probe, the read of what the wait waits
    for or of the markers it confirms, when that read takes a revision whose row the scope
    leaves out, a direct write's marker or another org's, leaves out one it admits or whose
    journal row is not found, answers for a name holding more owed deliveries or markers
    than it reads, answers no parked delivery for one holding more parked ones, or reads
    the owed deliveries past their index; rolled back, so the other tests see the seeded
    rows."""
    conn, _ = seeded
    settled, parked, _ = _DELIVERIES[ORG]["a"]
    hidden, read = settled + parked + 1, settled + parked + 2
    shadow = naming.shadow_of("a")
    scope = label_scope.LabelScope(
        targets=("a",), shadows={shadow: (1,)}, unheld={"a": ("src#1:everyone",)}
    )
    searched = pg_memory.SEARCHED
    transaction = conn.transaction()
    await transaction.start()
    try:
        await conn.execute(
            "UPDATE loom.memory_journal SET payload = jsonb_set(payload, '{row}', "
            """'{"reach_removed": ["src#1:everyone"]}') """
            "WHERE org = $1 AND namespace = 'a' AND seq = $2",
            ORG,
            hidden,
        )
        await conn.execute(
            "INSERT INTO loom.memory_deliveries (org, namespace, seq, targets, lease_until, "
            "committed_at) VALUES ($1, 'a', 100000, $2, now() + interval '30 seconds', now())",
            ORG,
            searched,
        )
        # The shadow's revision 1 is of a label set the caller holds, 2 of one it does not.
        await _journal_rows(conn, ORG, shadow, "generate_series(1, 2)")
        # A commit advances its namespace's generation with its deliveries.
        await conn.execute(
            "INSERT INTO loom.scope_generations (org, scope, generation) VALUES ($1, $2, 2)",
            ORG,
            shadow,
        )
        await conn.execute(
            "UPDATE loom.memory_journal SET payload = jsonb_set(payload, '{row}', "
            "jsonb_build_object('label_set_id', seq)) WHERE org = $1 AND namespace = $2",
            ORG,
            shadow,
        )
        await conn.execute(
            "INSERT INTO loom.memory_deliveries (org, namespace, seq, targets, lease_until) "
            "SELECT $1, $2, s, $3, now() + interval '30 seconds' FROM generate_series(1, 2) s",
            ORG,
            shadow,
            searched,
        )
        await _point_at_journal(conn)

        async def marker(org: str, table: str, seq: int | None) -> int:
            return int(
                await conn.fetchval(
                    "INSERT INTO loom.memory_unconfirmed (org, namespace, tbl, witness, version, "
                    "seq, committed_at) SELECT $1, 'a', $2, '[]', 1, $3, "
                    "(SELECT committed_at FROM loom.memory_journal WHERE org = $1 "
                    "AND namespace = 'a' AND seq = $3) RETURNING id",
                    org,
                    table,
                    seq,
                )
            )

        marked = await marker(ORG, "memory", read)
        await marker(ORG, "memory_embeddings", hidden)
        direct = await marker(ORG, "memory_chunks", None)
        await marker(OTHER, "memory", read)
        owed = [("a", read, 0), ("a", 100000, 0), (shadow, 1, 0)]
        for with_markers in (False, True):
            found = await pg_memory.unpublished(
                ORG, ["a", shadow, "c"], searched, marked=with_markers, scope=scope
            )
            assert found is not None and not found.parked
            assert sorted(found.revisions) == sorted(owed + [("a", read, marked)] * with_markers)
        # "a"'s parked deliveries point at journal rows the scope admits, of no key's head.
        for kind, held in (("history", True), ("heads", False)):
            found = await pg_memory.unpublished(
                ORG, ["a"], searched, marked=False, scope=scope, parked=kind
            )
            assert found is not None and found.parked is held, kind
        # The probe: "a" owes no audit row, and its parked deliveries owe the other targets.
        audit = pg_memory.AUDIT_ROW
        assert not await pg_memory.unpublished_any(ORG, ["a"], audit, marked=False, parked=False)
        assert await pg_memory.unpublished_any(ORG, ["a"], audit, marked=True, parked=False)
        assert await pg_memory.unpublished_any(ORG, [shadow], searched, marked=False, parked=False)
        row = pg_memory.MEMORY_ROW
        assert not await pg_memory.unpublished_any(OTHER, ["b"], row, marked=True, parked=False)
        assert await pg_memory.unpublished_any(OTHER, ["b"], row, marked=True, parked=True)
        monkeypatch.setattr(pg_memory, "UNPUBLISHED_MAX", 2)
        # Past the bound: three owed deliveries of "a" make the wait read again, and its
        # forty parked ones, none of a key's head, count as one parked.
        assert await pg_memory.unpublished(ORG, ["a"], searched, marked=False, scope=scope) is None
        found = await pg_memory.unpublished(
            ORG, ["a"], row, marked=False, scope=scope, parked="heads"
        )
        assert found == pg_memory.Pending([pg_memory.Unpublished("a", 100000, 0)], True)
        found = await pg_memory.unpublished(ORG, ["a"], audit, marked=True, scope=scope)
        assert found == pg_memory.Pending([pg_memory.Unpublished("a", read, marked)], False)
        await _read_through_the_index(conn, sent)
        later = await marker(ORG, "memory_embeddings", read)
        # A third marker of "a" past the bound of two.
        assert await pg_memory.unpublished(ORG, ["a"], audit, marked=True, scope=scope) is None
        kept = unconfirmed.Kept({"a": frozenset({marked, direct})}, {"a": frozenset({read})})
        stored = await unconfirmed.kept(ORG, kept, 10)
        assert [s.id for s in stored] == [marked, later]
    finally:
        await transaction.rollback()


async def test_a_wait_for_its_callers_own_writes_reads_that_writers_rows_alone(
    seeded: tuple[Any, dict[tuple[str, str], int]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The wait a read holds in a derived shadow it does not list
    (`pg_memory.own_unpublished`). The shadow of "a" owes two revisions of the caller's,
    one more whose vectors follow, and holds a parked one; another writer owes it twice
    the bound, with as many markers, and holds a parked one; a revision naming no writer,
    as an older build leaves it, is owed too. Fails when Postgres refuses the statement,
    when it takes another writer's row or one naming no writer, leaves out one of the
    caller's, counts another writer's rows toward its bound or misses the caller's past
    it, or reads the deliveries or the markers but through the writer's index; rolled
    back, so the other tests see the seeded rows."""
    conn, _ = seeded
    shadow = naming.shadow_of("a")
    me, other = "agent:me", "agent:other"
    searched = pg_memory.SEARCHED
    backlog = 2 * pg_memory.UNPUBLISHED_MAX
    statements: list[tuple[str, tuple[Any, ...]]] = []

    async def fetch(sql: str, *args: Any) -> list[Any]:
        statements.append((sql, args))
        return list(await conn.fetch(sql, *args))

    monkeypatch.setattr(pg, "fetch", fetch)
    transaction = conn.transaction()
    await transaction.start()
    try:
        # 1 and 2 the caller's, owed; 3 the caller's, its vectors to follow; 4 the
        # caller's, parked; 5 no one's; 6 another writer's, parked; from 7 its backlog.
        await conn.execute(
            "INSERT INTO loom.memory_deliveries (org, namespace, seq, targets, lease_until, "
            "fenced_until, vectors_follow, actor) VALUES "
            "($1, $2, 1, $3, now() + interval '30 seconds', NULL, false, $4), "
            "($1, $2, 2, $3, now() + interval '30 seconds', NULL, false, $4), "
            "($1, $2, 3, $5, now() + interval '30 seconds', NULL, true, $4), "
            "($1, $2, 4, $3, 'infinity', now(), false, $4), "
            "($1, $2, 5, $3, now() + interval '30 seconds', NULL, false, ''), "
            "($1, $2, 6, $3, 'infinity', now(), false, $6)",
            ORG,
            shadow,
            searched,
            me,
            pg_memory.SEARCH_DOC,
            other,
        )
        await conn.execute(
            "INSERT INTO loom.memory_deliveries (org, namespace, seq, targets, lease_until, "
            "actor) SELECT $1, $2, s, $3, now() + interval '30 seconds', $4 "
            "FROM generate_series(7, $5::bigint + 6) s",
            ORG,
            shadow,
            searched,
            other,
            backlog,
        )
        # Markers: the caller's of revision 1, a direct write's of no revision, and the
        # other writer's of each revision of its backlog.
        mine = await conn.fetchval(
            "INSERT INTO loom.memory_unconfirmed (org, namespace, tbl, witness, version, seq, "
            "actor) VALUES ($1, $2, 'memory', '[]', 1, 1, $3), "
            "($1, $2, 'memory_chunks', '[]', 1, NULL, $3) RETURNING id",
            ORG,
            shadow,
            me,
        )
        await conn.execute(
            "INSERT INTO loom.memory_unconfirmed (org, namespace, tbl, witness, version, seq, "
            "actor) SELECT $1, $2, 'memory_embeddings', '[]', 1, s, $3 "
            "FROM generate_series(7, $4::bigint + 6) s",
            ORG,
            shadow,
            other,
            backlog,
        )
        await conn.execute("ANALYZE loom.memory_deliveries")
        await conn.execute("ANALYZE loom.memory_unconfirmed")
        owed = [pg_memory.Unpublished(shadow, seq, 0) for seq in (1, 2)]
        names = ["a", shadow, "c"]
        for marked in (False, True):
            found = await pg_memory.own_unpublished(ORG, names, searched, actor=me, marked=marked)
            assert found is not None and not found.parked
            assert sorted(found.revisions) == sorted(
                owed + [pg_memory.Unpublished(shadow, 1, mine)] * marked
            )
        # The other writer's backlog is past the bound; a row naming no writer is no one's.
        found = await pg_memory.own_unpublished(ORG, names, searched, actor=other, marked=False)
        assert found is None
        found = await pg_memory.own_unpublished(ORG, names, searched, actor="", marked=True)
        assert found == pg_memory.Pending([], False)
        # The caller's parked revision is of no key's head; another writer's parked one
        # is not the caller's.
        for kind, held in (("history", True), ("heads", False)):
            found = await pg_memory.own_unpublished(
                ORG, [shadow], searched, actor=me, marked=False, parked=kind
            )
            assert found is not None and found.parked is held, kind
        found = await pg_memory.own_unpublished(
            ORG, [shadow], searched, actor="agent:third", marked=True, parked="history"
        )
        assert found == pg_memory.Pending([], False)
        # Each plan, the one for the caller's values and the generic one, reads the owed
        # and the parked deliveries and the markers through the writer's indexes alone.
        await conn.execute(
            "CREATE FUNCTION pg_temp.generic_json(q text) RETURNS SETOF json "
            "LANGUAGE plpgsql AS $f$ BEGIN "
            "RETURN QUERY EXECUTE 'EXPLAIN (GENERIC_PLAN, FORMAT JSON) ' || q; END $f$"
        )
        for sql, args in statements:
            if args[3] != me:
                continue
            expected = {"memory_deliveries_owed_writer"}
            if "NOT isfinite(d.lease_until)" in sql:
                expected.add("memory_deliveries_parked_writer")
            custom = await conn.fetchval(f"EXPLAIN (FORMAT JSON) {sql}", *args)
            generic = await conn.fetchval("SELECT pg_temp.generic_json($1)", sql)
            for explained in (custom, generic):
                plan = (json.loads(explained) if isinstance(explained, str) else explained)[0]
                scans = _scans(plan["Plan"], "memory_deliveries")
                assert _read_by_writer(scans) == expected, scans
                if "memory_unconfirmed" in sql:
                    marks = plan["Plan"]
                    assert _through(marks, "memory_unconfirmed", "memory_unconfirmed_writer"), plan
        # The bound counts the caller's rows alone: at a bound of two, its two owed
        # revisions answer beside another writer's backlog, and a third makes the wait read
        # again.
        monkeypatch.setattr(pg_memory, "UNPUBLISHED_MAX", 2)
        found = await pg_memory.own_unpublished(ORG, [shadow], searched, actor=me, marked=False)
        assert found is not None and sorted(found.revisions) == owed and not found.parked
        await conn.execute(
            "INSERT INTO loom.memory_deliveries (org, namespace, seq, targets, lease_until, "
            "actor) VALUES ($1, $2, $3, $4, now() + interval '30 seconds', $5)",
            ORG,
            shadow,
            backlog + 7,
            searched,
            me,
        )
        found = await pg_memory.own_unpublished(ORG, [shadow], searched, actor=me, marked=False)
        assert found is None
    finally:
        await transaction.rollback()


@contextlib.asynccontextmanager
async def _committing(monkeypatch: pytest.MonkeyPatch, *, locale: str = "") -> AsyncIterator[None]:
    """The server's pool under the Postgres authority, on a migrated database of the test's
    own of `locale` when given, as a commit and a clear on a self-managed replicated
    ClickHouse need it: the clear writes its markers."""
    from server.core import mode_steps, pg_code_repos
    from server.settings import settings

    async with own_database(locale=locale) as dsn:
        await pg.close_pool()
        monkeypatch.setattr(settings, "pg_dsn", dsn)
        monkeypatch.setattr(settings, "storage_authority", "postgres")
        monkeypatch.setattr(settings, "cell", "")
        # The repository registry's head was copied, as a boot leaves it.
        monkeypatch.setattr(mode_steps, "_passed", {pg_code_repos.STEP})
        monkeypatch.setattr(unconfirmed, "_listing", unconfirmed.Listing("c", False, {}))
        try:
            yield
        finally:
            await pg.close_pool()


async def _commit_as(memory_key: str, earlier: str, writer: str) -> tuple[str, str, int]:
    """Commit, under `writer`, a version of memory `memory_key` of namespace "n" whose row
    names `earlier` as its writer, as a copy of another writer's memory (a tombstone or a
    pin) keeps it; its delivery held by the commit (`follow_ups`). Its (org, namespace,
    seq)."""
    from server.memory.store import rows
    from tests.integration._review_rule import rules_off

    value = f"the deploy window of {memory_key} is friday"
    row = rows.build_first_version_row(
        {
            "org": ORG,
            "namespace": "n",
            "agent": "a",
            "user_id": "-",
            "session_id": "-",
            "memory_key": memory_key,
            "memory_type": "semantic",
            "value": value,
            "confidence": 0.9,
            "content_sha256": hashlib.sha256(value.encode()).hexdigest(),
            "actor": earlier,
            "source_class": "user",
            "version": rows.next_version(),
        },
        now=datetime.now(UTC),
    )
    committed = await pg_memory.commit_versions(
        [row],
        [{}],
        writer=writer,
        rules=rules_off([row]),
        protection=frozenset(),
        follow_ups=True,
    )
    [key] = committed.seqs
    return key


async def test_a_commits_delivery_and_its_marker_name_who_committed_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A copy's row (a tombstone or a pin of another's memory) keeps its earlier writer's
    `actor`; the commit names its own writer (`commit_versions`' `writer`, the audit row's)
    in each delivery, and a delivery's clear on a self-managed replicated ClickHouse writes
    its marker with the writer the delivery names. A wait for its caller's own writes reads
    them by it (`pg_memory.own_unpublished`). Fails when the delivery or the marker takes
    the row's writer, so the committer's read misses its own write and the earlier
    writer's reads wait for another's; when either loses its revision's place in the
    journal or the delivery a column the commit sets; or when the clear leaves no
    marker."""
    from server.settings import settings

    earlier, committer = "human:earlier@loom.test", "human:committer@loom.test"
    searched = pg_memory.SEARCHED
    async with _committing(monkeypatch):
        key = await _commit_as("k", earlier, committer)
        journal = await pg.fetchrow(
            "SELECT org, namespace, seq, committed_at, actor, version, user_id "
            "FROM loom.memory_journal WHERE org = $1",
            ORG,
        )
        assert (journal["org"], journal["namespace"], journal["seq"]) == key
        assert journal["actor"] == earlier
        delivery = await pg.fetchrow("SELECT * FROM loom.memory_deliveries WHERE org = $1", ORG)
        assert dict(delivery) == {
            "org": ORG,
            "namespace": "n",
            "seq": key[2],
            "committed_at": journal["committed_at"],
            "targets": pg_memory.MEMORY_ROW | pg_memory.AUDIT_ROW,
            "lease_token": pg_memory.FIRST_TOKEN,
            # The writer's lease, from the commit's time.
            "lease_until": journal["committed_at"]
            + timedelta(seconds=settings.pg_publish_lease_seconds),
            "attempts": 0,
            "last_error": "",
            "held": False,
            "fenced_until": None,
            "settled": False,
            "isolate": False,
            "silent_sends": 0,
            "vectors_follow": False,
            "quiet_token": 0,
            "actor": committer,
        }
        own = await pg_memory.own_unpublished(ORG, ["n"], searched, actor=committer, marked=False)
        assert own == pg_memory.Pending([pg_memory.Unpublished("n", key[2], 0)], False)
        assert await pg_memory.own_unpublished(
            ORG, ["n"], searched, actor=earlier, marked=True
        ) == pg_memory.Pending([], False)

        # The clear of its memory row leaves the marker, of the writer the delivery names,
        # and the delivery owes its audit row alone.
        await pg_memory.complete_each([pg_memory.Clear(key, pg_memory.MEMORY_ROW)])
        marker = await pg.fetchrow(
            "SELECT id, org, namespace, tbl, version, user_id, seq, committed_at, actor "
            "FROM loom.memory_unconfirmed WHERE org = $1",
            ORG,
        )
        assert {k: v for k, v in dict(marker).items() if k != "id"} == {
            "org": ORG,
            "namespace": "n",
            "tbl": "memory",
            "version": journal["version"],
            "user_id": journal["user_id"],
            "seq": key[2],
            "committed_at": journal["committed_at"],
            "actor": committer,
        }
        own = await pg_memory.own_unpublished(ORG, ["n"], searched, actor=committer, marked=True)
        assert own == pg_memory.Pending([pg_memory.Unpublished("n", key[2], marker["id"])], False)
        assert await pg_memory.own_unpublished(
            ORG, ["n"], searched, actor=earlier, marked=True
        ) == pg_memory.Pending([], False)


async def test_a_user_erasure_rewrites_the_writer_their_deliveries_and_markers_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A user, `human:JOSÉ@x.io`, whose commits in the org are copies of another writer's
    memories: the journal rows keep that writer, and the deliveries and markers alone name
    the user. One delivery parked, which stays until an operator acts, and one cleared
    whole, which leaves its marker; another person, `human:JOSÈ@x.io`, committed the same.
    In a database of the C locale, where Postgres keeps the `É` a fold leaves, the user
    erasure's census counts the user's delivery and marker for `josé@x.io`, its principal
    step writes `<erased>` in both, every other column and row of both tables read back
    as it was, and the census then counts none. Fails when the erasure widens the
    spellings by the heads' and journal's values alone and misses them, when it rewrites
    the other person's or any other column, or when the census misses either table."""
    from server.erasure.domain.scopes import ERASED, WRITER
    from server.erasure.store import memory_names, steps_pg

    class _NoHistory:
        """ClickHouse, holding no version of these memories."""

        async def query_all(self, *_: Any, **__: Any) -> list[dict[str, Any]]:
            return []

    async def wait_out(_leases: list[float]) -> None:
        return None  # the step's waits for the publishers: none holds these revisions

    spelling, ann = "josé@x.io", "human:ann@x.io"
    user, other = "human:JOSÉ@x.io", "human:JOSÈ@x.io"
    census = [f"{WRITER}:pg:loom.memory_deliveries", f"{WRITER}:pg:loom.memory_unconfirmed"]
    monkeypatch.setattr(memory_names, "_default_client", _NoHistory)
    monkeypatch.setattr(pg, "wait_out", wait_out)
    async with _committing(monkeypatch, locale="C"):
        for n, writer in enumerate((user, other)):
            parked = await _commit_as(f"parked-{n}", ann, writer)
            await pg.execute(
                "UPDATE loom.memory_deliveries SET lease_until = 'infinity', "
                "fenced_until = now() WHERE (org, namespace, seq) = ($1, $2, $3)",
                *parked,
            )
            cleared = await _commit_as(f"cleared-{n}", ann, writer)
            await pg_memory.complete_each(
                [pg_memory.Clear(cleared, pg_memory.MEMORY_ROW | pg_memory.AUDIT_ROW)]
            )
        # Every column of every delivery and marker of the org (namespace "n"), in key order.
        tables = {
            "delivery": "SELECT * FROM loom.memory_deliveries WHERE org = $1 ORDER BY seq",
            "marker": "SELECT * FROM loom.memory_unconfirmed WHERE org = $1 ORDER BY id",
        }

        async def written() -> dict[str, list[dict[str, Any]]]:
            out: dict[str, list[dict[str, Any]]] = {}
            for kind, sql in tables.items():
                out[kind] = [dict(r) for r in await pg.fetch(sql, ORG)]
            return out

        before = await written()
        stored = sorted((kind, r["actor"]) for kind, rows in before.items() for r in rows)
        assert stored == sorted(
            [("delivery", user), ("delivery", other), ("marker", user), ("marker", other)]
        )

        residue = await steps_pg.pg_residue(ORG, "user_id", "u", spellings=[spelling])
        assert {k: residue[k] for k in census} == dict.fromkeys(census, 1)
        # The user wrote no head or journal row: the step counts the memory rows alone.
        assert await steps_pg.scrub_pg_principals(ORG, [spelling]) == 0
        # Each row as it was, but for the user's writer.
        erased = f"human:{ERASED}"
        assert await written() == {
            kind: [{**r, "actor": erased} if r["actor"] == user else r for r in rows]
            for kind, rows in before.items()
        }
        # The journal rows keep their writer.
        journal = await pg.fetch("SELECT actor FROM loom.memory_journal WHERE org = $1", ORG)
        assert {r["actor"] for r in journal} == {ann}
        residue = await steps_pg.pg_residue(ORG, "user_id", "u", spellings=[spelling])
        assert {k: residue[k] for k in census} == dict.fromkeys(census, 0)


async def test_a_shadow_row_of_another_set_that_clickhouse_may_lack_is_found(
    seeded: tuple[Any, dict[tuple[str, str], int]],
    sent: list[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`pg_memory.other_sets_unpublished`. Shadows owing their memory rows: "x"'s revision
    1 of set 7 and 2 of set 9; "y"'s of set 9, parked with its payload cleared, which
    never sends; "z"'s of set 9, parked; "w"'s of set 9 sent, its delivery marker
    unconfirmed; "v"'s pointing at no journal row; and another org's "x" shadow owes one
    of set 11. "t" owes only audit rows of set 9, one delivery owed and one parked. "d"
    holds one unconfirmed marker of a direct write of a chunk, which names no revision.
    Fails when Postgres refuses the statement, when it answers for a revision of a live
    set, another org's, one parked with its payload cleared or one that owes no memory
    row, misses an owed, parked or unconfirmed one of another set or one with no journal
    row, misses the chunk's marker when a chunk hit is judged or counts it when none is,
    or answers for it once it is confirmed and gone, sends a statement for hits judged
    by entity summaries alone, answers a shadow past the bound as holding none, or reads
    a kind other than through its index; rolled back, so the other tests see the seeded
    rows."""
    conn, _ = seeded
    row, audit = pg_memory.MEMORY_ROW, pg_memory.AUDIT_ROW
    leased, parked, settled = "now() + interval '30 seconds'", "'infinity'", "now()"
    shadows = {n: naming.shadow_of(n) for n in ("x", "y", "z", "w", "v", "t", "d")}
    # (org, shadow, seq, label set, targets, lease, last error); a settled delivery owes
    # no target, and a parked one carries the fence a wait covers.
    revisions = [
        (ORG, shadows["x"], 1, 7, row, leased, ""),
        (ORG, shadows["x"], 2, 9, row, leased, ""),
        (ORG, shadows["y"], 1, 9, row, parked, pg_memory.PAYLOAD_CLEARED),
        (ORG, shadows["z"], 1, 9, row, parked, "boom"),
        (ORG, shadows["w"], 1, 9, 0, settled, ""),
        (ORG, shadows["t"], 1, 9, audit, leased, ""),
        (ORG, shadows["t"], 2, 9, audit, parked, "boom"),
        (OTHER, shadows["x"], 1, 11, row, leased, ""),
    ]
    transaction = conn.transaction()
    await transaction.start()
    try:
        for org, shadow, seq, label_set, targets, lease, error in revisions:
            await _journal_rows(conn, org, shadow, "generate_series($3::bigint, $3::bigint)", seq)
            await conn.execute(
                "UPDATE loom.memory_journal SET payload = jsonb_set(payload, '{row}', "
                "jsonb_build_object('label_set_id', $4::bigint)) "
                "WHERE org = $1 AND namespace = $2 AND seq = $3",
                org,
                shadow,
                seq,
                label_set,
            )
            fenced = "now()" if lease == parked else "NULL"
            await conn.execute(
                "INSERT INTO loom.memory_deliveries (org, namespace, seq, targets, lease_until, "
                f"fenced_until, last_error) VALUES ($1, $2, $3, $4, {lease}, {fenced}, $5)",
                org,
                shadow,
                seq,
                targets,
                error,
            )
        await _point_at_journal(conn)
        await conn.execute(
            "INSERT INTO loom.memory_unconfirmed (org, namespace, tbl, witness, version, seq, "
            "committed_at) SELECT org, namespace, 'memory', '[]', 1, seq, committed_at "
            "FROM loom.memory_journal WHERE org = $1 AND namespace = $2",
            ORG,
            shadows["w"],
        )
        await conn.execute(
            "INSERT INTO loom.memory_deliveries (org, namespace, seq, targets, lease_until, "
            f"committed_at) VALUES ($1, $2, 1, $3, {leased}, now())",
            ORG,
            shadows["v"],
            row,
        )
        # Markers of many other namespaces and of the other org, so a read that scans the
        # table reads thousands.
        await conn.execute(
            "INSERT INTO loom.memory_unconfirmed (org, namespace, tbl, witness, version) "
            "SELECT o, 'm' || i, 'memory_chunks', '[]'::jsonb, 1 "
            "FROM unnest(ARRAY[$1, $2]) o, generate_series(1, 200) i, generate_series(1, 5) s",
            ORG,
            OTHER,
        )
        await conn.execute("ANALYZE loom.memory_unconfirmed")
        key, chunk = {"loom.memory"}, {"loom.memory", "loom.memory_chunks"}
        entity = {"loom.entity_summaries"}

        async def found(org: str, name: str, sets: set[int], tables: set[str] = key) -> bool:
            return await pg_memory.other_sets_unpublished(org, shadows[name], sets, tables)

        assert await found(ORG, "x", {7})
        assert not await found(ORG, "x", {7, 9})
        assert not await found(ORG, "y", {7})
        assert await found(ORG, "z", {7})
        assert not await found(ORG, "z", {9})
        assert await found(ORG, "w", {7})
        # Entity summaries leave no delivery and no marker: nothing is asked of Postgres.
        asked = len(sent)
        assert not await found(ORG, "w", {7}, entity) and len(sent) == asked
        assert not await found(ORG, "w", {9})
        assert await found(ORG, "v", {7, 9})
        assert not await found(ORG, "t", {7}, chunk)
        assert await found(OTHER, "x", {7})
        # A direct write's marker names no revision: it counts until it is confirmed, when
        # the hits are judged by the table it names.
        assert not await found(ORG, "d", {7}, chunk)
        direct = await conn.fetchval(
            "INSERT INTO loom.memory_unconfirmed (org, namespace, tbl, witness, version) "
            "VALUES ($1, $2, 'memory_chunks', '[]', 1) RETURNING id",
            ORG,
            shadows["d"],
        )
        assert await found(ORG, "d", {7}, chunk)
        assert not await found(ORG, "d", {7}) and not await found(ORG, "d", {7}, entity)
        await conn.execute(
            "DELETE FROM loom.memory_unconfirmed WHERE org = $1 AND namespace = $2 AND id = $3",
            ORG,
            shadows["d"],
            direct,
        )
        assert not await found(ORG, "d", {7}, chunk)
        indexes = ("memory_deliveries_owed", "memory_deliveries_parked", "memory_unconfirmed_pkey")
        await _read_through_the_index(conn, sent, indexes)
        # Past the bound of one: "x"'s two owed revisions, both of live sets, are not judged.
        monkeypatch.setattr(pg_memory, "UNPUBLISHED_MAX", 1)
        assert await found(ORG, "x", {7, 9})
    finally:
        await transaction.rollback()


async def test_the_identity_dedup_reads_the_owed_deliveries_through_their_index(
    seeded: tuple[Any, dict[tuple[str, str], int]], sent: list[str]
) -> None:
    conn, _ = seeded
    # A bulk write's identity dedup: "a" owes one memory row, "b" none.
    everyone = SimpleNamespace(narrowed=False)
    keepers = await pg_memory.unpublished_keepers(ORG, "a", "", "-", ["x"], scope=everyone)
    assert len(keepers) == 1, keepers
    assert await pg_memory.unpublished_keepers(ORG, "b", "", "-", ["x"], scope=everyone) == []
    await _read_through_the_index(conn, sent)


async def test_the_scoped_claim_reads_the_owed_deliveries_through_their_index(
    seeded: tuple[Any, dict[tuple[str, str], int]], sent: list[str]
) -> None:
    conn, _ = seeded
    # The claim a search's wait runs on its namespace, with every org's owed deliveries
    # due; rolled back, so the other tests see the seeded rows.
    transaction = conn.transaction()
    await transaction.start()
    try:
        await conn.execute(
            "UPDATE loom.memory_deliveries SET lease_until = now() - interval '1 second' "
            "WHERE NOT settled AND lease_until <> 'infinity'"
        )
        await seal_as_boot(conn)
        claims = await pg_memory.claim_due(10, scope=(ORG, "a"), refused=[])
    finally:
        await transaction.rollback()
    settled, parked, owed = _DELIVERIES[ORG]["a"]
    first = settled + parked + 1
    assert [(c.org, c.namespace, c.seq) for c in claims] == [
        (ORG, "a", seq) for seq in range(first, first + len(owed))
    ], claims
    await _read_through_the_index(conn, sent)


def _deliveries_read(plan: Any) -> float:
    """The memory_deliveries rows a plan read, kept or filtered out, and the entries a
    bitmap scan of one of its indexes collected, over all its loops."""
    read = 0.0
    if plan.get("Relation Name") == "memory_deliveries":
        read = plan["Actual Rows"] + plan.get("Rows Removed by Filter", 0)
    elif plan.get("Index Name", "").startswith("memory_deliveries"):
        read = plan["Actual Rows"]  # a Bitmap Index Scan, which names no table
    read *= plan["Actual Loops"]
    return read + sum(_deliveries_read(child) for child in plan.get("Plans", []))


async def test_the_barrier_reads_one_owed_delivery_of_a_namespace_far_behind(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncpg

    async with own_database() as dsn:
        conn = await asyncpg.connect(dsn)
        try:
            # Many namespaces with settled deliveries; ns1 also owes a long backlog after
            # them. A plan that hashes the owed deliveries reads all of that backlog.
            settled, behind = 20, 2000
            generation = settled + behind
            await conn.execute(
                "INSERT INTO loom.scope_generations (org, scope, generation) "
                "SELECT $1, 'ns' || i, $2::bigint FROM generate_series(1, 2000) i",
                ORG,
                generation,
            )
            await _journal_rows(
                conn, ORG, "ns1", "generate_series($3::bigint + 1, $4::bigint)", settled, generation
            )
            await conn.execute(
                "INSERT INTO loom.memory_deliveries (org, namespace, seq, targets, lease_until) "
                "SELECT $1, 'ns' || i, s, 0, now() "
                "FROM generate_series(1, 2000) i, generate_series(1, $2::bigint) s "
                "UNION ALL SELECT $1, 'ns1', s, $4, now() + interval '30 seconds' "
                "FROM generate_series($2::bigint + 1, $3::bigint) s",
                ORG,
                settled,
                generation,
                pg_memory.SEARCH_DOC,
            )
            await _point_at_journal(conn)
            await conn.execute("ANALYZE loom.memory_deliveries")
            await conn.execute("ANALYZE loom.scope_generations")
            sent: list[str] = []

            async def fetch(sql: str, *args: Any) -> list[Any]:
                sent.append(sql)
                return await conn.fetch(sql, *args)

            monkeypatch.setattr(pg, "fetch", fetch)
            seen = await pg_memory.barrier(ORG, ["ns1", "ns2"], pg_memory.SEARCHED)
            assert seen.behind == {"ns1": generation}
            # A search of listed namespaces probes each one. The whole org's barrier is left
            # to the planner: it reads either every namespace or every owed delivery.
            await conn.execute(f"PREPARE barrier AS {sent[0]}")
            for mode in ("force_custom_plan", "force_generic_plan"):
                await conn.execute(f"SET plan_cache_mode = {mode}")
                explained = await conn.fetchval(
                    "EXPLAIN (ANALYZE, FORMAT JSON) "
                    f"EXECUTE barrier('{ORG}', {pg_memory.SEARCHED}, ARRAY['ns1', 'ns2'])"
                )
                plan = json.loads(explained)[0]["Plan"]
                assert _deliveries_read(plan) <= 1, (mode, explained)
        finally:
            await conn.close()


async def test_a_search_barrier_finds_a_parked_write_through_its_index(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Fails when a parked delivery owing no searched target, one parked with its payload
    # cleared, or one of another namespace or org counts, when a parked write of a
    # namespace read does not, when a live search counts a parked revision that is no
    # longer its key's live head (superseded, or a delete), or when the probe reads past
    # the parked index. The same for a wait over the revisions its caller reads, which
    # also fails when it counts a parked revision the caller does not read, or a name
    # holding more parked deliveries than it reads does not count, or one holding more
    # parked with their payload cleared does.
    import asyncpg

    async with own_database() as dsn:
        conn = await asyncpg.connect(dsn)
        try:
            # Parked deliveries of many other orgs, so a probe that reads every parked row
            # (the queue's index on lease_until) would read thousands.
            await conn.execute(
                "INSERT INTO loom.memory_deliveries (org, namespace, seq, targets, "
                "lease_until, fenced_until) SELECT 'f' || i, 'n', s, 3, 'infinity', now() "
                "FROM generate_series(1, 400) i, generate_series(1, 5) s"
            )

            async def revision(org: str, namespace: str, seq: int, memory_id: str) -> None:
                await conn.execute(
                    f"INSERT INTO loom.memory_journal ({pg_memory.JOURNAL_COLUMNS}) "
                    "VALUES ($1, $2, $3, now(), '-', 'a', '-', 'k', $4::uuid, $3, 'x', 'a', "
                    """'derived', '', '{"row": {}, "audit": {}}')""",
                    org,
                    namespace,
                    seq,
                    memory_id,
                )

            async def head(org: str, namespace: str, seq: int, memory_id: str, **row: Any) -> None:
                await conn.execute(
                    "INSERT INTO loom.memory_current (org, namespace, agent, user_id, "
                    "session_id, memory_key, memory_id, version, seq, content_sha256, row) "
                    "VALUES ($1, $2, 'a', '-', '-', 'k', $3::uuid, $4, $4, 'x', $5::jsonb)",
                    org,
                    namespace,
                    memory_id,
                    seq,
                    json.dumps(row),
                )

            async def owe(
                org: str,
                namespace: str,
                targets: int,
                lease: str,
                error: str = "",
                *,
                live: dict[str, Any] | None = None,
            ) -> str:
                """Revision 1 of a key, owing `targets`; its key's head with `live`'s row
                fields when given."""
                memory_id = str(uuid.uuid4())
                await revision(org, namespace, 1, memory_id)
                await conn.execute(
                    "INSERT INTO loom.memory_deliveries (org, namespace, seq, targets, "
                    f"lease_until, fenced_until, last_error) VALUES ($1, $2, 1, $3, {lease}, "
                    "now(), $4)",
                    org,
                    namespace,
                    targets,
                    error,
                )
                await conn.execute(
                    "INSERT INTO loom.scope_generations (org, scope, generation) "
                    "VALUES ($1, $2, 1)",
                    org,
                    namespace,
                )
                if live is not None:
                    await head(org, namespace, 1, memory_id, **live)
                return memory_id

            row, audit = pg_memory.MEMORY_ROW, pg_memory.AUDIT_ROW
            leased, parked = "now() + interval '30 seconds'", "'infinity'"
            refused = "ClickHouseError code 241"
            await owe(ORG, "p", row, parked, refused, live={})
            await owe(ORG, "q", audit, parked, refused, live={})
            await owe(ORG, "r", row, parked, pg_memory.PAYLOAD_CLEARED)
            await owe(ORG, "s", row, leased, live={})
            await owe(OTHER, "t", row, parked, refused, live={})
            # Revision 1 parked, revision 2 of the same memory published and the head.
            superseded = await owe(ORG, "u", row, parked, refused)
            await revision(ORG, "u", 2, superseded)
            await head(ORG, "u", 2, superseded)
            # A parked delete: the head is the tombstone.
            await owe(ORG, "v", row, parked, refused, live={"tombstoned_at": "2026-01-01"})
            await _point_at_journal(conn)
            await conn.execute("ANALYZE loom.memory_deliveries")
            await conn.execute(
                "CREATE FUNCTION pg_temp.generic_plan(q text) RETURNS SETOF text "
                "LANGUAGE plpgsql AS $f$ BEGIN "
                "RETURN QUERY EXECUTE 'EXPLAIN (GENERIC_PLAN) ' || q; END $f$"
            )
            sent: list[str] = []

            async def fetch(sql: str, *args: Any) -> list[Any]:
                sent.append(sql)
                return await conn.fetch(sql, *args)

            async def fetchval(sql: str, *args: Any) -> Any:
                sent.append(sql)
                return await conn.fetchval(sql, *args)

            monkeypatch.setattr(pg, "fetch", fetch)
            monkeypatch.setattr(pg, "fetchval", fetchval)

            async def seen(
                namespaces: Any, marked: bool = False, kind: Any = "heads"
            ) -> pg_memory.Barrier:
                owed = pg_memory.SEARCHED if kind == "heads" else pg_memory.MEMORY_ROW
                return await pg_memory.barrier(ORG, namespaces, owed, parked=kind, marked=marked)

            assert await seen(["p"]) == pg_memory.Barrier({}, parked=True)
            assert not (await seen(["q", "r", "u", "v"])).parked
            assert await seen(["s", "t"]) == pg_memory.Barrier({"s": 1})
            assert (await seen(None)).parked
            # With the markers' clause too, in the same statement.
            assert await seen(["p", "s"], True) == pg_memory.Barrier({"s": 1}, parked=True)
            # A search of the history misses a superseded revision or a delete, but not
            # one whose payload was cleared, which the history already holds.
            assert (await seen(["u"], kind="history")).parked
            assert (await seen(["v"], kind="history")).parked
            assert not (await seen(["q", "r"], kind="history")).parked
            # The probe a search sends again after its wait.
            searched = pg_memory.SEARCHED
            assert await pg_memory.parked_in(ORG, ["s", "p"], searched, "heads")
            assert not await pg_memory.parked_in(ORG, ["s", "u", "v"], searched, "heads")
            for sql in sent:
                plan = await conn.fetch("SELECT * FROM pg_temp.generic_plan($1)", sql)
                assert "memory_deliveries_parked" in "\n".join(r[0] for r in plan), plan
            # Not asked for: the statement has no parked probe.
            plain = await pg_memory.barrier(ORG, ["p"], pg_memory.SEARCHED)
            assert plain == pg_memory.Barrier({}) and "'parked'" not in sent[-1]

            # A wait over the revisions its caller reads. "w" holds two parked revisions, the
            # first its key's live head, whose rows carry a removal the caller does not
            # hold; "r" a second delivery parked with its payload cleared.
            entry = "src#1:everyone"
            await owe(ORG, "w", row, parked, refused, live={})
            await revision(ORG, "w", 2, str(uuid.uuid4()))
            await conn.execute(
                "INSERT INTO loom.memory_deliveries (org, namespace, seq, targets, lease_until, "
                "fenced_until, last_error) VALUES ($1, 'w', 2, $2, 'infinity', now(), $3), "
                "($1, 'r', 2, $2, 'infinity', now(), $4)",
                ORG,
                row,
                refused,
                pg_memory.PAYLOAD_CLEARED,
            )
            await conn.execute(
                "UPDATE loom.memory_journal SET payload = jsonb_set(payload, '{row}', $2::jsonb) "
                "WHERE org = $1 AND namespace = 'w'",
                ORG,
                json.dumps({"reach_removed": [entry]}),
            )
            await _point_at_journal(conn)
            names = ("p", "q", "r", "s", "u", "v", "w")
            hides = label_scope.LabelScope(targets=names, unheld={"w": (entry,)})
            holds = label_scope.LabelScope(targets=names)

            async def held(
                namespaces: Any, kind: Any, scope: label_scope.LabelScope = hides
            ) -> bool:
                found = await pg_memory.unpublished(
                    ORG, namespaces, searched, marked=False, scope=scope, parked=kind
                )
                assert found is not None
                owes = "s" in namespaces
                assert found.revisions == ([pg_memory.Unpublished("s", 1, 0)] if owes else [])
                return found.parked

            sent.clear()
            for kind in ("heads", "history"):
                assert await held(["p"], kind), kind
                assert await held(["w"], kind, holds), kind
                assert not await held(["q", "r", "s", "w"], kind), kind
            assert await held(["u", "v"], "history") and not await held(["u", "v"], "heads")
            for sql in sent:
                plan = await conn.fetch("SELECT * FROM pg_temp.generic_plan($1)", sql)
                assert "memory_deliveries_parked" in "\n".join(r[0] for r in plan), plan
            monkeypatch.setattr(pg_memory, "UNPUBLISHED_MAX", 1)
            # Past the bound: "w"'s two parked deliveries count as one the caller reads,
            # "r"'s two with their payload cleared do not.
            for kind in ("heads", "history"):
                assert await held(["w"], kind), kind
                assert not await held(["r"], kind), kind

            # The probe, which stops at the first row of a name whoever reads it.
            assert await pg_memory.unpublished_any(ORG, ["s"], searched, marked=False, parked=False)
            assert not await pg_memory.unpublished_any(
                ORG, ["p", "q"], searched, marked=False, parked=False
            )
            assert await pg_memory.unpublished_any(ORG, ["p"], searched, marked=False, parked=True)
            assert await pg_memory.unpublished_any(ORG, ["w"], searched, marked=False, parked=True)
            assert not await pg_memory.unpublished_any(
                ORG, ["q"], searched, marked=False, parked=True
            )
            assert not await pg_memory.unpublished_any(
                OTHER, ["p", "s"], searched, marked=False, parked=True
            )

            # The revisions a wait waited for, one of which may have parked while it ran.
            assert await pg_memory.parked_among(ORG, "p", [1], searched, "heads")
            assert not await pg_memory.parked_among(ORG, "p", [2], searched, "heads")
            assert not await pg_memory.parked_among(ORG, "u", [1], searched, "heads")
            assert await pg_memory.parked_among(ORG, "u", [1], searched, "history")
            assert await pg_memory.parked_among(ORG, "v", [1], searched, "history")
            for kind in ("heads", "history"):
                assert not await pg_memory.parked_among(ORG, "r", [1, 2], searched, kind), kind
                assert not await pg_memory.parked_among(ORG, "q", [1], searched, kind), kind
                assert not await pg_memory.parked_among(ORG, "s", [1], searched, kind), kind
                assert not await pg_memory.parked_among(ORG, "t", [1], searched, kind), kind
                assert await pg_memory.parked_among(OTHER, "t", [1], searched, kind), kind
        finally:
            await conn.close()


async def test_the_oldest_owed_row_is_of_a_delivery_that_can_still_send_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The relink sweep begins no later than this commit. Fails when a settled delivery, one
    # owing no memory row, one parked with its payload cleared or one of a refused or
    # deleted org (no claim takes it) holds the sweep back, or when one leased or parked out
    # of attempts (an operator's retry sends it) does not.
    import asyncpg

    from server.core.datetimes import to_naive_utc

    async with own_database() as dsn:
        conn = await asyncpg.connect(dsn)
        try:
            monkeypatch.setattr(pg, "fetchval", conn.fetchval)

            async def owe(
                seq: int, hours: float, targets: int, lease: str, error: str = "", org: str = ORG
            ) -> None:
                # Stamped with its commit's time, as the commit stamps it.
                await conn.execute(
                    "INSERT INTO loom.memory_deliveries (org, namespace, seq, targets, "
                    "lease_until, fenced_until, last_error, committed_at) "
                    f"VALUES ($1, 'a', $2, $3, {lease}, now() - interval '1 day', $4, "
                    "now() - make_interval(secs => $5))",
                    org,
                    seq,
                    targets,
                    error,
                    hours * 3600,
                )

            async def committed(seq: int) -> datetime:
                return to_naive_utc(
                    await conn.fetchval(
                        "SELECT committed_at FROM loom.memory_deliveries WHERE seq = $1", seq
                    )
                )

            leased, parked = "now() + interval '30 seconds'", "'infinity'"
            row, doc = pg_memory.MEMORY_ROW, pg_memory.SEARCH_DOC
            assert await pg_memory.oldest_owed_row_commit([]) is None
            await owe(1, 9, 0, "now()")
            await owe(2, 8, doc, leased)
            await owe(3, 7, row, parked, error=pg_memory.PAYLOAD_CLEARED)
            assert await pg_memory.oldest_owed_row_commit([]) is None
            await owe(4, 1, row | doc, leased)
            assert await pg_memory.oldest_owed_row_commit([]) == await committed(4)
            await owe(6, 3, row, parked, error="ClickHouseError code 241")
            assert await pg_memory.oldest_owed_row_commit([]) == await committed(6)
            await conn.execute(
                "INSERT INTO loom.orgs (org, state, change_seq) VALUES ('gone', 'deleted', 1)"
            )
            await owe(7, 4, row, leased, org="gone")
            await owe(8, 5, row, parked, error="ClickHouseError code 241", org=OTHER)
            assert await pg_memory.oldest_owed_row_commit([OTHER]) == await committed(6)
            assert await pg_memory.oldest_owed_row_commit([]) == await committed(8)
        finally:
            await conn.close()


async def test_a_redacted_revision_counts_while_its_delivery_can_still_send_its_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The redacted operand sweep starts its walk once this answers no revision. Fails when a
    # settled delivery, one owing no memory row, one parked with its payload cleared, one
    # whose row carries no stamp or the stamp of an `anonymize` expiry, a folded profile
    # version, a row of a version drawn later than the time asked about, one stamped later
    # or a delivery that points at no journal row holds the walk back, or when a stamped one
    # that is leased, parked out of attempts (an operator's retry sends it), of another org,
    # stored with no reason or of an org no claim takes does not, when the answer names
    # another org or namespace than the revision's, or when the read follows a delivery into
    # a journal partition other than the one its commit time names.
    import asyncpg

    from server.core import hourly_partitions
    from server.memory.domain.expire_reasons import ANONYMIZED_REASON
    from server.memory.store import pg_journal

    async with own_database() as dsn:
        conn = await asyncpg.connect(dsn)
        try:
            sent: list[str] = []

            async def fetchrow(sql: str, *args: Any) -> Any:
                sent.append(sql)
                return await conn.fetchrow(sql, *args)

            monkeypatch.setattr(pg, "fetchrow", fetchrow)

            async def text_at(when: str) -> str:
                """A redaction's time as a row stores it, `when` on the database's clock."""
                stored: str = await conn.fetchval(
                    f"SELECT to_char(({when}) AT TIME ZONE 'UTC', 'YYYY-MM-DD\"T\"HH24:MI:SS')"
                )
                return stored

            # An hour before the database's now: at least half an hour ago, less than two.
            stamp = {"redacted_at": await text_at("now() - interval '1 hour'")}
            half_hour, two_hours = 1800.0, 7200.0

            async def owe(
                seq: int,
                targets: int,
                lease: str,
                error: str = "",
                *,
                stored: dict[str, Any] | None = None,
                org: str = ORG,
                agent: str = "a",
                version: int | None = None,
            ) -> None:
                """Revision `seq` of `org`, its journal row holding `stored` (a redaction's
                stamp when None) at `version` (its seq when None, a version written long
                ago), and its delivery owing `targets`."""
                held = {**stamp, "redaction_reason": "pii|admin"} if stored is None else stored
                await conn.execute(
                    f"INSERT INTO loom.memory_journal ({pg_memory.JOURNAL_COLUMNS}) "
                    "VALUES ($1, 'a', $2, now(), '-', $3, '-', 'k', gen_random_uuid(), $4, "
                    "'x', 'a', 'derived', '', $5::jsonb)",
                    org,
                    seq,
                    agent,
                    seq if version is None else version,
                    json.dumps({"row": held, "audit": {}}),
                )
                await conn.execute(
                    "INSERT INTO loom.memory_deliveries (org, namespace, seq, targets, "
                    f"lease_until, fenced_until, last_error) VALUES ($1, 'a', $2, $3, {lease}, "
                    "now(), $4)",
                    org,
                    seq,
                    targets,
                    error,
                )
                await _point_at_journal(conn)

            async def settle(seq: int, org: str = ORG) -> None:
                await conn.execute(
                    "UPDATE loom.memory_deliveries SET targets = 0, lease_until = now() "
                    "WHERE (org, namespace, seq) = ($1, 'a', $2)",
                    org,
                    seq,
                )

            leased, parked = "now() + interval '30 seconds'", "'infinity'"
            row, doc = pg_memory.MEMORY_ROW, pg_memory.SEARCH_DOC
            refused = "ClickHouseError code 241"
            expired = {**stamp, "redaction_reason": f"{ANONYMIZED_REASON}:30d"}
            folded = {
                **stamp,
                "redaction_reason": "pii|admin",
                "memory_type": "profile",
                "source_trace": "profile.fold:6f1f8a52-0000-4000-8000-000000000001",
            }
            # A version drawn from the clock now, as a write draws one.
            written_now: int = await conn.fetchval(
                "SELECT (extract(epoch FROM now()) * 1000000000)::bigint"
            )
            assert await pg_memory.redacted_owed(half_hour) is None
            await owe(1, 0, "now()")
            await owe(2, doc, leased)
            await owe(3, row, parked, pg_memory.PAYLOAD_CLEARED)
            await owe(4, row, leased, stored={})
            await owe(5, row, leased, stored=expired)
            await owe(6, row, parked, refused, stored=expired)
            await owe(9, row, leased, stored=folded, agent="-")
            # A row written now that stores a stamp an hour old.
            await owe(10, row, leased, version=written_now)
            # A delivery that points at no journal row.
            await conn.execute(
                "INSERT INTO loom.memory_deliveries (org, namespace, seq, targets, "
                f"lease_until, fenced_until, committed_at) VALUES ($1, 'a', 12, $2, {leased}, "
                "now(), now())",
                ORG,
                row,
            )
            assert await pg_memory.redacted_owed(half_hour) is None

            # Leased: stamped at least half an hour ago, and less than two hours ago.
            await owe(7, row | doc, leased)
            assert await pg_memory.redacted_owed(half_hour) == (ORG, "a")
            assert await pg_memory.redacted_owed(two_hours) is None
            # Each delivery the read follows is a probe of the journal partition its commit
            # time names: no other partition is read.
            explained = await conn.fetchval(f"EXPLAIN (ANALYZE, FORMAT JSON) {sent[-1]}", half_hour)
            plan = (json.loads(explained) if isinstance(explained, str) else explained)[0]["Plan"]
            read = _journal_partitions(plan, ran=True)
            committed = {
                hourly_partitions.partition_name(pg_journal.TABLE, r["committed_at"])
                for r in await conn.fetch("SELECT committed_at FROM loom.memory_deliveries")
            }
            assert read and read <= committed, explained
            await settle(7)
            assert await pg_memory.redacted_owed(half_hour) is None

            # Parked out of attempts, in another org.
            await owe(1, row, parked, refused, org=OTHER)
            assert await pg_memory.redacted_owed(half_hour) == (OTHER, "a")
            await settle(1, OTHER)

            # A redacted row that stores no reason.
            await owe(8, row, leased, stored=stamp)
            assert await pg_memory.redacted_owed(half_hour) == (ORG, "a")
            await settle(8)
            assert await pg_memory.redacted_owed(half_hour) is None

            # The row written now counts for an ask that reaches its version.
            assert await pg_memory.redacted_owed(0.0) == (ORG, "a")
            await settle(10)
            assert await pg_memory.redacted_owed(0.0) is None

            # Stamped by a clock twenty seconds ahead of the database's: counted only by an
            # ask that reaches that far ahead.
            ahead = {"redacted_at": await text_at("now() + interval '20 seconds'")}
            await owe(11, row, leased, stored={**ahead, "redaction_reason": "pii|admin"})
            assert await pg_memory.redacted_owed(0.0) is None
            assert await pg_memory.redacted_owed(-60.0) == (ORG, "a")
            await settle(11)

            # Of an org no claim takes.
            await owe(1, row, leased, org="gone")
            await conn.execute(
                "INSERT INTO loom.orgs (org, state, change_seq) VALUES ('gone', 'deleted', 1)"
            )
            assert await pg_memory.redacted_owed(half_hour) == ("gone", "a")
        finally:
            await conn.close()


async def test_an_index_of_that_name_with_another_predicate_refuses_the_boot() -> None:
    import asyncpg

    from server.core.schema import pg_migrate

    async with own_database() as dsn:
        conn = await asyncpg.connect(dsn)
        try:
            await conn.execute("DROP INDEX loom.memory_deliveries_owed")
            await conn.execute(
                "CREATE INDEX memory_deliveries_owed ON loom.memory_deliveries "
                '(org COLLATE "C", namespace COLLATE "C", seq) WHERE NOT settled'
            )

            @contextlib.asynccontextmanager
            async def connect() -> AsyncIterator[Any]:
                yield conn

            with pytest.raises(ValueError, match="different definition.*predicate"):
                await pg_migrate.migrate(connect=connect)
        finally:
            await conn.close()
        # Refused, not dropped: the foreign index is still there. The refusal ended the
        # migration's session, so this reads on a new one.
        conn = await asyncpg.connect(dsn)
        try:
            predicate = await conn.fetchval(
                "SELECT pg_get_expr(indpred, indrelid) FROM pg_index "
                "WHERE indexrelid = 'loom.memory_deliveries_owed'::regclass"
            )
        finally:
            await conn.close()
        assert predicate == "(NOT settled)"


def _delivery_scans(plan: Any) -> list[str]:
    """Each read of memory_deliveries in a plan: its node and the index it reads through.
    A bitmap index scan names its index and no table."""
    found = []
    if plan.get("Relation Name") == "memory_deliveries" or plan.get("Index Name", "").startswith(
        "memory_deliveries"
    ):
        found.append(f"{plan['Node Type']} {plan.get('Index Name', '')}".strip())
    for child in plan.get("Plans", []):
        found += _delivery_scans(child)
    return found


def _scans(plan: Any, table: str) -> list[str]:
    """Each read of `table` in a plan: its node and the index it reads through."""
    found = []
    if plan.get("Relation Name") == table or plan.get("Index Name", "").startswith(table):
        found.append(f"{plan['Node Type']} {plan.get('Index Name', '')}".strip())
    for child in plan.get("Plans", []):
        found += _scans(child, table)
    return found


def _through(plan: Any, table: str, index: str) -> bool:
    """Whether a plan reads `table` and reads it only through `index`, by an index scan or
    a bitmap of it, never by a scan of the table."""
    scans = _scans(plan, table)
    return bool(scans) and all(s.endswith(f" {index}") or s == "Bitmap Heap Scan" for s in scans)


def _journal_partitions(plan: Any, *, ran: bool = False) -> set[str]:
    """The partitions of memory_journal a plan reads; with `ran`, those an analyzed plan
    read at least once."""
    name = plan.get("Relation Name", "")
    named = name.removeprefix("memory_journal_").isdigit()
    found = {name} if named and (not ran or plan["Actual Loops"]) else set()
    for child in plan.get("Plans", []):
        found |= _journal_partitions(child, ran=ran)
    return found


def _read_by_writer(scans: list[str]) -> set[str]:
    """The indexes `scans` read through, or a plain scan of the table among them."""
    plain = {scan for scan in scans if not scan.startswith(("Index", "Bitmap"))}
    return plain or {s.rsplit(" ", 1)[-1] for s in scans if s.startswith(("Index", "Bitmap I"))}


def _reads_the_gap_through_its_indexes(scans: list[str]) -> bool:
    """Each leg through its own partial index and nothing else of memory_deliveries."""
    indexes = {scan.rsplit(" ", 1)[-1] for scan in scans if scan.startswith(("Index", "Bitmap I"))}
    plain = [scan for scan in scans if not scan.startswith(("Index", "Bitmap"))]
    return indexes == {"memory_deliveries_owed", "memory_deliveries_parked"} and not plain


async def test_a_search_reads_its_namespaces_gap_through_the_two_partial_indexes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Fails when the gap read misses an owed or a parked delivery owing a searched target,
    # counts one settled, owing no searched target, past the namespace's generation or of
    # another namespace or org, comes back out of seq order or past its bound, reads a
    # revision's head other than its key's or opens it with a content key other than its
    # own, takes the newest marker of a namespace or org it does not read, or reads
    # memory_deliveries other than through memory_deliveries_owed and
    # memory_deliveries_parked (without the parked index the parked leg reads the queue's
    # memory_deliveries_due), reads the journal in the statement on the deliveries, sends
    # its statement on the journal without a gap within the cap, or reads a journal
    # partition no commit time of the gap names. On self-managed replicas, fails when it
    # misses a revision whose clear left a marker or reads another namespace's, reads the
    # markers other than through their primary key, overlays a namespace that holds a
    # direct write's marker without confirming it, or probes a revision's search-document
    # marker other than through memory_unconfirmed_documents. Under any ClickHouse, fails
    # when it reads an owed delivery whose vectors follow its answer, which the overlay has
    # no vector to score by, or leaves out a parked one, which a search reports.
    import asyncpg

    from server.core import hourly_partitions
    from server.memory.domain.sealed_memory import seal_row
    from server.memory.store import pg_journal
    from server.memory.store.rows import MemoryRow, build_memory_version_row

    async with own_database() as dsn:
        conn = await asyncpg.connect(dsn)
        try:
            await pg.init_connection(conn)
            # Settled deliveries of many namespaces, so a read that scans the table or the
            # queue's index reads thousands; each points at its journal row, as a commit
            # writes them.
            await conn.execute(
                f"WITH journal AS (INSERT INTO loom.memory_journal ({pg_memory.JOURNAL_COLUMNS}) "
                "SELECT o, 'n' || i, s, now(), '-', '', '', '', gen_random_uuid(), 1, "
                """'x', 'a', 'derived', '', '{"row": {}, "audit": {}}' """
                "FROM unnest(ARRAY[$1, $2]) o, generate_series(1, 200) i, "
                "generate_series(1, 20) s RETURNING org, namespace, seq, committed_at) "
                "INSERT INTO loom.memory_deliveries (org, namespace, seq, targets, lease_until, "
                "committed_at) SELECT org, namespace, seq, 0, now(), committed_at FROM journal",
                ORG,
                OTHER,
            )

            async def version_row(
                org: str, namespace: str, key: str, version: int, memory_id: str
            ) -> dict[str, Any]:
                head = MemoryRow(
                    memory_id=memory_id,
                    org=org,
                    namespace=namespace,
                    agent="a",
                    user_id="-",
                    session_id="-",
                    memory_key=key,
                    memory_type="semantic",
                    value=f"value {key}",
                    confidence=1.0,
                    version=version,
                    pinned=False,
                    created_at=datetime(2026, 1, 1),
                    expires_at=None,
                )
                row = pg_memory.encode_row(build_memory_version_row(head))
                # Sealed under its memory's own content key, as a commit stores it.
                ref = (org, namespace, uuid.UUID(memory_id))
                return seal_row(row, (await content_keys.keys_for(conn, [ref]))[ref])

            async def current(namespace: str, key: str, seq: int, memory_id: str) -> None:
                # The key's head at `seq`: version `seq`, as `owe` numbers them.
                row = await version_row(ORG, namespace, key, seq, memory_id)
                await conn.execute(
                    "INSERT INTO loom.memory_current (org, namespace, agent, user_id, "
                    "session_id, memory_key, memory_id, version, seq, content_sha256, row) "
                    "VALUES ($1, $2, 'a', '-', '-', $3, $4::uuid, $5, $5, 'x', $6::jsonb)",
                    ORG,
                    namespace,
                    key,
                    memory_id,
                    seq,
                    row,
                )

            ids: dict[int, str] = {}

            async def owe(org: str, namespace: str, seq: int, targets: int, lease: str) -> None:
                ids[seq] = str(uuid.uuid4())
                row = await version_row(org, namespace, f"k{seq}", seq, ids[seq])
                # One transaction, as a commit writes them: the delivery's commit time is
                # its journal row's.
                async with conn.transaction():
                    committed_at = await conn.fetchval(
                        f"INSERT INTO loom.memory_journal ({pg_memory.JOURNAL_COLUMNS}) "
                        "VALUES ($1, $2, $3, now(), '-', 'a', '-', $4, $5::uuid, $3, 'x', 'a', "
                        "'derived', '', jsonb_build_object('row', $6::jsonb, 'audit', '{}'::jsonb)) "
                        "RETURNING committed_at",
                        org,
                        namespace,
                        seq,
                        f"k{seq}",
                        ids[seq],
                        row,
                    )
                    await conn.execute(
                        "INSERT INTO loom.memory_deliveries (org, namespace, seq, targets, "
                        "lease_until, fenced_until, committed_at) "
                        f"VALUES ($1, $2, $3, $4, {lease}, now(), $5)",
                        org,
                        namespace,
                        seq,
                        targets,
                        committed_at,
                    )

            leased, parked = "now() + interval '30 seconds'", "'infinity'"
            doc, row, audit = pg_memory.SEARCH_DOC, pg_memory.MEMORY_ROW, pg_memory.AUDIT_ROW
            await owe(ORG, "n1", 21, doc | audit, leased)
            await owe(ORG, "n1", 22, row, parked)
            await owe(ORG, "n1", 23, audit, leased)  # owes no searched target
            await owe(ORG, "n1", 24, audit, parked)
            await owe(ORG, "n1", 25, row, leased)
            await owe(ORG, "n1", 26, doc, parked)
            await owe(ORG, "n1", 27, doc, leased)
            # Their vectors follow their answers: the owed one is left to its step, and the
            # parked one is read, for a search to report (`writes_parked`).
            await owe(ORG, "n1", 29, doc, leased)
            await owe(ORG, "n1", 32, doc, parked)
            await conn.execute(
                "UPDATE loom.memory_deliveries SET vectors_follow = true "
                "WHERE org = $1 AND namespace = 'n1' AND seq IN (29, 32)",
                ORG,
            )
            await owe(ORG, "n1", 40, doc, leased)  # past the generation
            await owe(ORG, "n2", 21, doc, parked)
            # n4 parked twice, then owed; n5 parked only.
            await owe(ORG, "n4", 21, doc, parked)
            await owe(ORG, "n4", 22, row, parked)
            await owe(ORG, "n4", 23, doc, leased)
            await owe(ORG, "n5", 21, doc, parked)
            await owe(ORG, "n5", 22, row, parked)
            await owe(OTHER, "n1", 28, doc, leased)
            # k21 and k22 are their own heads; k25's head is a newer revision of its key,
            # of another id (a delete and a bulk set since), sealed under that id's key;
            # the id of k26 is also under another key, with a newer version there (a
            # namespace restored into itself), which is not k26's head; k27 has no head
            # (erased).
            await current("n1", "k21", 21, ids[21])
            await current("n1", "k22", 22, ids[22])
            await current("n1", "k25", 30, str(uuid.uuid4()))
            await current("n1", "k26", 26, ids[26])
            await current("n1", "k26-restored", 31, ids[26])
            # Generation 39 for every namespace of both orgs, n6's included, whose revisions
            # come later.
            await conn.execute(
                "INSERT INTO loom.scope_generations (org, scope, generation) "
                "SELECT o, 'n' || i, 39 FROM unnest(ARRAY[$1, $2]) o, generate_series(1, 200) i",
                ORG,
                OTHER,
            )
            await conn.execute("ANALYZE loom.memory_deliveries")
            await conn.execute("ANALYZE loom.memory_journal")
            await conn.execute("ANALYZE loom.scope_generations")
            sent: list[tuple[str, tuple[Any, ...], list[Any]]] = []

            async def fetch(sql: str, *args: Any) -> list[Any]:
                rows = await conn.fetch(sql, *args)
                sent.append((sql, args, rows))
                return rows

            monkeypatch.setattr(pg, "fetch", fetch)
            gap = await pg_memory.gap(ORG, ["n1", "n3"], 10)
            assert gap.over == {} and gap.markers == {} and list(gap.rows) == ["n1"]
            # The deliveries' statement reads no journal. The journal's plan reads only the
            # partitions of the commit times the first read.
            (deliveries, _, _), (journal, args, _) = sent
            assert "memory_journal" not in deliveries and "memory_journal" in journal
            plan = await conn.fetchval(f"EXPLAIN (FORMAT JSON) {journal}", *args)
            committed = {hourly_partitions.partition_name(pg_journal.TABLE, t) for t in args[3]}
            assert _journal_partitions(plan[0]["Plan"]) == committed
            assert [g.seq for g in gap.rows["n1"]] == [21, 22, 25, 26, 27, 32]
            assert [
                g.head and (g.head["memory_key"], g.head["version"]) for g in gap.rows["n1"]
            ] == [
                ("k21", 21),
                ("k22", 22),
                ("k25", 30),
                ("k26", 26),
                None,
                None,
            ]
            assert [g.row["memory_key"] for g in gap.rows["n1"]] == [
                "k21",
                "k22",
                "k25",
                "k26",
                "k27",
                "k32",
            ]
            assert gap.rows["n1"][2].head["value"] == json.dumps("value k25")
            # On a replicated ClickHouse the same statement reads the newest unconfirmed
            # marker of the namespaces read, not another namespace's or another org's.
            marks = await conn.fetch(
                "INSERT INTO loom.memory_unconfirmed (org, namespace, tbl, witness, version) "
                "SELECT o, n, 'memory', '[]'::jsonb, 1 FROM unnest($1::text[], $2::text[]) "
                "AS m(o, n) RETURNING org, namespace, id",
                [ORG, ORG, ORG, OTHER],
                ["n1", "n1", "n2", "n1"],
            )
            newest = max(r["id"] for r in marks if (r["org"], r["namespace"]) == (ORG, "n1"))
            shared = unconfirmed.Listing("c", True, {})
            marked = await pg_memory.gap(ORG, ["n1", "n3"], 10, shared)
            assert marked.markers == {"n1": newest} and marked.rows.keys() == gap.rows.keys()
            assert marked.unread == {"n1"}
            # On self-managed replicas it reads the revisions the markers name: n6's 21,
            # whose delivery is gone, its markers left with its staged vectors, beside its
            # owed 22. n1's markers are a direct write's, which no overlay stands for.
            await owe(ORG, "n6", 21, doc | row, leased)
            await owe(ORG, "n6", 22, row, leased)
            await current("n6", "k21", 21, ids[21])
            await current("n6", "k22", 22, ids[22])
            await conn.execute(
                "DELETE FROM loom.memory_deliveries WHERE (org, namespace, seq) = ($1, 'n6', 21)",
                ORG,
            )
            await conn.execute(
                "INSERT INTO loom.memory_vector_stage (org, namespace, agent, user_id, "
                "session_id, memory_id, version, content_sha256, embedding_model, embedding, "
                "key_embedding) VALUES ($1, 'n6', 'a', '-', '-', $2::uuid, 21, 'x', 'm', "
                "'\\x803f'::bytea, '\\x803f'::bytea)",
                ORG,
                ids[21],
            )
            # Markers of many other namespaces and of the other org, so a read that scans
            # the table reads thousands.
            await conn.execute(
                "INSERT INTO loom.memory_unconfirmed (org, namespace, tbl, witness, version, "
                "seq) SELECT o, 'n' || i, t, '[]'::jsonb, 1, s "
                "FROM unnest(ARRAY[$1, $2]) o, generate_series(7, 200) i, "
                "unnest(ARRAY['memory', 'memory_embeddings']) t, generate_series(1, 10) s",
                ORG,
                OTHER,
            )
            # n6's markers carry 21's commit time, which names its journal row, as a clear's do.
            await conn.execute(
                "INSERT INTO loom.memory_unconfirmed (org, namespace, tbl, witness, version, "
                "seq, committed_at) SELECT o, 'n6', t, '[]'::jsonb, 21, 21, (SELECT "
                "j.committed_at FROM loom.memory_journal j WHERE (j.org, j.namespace, j.seq) = "
                "(o, 'n6', 21)) FROM unnest(ARRAY[$1, $2]) o, "
                "unnest(ARRAY['memory', 'memory_embeddings']) t",
                ORG,
                OTHER,
            )
            await conn.execute("ANALYZE loom.memory_unconfirmed")
            sent.clear()
            managed = unconfirmed.Listing("c", False, {})
            revisions = await pg_memory.gap(ORG, ["n6", "n1"], 10, managed)
            assert [(g.seq, g.targets, g.marked) for g in revisions.rows["n6"]] == [
                (21, row | doc, row | doc),
                (22, row, 0),
            ]
            first = revisions.rows["n6"][0]
            assert first.staged is not None and first.head["memory_key"] == "k21"
            assert revisions.unread == {"n1"} and set(revisions.markers) == {"n1", "n6"}
            (sql, args, _), (journal, journal_args, _) = sent
            assert journal_args[1:3] == (
                ["n1"] * 6 + ["n6", "n6"],
                [21, 22, 25, 26, 27, 32, 21, 22],
            )
            # The journal's statement probes each revision's search-document marker by seq.
            plan = await conn.fetchval(f"EXPLAIN (FORMAT JSON) {journal}", *journal_args)
            assert _through(plan[0]["Plan"], "memory_unconfirmed", "memory_unconfirmed_documents")
            await conn.execute(f"PREPARE marked AS {sql}")
            execute = f"EXECUTE marked('{ORG}', ARRAY['n6', 'n1'], {args[2]}, 11, 21)"
            for mode in ("force_custom_plan", "force_generic_plan"):
                await conn.execute(f"SET plan_cache_mode = {mode}")
                plan = (await conn.fetchval(f"EXPLAIN (FORMAT JSON) {execute}"))[0]["Plan"]
                assert _through(plan, "memory_unconfirmed", "memory_unconfirmed_pkey"), mode
            await conn.execute("DEALLOCATE marked")
            await conn.execute("RESET plan_cache_mode")
            # The stage sweep finds a kept stage's markers by seq, not by a scan of its
            # namespace's markers.
            await conn.execute("ANALYZE loom.memory_vector_stage")
            left = f"SELECT 1 FROM loom.memory_vector_stage v WHERE {pg_memory._STAGE_LEFT}"
            plan = await conn.fetchval(f"EXPLAIN (FORMAT JSON) {left}", 0.0, None)
            assert _through(plan[0]["Plan"], "memory_unconfirmed", "memory_unconfirmed_documents")
            # Past the cap: the read stops at its bound, in seq order, and the journal's
            # statement reads the namespace within it alone.
            gap = await pg_memory.gap(ORG, ["n1", "n2"], 2)
            assert gap.over == {"n1": 39} and [g.seq for g in gap.rows["n2"]] == [21]
            assert gap.parked == []
            (sql, args, rows), (_, sent_args, _) = sent[-2:]
            assert [(r["namespace"], r["seq"]) for r in rows] == [
                ("n1", 21),
                ("n1", 22),
                ("n1", 25),
                ("n2", 21),
            ]
            assert sent_args[1:3] == (["n2"], [21])
            await conn.execute(f"PREPARE gap AS {sql}")
            execute = f"EXECUTE gap('{ORG}', ARRAY['n1', 'n2'], {args[2]}, {args[3]})"
            for mode in ("force_custom_plan", "force_generic_plan"):
                await conn.execute(f"SET plan_cache_mode = {mode}")
                plan = await conn.fetchval(f"EXPLAIN (FORMAT JSON) {execute}")
                scans = _delivery_scans(plan[0]["Plan"])
                assert _reads_the_gap_through_its_indexes(scans), (mode, scans)
            # A namespace past the cap is waited for only while it holds an owed delivery,
            # which the read sees past its bound: n4's is its third, n5 has none.
            sent.clear()
            spread = await pg_memory.gap(ORG, ["n4", "n5"], 1)
            assert (spread.over, spread.parked, spread.rows) == ({"n4": 39}, ["n5"], {})
            # No gap within the cap, so no statement on the journal; nor for a namespace
            # with no gap at all.
            await pg_memory.gap(ORG, ["n3"], 10)
            assert ["memory_journal" in statement for statement, _, _ in sent] == [False, False]
            # A delivery the journal's drop carries forward between the two statements
            # points at a copy of its row in the current hour, its old partition gone: the
            # journal is read once more there.
            copied = ", ".join(
                "clock_timestamp()" if col == "committed_at" else col
                for col in pg_memory.JOURNAL_COLUMNS.split(", ")
            )
            carry = (
                "WITH old AS (DELETE FROM loom.memory_journal "
                "WHERE (org, namespace, seq) = ($1, 'n2', 21) RETURNING *), "
                f"copy AS (INSERT INTO loom.memory_journal ({pg_memory.JOURNAL_COLUMNS}) "
                f"SELECT {copied} FROM old RETURNING committed_at) "
                "UPDATE loom.memory_deliveries d SET committed_at = copy.committed_at FROM copy "
                "WHERE (d.org, d.namespace, d.seq) = ($1, 'n2', 21)"
            )

            async def carried(sql: str, *args: Any) -> list[Any]:
                if "memory_journal" in sql and len(sent) == 1:
                    await conn.execute(carry, ORG)
                return await fetch(sql, *args)

            sent.clear()
            monkeypatch.setattr(pg, "fetch", carried)
            moved = await pg_memory.gap(ORG, ["n2"], 10)
            assert [(g.seq, g.row["memory_key"]) for g in moved.rows["n2"]] == [(21, "k21")]
            assert ["memory_journal" in statement for statement, _, _ in sent] == [
                False,
                True,
                True,
            ]
            monkeypatch.setattr(pg, "fetch", fetch)
            # The check catches a parked leg read another way.
            await conn.execute("DEALLOCATE gap")
            await conn.execute("DROP INDEX loom.memory_deliveries_parked")
            await conn.execute(f"PREPARE gap AS {sql}")
            plan = await conn.fetchval(f"EXPLAIN (FORMAT JSON) {execute}")
            assert not _reads_the_gap_through_its_indexes(_delivery_scans(plan[0]["Plan"]))
        finally:
            await conn.close()


@pytest.mark.parametrize("changed", [False, True])
async def test_a_pending_document_serves_a_restore_only_with_the_same_cues(
    monkeypatch: pytest.MonkeyPatch, changed: bool
) -> None:
    from server.memory.app import pg_delivery

    mid, sha = uuid.uuid4(), "a" * 64
    row = dict(
        org=ORG,
        namespace="n",
        agent="a",
        user_id="-",
        session_id="-",
        memory_key="k",
        memory_id=str(mid),
        memory_type="semantic",
        content_sha256=sha,
        version=1,
        applies_when=["offline"],
    )
    head = {**row, "version": 3, "applies_when": ["stranded"] if changed else ["offline"]}
    async with own_connection() as conn:
        monkeypatch.setattr(pg, "fetch", conn.fetch)
        monkeypatch.setattr(pg, "connection", lambda: contextlib.nullcontext(conn))
        await conn.execute(
            f"INSERT INTO loom.memory_journal ({pg_memory.JOURNAL_COLUMNS}) "
            "VALUES ($1, 'n', 1, now(), '-', 'a', '-', 'k', $2, 1, $3, 'a', 'derived', '', $4)",
            ORG,
            mid,
            sha,
            {"row": row, "audit": {}},
        )
        await conn.execute(
            "INSERT INTO loom.memory_current (org, namespace, agent, user_id, session_id, "
            "memory_key, memory_id, version, seq, content_sha256, row) "
            "VALUES ($1, 'n', 'a', '-', '-', 'k', $2, 3, 3, $3, $4)",
            ORG,
            mid,
            sha,
            head,
        )
        await conn.execute(
            "INSERT INTO loom.memory_deliveries (org, namespace, seq, targets, lease_until, committed_at) "
            "SELECT org, namespace, seq, $1, now(), committed_at FROM loom.memory_journal",
            pg_memory.SEARCH_DOC,
        )
        await conn.execute(
            "INSERT INTO loom.memory_vector_stage (org, namespace, agent, memory_id, version, "
            "content_sha256, embedding_model, embedding, key_embedding) "
            "VALUES ($1, 'n', 'a', $2, 1, $3, 'm', $4, $4)",
            ORG,
            mid,
            sha,
            pg_memory.bfloat16_bytes([1.0, 0.0]),
        )
        await seal_as_boot(conn)
        claims = [
            pg_memory.Claimed(ORG, "n", 1, pg_memory.SEARCH_DOC, 1, 0, row, {}, 0),
            pg_memory.Claimed(ORG, "n", 3, pg_memory.MEMORY_ROW, 1, 0, head, {}, 0),
        ]
        queued = await pg_delivery._rows_to_queue(claims)
        staged = await pg_memory.staged_vectors(ORG, "n", [head], "m")
        assert queued == ([head] if changed else [])
        assert staged == ([None] if changed else [[1.0, 0.0]])
        assert await pg_memory.staged_vectors(ORG, "n", [row], "m") == [[1.0, 0.0]]
        await conn.execute("DELETE FROM loom.memory_journal WHERE org = $1", ORG)
        assert await pg_memory.staged_vectors(ORG, "n", [head], "m") == [None]


def _kept(rows: list[Any]) -> dict[str, list[tuple[int | None, str, bool]]]:
    """The deliveries and markers a statement of the read scope's gap kept, by namespace:
    each one's seq, kind and whether it is the row past the bound."""
    kept: dict[str, list[tuple[int | None, str, bool]]] = {}
    for r in rows:
        if r["seq"] is not None or r["marker"] is not None:
            kind = "delivery" if r["marker"] is None else "marker"
            kept.setdefault(r["namespace"], []).append((r["seq"], kind, r["past"]))
    return {n: sorted(found, key=lambda k: (k[1], k[0] or 0)) for n, found in kept.items()}


async def test_a_search_under_a_read_scope_reads_the_gap_of_its_callers_revisions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A search's gap under a narrowed read scope (`pg_memory.gap`'s `read`), on
    self-managed replicas. "r1" holds an owed, a parked and a marked revision of the
    caller's user "u" in session "s", the same of another user "v", and an owed one of "u"
    in session "s2"; "r5" a direct write's marker and one of "v"; "r6" an owed delivery
    whose journal row is absent. "r2" holds 1,001 owed deliveries of "v" before one of "u",
    "r3" 1,001 parked ones of "v", "r4" 1,001 markers of "v" below one of "u", and "r7"
    1,001 markers of "v" alone. Fails when Postgres refuses the read scope's statement,
    when it keeps a revision of another user (under `own_session`, of another session) or
    leaves out one of the caller's, the delivery with no journal row or the direct write's
    marker, when a namespace holding more than `UNPUBLISHED_MAX` of a kind is overlaid
    rather than past the cap, parked or confirmed, or when markers past the bound are
    confirmed short of the newest."""
    import asyncpg

    from server.identity.domain.read_scope import WHOLE_NAMESPACE, ReadFilters
    from server.memory.domain.sealed_memory import seal_row
    from server.memory.store.rows import MemoryRow, build_memory_version_row

    most = pg_memory.UNPUBLISHED_MAX
    async with own_database() as dsn:
        conn = await asyncpg.connect(dsn)
        try:
            await pg.init_connection(conn)
            leased, parked = "now() + interval '30 seconds'", "'infinity'"
            doc, row = pg_memory.SEARCH_DOC, pg_memory.MEMORY_ROW

            async def revision(
                namespace: str, seq: int, user: str, session: str, lease: str | None = None
            ) -> datetime:
                """Revision `seq` of `namespace`, a row of `user` in `session` sealed under
                its memory's content key, with its delivery owed or parked under `lease`:
                its commit time."""
                memory_id = str(uuid.uuid4())
                head = MemoryRow(
                    memory_id=memory_id,
                    org=ORG,
                    namespace=namespace,
                    agent="a",
                    user_id=user,
                    session_id=session,
                    memory_key=f"k{seq}",
                    memory_type="semantic",
                    value=f"value {seq}",
                    confidence=1.0,
                    version=seq,
                    pinned=False,
                    created_at=datetime(2026, 1, 1),
                    expires_at=None,
                )
                encoded = pg_memory.encode_row(build_memory_version_row(head))
                ref = (ORG, namespace, uuid.UUID(memory_id))
                sealed = seal_row(encoded, (await content_keys.keys_for(conn, [ref]))[ref])
                async with conn.transaction():
                    committed_at: datetime = await conn.fetchval(
                        f"INSERT INTO loom.memory_journal ({pg_memory.JOURNAL_COLUMNS}) "
                        "VALUES ($1, $2, $3, now(), $4, 'a', $5, $6, $7::uuid, $3, 'x', 'a', "
                        "'derived', '', jsonb_build_object('row', $8::jsonb, 'audit', "
                        "'{}'::jsonb)) RETURNING committed_at",
                        ORG,
                        namespace,
                        seq,
                        user,
                        session,
                        f"k{seq}",
                        memory_id,
                        sealed,
                    )
                    if lease is not None:
                        await conn.execute(
                            "INSERT INTO loom.memory_deliveries (org, namespace, seq, targets, "
                            "lease_until, fenced_until, committed_at) "
                            f"VALUES ($1, $2, $3, $4, {lease}, now(), $5)",
                            ORG,
                            namespace,
                            seq,
                            doc | row,
                            committed_at,
                        )
                return committed_at

            async def marker(namespace: str, seq: int | None, user: str) -> int:
                """A search document's marker of revision `seq`, or a direct write's."""
                return int(
                    await conn.fetchval(
                        "INSERT INTO loom.memory_unconfirmed (org, namespace, tbl, witness, "
                        "version, user_id, seq, committed_at) SELECT $1, $2, "
                        "'memory_embeddings', '[]', 1, $3, $4, (SELECT committed_at FROM "
                        "loom.memory_journal WHERE org = $1 AND namespace = $2 AND seq = $4) "
                        "RETURNING id",
                        ORG,
                        namespace,
                        user,
                        seq,
                    )
                )

            async def theirs(namespace: str, lease: str | None) -> None:
                """1,001 revisions of "v", each owed or parked under `lease`, or marked."""
                journal = (
                    f"INSERT INTO loom.memory_journal ({pg_memory.JOURNAL_COLUMNS}) "
                    "SELECT $1, $2, s, now(), 'v', 'a', '-', 'k' || s, gen_random_uuid(), s, "
                    """'x', 'a', 'derived', '', '{"row": {}, "audit": {}}' """
                    "FROM generate_series(1, $3::bigint) s "
                    "RETURNING org, namespace, seq, committed_at"
                )
                if lease is None:
                    then = (
                        "INSERT INTO loom.memory_unconfirmed (org, namespace, tbl, witness, "
                        "version, user_id, seq, committed_at) SELECT org, namespace, "
                        "'memory_embeddings', '[]', 1, 'v', seq, committed_at FROM journal"
                    )
                else:
                    then = (
                        "INSERT INTO loom.memory_deliveries (org, namespace, seq, targets, "
                        "lease_until, fenced_until, committed_at) SELECT org, namespace, seq, "
                        f"{doc | row}, {lease}, now(), committed_at FROM journal"
                    )
                await conn.execute(f"WITH journal AS ({journal}) {then}", ORG, namespace, most + 1)

            await revision("r1", 1, "u", "s", leased)
            await revision("r1", 2, "v", "-", leased)
            await revision("r1", 3, "u", "s", parked)
            await revision("r1", 4, "v", "-", parked)
            await revision("r1", 5, "u", "s")
            await revision("r1", 6, "v", "-")
            await revision("r1", 8, "u", "s2", leased)
            mine = await marker("r1", 5, "u")
            await marker("r1", 6, "v")
            direct = await marker("r5", None, "-")
            await revision("r5", 1, "v", "-")
            await marker("r5", 1, "v")
            await theirs("r2", leased)
            await revision("r2", most + 2, "u", "s", leased)
            await theirs("r3", parked)
            await theirs("r4", None)
            await revision("r4", most + 2, "u", "s")
            newest = await marker("r4", most + 2, "u")
            await conn.execute(
                "INSERT INTO loom.memory_deliveries (org, namespace, seq, targets, "
                f"lease_until, fenced_until, committed_at) VALUES ($1, 'r6', 1, {doc | row}, "
                f"{leased}, now(), now())",
                ORG,
            )
            await theirs("r7", None)
            newest_of_theirs = await conn.fetchval(
                "SELECT max(id) FROM loom.memory_unconfirmed WHERE org = $1 AND namespace = 'r7'",
                ORG,
            )
            await conn.execute(
                "INSERT INTO loom.scope_generations (org, scope, generation) "
                "SELECT $1, 'r' || i, 5000 FROM generate_series(1, 7) i",
                ORG,
            )
            await conn.execute("ANALYZE loom.memory_deliveries")
            await conn.execute("ANALYZE loom.memory_unconfirmed")
            sent: list[tuple[str, list[Any]]] = []

            async def fetch(sql: str, *args: Any) -> list[Any]:
                rows = await conn.fetch(sql, *args)
                sent.append((sql, rows))
                return rows

            monkeypatch.setattr(pg, "fetch", fetch)
            managed = unconfirmed.Listing("c", False, {})
            namespaces = ["r1", "r2", "r3", "r4", "r5", "r6", "r7"]
            own_user = ReadFilters("own_user", "u", None)
            own_session = ReadFilters("own_session", "u", "s")
            for read, seqs in ((own_user, [1, 3, 5, 8]), (own_session, [1, 3, 5])):
                sent.clear()
                gap = await pg_memory.gap(ORG, namespaces, 10, managed, read=read)
                [again] = [rows for sql, rows in sent if "AS past" in sql]
                kept = _kept(again)
                assert kept["r1"] == [(s, "delivery", False) for s in seqs if s != 5] + [
                    (5, "marker", False)
                ], read
                assert kept["r2"] == [(most + 1, "delivery", True)], read
                assert [(kind, past) for _, kind, past in kept["r3"]] == [("delivery", True)]
                # The caller's marker, and the row past the newest `UNPUBLISHED_MAX`.
                assert (most + 2, "marker", False) in kept["r4"], read
                assert sorted(past for _, _, past in kept["r4"]) == [False, True], read
                assert kept["r5"] == [(None, "marker", False)], read
                assert kept["r6"] == [(1, "delivery", False)], read
                assert [(kind, past) for _, kind, past in kept["r7"]] == [("marker", True)]
                # The caller's marked revision fits the cap beside its deliveries and is
                # overlaid; past the bound a namespace is over the cap, parked, or
                # confirmed, as is one holding a direct write's marker.
                assert [g.seq for g in gap.rows["r1"]] == seqs, read
                assert {g.row["user_id"] for g in gap.rows["r1"]} == {"u"}
                assert (gap.over, gap.parked) == ({"r2": 5000}, ["r3"]), read
                assert gap.unread == {"r4", "r5", "r7"}, read
                assert (gap.markers["r1"], gap.markers["r5"]) == (mine, direct), read
                # Past the bound the markers are confirmed up to the newest, whoever's.
                assert (gap.markers["r4"], gap.markers["r7"]) == (newest, newest_of_theirs)
                # A delivery with no journal row counts as the caller's and has no gap row.
                assert "r6" not in gap.rows, read
            # The whole namespace's gap overlays every revision of "r1", and its newest
            # marker is another user's.
            whole = await pg_memory.gap(ORG, ["r1"], 10, managed, read=WHOLE_NAMESPACE)
            assert [g.seq for g in whole.rows["r1"]] == [1, 2, 3, 4, 5, 6, 8]
            assert whole.markers["r1"] > mine
        finally:
            await conn.close()


async def test_a_marked_search_documents_staged_vectors_stay_until_its_marker_goes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Fails when a completion whose search document's clear leaves a marker deletes the
    # revision's staged vectors, when one that confirms the document (its memory row marked
    # or not) keeps them, when a later clear of what the delivery still owes takes vectors
    # an earlier marker keeps, when the retention sweep takes them, or when the search
    # document's marker goes and leaves them.
    from server.settings import settings

    async with own_database() as dsn:
        await pg.close_pool()
        monkeypatch.setattr(settings, "pg_dsn", dsn)
        monkeypatch.setattr(settings, "storage_authority", "postgres")
        monkeypatch.setattr(settings, "cell", "")
        monkeypatch.setattr(unconfirmed, "_listing", unconfirmed.Listing("c", False, {}))
        monkeypatch.setattr(pg_memory, "STAGE_GRACE_S", 0.0)
        try:
            searched, doc = pg_memory.SEARCHED, pg_memory.SEARCH_DOC
            audit = pg_memory.AUDIT_ROW
            for seq, targets in (
                (1, searched),
                (2, searched),
                (3, searched),
                (4, searched | audit),
            ):
                await pg.execute(
                    "WITH journal AS (INSERT INTO loom.memory_journal "
                    f"({pg_memory.JOURNAL_COLUMNS}) VALUES ($1, 'n', $2, now(), '-', 'a', '-', "
                    "'k', gen_random_uuid(), $2, 'x', 'a', 'derived', '', "
                    """'{"row": {}, "audit": {}}') RETURNING memory_id), """
                    "staged AS (INSERT INTO loom.memory_vector_stage (org, namespace, agent, "
                    "memory_id, version, content_sha256, embedding_model, embedding, "
                    "key_embedding) SELECT $1, 'n', 'a', memory_id, $2, 'x', 'm', "
                    "'\\x803f'::bytea, '\\x803f'::bytea FROM journal) "
                    "INSERT INTO loom.memory_deliveries (org, namespace, seq, targets, "
                    "lease_until, committed_at) VALUES ($1, 'n', $2, $3, "
                    "now() + interval '30 seconds', now())",
                    ORG,
                    seq,
                    targets,
                )

            async def staged() -> list[int]:
                rows = await pg.fetch(
                    "SELECT version FROM loom.memory_vector_stage ORDER BY version"
                )
                return [int(r["version"]) for r in rows]

            await pg_memory.complete_each(
                [
                    pg_memory.Clear((ORG, "n", 1), searched, model="m"),
                    pg_memory.Clear((ORG, "n", 2), searched, confirmed=searched, model="m"),
                    pg_memory.Clear((ORG, "n", 3), searched, confirmed=doc, model="m"),
                    pg_memory.Clear((ORG, "n", 4), searched, model="m"),
                ]
            )
            assert await staged() == [1, 4]
            # 4's audit row, cleared with no marker, empties its delivery: its search
            # document's marker still keeps its vectors.
            await pg_memory.complete_each([pg_memory.Clear((ORG, "n", 4), audit)])
            assert await staged() == [1, 4]
            assert await pg.fetchval("SELECT count(*) FROM loom.memory_deliveries") == 0
            # The retention sweep deletes vectors nothing keeps and leaves what a marker
            # keeps.
            await pg.execute(
                "INSERT INTO loom.memory_vector_stage (org, namespace, agent, memory_id, "
                "version, content_sha256, embedding_model, embedding, key_embedding) VALUES "
                "($1, 'n', 'a', gen_random_uuid(), 5, 'x', 'm', '\\x803f'::bytea, "
                "'\\x803f'::bytea)",
                ORG,
            )
            assert (await pg_memory.sweep_staged(10))[0] == 1 and await staged() == [1, 4]
            markers = await unconfirmed.captured(ORG, ["n"], 2**62, {}, 10)
            assert sorted((s.marker.table, s.marker.version) for s in markers) == [
                ("memory", 1),
                ("memory", 3),
                ("memory", 4),
                ("memory_embeddings", 1),
                ("memory_embeddings", 4),
            ]
            await pg_memory.delete_markers([s for s in markers if s.marker.table == "memory"])
            assert await staged() == [1, 4]
            await pg_memory.delete_markers(markers)
            assert await staged() == []
        finally:
            await pg.close_pool()
