"""The TTL clause that reads each row's retention stamps
(`server/storage/retention_overrides.py::_fixed_ttl`): its size does not grow with the
namespaces, its hold list stays under the statement bound, and on a real table it deletes
what the stamps and the hold say. Which deployments get it: only the ClickHouse +
Postgres mode (`retention_state.stamped_clauses`); a ClickHouse-only deployment keeps the
clause that names each namespace and reads nothing to decide so."""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from server.core.datetimes import naive_utc_now
from server.core.retention_stamps import FOREVER_DAYS, STATEMENT_BYTES
from server.storage import retention_overrides, retention_state
from server.storage.retention_state import (
    HOLD_ORGS_CAP,
    HOLD_PAIRS_CAP,
    RETENTION,
    WARM,
    Hold,
    HoldOrg,
    HoldPair,
)
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl, run
from tests.unit.test_retention_overrides import _FakeSettings

READS = {"loom.conversations": frozenset({RETENTION})}


def _alter(table: str, settings_obj: Any = None, **kwargs: Any) -> str:
    out = retention_overrides.compute_alters(settings_obj or _FakeSettings(), **kwargs)
    return next(sql for target, sql, _ in out if target.table == table)


def _overrides(n: int) -> list[dict[str, Any]]:
    return [
        {"org": f"org-{i}", "namespace": f"ns-{i}", "retention_days": 30, "warm_days": 0}
        for i in range(n)
    ]


def test_the_clause_that_reads_stamps_is_one_size_for_any_number_of_namespaces() -> None:
    many = _overrides(10_000)
    named = _alter("loom.conversations", namespace_overrides=many)
    assert len(retention_overrides.alter_statement(named)) > STATEMENT_BYTES
    small = _alter("loom.conversations", namespace_overrides=many[:1], stamps=READS)
    large = _alter("loom.conversations", namespace_overrides=many, stamps=READS)
    assert small == large
    assert "multiIf" not in large and "org-1" not in large


def test_a_full_hold_list_renders_under_the_statement_bound() -> None:
    top = 2**64 - 1
    pairs = tuple(
        HoldPair("o" * 2048, f"n{i}", top - i, 36_500, 36_500) for i in range(HOLD_PAIRS_CAP + 5)
    )
    orgs = tuple(HoldOrg(f"org{i}", top - i, 36_500) for i in range(HOLD_ORGS_CAP + 5))
    sql = _alter(
        "loom.conversations",
        stamps=READS,
        holds={"loom.conversations": Hold(pairs, orgs)},
    )
    assert len(retention_overrides.alter_statement(sql).encode()) < STATEMENT_BYTES
    # Admission keeps the lists at their caps; the clause never renders past them.
    assert str(top - HOLD_PAIRS_CAP) not in sql
    assert str(top - HOLD_PAIRS_CAP + 1) in sql


def test_a_held_entry_carries_its_new_days_and_forever_renders_never() -> None:
    hold = Hold(
        pairs=(HoldPair("o", "a", 11, 400, 0), HoldPair("o", "f", 12, 0, 0)),
        orgs=(HoldOrg("p", 13, 5),),
    )
    sql = _alter("loom.conversations", stamps=READS, holds={"loom.conversations": hold})
    # A pair entry holds every row of the pair; one without days of its own or of its
    # org's holds at the table default, here forever.
    assert f"transform(cityHash64(org, namespace), [11, 12], [400, {FOREVER_DAYS}], 0)" in sql
    # An org entry holds only the rows without a namespace value of their own.
    assert "if(retention_days = 0, transform(cityHash64(org), [13], [5], 0), 0)" in sql
    assert f"if(retention_ttl_days = {FOREVER_DAYS}, toDateTime('2099-12-31 23:59:59')" in sql
    # The hold list renders once, under the name the expiry reads.
    assert sql.count("cityHash64(org, namespace)") == 1
    assert "ts, 3) + toIntervalDay(retention_ttl_days)" in sql


def test_the_memory_clause_keeps_a_callers_expiry_inside_the_retained_branch() -> None:
    sql = _alter("loom.memory", stamps={"loom.memory": frozenset({RETENTION})})
    never, _, retained = sql.partition("toDateTime('2099-12-31 23:59:59'), ")
    assert "coalesce(expires_at" not in never
    assert retained.startswith(
        "coalesce(expires_at, toDateTime64(created_at, 3) + toIntervalDay(retention_ttl_days))"
    )


def test_tiering_without_a_table_default_leaves_a_row_without_its_own_days_in_place() -> None:
    reads = {"loom.conversations": frozenset({RETENTION, WARM})}
    sql = _alter("loom.conversations", stamps=reads)
    assert (
        "if(warm_days > 0, ts + toIntervalDay(warm_days), toDateTime('2099-12-31 23:59:59'))"
        " TO VOLUME 'warm'" in sql
    )
    with_default = _alter(
        "loom.conversations", _FakeSettings(tiering_conversations_warm_days=7), stamps=reads
    )
    assert "ts + toIntervalDay(7)) TO VOLUME 'warm'" in with_default


def test_stamp_targets_follow_the_authority_and_the_warm_volume(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.core import pg

    warm = frozenset({"loom.conversations", "loom.memory_versions"})
    assert retention_overrides.stamp_targets("loom.audit_log", warm) == frozenset()
    assert retention_overrides.stamp_targets("loom.memory", warm) == {RETENTION}
    assert retention_overrides.stamp_targets("loom.conversations", warm) == {RETENTION, WARM}
    assert retention_overrides.stamp_targets("loom.memory_versions", warm) == {RETENTION}
    monkeypatch.setattr(pg, "enabled", lambda: True)
    assert retention_overrides.stamp_targets("loom.memory", warm) == frozenset()
    assert retention_overrides.stamp_targets("loom.chunks", warm) == frozenset()
    assert retention_overrides.stamp_targets("loom.agent_events", frozenset()) == {RETENTION}


class _NoReads:
    """A client a ClickHouse-only deployment never reaches for the retention clauses."""

    async def query_all(self, *_: Any, **__: Any) -> Any:
        raise AssertionError("read on a ClickHouse-only deployment")

    query_one = execute = insert = query_all


@pytest.mark.stamp_clauses
@pytest.mark.asyncio
async def test_a_clickhouse_only_deployment_reads_no_stamp_state() -> None:
    assert not retention_state.stamped_clauses()
    assert await retention_overrides.reading_stamps(_FakeSettings(), _NoReads(), fresh=True) == {}


@pytest.mark.stamp_clauses
@pytest.mark.asyncio
async def test_the_postgres_mode_reads_the_clauses_the_backfill_finished(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.core import pg

    async def warm(ch: Any, settings_obj: Any) -> frozenset[str]:
        return frozenset()

    async def done(ch: Any, *, fresh: bool = False) -> frozenset[tuple[str, str]]:
        return frozenset({("loom.conversations", RETENTION), ("loom.memory", RETENTION)})

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(retention_overrides, "warm_volume_tables", warm)
    monkeypatch.setattr(retention_state, "backfilled", done)
    got = await retention_overrides.reading_stamps(_FakeSettings(), _NoReads())
    # memory has no stamp to read under the Postgres authority; agent_events waits.
    assert got == {"loom.conversations": frozenset({RETENTION})}


@pytest.mark.asyncio
async def test_the_restamp_and_backfill_workers_do_nothing_on_a_clickhouse_only_deployment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.erasure.workers import retention_backfill, retention_restamp

    def no_client() -> Any:
        raise AssertionError("a ClickHouse-only pass reached ClickHouse")

    monkeypatch.setattr(retention_restamp, "get_client", no_client)
    monkeypatch.setattr(retention_backfill, "get_client", no_client)
    assert "skipped" in await retention_restamp.run_pass()
    assert "skipped" in await retention_backfill.run_pass()


@pytest.mark.asyncio
async def test_only_the_postgres_mode_gives_a_stamped_batch_a_send_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.core import pg, retention_stamps

    rows = [{"org": "o", "namespace": "n"}]
    assert await retention_stamps.stamp_rows(None, "loom.conversations", rows) is None
    monkeypatch.setattr(pg, "enabled", lambda: True)
    deadline = await retention_stamps.stamp_rows(None, "loom.conversations", rows)
    assert deadline is not None
    token = retention_stamps.send_by(deadline - 3_600)
    try:
        with pytest.raises(Exception, match="too old to send"):
            retention_stamps.refuse_late_send("loom.conversations")
    finally:
        retention_stamps.reset_send_by(token)
    retention_stamps.refuse_late_send("loom.conversations")  # no batch, no deadline


@pytest.mark.asyncio
async def test_an_org_default_is_refused_on_a_clickhouse_only_deployment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.core.errors import PreconditionFailedError
    from server.identity.app import org_retention

    with pytest.raises(PreconditionFailedError, match="Postgres memory authority"):
        await org_retention._refuse_before_switch(_NoReads())


def _row(org: str, namespace: str, days: int, org_days: int, age_days: int) -> dict[str, Any]:
    return {
        "org": org,
        "namespace": namespace,
        "agent": "a",
        "thread_id": "t",
        "msg_id": f"{org}/{namespace}",
        "role": "user",
        "content": "turn",
        "ts": (naive_utc_now() - timedelta(days=age_days)).isoformat(sep=" "),
        "retention_days": days,
        "org_retention_days": org_days,
    }


@pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")
@pytest.mark.asyncio
async def test_on_a_real_table_the_stamps_and_the_hold_decide_what_goes(tmp_path: Path) -> None:
    ch = KeptCH(tmp_path, ddl("conversations"))
    (hashes,) = run(
        [],
        "SELECT cityHash64('o', 'held') AS pair, cityHash64('p') AS org",
    )
    hold = Hold(
        pairs=(HoldPair("o", "held", int(hashes["pair"]), 30, 0),),
        orgs=(HoldOrg("p", int(hashes["org"]), 10),),
    )
    sql = _alter("loom.conversations", stamps=READS, holds={"loom.conversations": hold})
    await ch.execute(retention_overrides.alter_statement(sql))
    rows = [
        _row("o", "short", 1, 0, 2),  # its own day is past
        _row("o", "kept", 0, 0, 2),  # no retention anywhere
        _row("o", "held", 1, 0, 2),  # lengthened to 30 and not restamped yet
        _row("p", "plain", 0, 1, 2),  # its org's default lengthened to 10 and held
        _row("p", "own", 1, 1, 2),  # its own day wins over the org's hold
        _row("q", "plain", 0, 1, 2),  # its org's default is past
        _row("q", "own", 30, 1, 2),  # its own 30 days win over the org's 1
    ]
    await ch.insert("loom.conversations", rows)
    await ch.execute("OPTIMIZE TABLE loom.conversations FINAL")
    left = await ch.query_all(
        "SELECT org, namespace FROM loom.conversations ORDER BY org, namespace"
    )
    assert [(r["org"], r["namespace"]) for r in left] == [
        ("o", "held"),
        ("o", "kept"),
        ("p", "plain"),
        ("q", "own"),
    ]


@pytest.mark.asyncio
async def test_the_expiry_sweep_leaves_to_the_ttl_only_what_the_installed_clause_deletes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.core import pg
    from server.memory.store import sweeps

    async def stamped(settings_obj: Any, ch: Any, **_: Any) -> dict[str, frozenset[str]]:
        return {"loom.memory": frozenset({RETENTION})}

    # The clause that names each namespace deletes their own retention only.
    named = await sweeps._not_ttl_managed(_NoReads())
    assert "loom.namespaces" in named and "loom.org_retention" not in named
    # The clause that reads the stamps also deletes an org default's rows.
    monkeypatch.setattr(retention_overrides, "reading_stamps", stamped)
    assert "loom.org_retention" in await sweeps._not_ttl_managed(_NoReads())
    # Under the Postgres authority loom.memory has no retention TTL.
    monkeypatch.setattr(pg, "enabled", lambda: True)
    assert await sweeps._not_ttl_managed(_NoReads()) == ""


@pytest.mark.asyncio
async def test_a_lengthening_a_full_hold_list_cannot_take_answers_retry_after(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.core.errors import OverloadedError
    from server.settings import settings
    from server.storage import retention_admission

    table = "loom.conversations"
    full_orgs = tuple(HoldOrg(f"org{i}", i, 30) for i in range(HOLD_ORGS_CAP))
    share = tuple(HoldPair("big", f"n{i}", i, 30, 0) for i in range(3))
    hold = Hold(pairs=share, orgs=full_orgs)

    async def held_tables(ch: Any) -> list[str]:
        return [table]

    async def holds(ch: Any, tables: list[str]) -> dict[str, Hold]:
        return {table: hold}

    async def states(ch: Any) -> dict[str, Any]:
        return {}

    async def lightweight(ch: Any) -> bool:
        return True

    monkeypatch.setattr(retention_admission, "held_tables", held_tables)
    monkeypatch.setattr(retention_state, "holds", holds)
    monkeypatch.setattr(retention_state, "table_states", states)
    monkeypatch.setattr(retention_state, "lightweight_updates", lightweight)
    monkeypatch.setattr(settings, "retention_hold_pairs_per_org", 3)
    with pytest.raises(OverloadedError) as refused:
        await retention_admission.admit(None, "org-new", None)
    # No hold run yet: one starts at the next pass.
    assert refused.value.extra["retry_after_s"] == settings.retention_reconcile_interval_seconds
    await retention_admission.admit(None, "org1", None)  # already held: keeps its entry
    with pytest.raises(OverloadedError):
        await retention_admission.admit(None, "big", "n-new")  # past the org's share
    await retention_admission.admit(None, "big", "n1")
    await retention_admission.admit(None, "small", "n")
