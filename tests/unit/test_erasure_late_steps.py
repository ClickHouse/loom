"""The saga steps that run after the memory steps.
Statement shapes through a stub client — keyed on (org, namespace) with the
list form under a namespace_list saga, the user axis where the table has
one, no FINAL on a plain MergeTree. CH-free; the learnings queue's step runs on
clickhouse-local in test_erasure_learnings_step.py."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from typing import Any

import pytest

from server.erasure.app import saga_steps
from server.erasure.store import census as erasure_census
from server.erasure.store import mutations as erasure_mutations
from server.erasure.store import predicates
from server.erasure.store import steps_ledgers as ledger_steps
from tests.unit.definition_queue_fake import install


class _StubCH:
    def __init__(self, count: int = 1) -> None:
        self.count = count
        self.counts: list[tuple[str, dict[str, Any]]] = []
        self.commands: list[tuple[str, dict[str, Any]]] = []

    async def query_one(self, sql, params=None):
        self.counts.append((sql, params or {}))
        # count=0 also stands for "no Keeper": the claims table is absent.
        return {"n": self.count, "engine": "KeeperMap" if self.count else ""}

    async def execute(self, sql, params=None):
        self.commands.append((sql, params or {}))

    async def query_all(self, sql, params=None):
        return [{"mutation_id": "m", "is_done": 1, "parts_to_do": 0, "latest_fail_reason": ""}]


def _tables(ch: _StubCH) -> list[str]:
    return [
        sql.split("ALTER TABLE")[1].split()[0] for sql, _ in ch.commands if "ALTER TABLE" in sql
    ]


def test_conversations_step_tombstones_three_tables() -> None:
    ch = _StubCH()
    n = asyncio.run(ledger_steps.tombstone_conversations_by_namespace("o", ["a", "b"], ch=ch))
    assert n == 3
    assert _tables(ch) == [
        "loom.conversations",
        "loom.conversation_threads",
        "loom.conversation_embeddings",
    ]
    by_table = {sql.split("FROM ")[1].split()[0]: sql for sql, _ in ch.counts}
    assert " FINAL" not in by_table["loom.conversations"]  # plain MergeTree: FINAL is code 181
    assert " FINAL" in by_table["loom.conversation_threads"]
    for sql, params in ch.commands:
        assert "namespace IN {ns:Array(String)}" in sql and params["ns"] == ["a", "b"]
    assert all("UPDATE tombstoned_at" in sql for sql, _ in ch.commands)


def test_conversations_user_scope_uses_the_user_column() -> None:
    ch = _StubCH()
    asyncio.run(ledger_steps.tombstone_conversations_by_user("o", "alice", ch=ch))
    assert len(ch.commands) == 3
    for sql, params in ch.commands:
        assert "user_id = {uid:String}" in sql and params["uid"] == "alice"


def test_query_history_registration_leaves_with_its_namespace(monkeypatch) -> None:
    install(monkeypatch)
    ch = _StubCH()
    count = asyncio.run(ledger_steps.delete_query_history_by_namespace("o", ["a", "b"], ch=ch))
    assert count == 1
    [(sql, params)] = ch.commands
    assert "loom.query_history_sources" in sql
    assert "org = {org:String}" in sql and params["org"] == "o"
    assert "namespace IN {ns:Array(String)}" in sql and params["ns"] == ["a", "b"]


@pytest.mark.parametrize(
    ("fn", "tables"),
    [
        (ledger_steps.delete_search_trace_log_by_namespace, ["loom.search_trace_log"]),
        (ledger_steps.delete_memory_exposures_by_namespace, ["loom.memory_exposures"]),
        (
            ledger_steps.delete_code_search_trace_by_namespace,
            ["loom.code_search_trace", "loom.code_search_outcome"],
        ),
        (ledger_steps.delete_events_by_namespace, ["loom.events"]),
        (ledger_steps.delete_memory_drops_by_namespace, ["loom.memory_drops"]),
        (
            ledger_steps.delete_learnings_queue_by_namespace,
            ["loom.learnings_supporters", "loom.learnings_queue"],
        ),
        (ledger_steps.delete_namespace_guides_by_namespace, ["loom.namespace_guides"]),
        (ledger_steps.delete_consolidation_runs_by_namespace, ["loom.consolidation_runs"]),
        (ledger_steps.delete_projection_failures_by_namespace, ["loom.memory_projection_failures"]),
    ],
)
def test_delete_steps_are_keyed_alter_deletes_over_the_namespace_list(
    fn, tables, monkeypatch
) -> None:
    if fn is ledger_steps.delete_learnings_queue_by_namespace:
        install(monkeypatch)
    ch = _StubCH(count=3)
    n = asyncio.run(fn("o", ["a", "b"], ch=ch))
    assert n == 3 * len(tables)
    assert _tables(ch) == tables
    for sql, params in ch.commands:
        assert "DELETE" in sql and "UPDATE" not in sql
        assert "(org = {org:String} AND namespace IN {ns:Array(String)})" in sql
        assert params["ns"] == ["a", "b"]
    for sql, _ in ch.counts:
        assert " FINAL" not in sql  # none of these carries a live predicate


def test_the_agent_runs_step_drops_the_runs_claims_too() -> None:
    ch = _StubCH(count=3)
    assert asyncio.run(ledger_steps.delete_agent_runs_by_namespace("o", ["a", "b"], ch=ch)) == 3
    assert _tables(ch) == ["loom.agent_run_claims", "loom.agent_runs"]
    assert "namespace IN {ns:Array(String)}" in ch.commands[0][0]
    assert ch.commands[0][1] == {"org": "o", "ns": ["a", "b"]}
    ch = _StubCH()
    asyncio.run(ledger_steps.delete_agent_runs_by_namespace("o", "a", ch=ch))
    assert "namespace IN {ns:Array(String)}" in ch.commands[0][0]
    assert ch.commands[0][1] == {"org": "o", "ns": ["a"]}
    ch = _StubCH()
    asyncio.run(ledger_steps.delete_agent_runs_by_user("o", "alice", ch=ch))
    assert _tables(ch) == ["loom.agent_run_claims", "loom.agent_runs"]
    assert all("user_id = {uid:String}" in sql for sql, _ in ch.commands)


def test_curation_step_tombstones_three_tables() -> None:
    ch = _StubCH()
    asyncio.run(ledger_steps.tombstone_curation_by_namespace("o", "ns", ch=ch))
    assert _tables(ch) == [
        "loom.operator_edges",
        "loom.conflict_allowlist",
        "loom.memory_categories",
    ]
    assert all("UPDATE tombstoned_at" in sql for sql, _ in ch.commands)


def test_context_blobs_are_tombstoned_in_both_scopes() -> None:
    ch = _StubCH()
    asyncio.run(ledger_steps.tombstone_context_blobs_by_namespace("o", "ns", ch=ch))
    asyncio.run(ledger_steps.tombstone_context_blobs_by_user("o", "alice", ch=ch))
    assert _tables(ch) == ["loom.context_blobs", "loom.context_blobs"]
    assert (
        "namespace = {ns:String}" in ch.commands[0][0]
        and "user_id = {uid:String}" in ch.commands[1][0]
    )


def test_user_scope_delete_steps_skip_the_tables_without_a_user_axis() -> None:
    ch = _StubCH()
    asyncio.run(ledger_steps.delete_code_search_trace_by_user("o", "alice", ch=ch))
    assert _tables(ch) == ["loom.code_search_trace"]  # code_search_outcome has no user_id
    for fn in (
        ledger_steps.delete_memory_exposures_by_user,
        ledger_steps.delete_events_by_user,
        ledger_steps.delete_consolidation_runs_by_user,
    ):
        ch = _StubCH()
        asyncio.run(fn("o", "alice", ch=ch))
        assert len(ch.commands) == 1 and "user_id = {uid:String}" in ch.commands[0][0]


def test_a_users_read_receipts_are_the_reads_they_made_under_any_spelling() -> None:
    """As the end user the read ran as, or as the token's subject. The step deletes every
    one it finds; the census counts the same readers."""
    ch = _StubCH(count=2)
    spellings = ["alice", "alice@example.com"]
    n = asyncio.run(ledger_steps.delete_read_receipts_by_user("o", spellings, ch=ch))
    assert n == 2
    [(sql, params)] = ch.commands
    assert sql.lstrip().startswith("DELETE FROM loom.read_receipts")
    assert predicates.RECEIPT_READER in sql and "recorded_at" not in sql
    assert "lowerUTF8(user_id)" in sql and "lowerUTF8(actor)" in sql
    assert (params["org"], params["spellings"]) == ("o", spellings)
    [row] = [s for s in erasure_census._CENSUS if s.table == "loom.read_receipts"]
    assert row.user_pred == predicates.RECEIPT_READER_UP_TO
    assert predicates.RECEIPT_READER in predicates.RECEIPT_READER_UP_TO
    assert (row.ns_step, row.user_step) == ("read_receipts.delete", "read_receipts.delete")


def test_a_users_census_counts_the_receipts_up_to_the_second_the_erasure_was_recorded_in(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A user who asked to be erased keeps reading, and each read writes a receipt: the
    census counts up to the second the erasure was recorded in, so those are not residue.
    That second counts: a read answered earlier in it came before the erasure."""

    async def no_copies(*args: Any, **kwargs: Any) -> dict[str, int]:
        return {}

    monkeypatch.setattr(erasure_census, "copy_residue", no_copies)
    recorded = datetime(2026, 3, 4, 5, 6, 7, 890000, tzinfo=UTC)

    def receipts_count() -> tuple[str, dict[str, Any]]:
        ch = _StubCH(count=0)
        asyncio.run(
            erasure_census.table_residue("o", "user_id", "alice", ch=ch, spellings=["alice"])
        )
        [(sql, params)] = [c for c in ch.counts if "loom.read_receipts" in c[0]]
        return sql, params

    with erasure_mutations.recorded_scope(recorded):
        sql, params = receipts_count()
    assert "ts <= {recorded_at:DateTime}" in sql and predicates.RECEIPT_READER in sql
    # Naive UTC to the second, as the column holds `ts`.
    assert params["recorded_at"] == datetime(2026, 3, 4, 5, 6, 7)
    # Outside an erasure the count runs up to now.
    monkeypatch.setattr(erasure_mutations, "_now_naive", lambda: datetime(2026, 3, 9, 1, 2, 3, 9))
    assert receipts_count()[1]["recorded_at"] == datetime(2026, 3, 9, 1, 2, 3)
    # A namespace's census counts every receipt under it, whenever it was written.
    ch = _StubCH(count=0)
    asyncio.run(erasure_census.table_residue("o", "namespace", "n", ch=ch))
    [(sql, params)] = [c for c in ch.counts if "loom.read_receipts" in c[0]]
    assert "recorded_at" not in sql and "recorded_at" not in params


class _DeadlineCH(_StubCH):
    """A stub that finds no row and keeps the deadline each table's count was sent under."""

    def __init__(self) -> None:
        super().__init__(count=0)
        self.deadlines: dict[str, float] = {}

    async def query_one(self, sql, params=None):
        from server.core.ch import class_timeout_s

        self.deadlines[sql.split("FROM ")[1].split()[0]] = class_timeout_s("read")
        return await super().query_one(sql, params)


def test_a_users_receipt_counts_run_under_the_ddl_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The sort key does not order a reader's rows, so the user step's count and the user
    census's read every receipt of the org: they take the DDL class's deadline, where the
    read deadline would fail the erasure of a large org."""
    from server.settings import settings

    async def no_copies(*args: Any, **kwargs: Any) -> dict[str, int]:
        return {}

    def deadlines(run: Any, *args: Any, **kwargs: Any) -> dict[str, float]:
        ch = _DeadlineCH()
        asyncio.run(run(*args, ch=ch, **kwargs))
        return ch.deadlines

    def by_user() -> tuple[float, set[float]]:
        step = deadlines(ledger_steps.delete_read_receipts_by_user, "o", ["alice"])
        census = deadlines(
            erasure_census.table_residue, "o", "user_id", "alice", spellings=["alice"]
        )
        assert set(step) == {"loom.read_receipts"} and "loom.read_receipts" in census
        return step["loom.read_receipts"], set(census.values())

    monkeypatch.setattr(erasure_census, "copy_residue", no_copies)
    monkeypatch.setattr(settings, "ch_timeout_read_s", 30.0)
    monkeypatch.setattr(settings, "ch_timeout_ddl_s", 300.0)
    assert by_user() == (300.0, {300.0})
    # A namespace's counts are keyed by the namespace and keep the read deadline.
    step = deadlines(ledger_steps.delete_read_receipts_by_namespace, "o", "n")
    census = deadlines(erasure_census.table_residue, "o", "namespace", "n")
    assert step == {"loom.read_receipts": 30.0} and set(census.values()) == {30.0}
    # With the DDL deadline off the scope sets nothing, and the read deadline stands.
    monkeypatch.setattr(settings, "ch_timeout_ddl_s", 0.0)
    assert by_user() == (30.0, {30.0})


def test_a_namespaces_read_receipts_leave_by_a_lightweight_delete_in_every_mode() -> None:
    """A namespace's receipts sit in every monthly part, so a mutation would rewrite the
    whole table: the step masks the rows instead, with or without a purge."""
    ch = _StubCH(count=3)
    assert asyncio.run(ledger_steps.delete_read_receipts_by_namespace("o", ["a", "b"], ch=ch)) == 3
    [(sql, params)] = ch.commands
    assert sql.lstrip().startswith("DELETE FROM loom.read_receipts")
    assert "(org = {org:String} AND namespace IN {ns:Array(String)})" in sql
    assert (params["org"], params["ns"]) == ("o", ["a", "b"])
    assert all(" FINAL" not in count for count, _ in ch.counts)  # a plain MergeTree
    assert "loom.read_receipts" in erasure_mutations.LIGHTWEIGHT_PURGE_TABLES


def test_a_purge_turns_the_conversation_tombstones_into_deletes() -> None:
    ch = _StubCH()
    with erasure_mutations.purge_scope(True):
        asyncio.run(ledger_steps.tombstone_conversations_by_namespace("o", ["a"], ch=ch))
    assert all("DELETE" in sql and "tombstoned_at IS NULL" not in sql for sql, _ in ch.commands)
    # conversation_embeddings is on the lightweight list: DELETE FROM, not ALTER
    lw = [sql for sql, _ in ch.commands if sql.lstrip().startswith("DELETE FROM")]
    assert len(lw) == 1 and "loom.conversation_embeddings" in lw[0]


def test_the_sagas_run_every_late_step_in_the_scope_that_owns_it() -> None:
    ns_steps = {name for name, _ in saga_steps._LATE_STEPS_NS}
    user_steps = {name for name, _ in saga_steps._LATE_STEPS_USER}
    owners_ns = set(erasure_census.step_owners("namespace"))
    owners_user = set(erasure_census.step_owners("user_id"))
    assert ns_steps <= owners_ns, ns_steps - owners_ns
    assert user_steps <= owners_user, user_steps - owners_user
    assert user_steps <= ns_steps
    # every census row is owned by a saga step in the scope it is counted in
    for sub in erasure_census._CENSUS:
        if sub.ns_step in ns_steps:
            assert sub.table in erasure_census.census_tables("namespace")
            assert (sub.user_step is not None) == (
                sub.table in erasure_census.census_tables("user_id")
            )
