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
import weakref
from collections.abc import AsyncIterator, Iterator
from contextlib import contextmanager
from typing import Any

import pytest

from server.auth import machines
from server.core import pg
from server.core.ch import get_client
from server.erasure.store import steps_ledgers
from server.knowledge.api.models_suites import (
    KnowledgeSuitesAddDraftInput,
    KnowledgeSuitesDismissDraftsInput,
    KnowledgeSuitesGetInput,
    KnowledgeSuitesListInput,
    KnowledgeSuitesPublishInput,
    KnowledgeSuitesResultsInput,
    KnowledgeSuitesSubmitResultsInput,
)
from server.knowledge.app import suite_checks, suite_stores
from server.knowledge.app import suite_drafts as drafts_app
from server.knowledge.app import suite_results as results_app
from server.knowledge.app import suites as suites_app
from server.knowledge.domain.suites import PG_TABLES
from server.knowledge.store import pg_suites, suite_results
from server.knowledge.store import suites as suites_repo
from server.knowledge.workers import suites_backfill
from server.settings import settings
from tests.integration._pg_database import own_database
from tests.integration._resources import unique_org
from tests.unit.principals import acting_as, principal

pytestmark = pytest.mark.asyncio

KEY = "billing/refunds"
ADDRESS = "https://docs.example.com/handbook/refunds"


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


def _admin(org: str, ns: str) -> Any:
    return principal("admin", org=org, namespaces=(ns,), service_account=False)


async def _publish(
    org: str, ns: str, expected: int, case_id: str, *, source_uris: list[str] | None = None
) -> Any:
    body = KnowledgeSuitesPublishInput(
        org=org,
        namespace=ns,
        suite="billing",
        expected_revision=expected,
        memory_keys=[KEY],
        memory_key_prefixes=[],
        source_uris=source_uris,
        cases=[{"case_id": case_id, "kind": "decline", "prompt": "Which law applies?"}],
    )
    with acting_as(_admin(org, ns)):
        return await suites_app.handle_knowledge_suites_publish(body)


async def _submit(
    org: str, ns: str, sha: str, *, candidate: str = "pass", source_uri: str | None = None
) -> Any:
    body = KnowledgeSuitesSubmitResultsInput(
        org=org,
        namespace=ns,
        suite="billing",
        revision=1,
        memory_key=None if source_uri else KEY,
        source_uri=source_uri,
        content_sha256=sha,
        outcomes=[{"case_id": "a", "candidate": candidate}],
        config={"model": "m"},
    )
    with acting_as(_admin(org, ns)):
        return await results_app.handle_knowledge_suites_submit_results(body)


async def _results(org: str, ns: str, sha: str, *, source_uri: str | None = None) -> Any:
    body = KnowledgeSuitesResultsInput(
        org=org,
        namespace=ns,
        memory_key=None if source_uri else KEY,
        source_uri=source_uri,
        content_sha256=sha,
    )
    with acting_as(_admin(org, ns)):
        return await results_app.handle_knowledge_suites_results(body)


async def _add_draft(org: str, ns: str, prompt: str) -> str:
    body = KnowledgeSuitesAddDraftInput(
        org=org, namespace=ns, memory_key=KEY, case={"kind": "decline", "prompt": prompt}
    )
    with acting_as(_admin(org, ns)):
        return (await drafts_app.handle_knowledge_suites_add_draft(body)).case_id


async def _dismiss(org: str, ns: str, case_ids: list[str]) -> int:
    body = KnowledgeSuitesDismissDraftsInput(
        org=org, namespace=ns, suite="billing", case_ids=case_ids
    )
    with acting_as(_admin(org, ns)):
        return (await drafts_app.handle_knowledge_suites_dismiss_drafts(body)).dismissed


async def _get(org: str, ns: str, revision: int = 0) -> Any:
    body = KnowledgeSuitesGetInput(org=org, namespace=ns, suite="billing", revision=revision)
    with acting_as(_admin(org, ns)):
        return await suites_app.handle_knowledge_suites_get(body)


async def _drafts(org: str, ns: str) -> tuple[list[str], int]:
    """The suite's pending drafts as `get` serves them, and their count as `list` does."""
    got = await _get(org, ns)
    with acting_as(_admin(org, ns)):
        listed = await suites_app.handle_knowledge_suites_list(
            KnowledgeSuitesListInput(org=org, namespace=ns)
        )
    return sorted(d.case_id for d in got.drafts), listed.suites[0].pending_drafts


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
    for ch_table, pg_table in PG_TABLES.items():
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
    # a short session for each submit: the test is about the lock, not the session cap,
    # and the loop's places are made afresh with it
    monkeypatch.setattr(settings, "pg_dedicated_max_sessions", 2)
    monkeypatch.setattr(pg, "_class_places_by_loop", weakref.WeakKeyDictionary())
    await _publish(org, ns, 0, "a")
    real = suite_results.insert_rows
    held = asyncio.Event()

    async def first_held(rows: list[dict[str, Any]]) -> None:
        if rows[0]["content_sha256"] == "a" * 64:
            held.set()
            # past the lock wait: an exclusive lock would answer the other submit 503
            await asyncio.sleep(pg_suites.SUITES_LOCK_WAIT_MS / 1000 + 1)
        await real(rows)

    monkeypatch.setattr(suite_results, "insert_rows", first_held)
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


async def test_drafts_of_both_builds_are_pending_once_and_either_build_ends_them(
    stores: Any, scope: tuple[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    org, ns = scope
    await _publish(org, ns, 0, "a")
    with clickhouse_only(monkeypatch):
        old = await _add_draft(org, ns, "Is a refund due after 30 days?")
    new = await _add_draft(org, ns, "Is a refund due after 60 days?")
    assert await _drafts(org, ns) == (sorted([old, new]), 2)
    with clickhouse_only(monkeypatch):
        assert await _drafts(org, ns) == (sorted([old, new]), 2)

    # This build dismisses the other's draft, and the other dismisses this one's.
    assert await _dismiss(org, ns, [old]) == 1
    assert await _drafts(org, ns) == ([new], 1)
    with clickhouse_only(monkeypatch):
        assert await _drafts(org, ns) == ([new], 1)
        assert await _dismiss(org, ns, [new]) == 1
    assert await _drafts(org, ns) == ([], 0)
    assert await _dismiss(org, ns, [old, new]) == 0

    # A draft of the other build that this build's publish takes is pending on neither.
    with clickhouse_only(monkeypatch):
        taken = await _add_draft(org, ns, "Is a refund due after 90 days?")
    assert await _drafts(org, ns) == ([taken], 1)
    assert (await _publish(org, ns, 1, taken)).revision == 2
    assert await _drafts(org, ns) == ([], 0)
    with clickhouse_only(monkeypatch):
        assert await _drafts(org, ns) == ([], 0)
    # This build's draft and its dismissal of the other's: the other's rows are in
    # ClickHouse alone until the backfill copies them.
    assert await _pg_count(stores, "loom.suite_drafts", org, ns) == 2


async def test_result_sets_of_both_builds_add_up_and_each_kind_reads_its_own(
    stores: Any, scope: tuple[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    org, ns = scope
    await _publish(org, ns, 0, "a", source_uris=[ADDRESS])
    sha = "c" * 64
    with clickhouse_only(monkeypatch):
        await _submit(org, ns, sha, candidate="fail")
    await _submit(org, ns, sha)
    await _submit(org, ns, sha, candidate="fail", source_uri=ADDRESS)

    key = await _results(org, ns, sha)
    assert (key.state, key.passed, key.earlier, key.earlier_failed) == ("satisfied", 1, 1, 1)
    document = await _results(org, ns, sha, source_uri=ADDRESS)
    assert (document.state, document.failed, document.earlier) == ("failed", 1, 0)
    # The build that reads ClickHouse alone answers the same.
    with clickhouse_only(monkeypatch):
        assert await _results(org, ns, sha) == key
        assert await _results(org, ns, sha, source_uri=ADDRESS) == document

    # The gates read the same counts, each of its own kind.
    checks = await suite_checks.for_keys(org, ns, [(KEY, sha)])
    assert (checks[(KEY, sha)].state, checks[(KEY, sha)].passed) == ("satisfied", 1)
    checks = await suite_checks.for_documents(org, ns, [(ADDRESS, sha)])
    assert (checks[(ADDRESS, sha)].state, checks[(ADDRESS, sha)].failed) == ("failed", 1)
    edge = await pg_suites.boundary()
    assert await pg_suites.newest_counts(org, ns, edge, [ADDRESS], "memory", 10) == []
    [group] = await pg_suites.newest_counts(org, ns, edge, [ADDRESS], "document", 10)
    assert (group["sets"], group["failed"]) == (1, 1)


async def test_a_revision_reads_the_document_selection_in_force_at_it(
    stores: Any, scope: tuple[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    org, ns = scope
    with clickhouse_only(monkeypatch):
        await _publish(org, ns, 0, "a", source_uris=[ADDRESS])
    await _publish(org, ns, 1, "b")  # states no selection: revision 1's stays
    with clickhouse_only(monkeypatch):
        await _publish(org, ns, 2, "c", source_uris=[])

    async def read() -> list[tuple[str, list[str]]]:
        got = [await _get(org, ns, revision) for revision in (1, 2, 3)]
        return [(g.cases[0].case_id, g.source_uris) for g in got]

    expected = [("a", [ADDRESS]), ("b", [ADDRESS]), ("c", [])]
    assert await read() == expected
    assert (await _get(org, ns)).revision == 3
    with clickhouse_only(monkeypatch):
        assert await read() == expected


async def test_the_re_verify_deletes_a_postgres_row_a_clickhouse_only_erasure_left(
    stores: Any, scope: tuple[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.cli import hygiene

    org, ns = scope
    await _publish(org, ns, 0, "a")
    with clickhouse_only(monkeypatch):
        await steps_ledgers.delete_knowledge_suites_by_namespace(org, ns)
    assert await _pg_count(stores, "loom.suite_revisions", org, ns) == 1
    ch = get_client()
    assert await hygiene._suite_rows_left(ch, org, ns, resume=False) == 1
    assert await hygiene._suite_rows_left(ch, org, ns, resume=True) == 0
    assert await _pg_count(stores, "loom.suite_revisions", org, ns) == 0
    assert await hygiene._suite_rows_left(ch, org, ns, resume=False) == 0


async def test_an_orgs_deletion_takes_its_suite_rows_batch_by_batch(
    stores: Any, scope: tuple[str, str]
) -> None:
    from server.erasure.store import org_scope

    org, ns = scope
    await _publish(org, ns, 0, "a")
    await _submit(org, ns, "a" * 64)
    await _submit(org, ns, "b" * 64)
    await _add_draft(org, ns, "Is a refund due after 30 days?")
    await _add_draft(org, ns, "Is a refund due after 60 days?")
    await stores.execute(
        "INSERT INTO loom.suite_sends (org, namespace, token, until) "
        "VALUES ($1, $2, $3, clock_timestamp())",
        org,
        ns,
        uuid.uuid4(),
    )
    held = {t: n for t, n in (await org_scope.pg_counts(org)).items() if "suite_" in t}
    assert held == {
        "pg:loom.suite_revisions": 1,
        "pg:loom.suite_result_sets": 2,
        "pg:loom.suite_drafts": 2,
        "pg:loom.suite_sends": 1,
    }
    # One row a batch, so each batch after the first starts past the last key.
    for batch in (b for b in org_scope.PG_ORG_BATCHES if f"pg:{b.table}" in held):
        n, _, after = await org_scope.delete_pg_batch(stores, org, batch, None, 1)
        while n:
            n, _, after = await org_scope.delete_pg_batch(stores, org, batch, after, 1)
    assert not [t for t in await org_scope.pg_counts(org) if "suite_" in t]
