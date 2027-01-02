"""A failed merge is a health failure.

When every merge on a table fails (for example on a skip index the server
cannot build), parts pile to the insert limit and every INSERT is refused,
while a part count alone only says "warn". The check reads system.part_log
for failed merges and fails
on them, on a partition within 10 % of parts_to_throw_insert, which ClickHouse
applies to each partition, or on a table within 10 % of max_parts_in_total, which it
applies to all of a table's partitions, naming the repair
(exclude_materialize_skip_indexes_on_merge).
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from server.insights.api.models_ops import OpsHealthCheck, OpsHealthInput
from server.insights.app import ops as ops_mod
from server.settings import settings


class _CH:
    """Answers `query_all` / `query_one` by a marker in the SQL; unknown SQL
    is an empty answer, so the other health checks stay quiet. `limits` is each table's
    max_parts_in_total as ClickHouse reads it; a table it leaves out is unread."""

    def __init__(
        self,
        parts: list[dict[str, Any]],
        failed: list[dict[str, Any]] | Exception,
        limits: dict[str, int] | None = None,
    ):
        self.parts = parts
        self.failed = failed
        self.limits = limits or {}
        self.sqls: list[str] = []
        self.limits_asked: list[str] = []

    async def query_all(self, sql: str, params: dict[str, Any] | None = None):
        self.sqls.append(sql)
        if "FROM system.part_log" in sql:
            if isinstance(self.failed, Exception):
                raise self.failed
            return list(self.failed)
        if "FROM system.parts" in sql:
            return list(self.parts)
        return []

    async def query_one(self, sql: str, params: dict[str, Any] | None = None):
        self.sqls.append(sql)
        if "system.merge_tree_settings" in sql:
            table = (params or {})["table"]
            self.limits_asked.append(table)
            if table in self.limits:
                plain = self.limits[table]
                return {"table": table, "engine": "MergeTree", "own": "", "plain": plain}
        return None


def _parts_check(monkeypatch: pytest.MonkeyPatch, ch: _CH) -> Any:
    import server.core.ch as _ch
    from server.core.vectors.index import budget

    monkeypatch.setattr(_ch, "get_client", lambda: ch)
    monkeypatch.setattr(budget, "_MAX_PARTS", {})  # no limit kept from another case
    # With auth off the caller reads each table's rows (test_ops_health_deployment_figures).
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: False)
    out = asyncio.run(ops_mod.handle_ops_health(OpsHealthInput(org="o")))
    return next(c for c in out.checks if c.name == "clickhouse_parts")


_FAILURE = {
    "table": "memory_embeddings",
    "failures": 33203,
    "error_code": 49,
    "merge_reason": "TTLDropMerge",
    "last_failure": "2026-09-20 09:43:12",
}


def test_failed_merges_fail_the_check_and_name_the_error_code_and_the_repair(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ch = _CH(
        parts=[
            {
                "table": "memory_embeddings",
                "partition_parts": 3001,
                "parts": 3001,
                "rows": 2_750_023,
            }
        ],
        failed=[_FAILURE],
    )
    c = _parts_check(monkeypatch, ch)
    assert c.status == "fail"
    assert "33203 failed merges on loom.memory_embeddings" in c.detail
    # The merge's exception text stays in system.part_log, where the repair points.
    assert c.detail.endswith("(error code 49)")
    assert "any(exception)" not in next(q for q in ch.sqls if "system.part_log" in q)
    assert "exclude_materialize_skip_indexes_on_merge" in c.repair
    assert c.data["failed_merges"] == [_FAILURE]
    # The part_log read is bounded to the last quarter hour and to merges.
    sql = next(q for q in ch.sqls if "system.part_log" in q)
    assert (
        "INTERVAL 15 MINUTE" in sql and "event_type = 'MergeParts'" in sql and "error != 0" in sql
    )
    assert "merge_reason" in sql


def test_a_table_near_the_insert_limit_fails_even_when_merges_are_clean(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    c = _parts_check(
        monkeypatch,
        _CH(
            parts=[
                {"table": "memory_embeddings", "partition_parts": 2700, "parts": 2700, "rows": 1}
            ],
            failed=[],
        ),
    )
    assert c.status == "fail"
    assert "2700 active parts" in c.detail and "3000" in c.detail
    assert ops_mod.PARTS_FAIL_AT == 2700


def test_half_way_to_the_limit_without_failures_is_a_warning(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    c = _parts_check(
        monkeypatch,
        _CH(
            parts=[{"table": "otel_traces", "partition_parts": 1600, "parts": 1600, "rows": 1}],
            failed=[],
        ),
    )
    assert c.status == "warn"
    assert "max active parts in one partition of a loom table = 1600" in c.detail
    assert "batching" in c.repair and "part_log" in c.repair
    assert ops_mod.PARTS_WARN_AT == 1500
    # Below half-way is ordinary.
    c = _parts_check(
        monkeypatch,
        _CH(
            parts=[{"table": "otel_traces", "partition_parts": 1200, "parts": 1200, "rows": 1}],
            failed=[],
        ),
    )
    assert c.status == "ok"


def test_the_insert_limit_is_judged_per_partition(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when a table partitioned by namespace, with a part in each of thousands of
    partitions and none near the limit, reads as inserts refused: ClickHouse applies
    parts_to_throw_insert to each partition, so the check compares the fullest one."""
    many = {"table": "chunk_vectors", "partition_parts": 2, "parts": 2_900, "rows": 1}
    ch = _CH(parts=[many], failed=[])
    c = _parts_check(monkeypatch, ch)
    assert c.status == "ok" and c.repair == ""
    assert c.detail == (
        "max active parts in one partition of a loom table = 2 (loom.chunk_vectors), "
        "in one table = 2900 (loom.chunk_vectors, inserts refused at 100000)"
    )
    sql = next(q for q in ch.sqls if "FROM system.parts" in q and "part_log" not in q)
    assert "GROUP BY table, partition_id" in sql and "max(n) AS partition_parts" in sql
    full = {"table": "chunk_vectors", "partition_parts": 2_750, "parts": 2_900, "rows": 1}
    c = _parts_check(monkeypatch, _CH(parts=[full], failed=[]))
    assert c.status == "fail"
    assert c.detail == (
        "loom.chunk_vectors has 2750 active parts in one partition (inserts refused at 3000)"
    )


def _spread(parts: int) -> dict[str, Any]:
    """`chunk_vectors` with `parts` active parts, one in each partition."""
    return {"table": "chunk_vectors", "partition_parts": 1, "parts": parts, "rows": 1}


_FULLEST = {"table": "memory", "partition_parts": 40, "parts": 40, "rows": 1}


def test_the_insert_limit_of_a_table_is_judged_on_its_parts_in_all(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a table near max_parts_in_total, which ClickHouse applies to all of a
    table's partitions, reads as quiet because no one partition is near
    parts_to_throw_insert, or when the check judges only the table listed first (the one
    with the fullest partition), lists a caller more than 20 tables, or names neither table
    in a warning."""
    quiet = [{"table": f"t{i:02}", "partition_parts": 1, "parts": 1, "rows": 1} for i in range(30)]
    limits = {"chunk_vectors": 100_000}

    ch = _CH(parts=[_FULLEST, *quiet, _spread(90_000)], failed=[], limits=limits)
    c = _parts_check(monkeypatch, ch)
    assert c.status == "fail" and "TOO_MANY_PARTS" in c.repair
    assert (
        c.detail == "loom.chunk_vectors has 90000 active parts in all (inserts refused at 100000)"
    )
    assert ch.limits_asked == ["chunk_vectors"]
    assert [t["table"] for t in c.data["top_tables"]] == [
        "memory",
        *[f"t{i:02}" for i in range(19)],
    ]
    sql = next(q for q in ch.sqls if "FROM system.parts" in q and "part_log" not in q)
    assert "sum(n) AS parts" in sql and "LIMIT 1000" in sql
    c = _parts_check(monkeypatch, _CH(parts=[_FULLEST, _spread(50_000)], failed=[], limits=limits))
    assert c.status == "warn"
    assert c.detail == (
        "max active parts in one partition of a loom table = 40 (loom.memory), "
        "in one table = 50000 (loom.chunk_vectors, inserts refused at 100000)"
    )
    assert c.repair.startswith("half-way to max_parts_in_total (100000)")
    c = _parts_check(monkeypatch, _CH(parts=[_FULLEST, _spread(49_999)], failed=[], limits=limits))
    assert c.status == "ok" and c.repair == ""


def test_a_table_is_judged_against_the_limit_clickhouse_applies_to_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the check judges a table by ClickHouse's default max_parts_in_total where
    the server's configuration lowers it (inserts refused while the check reads `ok`), when
    a table held to no limit fails, or when a limit it cannot read stops the check from
    judging the table at the default."""
    lowered = {"chunk_vectors": 20_000}
    c = _parts_check(monkeypatch, _CH(parts=[_FULLEST, _spread(18_000)], failed=[], limits=lowered))
    assert c.status == "fail"
    assert c.detail == "loom.chunk_vectors has 18000 active parts in all (inserts refused at 20000)"
    c = _parts_check(monkeypatch, _CH(parts=[_FULLEST, _spread(10_000)], failed=[], limits=lowered))
    assert c.status == "warn" and c.repair.startswith("half-way to max_parts_in_total (20000)")
    unlimited = {"chunk_vectors": 0}
    c = _parts_check(
        monkeypatch, _CH(parts=[_FULLEST, _spread(900_000)], failed=[], limits=unlimited)
    )
    assert c.status == "ok"
    assert c.detail.endswith("in one table = 900000 (loom.chunk_vectors, no max_parts_in_total)")
    unread = _CH(parts=[_FULLEST, _spread(90_000)], failed=[])
    c = _parts_check(monkeypatch, unread)
    assert unread.limits_asked == ["chunk_vectors"]
    assert c.status == "fail" and c.detail.endswith("(inserts refused at 100000)")


def test_a_quiet_store_is_ok(monkeypatch: pytest.MonkeyPatch) -> None:
    c = _parts_check(
        monkeypatch,
        _CH(parts=[{"table": "memory", "partition_parts": 25, "parts": 25, "rows": 1}], failed=[]),
    )
    assert c.status == "ok" and c.repair == "" and c.data["failed_merges"] == []


def test_a_fresh_server_without_part_log_is_not_a_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    # system.part_log appears after the first flush; UNKNOWN_TABLE (60) until then.
    absent = RuntimeError(
        "Code: 60. DB::Exception: Unknown table expression identifier 'system.part_log'"
    )
    c = _parts_check(
        monkeypatch,
        _CH(
            parts=[{"table": "memory", "partition_parts": 25, "parts": 25, "rows": 1}],
            failed=absent,
        ),
    )
    assert c.status == "ok" and c.data["failed_merges"] == []
    assert c.data["part_log"] == "absent: RuntimeError"  # the driver's text is logged
    # …and the parts thresholds still apply without it.
    c = _parts_check(
        monkeypatch,
        _CH(
            parts=[{"table": "memory", "partition_parts": 2800, "parts": 2800, "rows": 1}],
            failed=absent,
        ),
    )
    assert c.status == "fail" and "2800 active parts" in c.detail


def test_an_org_admin_reads_each_workers_error_kind_and_a_probes_kind(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The worker registry is the process's, every org's passes in it, and a probe's
    error can carry a statement: `ops.health` shows kinds; the text is logged."""
    import server.core.ch as _ch
    from server.insights.store import ops as ops_store
    from server.workers.status import get_registry, record_pass

    text = "Code: 210. Connection refused (ch-internal-7:9440) SELECT count() FROM loom.memory"

    async def _stubs(org, namespace=None, *, ch=None):
        raise RuntimeError(text)

    monkeypatch.setattr(ops_store, "embedding_stub_count", _stubs)
    monkeypatch.setattr(_ch, "get_client", lambda: _CH(parts=[], failed=[]))
    # With auth off the install's caller reads the org whole, so the org's counts are read.
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: False)
    try:
        with pytest.raises(RuntimeError), record_pass("w_ops_health"):
            raise RuntimeError(text)
        with record_pass("w_ops_outcome") as rec:
            rec.outcome = {"rows": 3, "partial": False, "stopped": f"other-org/ns: {text}"}
        out = asyncio.run(ops_mod.handle_ops_health(OpsHealthInput(org="o")))
    finally:
        get_registry().reset()
    row = out.worker_status["w_ops_health"]
    assert "last_error" not in row and row["last_error_kind"] == "RuntimeError"
    # An outcome's strings can name another org or carry text: its numbers remain.
    assert out.worker_status["w_ops_outcome"]["last_outcome"] == {"rows": 3, "partial": False}
    stubs = next(c for c in out.checks if c.name == "embedding_stubs")
    assert stubs.status == "fail" and stubs.detail == "RuntimeError"
    assert text not in out.model_dump_json()


@pytest.mark.parametrize(("read", "overall"), [("not_permitted", "ok"), ("unread", "warn")])
def test_a_count_left_out_grades_the_answer_only_when_the_reach_was_not_read(
    monkeypatch: pytest.MonkeyPatch, read: str, overall: str
) -> None:
    """A caller that may not read the whole org gets the three counts as not counted, and
    its own reach leaves `overall` alone; one whose reach could not be read gets a warning."""
    import server.core.ch as _ch

    async def org_whole_read(org: str) -> tuple[str, str]:
        return read, ""

    async def no_gaps(ch: Any, **_served: Any) -> list[Any]:
        return []

    async def backed_up(ch: Any) -> OpsHealthCheck:
        return OpsHealthCheck(name="backups", status="ok", detail="")

    monkeypatch.setattr(ops_mod, "org_whole_read", org_whole_read)
    monkeypatch.setattr(ops_mod, "session_search_checks", no_gaps)
    monkeypatch.setattr(ops_mod, "_backups_check", backed_up)
    monkeypatch.setattr(_ch, "get_client", lambda: _CH(parts=[], failed=[]))
    out = asyncio.run(ops_mod.handle_ops_health(OpsHealthInput(org="o")))
    left_out = [(c.name, c.status, c.data) for c in out.checks if "read" in c.data]
    names = ["embedding_stubs", "op_mix", "procedure_plane"]
    assert left_out == [(name, "warn", {"read": read}) for name in names]
    assert out.overall == overall


@pytest.mark.parametrize(("provider", "failed"), [("openai", True), ("none", False)])
def test_a_worker_held_for_an_llm_is_no_failed_worker(
    monkeypatch: pytest.MonkeyPatch, provider: str, failed: bool
) -> None:
    """A reset to an environment that sets LOOM_LLM_PROVIDER=none holds a `needs_llm`
    worker at once, and the streak its last passes left in this process's registry stays
    there, since it runs no pass that could end it. The `workers` check leaves it out, as
    `ops.incidents` does; its row is still served."""
    import server.core.ch as _ch
    from server.workers.status import get_registry

    async def no_gaps(ch: Any, **_served: Any) -> list[Any]:
        return []

    monkeypatch.setattr(ops_mod, "session_search_checks", no_gaps)
    monkeypatch.setattr(_ch, "get_client", lambda: _CH(parts=[], failed=[]))
    monkeypatch.setattr(settings, "llm_provider", provider)
    monkeypatch.setattr(settings, "llm_model", "gpt-6-luna" if provider == "openai" else "")
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: False)
    registry = get_registry()
    registry.reset()
    try:
        for name in ("structured_profile", "embedding_worker"):
            registry.record_failure(name, duration_ms=5, exc=RuntimeError("rate limited"))
        out = asyncio.run(ops_mod.handle_ops_health(OpsHealthInput(org="o")))
    finally:
        registry.reset()
    workers = next(c for c in out.checks if c.name == "workers")
    expected = [*(["structured_profile"] if failed else []), "embedding_worker"]
    assert (workers.status, workers.data) == ("warn", {"failed_workers": expected})
    assert out.worker_status["structured_profile"]["consecutive_failures"] == 1
