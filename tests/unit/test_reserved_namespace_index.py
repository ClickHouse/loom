"""An org admin's ledger reads skip the granules of mirrors, code stores and derived
shadows. Their scope leaves those namespaces out by the form of their names
(`naming.not_reserved_sql`), a term the sort key cannot narrow to, so each ledger table
carries a minmax skip index on the same expression, and the rows a read counts do not
grow with those namespaces' rows. The reads run on clickhouse-local against the
production table definitions."""

from __future__ import annotations

import asyncio
import re
from datetime import date
from pathlib import Path
from typing import Any

import pytest

from server.auth import context as auth_context
from server.auth.jwt import AuthInfo
from server.core import naming
from server.insights.store import cost as cost_store
from server.operations.base import Role
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl

sql_test = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

# The tables an org-wide scope reads the ledger from: both event streams, the cost
# roll-up and the turn ledger.
LEDGER_TABLES = (
    "agent_events",
    "agent_events_private",
    "agent_cost_rollup_daily",
    "agent_turn_usage",
)
ORG = "acme"
# The rows of a granule, as each ledger table declares it.
GRANULE = 8192
# A mirror, a code store and a derived shadow, each of many granules.
RESERVED = ("acl-0123456789abcdef01234567", "crs-0123456789abcdef01234567", "team-a~derived")
RESERVED_GRANULES = 16
# What the admin reads: a namespace, and one whose name starts as a mirror's does but is
# not of its form, which sorts between the mirror and the code store.
SHOWN = {"team-a": 50, "acl-team": 7}
# A namespace the admin is not shown, as a restricted one it holds no grant for.
HIDDEN = ("team-hidden",)
ADMIN = AuthInfo(
    subject="owner", org=ORG, namespaces=("*",), roles=(Role.ORG_ADMIN,), is_service_account=False
)
# Every row's day, the summary's window and the month the roll-up's marks name: the
# statements read no clock.
DAY = date(2026, 6, 10)
WINDOW = (date(2026, 6, 1), date(2026, 6, 30))


def test_each_ledger_table_indexes_the_reserved_name_term() -> None:
    """Fails when a ledger table loses its index, or the index's expression drifts from
    the term `not_reserved_sql` negates: ClickHouse matches an index to a condition by
    its expression, so a different text is an index no read uses."""
    for table in LEDGER_TABLES:
        indexes = re.findall(
            r"INDEX reserved_namespace_minmax (.+) TYPE (\w+) GRANULARITY (\d+)", ddl(table)
        )
        assert indexes == [(naming.reserved_name_sql(), "minmax", "1")], table
    assert naming.not_reserved_sql() == f"NOT {naming.reserved_name_sql()}"


def _rows(table: str, namespace: str, n: int) -> str:
    """`n` rows of `namespace` in `table` on `DAY`, each its own key."""
    at = f"toDateTime64('{DAY} 12:00:00', 3)"
    if table.startswith("agent_events"):
        return (
            f"INSERT INTO loom.{table} (ts, org, namespace, agent, operation, ingested_at, "
            f"upstream_cost_usd) SELECT {at}, '{ORG}', '{namespace}', toString(number), "
            f"'memory.ask', {at}, 0.001 FROM numbers({n})"
        )
    if table == "agent_cost_rollup_daily":
        return (
            f"INSERT INTO loom.{table} (org, namespace, agent, day, operation, ops_state) "
            f"SELECT '{ORG}', '{namespace}', toString(number), toDate('{DAY}'), 'memory.ask', "
            f"countState() FROM numbers({n}) GROUP BY number"
        )
    return (
        f"INSERT INTO loom.{table} (org, namespace, session_id, message_id, turn_at, version) "
        f"SELECT '{ORG}', '{namespace}', 's', toString(number), {at}, 1 FROM numbers({n})"
    )


class CountedCH(KeptCH):
    """The ledger tables, each holding `SHOWN` and `reserved` rows of each of `RESERVED`,
    merged into one part, read as a KeptCH that keeps the rows ClickHouse read for each
    statement it answers. agent_events refuses a mirror's rows, which go to
    agent_events_private."""

    def __init__(self, path: Path, reserved: int) -> None:
        setup = [ddl(table) for table in LEDGER_TABLES]
        for table in LEDGER_TABLES:
            setup += [_rows(table, ns, n) for ns, n in SHOWN.items()]
            setup += [
                _rows(table, ns, reserved)
                for ns in RESERVED
                if not (table == "agent_events" and naming.is_mirror_name(ns))
            ]
            setup.append(f"OPTIMIZE TABLE loom.{table} FINAL")
        super().__init__(path, *setup)
        self.read: list[int] = []

    async def query_all(self, sql: str, params: dict[str, Any] | None = None, **kw: Any) -> Any:
        self.read.append(self.rows_read(sql, params, settings=kw.get("settings")))
        return await super().query_all(sql, params, **kw)


async def _admin_reads(ch: CountedCH) -> list[dict[str, int]]:
    """What each counted ledger read of an org admin answers by namespace: the ops of
    `cost.summary`'s roll-up and scan, then the turns of `cost.agent_summary`'s turn
    ledger, under the scope both ops build (`resolve_org_scope`)."""
    scope = await auth_context.resolve_org_scope(ORG)
    assert naming.not_reserved_sql() in scope.where and scope.hidden == HIDDEN
    assert scope.params["col_readable"] == []
    where, params = cost_store.summary_where(
        ORG, *WINDOW, scope_where=scope.where, scope_params=dict(scope.params), filters={}
    )
    answers = []
    for scan in (False, True):
        rows = await cost_store.summary_rows(
            where,
            params,
            dims=["namespace"],
            scan=scan,
            include_cache=False,
            include_marked=True,
            unpriced_marked=True,
            groups=None,
            ch=ch,
        )
        answers.append({r["namespace"]: int(r["ops"]) for r in rows})
    turns = await cost_store.agent_summary_rows(
        ORG,
        *WINDOW,
        dims=["namespace"],
        namespace=None,
        scope_where=scope.where,
        scope_params=dict(scope.params),
        agent=None,
        consumer=None,
        ch=ch,
    )
    answers.append({r["namespace"]: int(r["turns"]) for r in turns})
    return answers


@sql_test
def test_an_org_admins_ledger_reads_read_only_the_reserved_rows_at_a_shown_namespaces_edge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an org admin's counted ledger read reads a mirror's, a code store's or a
    derived shadow's rows past the granules at the edges of a shown namespace's key range,
    or when the read drops a shown row, a namespace whose name only starts as a reserved
    one does included. The admin's scope also leaves out a namespace it is not shown and
    the collections it cannot read."""

    async def hidden(org: str) -> list[str]:
        return list(HIDDEN)

    async def no_collections(org: str) -> list[str]:
        return []

    async def no_marks(ch: Any) -> tuple[date, cost_store.Marks]:
        """The roll-up's marks with no fold yet: none, in the month of `DAY`."""
        return DAY.replace(day=1), {}

    monkeypatch.setattr(auth_context, "current_auth", lambda: ADMIN)
    monkeypatch.setattr(auth_context, "org_wide_read_hidden", hidden)
    monkeypatch.setattr(auth_context, "readable_collections", no_collections)
    monkeypatch.setattr(cost_store, "rollup_marks", no_marks)
    ch = CountedCH(tmp_path, RESERVED_GRANULES * GRANULE)
    # With no marks the roll-up counts its own rows and both streams' rows, which it has
    # not folded; the scan counts both streams' rows, the turn ledger its own.
    assert asyncio.run(_admin_reads(ch)) == [
        {ns: 3 * n for ns, n in SHOWN.items()},
        {ns: 2 * n for ns, n in SHOWN.items()},
        SHOWN,
    ]
    # In each table every shown namespace meets a reserved one at both ends of its key
    # range. The granule at each edge can hold reserved rows, and under FINAL ClickHouse
    # also reads the granule past it, for the versions of the keys at the edge.
    edges = 2 * len(SHOWN)
    # The roll-up reads its table and both event streams, the scan both streams, the turn
    # ledger its table under FINAL.
    for read, tables in zip(ch.read, (3, 2, 1), strict=True):
        assert read <= 2 * edges * GRANULE * tables, ch.read
