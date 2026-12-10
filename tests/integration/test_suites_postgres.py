"""The regression suites under the Postgres authority, on a live ClickHouse with its Keeper
and a Postgres database of the test's own, beside a build that writes ClickHouse alone
(docs/architecture/rolling-upgrades.md, "The regression suites in Postgres"). That build
is this process with the ClickHouse authority: its suite code is the same. Skips without
LOOM_CH_HOST or LOOM_PG_DSN."""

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
from server.core import pg
from server.core.ch import get_client
from server.erasure.store import steps_ledgers
from server.knowledge.api.models_suites import (
    KnowledgeSuitesPublishInput,
    KnowledgeSuitesSubmitResultsInput,
)
from server.knowledge.app import suite_results as results_app
from server.knowledge.app import suite_stores
from server.knowledge.app import suites as suites_app
from server.knowledge.store import pg_suites, suite_results
from server.knowledge.store import suites as suites_repo
from server.knowledge.workers import suites_backfill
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

        monkeypatch.setattr(machines, "fleet_at", every_replica)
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


async def test_a_publish_lands_in_both_stores_and_a_clickhouse_only_reader_reads_it(
    stores: Any, scope: tuple[str, str]
) -> None:
    org, ns = scope
    out = await _publish(org, ns, 0, "no-legal-advice")
    assert (out.written, out.revision) == (True, 1)
    row = await stores.fetchrow(
        "SELECT revision, case_ids, id, copied FROM loom.suite_revisions "
        "WHERE org = $1 AND namespace = $2",
        org,
        ns,
    )
    assert (row["revision"], row["case_ids"], row["copied"]) == (1, ["no-legal-advice"], False)
    [twin] = await _ch_rows("loom.knowledge_suites", org, ns)
    assert twin["id"] == str(row["id"])
    # What a build that writes ClickHouse alone reads, its numbering included.
    head = await suites_repo.head(org, ns, "billing")
    assert head is not None and int(head["revision"]) == 1
    assert "no-legal-advice" in head["cases"]
    assert await stores.fetchval("SELECT count(*) FROM loom.suite_sends") == 0


async def test_rows_of_a_clickhouse_only_build_are_served_once_before_and_after_the_copy(
    stores: Any, scope: tuple[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    org, ns = scope
    with clickhouse_only(monkeypatch):
        assert (await _publish(org, ns, 0, "a")).revision == 1
    assert await _served(org, ns) == [("billing", 1, ["a"])]
    # The next number is above the other build's revision, and it reads this one.
    assert (await _publish(org, ns, 1, "b")).revision == 2
    with clickhouse_only(monkeypatch):
        assert (await _publish(org, ns, 2, "c")).revision == 3
        assert (await _publish(org, ns, 2, "d")).conflict  # the gate answer on both builds
    assert (await _publish(org, ns, 2, "d")).conflict
    served = await _served(org, ns)
    assert served == [("billing", 3, ["c"])]

    await suites_backfill.copy_pass()
    assert await stores.fetchval(
        "SELECT array_agg(revision ORDER BY revision) FROM loom.suite_revisions "
        "WHERE org = $1 AND namespace = $2 AND copied",
        org,
        ns,
    ) == [1, 3]
    assert await _served(org, ns) == served
    # A boundary past every stamp: Postgres serves the copies, and ClickHouse's tail is empty.
    await stores.execute(
        "UPDATE loom.suites_backfill SET copied_through = clock_timestamp() + interval '2 hours'"
    )
    assert await _served(org, ns) == served
    first = await suite_stores.head(org, ns, "billing", 1)
    assert first is not None and '"a"' in first["cases"]
    await suites_backfill.copy_pass()  # a second copy inserts nothing
    assert await _pg_count(stores, "loom.suite_revisions", org, ns) == 3


async def test_an_erasure_leaves_no_row_in_either_store_and_no_copy_comes_back(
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
    await suites_backfill.copy_pass()
    assert await _pg_count(stores, "loom.suite_revisions", org, ns) == 0
    assert await _served(org, ns) == []


async def test_an_erasure_waits_for_a_writes_send_row(stores: Any, scope: tuple[str, str]) -> None:
    org, ns = scope
    await _publish(org, ns, 0, "a")
    # A write whose ClickHouse insert may still land until its send row's end.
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
    assert await _ch_rows("loom.knowledge_suites", org, ns) == []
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
    real = suite_results.insert_set
    held = asyncio.Event()

    async def first_held(row: dict[str, Any], **kw: Any) -> None:
        if row["content_sha256"] == "a" * 64:
            held.set()
            # past the lock wait: an exclusive lock would answer the other submit 503
            await asyncio.sleep(pg_suites.SUITES_LOCK_WAIT_MS / 1000 + 1)
        await real(row, **kw)

    monkeypatch.setattr(suite_results, "insert_set", first_held)
    first = asyncio.create_task(_submit(org, ns, "a" * 64))
    await held.wait()
    t0 = time.monotonic()
    second = await _submit(org, ns, "b" * 64)
    assert time.monotonic() - t0 < pg_suites.SUITES_LOCK_WAIT_MS / 1000
    assert not first.done()
    assert (await first).state == second.state == "satisfied"
    assert await _pg_count(stores, "loom.suite_result_sets", org, ns) == 2


async def test_a_copy_of_many_result_sets_lands_once(stores: Any, scope: tuple[str, str]) -> None:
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
    copied = await suites_backfill.copy_pass()
    took = time.monotonic() - t0
    print(f"copied {copied} result sets in {took:.1f} s")
    assert copied >= n  # and the rows other tests left in the shared ClickHouse
    assert await _pg_count(stores, "loom.suite_result_sets", org, ns) == n
    await suites_backfill.copy_pass()
    assert await _pg_count(stores, "loom.suite_result_sets", org, ns) == n
