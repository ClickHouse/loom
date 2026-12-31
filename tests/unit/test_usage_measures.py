"""cost.summary's measures. Storage apportions each part's bytes on disk to the
namespaces by their share of its rows, so a part's namespaces sum to its bytes; compute
sums the query-log CPU of the statements tagged with the operation and request id of a
summary's row, a call once in each row it falls in and once in the total; index memory
is the ready graphs' bytes. Storage and index memory go on rows grouped by namespace or
on the ungrouped row; compute goes on every row. A price turns what a row holds into an
estimate. The statements run on clickhouse-local against the production table
definitions."""

from __future__ import annotations

import asyncio
import json
import uuid
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from clickhouse_connect.driver.binding import format_bind_value
from clickhouse_connect.driver.external import ExternalData

from server.auth import context as auth_context
from server.core import ch as ch_module
from server.core import pg, pg_groups, pg_registry, replicas, request_work
from server.core.ch_params import FIELD_BYTES
from server.core.event_source import STORE_PARTS_WITHHELD
from server.core.retention_stamps import FOREVER_DAYS
from server.core.vectors.index import budget, pg_state
from server.core.vectors.index import build as index_build
from server.core.vectors.index import domain as vi
from server.core.vectors.index import state as index_state
from server.core.vectors.index.domain import IndexState
from server.identity.app import registration
from server.identity.store import retention as retention_store
from server.insights.api.models_cost import CostSummaryInput
from server.insights.app import cost as cost_app
from server.insights.domain.usage_measures import (
    GIB,
    Prices,
    estimated_cost,
    ledger_kept_from,
    merge_measures,
)
from server.insights.store import cost as cost_store
from server.insights.store import usage_measures
from server.knowledge.app.vector_index_build import DOCUMENTS
from server.knowledge.domain import mining
from server.knowledge.store import decision_mining as mining_store
from server.knowledge.store import sources as sources_store
from server.memory.app.vector_index_build import MEMORY
from server.observability.cost_accumulator import _Accumulator
from server.settings import settings
from server.storage import retention_state
from server.transport.http import server_timing_header
from tests.fixtures.ledger_rows import event_row, insert_sql
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, LocalCH, ddl

NOW = datetime.now(UTC)
TODAY = NOW.date()
ALICE, BOB, CAROL = "alice@example.com", "bob@example.com", "carol@example.com"
SOURCE_ID = "5f0c1d2e-0000-4000-8000-000000000001"
TURN_ID = "st_" + "b" * 32

sql_test = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

NO_PRICES = Prices(None, None, None)
LIMIT = cost_store.SUMMARY_LIMIT


def test_no_price_answers_no_estimate() -> None:
    assert (
        estimated_cost(storage_bytes=GIB, index_bytes=GIB, cpu_s=10.0, days=30, prices=NO_PRICES)
        is None
    )


def test_a_row_holding_no_priced_measure_answers_no_estimate() -> None:
    storage_only = Prices(storage_gib_month=0.25, index_memory_gib_month=None, cpu_s=None)
    # A row grouped by bot holds compute alone; the storage price does not apply to it.
    assert (
        estimated_cost(storage_bytes=None, index_bytes=None, cpu_s=2.0, days=7, prices=storage_only)
        is None
    )
    # A size of zero is held, and priced at zero.
    assert (
        estimated_cost(storage_bytes=0, index_bytes=None, cpu_s=2.0, days=7, prices=storage_only)
        == 0.0
    )


def test_sizes_are_priced_per_gib_month_over_the_window_and_cpu_per_second() -> None:
    prices = Prices(storage_gib_month=0.5, index_memory_gib_month=4.0, cpu_s=0.001)
    # 2 GiB stored and 1 GiB of index held for 15 days, half a month, and 100 CPU seconds.
    cost = estimated_cost(
        storage_bytes=2 * GIB, index_bytes=GIB, cpu_s=100.0, days=15, prices=prices
    )
    assert cost == pytest.approx(2 * 0.5 * 0.5 + 1 * 4.0 * 0.5 + 100 * 0.001)
    # A measure without a price, or not read, adds nothing.
    only_cpu = Prices(storage_gib_month=None, index_memory_gib_month=None, cpu_s=0.01)
    assert (
        estimated_cost(storage_bytes=GIB, index_bytes=None, cpu_s=3.0, days=30, prices=only_cpu)
        == 0.03
    )
    assert (
        estimated_cost(storage_bytes=None, index_bytes=None, cpu_s=None, days=7, prices=prices)
        is None
    )


def _row(**dims: Any) -> dict[str, Any]:
    return {
        **dims,
        "ops": 1,
        "errors": 0,
        "tokens": 0,
        "embed_tokens": 0,
        "cost_usd": 0.1,
        "lat_q": [],
    }


def test_by_namespace_each_row_holds_its_sizes_and_a_namespace_with_no_calls_gains_a_row() -> None:
    rows = merge_measures(
        [_row(namespace="team-a")],
        ["namespace"],
        storage={"team-a": 300, "team-b": 100},
        index={"team-b": 50},
        compute=[{"namespace": "team-a", "compute_cpu_s": 1.23456789}],
        limit=LIMIT,
    )
    by_ns = {r["namespace"]: r for r in rows}
    assert {
        ns: (r["storage_bytes"], r["index_memory_bytes"], r["compute_cpu_s"])
        for ns, r in by_ns.items()
    } == {
        "team-a": (300, 0, 1.234568),
        "team-b": (100, 50, 0.0),
    }
    assert (by_ns["team-b"]["ops"], by_ns["team-b"]["cost_usd"]) == (0, 0.0)


def test_the_ungrouped_row_holds_the_scopes_sums_and_other_rows_only_compute() -> None:
    (whole,) = merge_measures(
        [],
        [],
        storage={"team-a": 300, "team-b": 100},
        index={"team-a": 7},
        compute=None,
        limit=LIMIT,
    )
    assert (whole["storage_bytes"], whole["index_memory_bytes"], whole["ops"]) == (400, 7, 0)
    assert "compute_cpu_s" not in whole
    by_bot = merge_measures(
        [_row(bot="triage-bot"), _row(bot="")],
        ["bot"],
        storage={"team-a": 300},
        index=None,
        compute=[{"bot": "triage-bot", "compute_cpu_s": 2.5}],
        limit=LIMIT,
    )
    assert [(r["bot"], r.get("storage_bytes"), r["compute_cpu_s"]) for r in by_bot] == [
        ("triage-bot", None, 2.5),
        ("", None, 0.0),
    ]


def test_namespaces_with_no_calls_fill_the_answer_up_to_its_limit_the_largest_first() -> None:
    sized = {"team-a": 300, "team-b": 100, "team-c": 200, "team-d": 200}
    rows = merge_measures(
        [_row(namespace="team-a")], ["namespace"], storage=sized, index=None, compute=None, limit=3
    )
    assert [(r["namespace"], r["ops"], r["storage_bytes"]) for r in rows] == [
        ("team-a", 1, 300),
        ("team-c", 0, 200),
        ("team-d", 0, 200),
    ]
    # A summary cut at the limit gains none: a namespace past the cut may have made calls.
    cut = merge_measures(
        [_row(namespace="team-a"), _row(namespace="team-b")],
        ["namespace"],
        storage=sized,
        index=None,
        compute=None,
        limit=2,
    )
    assert [r["namespace"] for r in cut] == ["team-a", "team-b"]


def _state(namespace: str, build: str, detail: dict[str, Any], **ages: int) -> IndexState:
    return IndexState(
        org="acme",
        namespace=namespace,
        method=vi.HNSW,
        method_age_ms=0,
        reset=0,
        reset_pending=False,
        build=build,
        build_age_ms=0,
        detail=detail,
        ages_ms=ages,
    )


def _counted(graph_bytes: int) -> dict[str, Any]:
    """A build row's figure as this release records it, saying how it was counted."""
    return {vi.GRAPH_BYTES: graph_bytes, vi.LOADED_BY: budget.BLOCK_CAPACITY}


def test_index_memory_is_the_ready_graphs_bytes_of_the_namespaces_asked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    states = [
        _state("team-a", vi.READY, _counted(4096)),
        # Ready before, catching up now: its graph stays loaded.
        _state("team-b", vi.BUILDING, _counted(2048), **{vi.READY_AT: 10}),
        # Never ready: no graph is loaded yet.
        _state("team-c", vi.BUILDING, _counted(1024)),
    ]

    async def org_build_states(spec: Any, org: str) -> list[IndexState]:
        assert org == "acme"
        return states

    monkeypatch.setattr(index_state, "org_build_states", org_build_states)
    monkeypatch.setattr(settings, "vector_index_memory_budget_bytes", None)
    plane = SimpleNamespace(spec=SimpleNamespace(index_table="memory_vector_index"))
    every = asyncio.run(index_build.graph_bytes_by_namespace(plane, "acme", None))  # type: ignore[arg-type]
    assert every == {"team-a": 4096, "team-b": 2048}
    one = asyncio.run(index_build.graph_bytes_by_namespace(plane, "acme", ["team-b"]))  # type: ignore[arg-type]
    assert one == {"team-b": 2048}
    # A budget of 0 turns every index off: no graph is held.
    monkeypatch.setattr(settings, "vector_index_memory_budget_bytes", 0)
    assert asyncio.run(index_build.graph_bytes_by_namespace(plane, "acme", None)) == {}  # type: ignore[arg-type]


def test_index_memory_counts_no_figure_the_release_before_recorded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The release before wrote the sum of every graph of the deployment, every org's,
    into a row it failed for the index cache; its ready rows hold serialized bytes.
    Neither figure is the namespace's own, so neither lands in the org's summary until
    this release's pass records one."""
    deployment = 9 * 2**30
    failed = {"reason": vi.CACHE_TOO_SMALL, vi.GRAPH_BYTES: deployment}
    # The failed row carries `ready_at` only so that the case reaches `loaded_bytes()`.
    states = [
        _state("team-a", vi.READY, _counted(4096)),
        _state("team-b", vi.FAILED, failed, **{vi.READY_AT: 10}),
        _state("team-c", vi.READY, {vi.GRAPH_BYTES: 512}),
    ]

    async def org_build_states(spec: Any, org: str) -> list[IndexState]:
        return states

    monkeypatch.setattr(index_state, "org_build_states", org_build_states)
    monkeypatch.setattr(settings, "vector_index_memory_budget_bytes", None)
    plane = SimpleNamespace(spec=SimpleNamespace(index_table="chunk_vector_index"))
    every = asyncio.run(index_build.graph_bytes_by_namespace(plane, "acme", None))  # type: ignore[arg-type]
    assert every == {"team-a": 4096}


def _events(*fields: dict[str, Any]) -> list[dict[str, Any]]:
    return [event_row(ts=NOW, **f) for f in fields]


@sql_test
def test_storage_apportions_each_parts_bytes_by_row_share(tmp_path: Path) -> None:
    rows = _events(
        *({"namespace": "team-a"} for _ in range(30)),
        *({"namespace": "team-b"} for _ in range(10)),
        *({"org": "globex", "namespace": "team-a"} for _ in range(20)),
    )
    ch = KeptCH(
        tmp_path,
        ddl("agent_events"),
        ddl("knowledge_sources"),
        # Keyed by org with no namespace column: nothing of it is a namespace's.
        ddl("principal_groups"),
    )
    asyncio.run(ch.execute(insert_sql("loom.agent_events", rows)))
    for org in ("acme", "globex"):
        asyncio.run(
            ch.execute(
                insert_sql(
                    "loom.knowledge_sources",
                    [
                        {
                            "org": org,
                            "namespace": "team-a",
                            "name": "docs",
                            "kind": "notion",
                            "version": 1,
                        }
                    ],
                )
            )
        )
    asyncio.run(
        ch.execute(
            insert_sql(
                "loom.principal_groups",
                [{"org": "acme", "group_id": "eng", "members": [ALICE], "version": 1}],
            )
        )
    )
    acme = asyncio.run(usage_measures.storage_by_namespace("acme", "", {}, ch=ch))
    globex = asyncio.run(usage_measures.storage_by_namespace("globex", "", {}, ch=ch))
    (parts,) = asyncio.run(
        ch.query_all(
            "SELECT sum(bytes_on_disk) AS bytes, groupUniqArray(table) AS tables FROM system.parts "
            "WHERE database = 'loom' AND active"
        )
    )
    assert sorted(parts["tables"]) == ["agent_events", "knowledge_sources", "principal_groups"]
    (groups,) = asyncio.run(
        ch.query_all(
            "SELECT sum(bytes_on_disk) AS bytes FROM system.parts "
            "WHERE database = 'loom' AND table = 'principal_groups' AND active"
        )
    )
    # Every byte of the tables keyed by org and namespace is some namespace's, within rounding.
    held = sum(acme.values()) + sum(globex.values())
    assert abs(held - (int(parts["bytes"]) - int(groups["bytes"]))) <= 4
    assert set(acme) == {"team-a", "team-b"}
    assert set(globex) == {"team-a"}
    # team-a holds three times team-b's events, and its source's row besides.
    assert acme["team-a"] > 3 * acme["team-b"]
    scoped = asyncio.run(
        usage_measures.storage_by_namespace(
            "acme", " AND namespace IN {names:Array(String)}", {"names": ["team-b"]}, ch=ch
        )
    )
    assert scoped == {"team-b": acme["team-b"]}


# The statements the query log holds: (type, quota key, tag, user CPU microseconds).
_LOG = [
    ("QueryStart", "acme:" + ALICE, "memory.ask req-a", 9_000_000),
    ("QueryFinish", "acme:" + ALICE, "memory.ask req-a", 1_500_000),
    # Unkeyed (auth off, or a worker statement): joined by its tag alone.
    ("QueryFinish", "", "memory.ask req-a", 500_000),
    ("QueryFinish", "acme:" + BOB, "memory.ask req-b", 250_000),
    ("ExceptionWhileProcessing", "acme:" + BOB, "memory.ask req-b", 250_000),
    # Another org's statement under the same id counts nothing here.
    ("QueryFinish", "globex:eve@example.com", "memory.ask req-b", 7_000_000),
    # Another operation's statement under the same id counts nothing for this call.
    ("QueryFinish", "acme:" + BOB, "memory.search req-b", 6_000_000),
    ("QueryFinish", "", f"worker.knowledge_source_sync.turn {TURN_ID}", 4_000_000),
    # A caller's own id, sent by two agents' calls: its CPU is theirs together.
    ("QueryFinish", "acme:" + CAROL, "memory.ask req-c", 1_000_000),
    # A statement tagged with no request id joins nothing.
    ("QueryFinish", "", "worker.code_ingest", 3_000_000),
    ("QueryFinish", "globex:eve@example.com", "memory.ask req-x", 5_000_000),
]


def _log_setup() -> list[str]:
    values = ", ".join(
        f"(today(), '{t}', '{q}', '{c}', map('UserTimeMicroseconds', {us}, 'SystemTimeMicroseconds', 0))"
        for t, q, c, us in _LOG
    )
    return [
        "CREATE TABLE loom.query_log_copy (event_date Date, type String, quota_key String, "
        "log_comment String, ProfileEvents Map(String, UInt64)) ENGINE = MergeTree ORDER BY event_date",
        f"INSERT INTO loom.query_log_copy VALUES {values}",
    ]


def _two_models() -> _Accumulator:
    acc = _Accumulator()
    acc.add_embed("text-embedding-3-large", 2000)
    acc.add_llm("gpt-4.1-mini", 400, 30)
    return acc


def _compute_client(path: Path | None = None) -> LocalCH | KeptCH:
    """The ledger, the groups and the query log; kept under `path` when given, for a read
    that sends an external table."""
    acc = _two_models()
    rows = _events(
        {
            "request_id": "req-a",
            "subject": ALICE,
            "bot": "triage-bot",
            "upstream_cost_usd": acc.cost_usd,
            "cost_by_model": acc.breakdown(),
        },
        {"request_id": "req-b", "subject": BOB},
        # A row of another operation under the same id joins its own statements, of which
        # there are none.
        {"request_id": "req-b", "subject": BOB, "kind": "worker", "operation": "worker.mine"},
        {
            "request_id": TURN_ID,
            "kind": "worker",
            "operation": "worker.knowledge_source_sync.turn",
            "args": {"source_id": SOURCE_ID},
        },
        {"request_id": "req-c", "subject": CAROL, "agent": "agent-a"},
        {"request_id": "req-c", "subject": CAROL, "agent": "agent-b"},
        {"request_id": "req-x", "org": "globex"},
        {"request_id": ""},
    )
    groups = [
        {"org": "acme", "group_id": "eng", "members": [ALICE, BOB], "version": 1},
        {"org": "acme", "group_id": "ops", "members": [ALICE], "version": 1},
    ]
    setup = [
        ddl("agent_events"),
        ddl("agent_events_private"),
        ddl("principal_groups"),
        *(insert_sql("loom.agent_events", [r]) for r in rows),
        *(insert_sql("loom.principal_groups", [g]) for g in groups),
        *_log_setup(),
    ]
    return KeptCH(path, *setup) if path else LocalCH(*setup)


def _compute(
    dims: list[str], keys: list[tuple[Any, ...]] | None = None, path: Path | None = None
) -> tuple[dict[tuple[Any, ...], float], float]:
    """Each row's CPU seconds, of the tuples `keys` (default: every tuple of the ledger's
    own columns), and the total, each call counted once."""
    scope_where, scope_params = cost_store.namespace_scope("team-a")
    where, params = cost_store.summary_where(
        "acme", TODAY, TODAY, scope_where=scope_where, scope_params=scope_params, filters={}
    )
    client = _compute_client(path)
    if keys is None:
        held = asyncio.run(
            client.query_all(
                f"SELECT DISTINCT {cost_store.select_dims(dims) or '1 AS one'} "
                f"FROM {cost_store.scan_source(dims)} "
                "WHERE org = {org:String} AND request_id != ''" + where,
                params,
            )
        )
        keys = [tuple(r[d] for d in dims) for r in held]

    async def on_every_replica(
        ch: Any, sql: str, table: str, bound: dict[str, Any], external_data: Any = None
    ) -> Any:
        assert all(_field_bytes(v) <= FIELD_BYTES for v in bound.values())
        return await client.query_all(
            sql.replace("{source}", "loom.query_log_copy"), bound, external_data=external_data
        )

    groups = asyncio.run(cost_store.scan_table("acme", dims))
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(usage_measures, "on_every_replica", on_every_replica)
        rows, total = asyncio.run(
            usage_measures.compute_rows(
                where,
                params,
                dims=dims,
                of_rows=[dict(zip(dims, k, strict=True)) for k in keys],
                org_admin=False,
                groups=groups,
                ch=client,  # type: ignore[arg-type]
            )
        )
    return {tuple(r[d] for d in dims): round(float(r["compute_cpu_s"]), 6) for r in rows}, total


# req-a, req-b, the turn and req-c, each once.
ONCE = 2.0 + 0.5 + 4.0 + 1.0


def _wrapped_date(value: Any) -> Any:
    """`value`, or the day a `Date` (a count of days since 1970-01-01 in 16 bits) wraps
    it to when it lies outside 1970-01-01 to 2149-06-06."""
    epoch = date(1970, 1, 1)
    if type(value) is not date or epoch <= value <= date(2149, 6, 6):
        return value
    return epoch + timedelta(days=(value - epoch).days % 65536)


def _withheld_compute(
    hidden_us: int,
    *,
    org_admin: bool,
    dims: list[str],
    window: tuple[date, date] = (TODAY, TODAY),
) -> tuple[dict[tuple[Any, ...], float], float]:
    """CPU seconds per `dims` row of team-a and the total, of an ordinary call (2 s), a
    marked one (0.5 s), and four calls that held their store parts back, whose statements
    took `hidden_us` microseconds each: what they read depends on rows their caller may
    not be admitted to. req-m is marked too; req-h, req-t and req-y are team-b's. req-t's
    row is dated a day after the window and req-y's a day before it, while their
    statements fall inside it. A call of team-a sent under req-h's id (0.25 s), under
    req-t's (0.125 s), under req-y's (0.0625 s) or under the marked call's shares that
    call's tag. team-a's rows under req-h name two agents, so the key has two rows of
    the scope with different values of `agent`. The summary's window is `window`, today
    unless given. A date parameter outside `Date`'s range is bound as a server that wraps
    it, instead of reading it as the nearer end as ClickHouse does, would read it
    (`_wrapped_date`), so no answer rests on the server's reading."""
    flag = {STORE_PARTS_WITHHELD: "true"}
    ordinary = [
        *_events(
            {"request_id": "req-a", "subject": ALICE, "agent": "agent-a"},
            {"request_id": "req-h", "subject": BOB, "namespace": "team-b", "args": flag},
            # The caller's own id, sent again: its statements carry the held call's tag.
            {"request_id": "req-h", "subject": ALICE, "agent": "agent-a"},
            {"request_id": "req-h", "subject": ALICE, "agent": "agent-b"},
            {"request_id": "req-k", "subject": ALICE, "agent": "agent-a"},
            {"request_id": "req-t", "subject": ALICE, "agent": "agent-a"},
            {"request_id": "req-y", "subject": ALICE, "agent": "agent-a"},
        ),
        # Filed when the call answered, before midnight; statements it left to run after
        # the answer ran past it: a day before the window.
        event_row(
            ts=NOW - timedelta(days=1),
            request_id="req-y",
            subject=BOB,
            namespace="team-b",
            args=flag,
        ),
        # Filed once the call answered, after midnight: a day after the window.
        event_row(
            ts=NOW + timedelta(days=1),
            request_id="req-t",
            subject=BOB,
            namespace="team-b",
            args=flag,
        ),
    ]
    marked = _events(
        {"request_id": "req-k", "subject": CAROL, "agent": "agent-a", "mirror_marked": True},
        {
            "request_id": "req-m",
            "subject": CAROL,
            "agent": "agent-b",
            "mirror_marked": True,
            "args": flag,
        },
    )
    log = [
        ("acme:" + ALICE, "memory.ask req-a", 2_000_000),
        ("acme:" + BOB, "memory.ask req-h", hidden_us),
        ("acme:" + ALICE, "memory.ask req-h", 250_000),
        ("acme:" + CAROL, "memory.ask req-k", 500_000),
        ("acme:" + CAROL, "memory.ask req-m", hidden_us),
        ("acme:" + BOB, "memory.ask req-t", hidden_us),
        ("acme:" + ALICE, "memory.ask req-t", 125_000),
        ("acme:" + BOB, "memory.ask req-y", hidden_us),
        ("acme:" + ALICE, "memory.ask req-y", 62_500),
    ]
    values = ", ".join(
        f"(today(), 'QueryFinish', '{q}', '{c}', "
        f"map('UserTimeMicroseconds', {us}, 'SystemTimeMicroseconds', 0))"
        for q, c, us in log
    )
    client = LocalCH(
        ddl("agent_events"),
        ddl("agent_events_private"),
        insert_sql("loom.agent_events", ordinary),
        insert_sql("loom.agent_events_private", marked),
        "CREATE TABLE loom.query_log_copy (event_date Date, type String, quota_key String, "
        "log_comment String, ProfileEvents Map(String, UInt64)) "
        "ENGINE = MergeTree ORDER BY event_date",
        f"INSERT INTO loom.query_log_copy VALUES {values}",
    )
    scope_where, scope_params = cost_store.namespace_scope("team-a")
    where, params = cost_store.summary_where(
        "acme", *window, scope_where=scope_where, scope_params=scope_params, filters={}
    )

    async def on_every_replica(
        ch: Any, sql: str, table: str, bound: dict[str, Any], external_data: Any = None
    ) -> Any:
        wrapped = {k: _wrapped_date(v) for k, v in bound.items()}
        return await client.query_all(sql.replace("{source}", "loom.query_log_copy"), wrapped)

    keys = [("agent-a",), ("agent-b",)] if dims else [()]
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(usage_measures, "on_every_replica", on_every_replica)
        rows, total = asyncio.run(
            usage_measures.compute_rows(
                where,
                params,
                dims=dims,
                of_rows=[dict(zip(dims, k, strict=True)) for k in keys],
                org_admin=org_admin,
                groups=None,
                ch=client,  # type: ignore[arg-type]
            )
        )
    return {tuple(r[d] for d in dims): round(float(r["compute_cpu_s"]), 6) for r in rows}, total


@sql_test
@pytest.mark.parametrize("dims", [[], ["agent"]], ids=["ungrouped", "by-agent"])
def test_compute_leaves_out_a_call_that_held_its_store_parts_back_except_for_an_org_admin(
    dims: list[str],
) -> None:
    """Unless the read is an org admin's, a call that held its store parts back counts no
    compute, marked or not, so the answer is the same however much its hidden work cost,
    and a marked call counts none either. A call sent under such a call's id in another
    namespace, which shares its statements' tag, counts none, also when the held call's
    row is dated a day after the window or a day before it, and every row of the scope
    under such an id is left out, whatever agent it names. An org admin counts every call,
    req-h in both of its agents' rows and once in the total. A read that judges each
    ledger row alone, the summary's namespace alone or the window's days alone fails the
    first."""
    for hidden_us in (1_000_000, 9_000_000):
        plain = _withheld_compute(hidden_us, org_admin=False, dims=dims)
        assert plain == ({("agent-a",): 2.0} if dims else {(): 2.0}, 2.0)
    hidden = 9.0
    admin = _withheld_compute(9_000_000, org_admin=True, dims=dims)
    whole = 2.0 + (hidden + 0.25) + 0.5 + hidden + (hidden + 0.125) + (hidden + 0.0625)
    assert admin == (
        {("agent-a",): 2.9375 + 3 * hidden, ("agent-b",): 2 * hidden + 0.25}
        if dims
        else {(): whole},
        whole,
    )


@sql_test
@pytest.mark.parametrize(
    "window",
    [
        pytest.param((TODAY, date(2149, 6, 6)), id="to-the-last-date"),
        pytest.param((TODAY, date(9999, 12, 31)), id="to-past-the-last-date"),
        pytest.param((date(1970, 1, 1), date(2149, 6, 6)), id="first-to-last-date"),
        pytest.param((date(1970, 1, 1), date(9999, 12, 31)), id="first-to-past-the-last"),
        pytest.param((date(1960, 1, 1), TODAY), id="from-before-the-first-date"),
        pytest.param((date(1800, 1, 1), date(1969, 12, 31)), id="before-the-first-date"),
    ],
)
@pytest.mark.parametrize("org_admin", [False, True], ids=["viewer", "org-admin"])
def test_a_window_at_the_ends_of_the_date_range_leaves_out_what_a_days_window_does(
    window: tuple[date, date], org_admin: bool
) -> None:
    """ClickHouse's `Date` runs from 1970-01-01 to 2149-06-06, reads a parameter outside
    it as the nearer end, and wraps a day added to the last or taken from the first. A
    window that reaches past either end answers what the part of it within the range
    does: today's answer, or nothing for a window that ends before 1970-01-01. A viewer
    still leaves out the held and marked calls, and an org admin still counts every
    call. A read that adds a day to the window's end in the statement leaves out nothing
    at the last day, one that takes a day from the first counted day reads no call from
    the first day, and one that binds a date outside the range as given rests on the
    server reading it as the nearer end, which the fixture's wrapping binding does not."""
    hidden = 9.0
    got = _withheld_compute(9_000_000, org_admin=org_admin, dims=[], window=window)
    whole = 2.0 + (hidden + 0.25) + 0.5 + hidden + (hidden + 0.125) + (hidden + 0.0625)
    if window[1] < date(1970, 1, 1):
        assert got == ({(): 0.0}, 0.0)
    else:
        assert got == (({(): whole}, whole) if org_admin else ({(): 2.0}, 2.0))


@pytest.mark.parametrize(
    ("shortest_days", "settled_at", "kept_from"),
    [
        pytest.param(0, None, None, id="kept-forever"),
        pytest.param(3, None, date(2026, 3, 29), id="three-days"),
        pytest.param(2, None, date(2026, 3, 30), id="two-days"),
        pytest.param(1, None, date(2026, 3, 31), id="one-day-counts-none"),
        pytest.param(0, datetime(2026, 3, 20, 23, 59), date(2026, 3, 22), id="lengthened"),
        pytest.param(30, datetime(2026, 3, 20, 8), date(2026, 3, 22), id="lengthening-wins"),
        pytest.param(3, datetime(2026, 3, 20, 8), date(2026, 3, 29), id="retention-wins"),
    ],
)
def test_compute_counts_a_day_only_while_the_ledger_rows_of_it_and_the_day_before_are_kept(
    shortest_days: int, settled_at: datetime | None, kept_from: date | None
) -> None:
    """A row is kept at least its shortest retention after its own time, and a call's row
    can fall on the day before its statements: the statements of a day count while every
    row of the day before is kept. A row written before a lengthening settled may have
    followed a shorter retention no longer recorded, so its day and the next count none.
    A day after today counts nothing."""
    today = date(2026, 3, 30)
    assert ledger_kept_from(today, shortest_days=shortest_days, settled_at=settled_at) == kept_from


@sql_test
@pytest.mark.parametrize("org_admin", [False, True], ids=["viewer", "org-admin"])
def test_compute_counts_no_call_whose_held_row_retention_dropped(org_admin: bool) -> None:
    """team-b keeps its ledger rows 3 days. Five days ago it held a call's store parts back,
    and retention has dropped that row, while the query log still holds the call's
    statements and team-a's call sent under the same id. A viewer's compute counts no day
    before the first whose rows and the day before's are all kept, so the held call's
    hidden work never joins team-a's row; `compute_from` names that day. Nor does a row
    of team-a's dated more than a day before that day count: a statement today under its
    id (req-o) is another call's. An org admin's counts every day the log holds. A read
    that trusts the ledger to hold every held row, or reads the scope's calls from the
    window's first day, fails the first case."""
    hidden_us = 9_000_000
    client = LocalCH(
        ddl("agent_events"),
        ddl("agent_events_private"),
        ddl("namespaces"),
        ddl("org_retention"),
        ddl("retention_tables"),
        insert_sql(
            "loom.namespaces",
            [
                {"org": "acme", "namespace": "team-a", "retention_days": 0},
                {"org": "acme", "namespace": "team-b", "retention_days": 3},
            ],
        ),
        insert_sql(
            "loom.agent_events",
            [
                event_row(request_id="req-a", subject=ALICE),
                # team-a's own call under req-h, five days ago. team-b's held row of req-h,
                # filed the same day, is gone, so no row says req-h held its store parts.
                event_row(ts=NOW - timedelta(days=5), request_id="req-h", subject=ALICE),
                event_row(ts=NOW - timedelta(days=4), request_id="req-o", subject=ALICE),
            ],
        ),
        "CREATE TABLE loom.query_log_copy (event_date Date, type String, quota_key String, "
        "log_comment String, ProfileEvents Map(String, UInt64)) "
        "ENGINE = MergeTree ORDER BY event_date",
        "INSERT INTO loom.query_log_copy VALUES "
        f"(today(), 'QueryFinish', 'acme:{ALICE}', 'memory.ask req-a', "
        "map('UserTimeMicroseconds', 2000000)), "
        f"(today() - 5, 'QueryFinish', 'acme:{BOB}', 'memory.ask req-h', "
        f"map('UserTimeMicroseconds', {hidden_us})), "
        f"(today() - 5, 'QueryFinish', 'acme:{ALICE}', 'memory.ask req-h', "
        "map('UserTimeMicroseconds', 250000)), "
        f"(today(), 'QueryFinish', 'acme:{ALICE}', 'memory.ask req-o', "
        "map('UserTimeMicroseconds', 500000))",
    )
    first = TODAY - timedelta(days=6)
    inp = CostSummaryInput(
        org="acme", namespace="team-a", from_date=first, to_date=TODAY, measures=["compute"]
    )
    scope_where, scope_params = cost_store.namespace_scope("team-a")
    where, params = cost_store.summary_where(
        "acme", first, TODAY, scope_where=scope_where, scope_params=scope_params, filters={}
    )

    async def on_every_replica(
        ch: Any, sql: str, table: str, bound: dict[str, Any], external_data: Any = None
    ) -> Any:
        rows = await client.query_all(sql.replace("{source}", "loom.query_log_copy"), bound)
        # clickhouse-local answers a day as its text; the driver reads it as a date.
        return [
            {**r, "first": date.fromisoformat(r["first"])} if r.get("first") else r for r in rows
        ]

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(usage_measures, "on_every_replica", on_every_replica)
        mp.setattr(cost_app, "_org_admin", lambda org: org_admin)
        mp.setattr(cost_app, "naive_utc_now", lambda: NOW.replace(tzinfo=None))
        mp.setattr(settings, "retention_agent_events_days", 0)
        mp.setattr(pg, "enabled", lambda: False)
        (rows, total), compute_from = asyncio.run(
            cost_app._compute(
                inp,
                [{}],
                dims=[],
                where=where,
                params=params,
                groups=None,
                ch=client,  # type: ignore[arg-type]
            )
        )
    if org_admin:
        assert (total, compute_from) == (2.0 + 9.0 + 0.25 + 0.5, TODAY - timedelta(days=5))
    else:
        assert (total, compute_from) == (2.0, TODAY - timedelta(days=1))


# A namespace's and the org default's latest lengthenings, and the delay a row stamped
# before one can still land in.
_NS_LENGTHENED = datetime(2026, 3, 12, 9, 30, tzinfo=UTC)
_ORG_EARLIER = datetime(2026, 3, 10, 8, tzinfo=UTC)
_ORG_LATER = datetime(2026, 3, 14, 7, tzinfo=UTC)
_DELAY = timedelta(seconds=600)


def _naive(at: datetime) -> datetime:
    return at.replace(tzinfo=None)


@sql_test
@pytest.mark.parametrize(
    ("own_days", "org_default", "setting", "recorded", "expected"),
    [
        pytest.param(4, (8, _ORG_EARLIER), 30, 30, (4, _NS_LENGTHENED), id="namespace"),
        pytest.param(12, (5, _ORG_LATER), 30, 30, (5, _ORG_LATER), id="org-default"),
        pytest.param(12, (8, _ORG_EARLIER), 3, 30, (3, _NS_LENGTHENED), id="setting"),
        # The TTL leader recorded 2 days: this process, still on 30, counts no day dropped.
        pytest.param(12, (8, _ORG_EARLIER), 30, 2, (2, _NS_LENGTHENED), id="recorded"),
        pytest.param(0, None, 0, FOREVER_DAYS, (0, _NS_LENGTHENED), id="forever"),
    ],
)
def test_the_ledger_retention_is_the_shortest_days_and_the_latest_lengthening(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    own_days: int,
    org_default: tuple[int, datetime] | None,
    setting: int,
    recorded: int,
    expected: tuple[int, datetime],
) -> None:
    """The org's ledger keeps every row at least the fewest days of its namespaces' own
    retention, its default, this process's global window and the one the TTL leader
    recorded for a ledger table, a forever default counting none; and a row may have
    followed a shorter retention until the latest lengthening of a namespace or the
    default, plus the eligibility delay. Another org's rows and a table outside the
    ledger change neither. A min taken as a max, a dropped source or a lengthening read
    from one place alone fails a case."""
    org_rows = [{"org": "globex", "retention_days": 1, "retention_lengthened_at": _ORG_LATER}]
    if org_default is not None:
        org_rows.append(
            {
                "org": "acme",
                "retention_days": org_default[0],
                "retention_lengthened_at": org_default[1],
            }
        )
    epoch = datetime(1970, 1, 1, tzinfo=UTC)
    ch = KeptCH(
        tmp_path,
        ddl("namespaces"),
        ddl("org_retention"),
        ddl("retention_tables"),
        insert_sql(
            "loom.namespaces",
            [
                {
                    "org": "acme",
                    "namespace": "team-a",
                    "retention_days": 0,
                    "retention_lengthened_at": epoch,
                },
                {
                    "org": "acme",
                    "namespace": "team-b",
                    "retention_days": own_days,
                    "retention_lengthened_at": _NS_LENGTHENED,
                },
                # Another org's one-day namespace, lengthened later than any of acme's.
                {
                    "org": "globex",
                    "namespace": "team-z",
                    "retention_days": 1,
                    "retention_lengthened_at": _ORG_LATER + timedelta(days=3),
                },
            ],
        ),
        insert_sql("loom.org_retention", org_rows),
        insert_sql(
            "loom.retention_tables",
            [
                {"table_name": "loom.agent_events", "default_days": recorded},
                {"table_name": "loom.agent_events_private", "default_days": FOREVER_DAYS},
                {"table_name": "loom.memory", "default_days": 1},
            ],
        ),
    )
    monkeypatch.setattr(pg, "enabled", lambda: False)
    monkeypatch.setattr(settings, "retention_agent_events_days", setting)
    monkeypatch.setattr(retention_state, "eligibility_delay_s", lambda: 600)
    days, settled_at = asyncio.run(registration.ledger_retention("acme", ch=ch))
    assert (days, settled_at) == (expected[0], _naive(expected[1]) + _DELAY)


@sql_test
def test_an_org_whose_retention_was_never_lengthened_has_no_settling_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ch = KeptCH(
        tmp_path,
        ddl("namespaces"),
        ddl("org_retention"),
        ddl("retention_tables"),
        insert_sql(
            "loom.namespaces", [{"org": "acme", "namespace": "team-a", "retention_days": 6}]
        ),
    )
    monkeypatch.setattr(pg, "enabled", lambda: False)
    monkeypatch.setattr(settings, "retention_agent_events_days", 0)
    assert asyncio.run(registration.ledger_retention("acme", ch=ch)) == (6, None)
    assert asyncio.run(registration.ledger_retention("initech", ch=ch)) == (0, None)


def test_under_postgres_the_namespace_bounds_are_one_statement_on_the_head_rows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Under the Postgres authority the shortest own retention and the latest lengthening
    come from one statement on the org's head rows; asyncpg's aware time reads as naive
    UTC, and an org with no row reads as none set. An org Postgres cannot store sends
    nothing. The statement itself runs in tests/integration/test_org_retention_pg.py."""
    answers = [
        {"days": 4, "lengthened": _NS_LENGTHENED},
        {"days": 4, "lengthened": _NS_LENGTHENED},
        {"days": 0, "lengthened": None},
    ]
    sent: list[tuple[str, tuple[Any, ...]]] = []

    async def fetchrow(sql: str, *args: Any) -> Any:
        sent.append((sql, args))
        return answers[len(sent) - 1]

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg, "fetchrow", fetchrow)
    assert asyncio.run(pg_registry.retention_bounds("acme")) == (4, _NS_LENGTHENED)
    assert asyncio.run(retention_store.namespace_bounds("acme")) == (4, _naive(_NS_LENGTHENED))
    assert asyncio.run(retention_store.namespace_bounds("initech")) == (0, datetime(1970, 1, 1))
    assert asyncio.run(retention_store.namespace_bounds("ac\x00me")) == (0, datetime(1970, 1, 1))
    assert [args for _, args in sent] == [("acme",), ("acme",), ("initech",)]


@sql_test
def test_compute_counts_a_call_in_each_row_it_falls_in_and_once_in_the_total() -> None:
    assert _compute([]) == ({(): ONCE}, ONCE)
    assert _compute(["bot"]) == ({("triage-bot",): 2.0, ("",): 5.5}, ONCE)
    assert _compute(["source"]) == ({(SOURCE_ID,): 4.0, ("",): 3.5}, ONCE)
    # A row joins the statements of its own operation: the worker row under req-b none.
    assert _compute(["operation"]) == (
        {("memory.ask",): 3.5, ("worker.knowledge_source_sync.turn",): 4.0},
        ONCE,
    )
    # req-c's rows name two agents: its CPU is in both rows, and once in the total.
    assert _compute(["agent"]) == ({("agent-a",): ONCE, ("agent-b",): 1.0}, ONCE)
    assert _compute(["day", "idp_group"]) == (
        {
            (TODAY.isoformat(), "group:eng"): 2.5,
            (TODAY.isoformat(), "group:ops"): 2.0,
            (TODAY.isoformat(), ""): 5.0,
        },
        ONCE,
    )
    # An op of two models counts in both rows, as its `ops` do.
    models = [("gpt-4.1-mini",), ("text-embedding-3-large",), ("",)]
    by_model, once = _compute(["model"], models)
    assert by_model[("gpt-4.1-mini",)] == by_model[("text-embedding-3-large",)] == 2.0
    assert once == ONCE


@sql_test
def test_compute_answers_only_the_summarys_tuples_and_the_whole_total() -> None:
    # The summary returned the bot row alone (a cut): the read answers no other row, and
    # its total still counts every call once.
    assert _compute(["bot"], [("triage-bot",)]) == ({("triage-bot",): 2.0}, ONCE)
    assert _compute(["day", "bot"], [(TODAY, "")]) == ({(TODAY.isoformat(), ""): 5.5}, ONCE)
    assert _compute(["source"], []) == ({}, ONCE)


def _field_bytes(value: object) -> int:
    """A bound parameter's size as the server measures its form field: bytes of UTF-8."""
    return len(format_bind_value(value).encode())


# The summary's cap of rows, each a uuid-shaped source id: whole, one parameter of them is
# past the server's default field limit of 128 KiB.
CAPPED_SOURCES = [(str(uuid.UUID(int=i)),) for i in range(LIMIT)]


@sql_test
def test_compute_answers_the_summarys_capped_rows_through_parameters_that_each_fit() -> None:
    keys = [(SOURCE_ID,), ("",), *CAPPED_SOURCES[2:]]
    assert _field_bytes([list(k) for k in keys]) > 128 * 1024
    assert _compute(["source"], keys) == ({(SOURCE_ID,): 4.0, ("",): 3.5}, ONCE)


@pytest.mark.parametrize(
    ("dims", "keys"),
    [
        (["source"], CAPPED_SOURCES),
        (
            ["day", "agent", "operation"],
            [(TODAY, f"agent-{i:04d}", "memory.search") for i in range(LIMIT)],
        ),
    ],
)
def test_compute_binds_the_summarys_tuples_in_parameters_that_each_fit_a_form_field(
    monkeypatch: pytest.MonkeyPatch, dims: list[str], keys: list[tuple[Any, ...]]
) -> None:
    seen: list[tuple[str, dict[str, Any]]] = []

    async def on_every_replica(
        ch: Any, sql: str, table: str, params: dict[str, Any], external_data: Any = None
    ) -> list[Any]:
        seen.append((sql, params))
        return []

    monkeypatch.setattr(usage_measures, "on_every_replica", on_every_replica)
    asyncio.run(
        usage_measures.compute_rows(
            "",
            {"org": "acme", "from_d": TODAY, "to_d": TODAY},
            dims=dims,
            of_rows=[dict(zip(dims, k, strict=True)) for k in keys],
            org_admin=False,
            groups=None,
            ch=None,  # type: ignore[arg-type]
        )
    )
    ((sql, params),) = seen
    bound = {name: value for name, value in params.items() if name.startswith("keys")}
    assert len(bound) > 1
    assert all(_field_bytes(value) <= FIELD_BYTES for value in bound.values())
    # Every tuple, as text, in order, each in one parameter the statement reads.
    assert [k for value in bound.values() for k in value] == [[str(v) for v in k] for k in keys]
    assert all(f"{{{name}:Array(Array(String))}}" in sql for name in bound)


@sql_test
def test_compute_by_group_under_postgres_joins_the_heads_memberships(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The head holds the groups and the ClickHouse rows stopped at its copy: Bob left eng
    and Carol joined sre after it, in the head alone, and the compute rows follow the head."""

    async def memberships(org: str, *, at_most: int | None) -> str:
        assert org == "acme"
        # As Postgres writes the text.
        return (
            f'{{"member" : "{ALICE}", "group_id" : "eng"}}\n'
            f'{{"member" : "{CAROL}", "group_id" : "sre"}}'
        )

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg_groups, "memberships", memberships)
    keys = [("group:eng",), ("group:sre",), ("",)]
    # req-a in eng, req-c in sre, and req-b and the turn in no group.
    assert _compute(["idp_group"], keys, tmp_path) == (
        {("group:eng",): 2.0, ("group:sre",): 1.0, ("",): 4.5},
        ONCE,
    )


@sql_test
def test_a_summary_by_group_with_compute_reads_the_heads_memberships_once(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Under Postgres the summary's scan and its compute read join the same memberships,
    read from the head once for the request."""
    read: list[str] = []

    async def memberships(org: str, *, at_most: int | None) -> str:
        read.append(org)
        return (
            f'{{"member" : "{ALICE}", "group_id" : "eng"}}\n'
            f'{{"member" : "{CAROL}", "group_id" : "sre"}}'
        )

    client = _compute_client(tmp_path)

    async def on_every_replica(
        ch: Any, sql: str, table: str, bound: dict[str, Any], external_data: Any = None
    ) -> Any:
        return await client.query_all(
            sql.replace("{source}", "loom.query_log_copy"), bound, external_data=external_data
        )

    async def kept_forever(org: str, **_: Any) -> tuple[int, None]:
        return 0, None

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg_groups, "memberships", memberships)
    monkeypatch.setattr(cost_app, "get_client", lambda: client)
    monkeypatch.setattr(cost_app.registration, "ledger_retention", kept_forever)
    monkeypatch.setattr(usage_measures, "on_every_replica", on_every_replica)
    inp = CostSummaryInput(
        org="acme",
        namespace="team-a",
        from_date=TODAY,
        to_date=TODAY,
        group_by=["idp_group"],
        measures=["compute"],
    )
    out = asyncio.run(cost_app.handle_cost_summary(inp))
    assert read == ["acme"]
    assert {r.idp_group: (r.ops, r.compute_cpu_s) for r in out.rows} == {
        "group:eng": (1, 2.0),
        "group:sre": (2, 1.0),
        "": (4, 4.5),
    }
    assert out.total_compute_cpu_s == ONCE


@pytest.mark.parametrize("cluster_known", [True, False])
def test_an_every_replica_read_sends_its_external_table(
    monkeypatch: pytest.MonkeyPatch, cluster_known: bool
) -> None:
    """The table goes with the read over the cluster, and with the read of the connected
    server alone when the server does not know the cluster."""
    table = ExternalData(file_name="t", data=b"", fmt="JSONEachRow", structure="member String")
    sent: list[tuple[str, Any]] = []

    class _Client:
        async def query_all(
            self, sql: str, params: dict[str, Any], *, external_data: Any = None
        ) -> list[Any]:
            sent.append((sql, external_data))
            if "clusterAllReplicas" in sql and not cluster_known:
                raise RuntimeError("Code: 701. DB::Exception: Requested cluster 'c' not found")
            return []

    monkeypatch.setattr(settings, "ch_cluster", "c")
    asyncio.run(
        replicas.on_every_replica(
            _Client(),  # type: ignore[arg-type]
            "SELECT 1 FROM {source}",
            "system.query_log",
            {},
            external_data=table,
        )
    )
    assert [data for _, data in sent] == ([table] if cluster_known else [table, table])
    assert "clusterAllReplicas" in sent[0][0]


def test_compute_reads_every_replica_with_the_orgs_quota_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[tuple[str, dict[str, Any]]] = []

    async def on_every_replica(
        ch: Any, sql: str, table: str, params: dict[str, Any], external_data: Any = None
    ) -> list[Any]:
        seen.append((table, params))
        return [{"whole": 1, "compute_cpu_s": 1.5}]

    monkeypatch.setattr(usage_measures, "on_every_replica", on_every_replica)
    rows, total = asyncio.run(
        usage_measures.compute_rows(
            "",
            {"org": "acme", "from_d": TODAY, "to_d": TODAY},
            dims=[],
            of_rows=[],
            org_admin=False,
            groups=None,
            ch=None,  # type: ignore[arg-type]
        )
    )
    assert (rows, total) == ([{"whole": 1, "compute_cpu_s": 1.5}], 1.5)
    ((table, params),) = seen
    assert (table, params["org_key"]) == ("system.query_log", "acme:")
    assert "keys" not in params


# The request's own work in the cases below: the ledger's read of the viewer's namespace.
LEDGER_ROWS = 30
# The rows each build unit holds in a state table: method, build, reset, graph and more.
UNIT_ROWS = 6
# The source team-a's calls book to, and the sources team-b registers beside it.
SOURCE_A = "5f0c1d2e-0000-4000-8000-00000000000a"
SOURCES_B = [f"5f0c1d2e-0000-4000-8000-00000000000{i}" for i in range(3)]
# The id team-a's uploads are mined and booked under, which no registration names.
UPLOADS_A = mining.uploads_source_id("acme", "team-a")
# The planes whose build states index memory reads: documents, then memories.
PLANES = (DOCUMENTS, MEMORY)
# What a statement sent: its `log_comment`, and the request id its `query_id` carries.
Sent = tuple[str, str | None]


def _noted(rows: int, sent: list[Sent]) -> None:
    """One ClickHouse statement that read `rows` rows (100 bytes a row), noted on the bound
    work as the client notes a statement's summary, with the `log_comment` and the request
    id of the `query_id` the client would send (`ch.statement_settings`)."""
    request_work.note_ch_summary(
        {"read_rows": rows, "read_bytes": 100 * rows, "elapsed_ns": 1_000_000}
    )
    settings_sent = ch_module.statement_settings("SELECT 1")
    query_id = settings_sent.get("query_id")
    sent.append((settings_sent.get("log_comment", ""), query_id and query_id.split(":")[0]))


def _ledger_row(**dims: Any) -> dict[str, Any]:
    """A summary row of the viewer's namespace, as the ledger read returns it."""
    return _row(**dims) | {"unpriced_ops": 0}


async def _viewer_summary(
    monkeypatch: pytest.MonkeyPatch, case: str, *, others: bool, postgres: bool = False
) -> tuple[dict[str, Any], tuple[float, ...], str, list[Sent]]:
    """The answer, the counted work (ClickHouse statements, rows and bytes, then Postgres
    statements and their time), the `Server-Timing` and what each statement sent, of an
    org-wide `cost.summary` in its own HTTP request by a member of team-a alone: of the
    measure `case` by namespace, by source for `source`, or by group for `idp_group`. Each
    read past the ledger reads what it reads in production past that scope: every build
    unit of the org in each state table (`index_state.org_build_states`, under `postgres`
    the documents' from Postgres) and the names that hold a graph
    (`auth.context.admitted`), every registration of the org (`sources.names_by_id`),
    each table's parts on the replica, every statement of the window in the query log,
    every membership of the org's groups (under `postgres` read from Postgres first and
    sent with the grouped read). With `others` team-b holds a graph of each plane,
    sources, rows, statements and group members as well."""
    graphs = {"team-a": 4096, **({"team-b": 8192} if others else {})}
    members = [("alice@example.com", "eng")]
    if others:
        members += [("bob@example.com", "eng"), ("bob@example.com", "ops")]
    registered = {SOURCE_A: ("team-a", "docs-a")}
    if others:
        registered |= {s: ("team-b", f"docs-b{i}") for i, s in enumerate(SOURCES_B)}
    sent: list[Sent] = []

    class StateCH:
        async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[Any]:
            assert sum(sql == index_state.sql(p.spec).org_build_states for p in PLANES) == 1
            _noted(UNIT_ROWS * len(graphs), sent)
            return [
                {
                    "org": params["org"],
                    "namespace": ns,
                    "method": vi.HNSW,
                    "build": vi.READY,
                    "build_detail": json.dumps(_counted(n)),
                }
                for ns, n in graphs.items()
            ]

    async def pg_fetch(sql: str, *args: Any) -> list[Any]:
        """The documents' build states under the Postgres authority: one statement over
        every build unit of the org, which takes longer the more rows it reads."""
        assert sql == pg_state.ORG_BUILD_STATES
        request_work.note_pg_statement(float(UNIT_ROWS * len(graphs)))
        return [
            {
                "org": args[0],
                "namespace": ns,
                "slot": slot,
                "value": value,
                "detail": detail,
                "written_ms": 1_000,
                "now_ms": 2_000,
            }
            for ns, n in graphs.items()
            for slot, value, detail in ((vi.METHOD, vi.HNSW, {}), (vi.BUILD, vi.READY, _counted(n)))
        ]

    class SourcesCH:
        async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[Any]:
            assert "FROM loom.knowledge_sources FINAL" in sql, sql
            _noted(len(registered), sent)
            ids: set[str] = set()
            for key, value in params.items():
                if key.startswith("ids"):
                    ids |= set(value) if isinstance(value, list) else {value}
            return [
                {"source_id": s, "namespace": ns, "name": name}
                for s, (ns, name) in registered.items()
                if s in ids
            ]

    class NamesCH:
        async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[Any]:
            assert "arrayJoin({admit_names:Array(String)})" in sql, sql
            _noted(len(params["admit_names"]), sent)
            return [{"namespace": n} for n in params["admit_names"] if n in params["ns_list"]]

    async def scope(org: str) -> Any:
        return auth_context.OrgScopeFilter(
            accessible=True,
            where=" AND namespace IN {ns_list:Array(String)}",
            params={"ns_list": ["team-a"]},
            names=("team-a",),
        )

    async def memberships(org: str, *, at_most: int | None) -> str:
        """The org's memberships under the Postgres authority: one statement over every
        member row of the org, which takes longer the more rows it reads."""
        request_work.note_pg_statement(float(len(members)))
        return "\n".join(json.dumps({"member": m, "group_id": g}) for m, g in members)

    async def summary_rows(
        where: str, params: Any, *, dims: Any, groups: Any, **_: Any
    ) -> list[dict[str, Any]]:
        """By group, the read of the totals reads the viewer's ledger rows alone, and the
        grouped read those rows and every membership of the org: ClickHouse's own, or
        under `postgres` the table the request sends."""
        if "idp_group" not in dims:
            _noted(LEDGER_ROWS, sent)
            return [_ledger_row()]
        assert (groups is not None) == postgres
        _noted(LEDGER_ROWS + len(members), sent)
        return [_ledger_row(idp_group="group:eng")]

    async def mining_homes(org: str, ids: list[str]) -> dict[str, str]:
        """The namespace of each uploads id's mining rows: one statement over those ids'
        ranges of the sort key, whose edges hold other sources' rows, team-b's among them."""
        _noted(len(ids) + (5 if others else 0), sent)
        return {s: "team-a" for s in ids if s == UPLOADS_A}

    async def summary_reads(*_: Any, **__: Any) -> Any:
        _noted(LEDGER_ROWS, sent)
        if case != "source":
            return [], None, 0, 0.0
        return [_ledger_row(source=SOURCE_A), _ledger_row(source=UPLOADS_A)], None, 0, 0.0

    async def storage(org: str, scope_where: str, scope_params: Any, *, ch: Any) -> Any:
        _noted(100 + (50 if others else 0), sent)
        return {"team-a": 1000}

    async def compute_rows(*_: Any, **__: Any) -> Any:
        _noted(400 + (70 if others else 0), sent)
        return [], 0.5

    async def compute_from(*_: Any, **__: Any) -> Any:
        _noted(20 + (5 if others else 0), sent)
        return TODAY

    async def ledger_retention(org: str, *, ch: Any = None) -> Any:
        """The org's ledger retention, which a viewer's compute is bounded by: a read of
        every namespace's row of the org, team-b's among them."""
        _noted(1 + (1 if others else 0), sent)
        return 0, None

    monkeypatch.setattr(pg, "enabled", lambda: postgres)
    monkeypatch.setattr(pg, "fetch", pg_fetch)
    monkeypatch.setattr(settings, "vector_index_memory_budget_bytes", None)
    monkeypatch.setattr(index_state, "_default_client", lambda: StateCH())
    monkeypatch.setattr(sources_store, "_default_client", lambda: SourcesCH())
    monkeypatch.setattr(ch_module, "get_client", lambda: NamesCH())
    monkeypatch.setattr(auth_context, "resolve_org_scope", scope)
    monkeypatch.setattr(cost_app, "get_client", lambda: object())
    monkeypatch.setattr(pg_groups, "memberships", memberships)
    monkeypatch.setattr(mining_store, "namespaces_of", mining_homes)
    monkeypatch.setattr(cost_store, "summary_rows", summary_rows)
    if case != "idp_group":
        monkeypatch.setattr(cost_app, "_summary_reads", summary_reads)
    monkeypatch.setattr(usage_measures, "storage_by_namespace", storage)
    monkeypatch.setattr(usage_measures, "compute_rows", compute_rows)
    monkeypatch.setattr(usage_measures, "compute_from", compute_from)
    monkeypatch.setattr(registration, "ledger_retention", ledger_retention)
    grouped = case in ("source", "idp_group")
    inp = CostSummaryInput(
        org="acme",
        from_date=TODAY,
        to_date=TODAY,
        group_by=[case if grouped else "namespace"],  # type: ignore[list-item]
        measures=[] if grouped else [case],  # type: ignore[list-item]
    )
    bag = request_work.RequestWork()
    with (
        request_work.http_owner({}),
        request_work.bind(bag),
        ch_module.query_tag("cost.summary req-1"),
    ):
        out = await cost_app.handle_cost_summary(inp)
        timing = server_timing_header(5, narrowed=False)
    work: tuple[float, ...] = (bag.ch_statements, bag.ch_read_rows, bag.ch_read_bytes)
    work += (bag.pg_statements, bag.pg_elapsed_ms)
    return out.model_dump(), work, timing, sent


def _same_whatever_team_b_holds(
    monkeypatch: pytest.MonkeyPatch, case: str, *, postgres: bool = False
) -> tuple[dict[str, Any], str, list[Sent]]:
    """The answer, `Server-Timing` and what each statement sent, after checking that they
    and the counted work are the same with and without team-b's data, and that the work
    is the ledger's read alone; the private statements name the op alone in
    `log_comment` and send no request id in a `query_id`, the ledger's both. A summary
    that reads compute holds its store parts back as well, so its `Server-Timing` has no
    `ch` part."""
    quiet = asyncio.run(_viewer_summary(monkeypatch, case, others=False, postgres=postgres))
    busy = asyncio.run(_viewer_summary(monkeypatch, case, others=True, postgres=postgres))
    assert busy == quiet
    answer, work, timing, sent = busy
    assert work == (1, LEDGER_ROWS, 100 * LEDGER_ROWS, 0, 0.0)
    if case == "compute":
        assert "ch;" not in timing, timing
    else:
        assert timing.endswith('ch;dur=1.0;desc="1 statement, 3 kB"'), timing
    assert set(sent) == {("cost.summary req-1", "req-1"), ("cost.summary", None)}
    assert sent.count(("cost.summary req-1", "req-1")) == 1
    return answer, timing, sent


@pytest.mark.parametrize("case", ["storage", "index_memory", "compute", "source"])
def test_a_measure_or_a_source_name_counts_no_work_on_the_request(
    monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    """A measure and the source names read past the viewer's scope (other namespaces'
    build units and registrations, the uploads' mining rows, each table's parts, every
    org's statements in the query log, for compute the org's ledger retention too), so
    they are the request's private work: the request's counted work, the viewer's `ch`
    part of `Server-Timing` (none for compute, whose summary holds its store parts back)
    and the ledger figures count the ledger's read alone, which its `(org, namespace,
    ...)` key bounds, the same whether team-b holds anything or not. A private statement carries the op alone in `log_comment` and no
    request id in a `query_id`, so no later summary's compute counts it. The answer holds
    team-a's figures alone."""
    answer, _timing, _sent = _same_whatever_team_b_holds(monkeypatch, case)
    sizes = {"storage": ("storage_bytes", 1000), "index_memory": ("index_memory_bytes", 8192)}
    if case in sizes:
        # Each plane holds a graph of team-a's: the documents' and the memories'.
        field, size = sizes[case]
        assert [(r["namespace"], r[field]) for r in answer["rows"]] == [("team-a", size)]
    elif case == "source":
        assert sorted((r["source"], r["source_name"]) for r in answer["rows"]) == sorted(
            [(SOURCE_A, "docs-a"), (UPLOADS_A, "Uploaded files in team-a")]
        )
    else:
        assert (answer["rows"], answer["total_compute_cpu_s"]) == ([], 0.5)


def test_index_memory_under_postgres_counts_no_postgres_work_on_the_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Under the Postgres authority the documents' build states are one Postgres
    statement over every build unit of the org, whose time grows with them: it counts in
    no `pg` part of the viewer's `Server-Timing`, with or without team-b's graphs."""
    answer, timing, _sent = _same_whatever_team_b_holds(monkeypatch, "index_memory", postgres=True)
    assert "pg;" not in timing
    assert [(r["namespace"], r["index_memory_bytes"]) for r in answer["rows"]] == [("team-a", 8192)]


@pytest.mark.parametrize("postgres", [False, True], ids=["clickhouse", "postgres"])
def test_a_summary_by_idp_group_counts_no_read_of_the_memberships_on_the_request(
    monkeypatch: pytest.MonkeyPatch, postgres: bool
) -> None:
    """The grouped read joins every membership of the org's groups, ClickHouse's own or,
    under the Postgres authority, the table the request reads from Postgres first and
    sends with it: the memberships' read and the grouped read are private work. The read
    of the totals reads the same ledger rows without the memberships, and it is the
    counted work, the same whatever groups team-b's people are in."""
    answer, timing, _sent = _same_whatever_team_b_holds(monkeypatch, "idp_group", postgres=postgres)
    assert "pg;" not in timing
    assert [(r["idp_group"], r["ops"]) for r in answer["rows"]] == [("group:eng", 1)]
    assert answer["total_ops"] == 1
