"""The retention restamp and backfill (`server/erasure/workers/retention_restamp.py`,
`server/erasure/workers/retention_backfill.py`): which changes a run takes and in what
order, the statements it sends and their size, when a daily or a hold run starts, and the
backfill's statement on a real table."""

from __future__ import annotations

import re
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from clickhouse_connect.driver.binding import format_bind_value

from server.core.retention_stamps import EPOCH, STATEMENT_BYTES
from server.erasure.domain import retention_restamp as plan
from server.erasure.domain.retention_restamp import Entry
from server.erasure.store import retention_backfill as backfill_store
from server.erasure.store import retention_restamp as store
from server.erasure.workers import retention_restamp as worker
from server.settings import settings
from server.storage import retention_state
from server.storage.retention_state import RETENTION, TableState
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl

NOW = datetime(2026, 6, 1, 12, 0, 0)


def _entry(org: str, namespace: str, minutes_ago: int, days: int = 30, **kw: Any) -> Entry:
    return Entry(org, namespace, NOW - timedelta(minutes=minutes_ago), days, **kw)


def test_a_change_waits_out_the_eligibility_delay() -> None:
    delay = retention_state.eligibility_delay_s()
    assert delay == 300 + int(settings.ch_timeout_write_s) + 5
    young = _entry("o", "a", 0)
    old = _entry("o", "b", delay // 60 + 1)
    assert plan.eligible([young, old], NOW, delay) == [old]


def test_a_run_takes_orgs_in_turn_and_one_orgs_changes_in_order() -> None:
    big = [_entry("x", f"n{i:05d}", 1_000 - i) for i in range(500)]
    y = _entry("y", "a", 10)
    z = _entry("z", "", 5)  # an org default counts as one entry
    taken = plan.take([*big, y, z], per_org=100)
    # The first round holds one of each org, oldest org first.
    assert [(e.org, e.namespace) for e in taken[:3]] == [("x", "n00000"), ("y", "a"), ("z", "")]
    assert sum(e.org == "x" for e in taken) == 100
    xs = [e for e in taken if e.org == "x"]
    assert xs == sorted(xs, key=lambda e: e.changed_at)


def test_an_org_default_never_goes_before_an_earlier_change_in_its_org() -> None:
    own = _entry("o", "p", 20)
    default = _entry("o", "", 10, days=1)
    assert [e.namespace for e in plan.take([default, own], per_org=1)] == ["p"]


def _rendered(statement: plan.Statement, *, warm: bool) -> int:
    set_clause, where, params = store.restamp_sql(statement, retention=True, warm=warm)
    sql = f"UPDATE loom.conversations SET {set_clause} WHERE {where}"
    return len(sql.encode()) + sum(len(format_bind_value(v).encode()) for v in params.values())


@pytest.mark.parametrize("warm", [False, True])
def test_every_restamp_statement_renders_under_the_bound(warm: bool) -> None:
    widest = [_entry("o" * 2048, f"{i:0128d}", 1, days=36_500, warm=36_500) for i in range(1_000)]
    statements = store.statements(widest, warm=warm)
    assert sum(len(s.entries) for s in statements) == 1_000
    assert len(statements) > 1
    assert all(_rendered(s, warm=warm) < STATEMENT_BYTES for s in statements)
    typical = [_entry(f"org-{i % 50}", f"ns-{i}", 1) for i in range(50_000)]
    assert (
        len(store.statements(typical, warm=False)) <= settings.retention_restamp_statements_per_run
    )


def test_a_restamp_sets_only_the_stamps_the_clause_reads() -> None:
    pairs = plan.Statement((_entry("o", "a", 1, days=7, warm=3),))
    set_clause, where, params = store.restamp_sql(pairs, retention=True, warm=False)
    assert "warm_days" not in set_clause and "org_retention_days" not in set_clause
    assert params["keys"] == ["o\0a"] and params["days"] == [7]
    assert where == "(org, namespace) IN {pairs:Array(Tuple(String, String))}"
    orgs = plan.Statement((_entry("o", "", 1, days=1),))
    set_clause, where, params = store.restamp_sql(orgs, retention=True, warm=True)
    assert set_clause.startswith("org_retention_days = transform(org,")
    assert where == "org IN {orgs:Array(String)}" and params == {"orgs": ["o"], "days": [1]}
    assert store.restamp_sql(orgs, retention=False, warm=True) == ("", "", {})


def _state(**kw: Any) -> TableState:
    return TableState("loom.conversations", **kw)


def test_a_daily_run_starts_once_per_interval_and_takes_an_orgs_share(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "retention_restamp_interval_s", 7_200)
    monkeypatch.setattr(settings, "retention_restamp_pairs_per_org", 2)
    ready = [_entry("o", f"n{i}", 60 - i) for i in range(3)] + [_entry("p", "a", 30)]
    chosen, state = worker._choose(ready, _state(), NOW, rewrite=False)
    assert [(e.org, e.namespace) for e in chosen] == [("o", "n0"), ("p", "a"), ("o", "n1")]
    assert state.daily_at == NOW
    later = NOW + timedelta(hours=1)
    assert worker._choose([_entry("o", "b", 60)], state, later, rewrite=False)[0] == []
    later = NOW + timedelta(hours=2)
    assert worker._choose([_entry("o", "b", 60)], state, later, rewrite=False)[0]


def test_the_org_retention_ops_are_org_admin_ops() -> None:
    from server.operations.base import Role
    from server.operations.registry import OPERATIONS_BY_NAME

    for name in ("org.retention", "org.set_retention"):
        op = OPERATIONS_BY_NAME[name]
        assert op.required_role == Role.ORG_ADMIN and op.skip_namespace_authz, name
    assert OPERATIONS_BY_NAME["org.set_retention"].audit


def test_an_issued_entry_goes_on_inside_the_interval() -> None:
    issued = _entry("o", "a", 60, issued_changed_at=NOW - timedelta(hours=1))
    chosen, _ = worker._choose([issued], _state(daily_at=NOW), NOW, rewrite=False)
    assert chosen == [issued]


def test_a_hold_run_starts_at_its_interval_or_early_when_the_list_fills(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lengthened = NOW - timedelta(hours=1)
    held = [_entry("o", f"n{i}", 60, lengthened_at=lengthened) for i in range(3)]
    state = _state(daily_at=NOW, hold_at=NOW - timedelta(minutes=30))
    assert worker._choose(held, state, NOW, rewrite=False)[0] == []
    monkeypatch.setattr(settings, "retention_hold_pairs_per_org", 3)
    # An org at its share starts one early, but never within an hour of the last.
    assert worker._choose(held, state, NOW, rewrite=False)[0] == []
    state = replace(state, hold_at=NOW - timedelta(hours=2))
    chosen, after = worker._choose(held, state, NOW, rewrite=False)
    assert chosen == held and after.hold_at == NOW


def test_a_rewrite_path_table_does_its_hold_work_in_its_one_run() -> None:
    held = [_entry("o", "a", 60, lengthened_at=NOW - timedelta(hours=1))]
    state = _state(daily_at=NOW - timedelta(days=1), hold_at=NOW - timedelta(days=1))
    assert worker._choose(held, state, NOW, rewrite=True)[0] == []
    state = replace(state, daily_at=NOW - timedelta(days=8))
    chosen, after = worker._choose(held, state, NOW, rewrite=True)
    assert chosen == held and after.daily_at == after.hold_at == NOW


def test_a_finished_mutation_restamp_also_covers_the_lowering_it_applied() -> None:
    lowered = NOW - timedelta(hours=2)
    e = _entry("o", "a", 120, lowered_at=lowered, issued_changed_at=NOW - timedelta(hours=2))
    (done,) = worker._done([e], rewrote=True)
    assert done.done_changed_at == e.issued_changed_at and done.recalc_lowered_at == lowered
    assert worker._done([e])[0].recalc_lowered_at == EPOCH
    assert not done.issued and done.issued_tag == ""


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("retention_hold_restamp_interval_s", 3_599),
        ("retention_restamp_rewrite_interval_s", 86_399),
        ("retention_patch_fold_age_s", 86_399),
        ("retention_hold_pairs_per_org", 2_001),
        ("namespace_retention_cache_ttl_s", 301),
        ("retention_restamp_statements_per_run", 501),
    ],
)
def test_a_restamp_setting_out_of_its_bounds_is_refused(name: str, value: int) -> None:
    from pydantic import ValidationError

    from server.settings.catalog import StorageSettings

    with pytest.raises(ValidationError):
        StorageSettings(**{name: value})


def test_the_eligibility_delay_counts_the_catalog_cap_not_the_current_ttl(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.settings.catalog import retention_cache_cap_s

    monkeypatch.setattr(settings, "namespace_retention_cache_ttl_s", 10)
    assert retention_cache_cap_s() == 300
    assert retention_state.eligibility_delay_s() == 300 + int(settings.ch_timeout_write_s) + 5


def _turn(org: str, namespace: str, days: int, org_days: int) -> dict[str, Any]:
    return {
        "org": org,
        "namespace": namespace,
        "agent": "a",
        "thread_id": "t",
        "msg_id": f"{org}/{namespace}",
        "role": "user",
        "content": "turn",
        "retention_days": days,
        "org_retention_days": org_days,
    }


@pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")
@pytest.mark.asyncio
async def test_a_backfill_range_sets_every_rows_stamps_to_the_directorys(tmp_path: Path) -> None:
    ch = KeptCH(tmp_path, ddl("conversations"))
    await ch.insert(
        "loom.conversations",
        [
            _turn("o", "a", 0, 0),  # written before stamping: its own 7 is missing
            _turn("o", "b", 30, 0),  # copied with another namespace's stamp
            _turn("o", "c", 0, 0),  # nothing to set
            _turn("p", "d", 0, 9),  # its org's default was cleared
            _turn("q", "e", 0, 0),  # past the range
        ],
    )
    item = backfill_store.Item
    r = backfill_store.Range(
        lo=("", ""),
        hi=("q", ""),
        pairs=(item("o", "a", 7, EPOCH),),
        orgs=(item("o", "", 3, EPOCH),),
    )
    set_clause, where, params = backfill_store.range_sql(RETENTION, r)
    sql = f"ALTER TABLE loom.conversations UPDATE {set_clause} WHERE {where}"
    # The keys hold a NUL byte, which no command-line parameter carries: inline them.
    sql = re.sub(
        r"\{(\w+):[^}]+\}",
        lambda m: format_bind_value(params[m[1]], top_level=False).replace("\x00", "\\0"),
        sql,
    )
    await ch.execute(sql + " SETTINGS mutations_sync = 2")
    rows = await ch.query_all(
        "SELECT namespace, retention_days AS d, org_retention_days AS od"
        " FROM loom.conversations ORDER BY namespace"
    )
    assert [(r["namespace"], r["d"], r["od"]) for r in rows] == [
        ("a", 7, 3),
        ("b", 0, 3),
        ("c", 0, 3),
        ("d", 0, 0),
        ("e", 0, 0),
    ]


class _Inserts:
    def __init__(self) -> None:
        self.rows: dict[str, list[dict[str, Any]]] = {}

    async def insert(self, table: str, rows: list[dict[str, Any]], **_: Any) -> None:
        self.rows.setdefault(table, []).extend(rows)

    async def query_all(self, *_: Any, **__: Any) -> list[Any]:
        return []


@pytest.mark.asyncio
async def test_the_marker_and_table_state_writes_carry_every_column() -> None:
    from tests.unit.schema_ddl import columns

    ch = _Inserts()
    await backfill_store.write_marker(backfill_store.Marker("loom.conversations", RETENTION), ch=ch)
    await retention_state.write_table_state(ch, _state())
    await store.record("loom.conversations", [_entry("o", "a", 1)], ch=ch)
    for table, (row,) in ch.rows.items():
        assert set(row) == set(columns(table.removeprefix("loom."))), table
    assert set(ch.rows) == {
        "loom.retention_backfills",
        "loom.retention_tables",
        "loom.retention_restamps",
    }


@pytest.mark.asyncio
async def test_an_org_default_row_carries_every_column(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.identity.api.models_org_retention import OrgSetRetentionInput
    from server.identity.app import org_retention
    from tests.unit.schema_ddl import columns

    written: list[dict[str, Any]] = []

    async def no_refusal(ch: Any) -> None:
        return None

    async def org_row(org: str, *, ch: Any = None) -> None:
        return None

    async def insert_org_row(row: dict[str, Any], *, ch: Any = None) -> None:
        written.append(row)

    async def admit(ch: Any, org: str, namespace: Any) -> None:
        return None

    async def applies_by(ch: Any, org: str, **_: Any) -> None:
        return None

    from server.storage import retention_admission

    monkeypatch.setattr(org_retention, "_refuse_before_switch", no_refusal)
    monkeypatch.setattr(org_retention, "one_org", lambda org: None)
    monkeypatch.setattr(org_retention, "caller", lambda: ("admin", None))
    monkeypatch.setattr(org_retention, "get_client", lambda: None)
    monkeypatch.setattr(org_retention.repo, "org_row", org_row)
    monkeypatch.setattr(org_retention.repo, "insert_org_row", insert_org_row)
    monkeypatch.setattr(retention_admission, "admit", admit)
    monkeypatch.setattr(retention_admission, "applies_by", applies_by)
    out = await org_retention.handle_org_set_retention(
        OrgSetRetentionInput(org="o", retention_days=30)
    )
    (row,) = written
    assert set(row) == set(columns("org_retention"))
    assert out.retention_days == 30 and row["retention_changed_at"] == row["updated_at"]
    # 0 -> 30 days keeps rows for less than forever: a lowering, not a lengthening.
    assert row["retention_lowered_at"] == row["updated_at"]
    assert row["retention_lengthened_at"] == EPOCH
