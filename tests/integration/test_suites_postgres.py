"""The regression suites under the Postgres authority, on a live ClickHouse with its Keeper
and a Postgres database of the test's own: every write and read is Postgres's alone, the
copy at boot takes the rows a build that writes ClickHouse alone left, and the erasure
still deletes ClickHouse's rows, a table that is gone counting as empty
(docs/architecture/rolling-upgrades.md, "The regression suites in Postgres"). The
ClickHouse-only build is this process with the ClickHouse authority: its suite code is
the same. Skips without LOOM_CH_HOST or LOOM_PG_DSN."""

from __future__ import annotations

import asyncio
import os
import time
import uuid
from collections.abc import AsyncIterator, Iterator
from contextlib import contextmanager
from typing import Any

import pytest

from server.auth import machines
from server.core import instances, pg
from server.core.ch import get_client
from server.erasure.store import steps_ledgers
from server.knowledge.api.models_suites import (
    KnowledgeSuitesPublishInput,
    KnowledgeSuitesSubmitResultsInput,
)
from server.knowledge.app import suite_results as results_app
from server.knowledge.app import suite_stores, suites_boot
from server.knowledge.app import suites as suites_app
from server.knowledge.store import pg_suites
from server.settings import settings
from tests.integration._pg_database import own_database
from tests.integration._resources import unique_org
from tests.unit.principals import acting_as, principal

pytestmark = pytest.mark.asyncio

_TABLES = {
    "loom.knowledge_suites": "loom.suite_revisions",
    "loom.knowledge_suite_results": "loom.suite_result_sets",
    "loom.knowledge_suite_drafts": "loom.suite_drafts",
}


@pytest.fixture
async def stores(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Any]:
    """This process runs the Postgres authority on a database of the test's own; a
    connection to it."""
    import asyncpg

    if not os.environ.get("LOOM_CH_HOST"):
        pytest.skip("LOOM_CH_HOST not set")
    async with own_database() as dsn:
        monkeypatch.setattr(settings, "storage_authority", "postgres")
        monkeypatch.setattr(settings, "pg_dsn", dsn)

        async def every_replica(*_: Any) -> bool:
            return True

        async def none_below(*_: Any) -> tuple[int, bool]:
            return 10**12, False  # no ClickHouse-only build has run

        monkeypatch.setattr(machines, "fleet_at", every_replica)
        monkeypatch.setattr(instances, "read_below", none_below)
        conn = await asyncpg.connect(dsn)
        await get_client().connect()
        try:
            yield conn
        finally:
            await get_client().disconnect()
            await pg.close_pool()
            await conn.close()


@pytest.fixture
def scope() -> tuple[str, str]:
    return unique_org("suitespg"), "ns"


@contextmanager
def clickhouse_only(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Run as the build that writes ClickHouse alone."""
    with monkeypatch.context() as m:
        m.setattr(settings, "storage_authority", "clickhouse")
        yield


async def _publish(org: str, ns: str, expected: int, case_id: str) -> Any:
    body = KnowledgeSuitesPublishInput(
        org=org,
        namespace=ns,
        suite="billing",
        expected_revision=expected,
        memory_keys=["billing/refunds"],
        memory_key_prefixes=[],
        cases=[{"case_id": case_id, "kind": "decline", "prompt": "Which law applies?"}],
    )
    admin = principal("admin", org=org, namespaces=(ns,), service_account=False)
    with acting_as(admin):
        return await suites_app.handle_knowledge_suites_publish(body)


async def _submit(org: str, ns: str, sha: str) -> Any:
    body = KnowledgeSuitesSubmitResultsInput(
        org=org,
        namespace=ns,
        suite="billing",
        revision=1,
        memory_key="billing/refunds",
        content_sha256=sha,
        outcomes=[{"case_id": "a", "candidate": "pass"}],
        config={"model": "m"},
    )
    admin = principal("admin", org=org, namespaces=(ns,), service_account=False)
    with acting_as(admin):
        return await results_app.handle_knowledge_suites_submit_results(body)


async def _ch_rows(table: str, org: str, ns: str) -> list[dict[str, Any]]:
    return await get_client().query_all(
        f"SELECT * FROM {table} WHERE org = {{org:String}} AND namespace = {{ns:String}}",
        params={"org": org, "ns": ns},
    )


async def _pg_count(conn: Any, table: str, org: str, ns: str) -> int:
    count: int = await conn.fetchval(
        f"SELECT count(*) FROM {table} WHERE org = $1 AND namespace = $2", org, ns
    )
    return count


async def _served(org: str, ns: str) -> list[tuple[str, int, list[str]]]:
    heads = await suite_stores.heads_with_ids(org, ns)
    return [(h["suite"], int(h["revision"]), list(h["case_ids"])) for h in heads]


async def test_a_publish_lands_in_postgres_alone(stores: Any, scope: tuple[str, str]) -> None:
    org, ns = scope
    out = await _publish(org, ns, 0, "no-legal-advice")
    assert (out.written, out.revision) == (True, 1)
    row = await stores.fetchrow(
        "SELECT revision, case_ids, copied FROM loom.suite_revisions "
        "WHERE org = $1 AND namespace = $2",
        org,
        ns,
    )
    assert (row["revision"], row["case_ids"], row["copied"]) == (1, ["no-legal-advice"], False)
    assert await _ch_rows("loom.knowledge_suites", org, ns) == []
    assert await _served(org, ns) == [("billing", 1, ["no-legal-advice"])]
    assert (await _publish(org, ns, 0, "other")).conflict


async def test_a_revision_the_build_before_wrote_is_the_head_here(
    stores: Any, scope: tuple[str, str]
) -> None:
    """The build before this one commits each revision to Postgres too: its row is the
    head, and the next publish here numbers above it."""
    org, ns = scope
    await _publish(org, ns, 0, "a")
    await stores.execute(
        "INSERT INTO loom.suite_revisions (org, namespace, suite, revision, memory_keys, "
        "memory_key_prefixes, case_ids, case_kinds, cases, required, written_by, "
        "written_at, id) SELECT org, namespace, suite, 2, memory_keys, memory_key_prefixes, "
        "ARRAY['b'], case_kinds, replace(cases, '\"a\"', '\"b\"'), required, written_by, "
        "clock_timestamp(), $3 FROM loom.suite_revisions WHERE org = $1 AND namespace = $2",
        org,
        ns,
        uuid.uuid4(),
    )
    assert await _served(org, ns) == [("billing", 2, ["b"])]
    assert (await _publish(org, ns, 2, "c")).revision == 3


async def test_the_boot_copies_a_clickhouse_only_builds_rows_once(
    stores: Any, scope: tuple[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    org, ns = scope
    with clickhouse_only(monkeypatch):
        assert (await _publish(org, ns, 0, "a")).revision == 1
        assert (await _submit(org, ns, "a" * 64)).state == "satisfied"
    assert await _served(org, ns) == []
    assert await suites_boot.copy_at_boot(get_client()) >= 2
    assert await _served(org, ns) == [("billing", 1, ["a"])]
    deciding, _ = await suite_stores.sets_for(org, ns, "billing/refunds", "billing", "a" * 64, 1)
    assert deciding is not None and deciding["sets"] == 1
    through, since = await pg_suites.marker(stores)
    assert through is not None and since is not None
    await suites_boot.copy_at_boot(get_client())  # a second copy inserts nothing
    assert await _pg_count(stores, "loom.suite_revisions", org, ns) == 1
    assert await _pg_count(stores, "loom.suite_result_sets", org, ns) == 1
    assert (await pg_suites.marker(stores))[1] == since


async def test_a_boot_keeps_a_marker_ahead_of_its_clock(
    stores: Any, scope: tuple[str, str]
) -> None:
    """Another boot moved the marker past this one's clock read: the marker stays."""
    await stores.execute(
        "INSERT INTO loom.suites_backfill (id, copied_through) "
        "VALUES (true, clock_timestamp() + interval '1 hour')"
    )
    ahead, _ = await pg_suites.marker(stores)
    await suites_boot.copy_at_boot(get_client())
    assert (await pg_suites.marker(stores))[0] == ahead


async def _pg_revision(conn: Any, org: str, ns: str, revision: int, *, twin: bool = False) -> None:
    """A revision the build before this one committed to both stores, whose ClickHouse
    row is gone unless `twin`."""
    row_id = uuid.uuid4()
    await conn.execute(
        "INSERT INTO loom.suite_revisions (org, namespace, suite, revision, memory_keys, "
        "memory_key_prefixes, case_ids, case_kinds, cases, required, written_by, "
        "written_at, id) VALUES ($1, $2, 'billing', $3, ARRAY['billing/refunds'], "
        "ARRAY[]::text[], ARRAY['a'], ARRAY['decline'], '[]', 0, 'human:lead', "
        "clock_timestamp(), $4)",
        org,
        ns,
        revision,
        row_id,
    )
    if twin:
        await get_client().execute(
            "INSERT INTO loom.knowledge_suites (org, namespace, suite, revision, cases, "
            "written_by, written_at, id) SELECT {org:String}, {ns:String}, 'billing', "
            "{revision:UInt32}, '[]', 'human:lead', now64(3), {id:String}",
            params={"org": org, "ns": ns, "revision": revision, "id": str(row_id)},
        )


async def test_the_first_boot_deletes_the_rows_an_older_builds_erasure_left(
    stores: Any, scope: tuple[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Rule 14: an erasure of a ClickHouse-only build deleted the namespace's ClickHouse
    rows and kept the Postgres ones, whether or not the ledger still holds it. The first
    boot deletes a row with no twin in every namespace, and keeps a row with its own id's
    twin, a copied row, and every row once a boot was recorded."""
    org, ns = scope
    await _pg_revision(stores, org, ns, 5)
    with clickhouse_only(monkeypatch):
        assert (await _publish(org, ns, 0, "b")).revision == 1
    await _pg_revision(stores, org, "other", 1)
    await _pg_revision(stores, org, "kept", 1, twin=True)
    await suites_boot.copy_at_boot(get_client())
    copied = await stores.fetch(
        "SELECT copied FROM loom.suite_revisions WHERE org = $1 AND namespace = $2", org, ns
    )
    assert [r["copied"] for r in copied] == [True]
    assert await _pg_count(stores, "loom.suite_revisions", org, "other") == 0
    assert await _pg_count(stores, "loom.suite_revisions", org, "kept") == 1
    await _pg_revision(stores, org, ns, 6)
    await suites_boot.copy_at_boot(get_client())
    assert await _pg_count(stores, "loom.suite_revisions", org, ns) == 2


async def test_an_erasure_leaves_no_row_in_either_store(
    stores: Any, scope: tuple[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    org, ns = scope
    with clickhouse_only(monkeypatch):
        await _publish(org, ns, 0, "a")
    await _publish(org, ns, 1, "b")
    assert await steps_ledgers.delete_knowledge_suites_by_namespace(org, ns) > 0
    for ch_table, pg_table in _TABLES.items():
        assert await _ch_rows(ch_table, org, ns) == []
        assert await _pg_count(stores, pg_table, org, ns) == 0
    assert await _served(org, ns) == []


async def test_an_erasure_after_the_clickhouse_tables_are_dropped_succeeds(
    stores: Any, scope: tuple[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The release after this one drops the three tables while this build serves: the
    live server answers UNKNOWN_TABLE for each, and the step counts it as empty."""
    org, ns = scope
    await _publish(org, ns, 0, "a")
    gone = tuple(
        (f"loom.dropped_{uuid.uuid4().hex[:8]}", pg_table) for pg_table in _TABLES.values()
    )
    monkeypatch.setattr(steps_ledgers, "_SUITE_TABLES", gone)
    assert await steps_ledgers.delete_knowledge_suites_by_namespace(org, ns) == 1
    assert await _pg_count(stores, "loom.suite_revisions", org, ns) == 0


async def test_an_erasure_waits_for_a_writes_send_row(stores: Any, scope: tuple[str, str]) -> None:
    """A send row of the build before this one, whose ClickHouse insert may still land."""
    org, ns = scope
    await _publish(org, ns, 0, "a")
    await stores.execute(
        "INSERT INTO loom.suite_sends (org, namespace, token, until) "
        "VALUES ($1, $2, $3, clock_timestamp() + interval '1.5 seconds')",
        org,
        ns,
        uuid.uuid4(),
    )
    t0 = time.monotonic()
    await steps_ledgers.delete_knowledge_suites_by_namespace(org, ns)
    assert time.monotonic() - t0 >= 1.0
    assert await _pg_count(stores, "loom.suite_revisions", org, ns) == 0
    assert await stores.fetchval("SELECT count(*) FROM loom.suite_sends") == 0


async def test_a_publish_waits_for_another_writes_lock(stores: Any, scope: tuple[str, str]) -> None:
    org, ns = scope

    async def held() -> None:
        async with suite_stores.writing(org, ns):
            await asyncio.sleep(0.6)

    holder = asyncio.create_task(held())
    await asyncio.sleep(0.2)
    t0 = time.monotonic()
    out = await _publish(org, ns, 0, "a")
    await holder
    assert out.revision == 1 and time.monotonic() - t0 >= 0.3


async def test_two_result_submits_to_one_namespace_do_not_wait_for_each_other(
    stores: Any, scope: tuple[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    org, ns = scope
    await _publish(org, ns, 0, "a")
    real = pg_suites.insert
    held = asyncio.Event()

    async def first_held(conn: Any, table: str, rows: Any) -> None:
        if rows[0].get("content_sha256") == "a" * 64:
            held.set()
            # past the lock wait: an exclusive lock would answer the other submit 503
            await asyncio.sleep(pg_suites.SUITES_LOCK_WAIT_MS / 1000 + 1)
        await real(conn, table, rows)

    monkeypatch.setattr(pg_suites, "insert", first_held)
    first = asyncio.create_task(_submit(org, ns, "a" * 64))
    await held.wait()
    t0 = time.monotonic()
    second = await _submit(org, ns, "b" * 64)
    assert time.monotonic() - t0 < pg_suites.SUITES_LOCK_WAIT_MS / 1000
    assert not first.done()
    assert (await first).state == second.state == "satisfied"
    assert await _pg_count(stores, "loom.suite_result_sets", org, ns) == 2


async def test_a_boot_copy_of_many_result_sets_lands_once(
    stores: Any, scope: tuple[str, str]
) -> None:
    org, ns = scope
    n = 100_000
    await get_client().execute(
        "INSERT INTO loom.knowledge_suite_results (org, namespace, suite, memory_key, "
        "content_sha256, suite_revision, case_ids, candidate, baseline, config, runner, "
        "recorded_at) SELECT {org:String}, {ns:String}, 'billing', 'billing/refunds', "
        "hex(number), 1, ['a', 'b'], ['a'], ['a', 'b'], map('model', 'm'), 'ci', "
        "now64(3) - toIntervalMillisecond(number) FROM numbers({n:UInt32})",
        params={"org": org, "ns": ns, "n": n},
    )
    t0 = time.monotonic()
    copied = await suites_boot.copy_at_boot(get_client())
    took = time.monotonic() - t0
    print(f"copied {copied} result sets in {took:.1f} s")
    assert copied >= n  # and the rows other tests left in the shared ClickHouse
    assert await _pg_count(stores, "loom.suite_result_sets", org, ns) == n
    await suites_boot.copy_at_boot(get_client())
    assert await _pg_count(stores, "loom.suite_result_sets", org, ns) == n


async def test_the_required_suite_read_p50_in_each_store(
    stores: Any, scope: tuple[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """What `memory.set` waits on before its commit (step 2), timed in Postgres and in
    the two sequential ClickHouse statements it replaces; printed, not judged."""
    import statistics

    from server.memory.app import suite_holds

    org, ns = scope
    pairs = [("billing/refunds", "a" * 64)]

    async def p50() -> float:
        took = []
        for _ in range(50):
            t0 = time.perf_counter()
            await suite_holds.read_required(org, ns, pairs, ch=None)
            took.append(time.perf_counter() - t0)
        return statistics.median(took) * 1000

    await _publish(org, ns, 0, "a")
    in_pg = await p50()
    with clickhouse_only(monkeypatch):
        await _publish(org, ns, 0, "a")
        in_ch = await p50()
    print(f"required-suite read p50: Postgres {in_pg:.2f} ms, ClickHouse {in_ch:.2f} ms")
    assert in_pg > 0 and in_ch > 0
