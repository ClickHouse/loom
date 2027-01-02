"""The readers of the ledger that serve who called, which op, when and what it cost count a
row that carries labels (`event_source.ROW_LABELS`) only for a caller those labels serve,
on clickhouse-local over the production table definitions.

Each case files one call every reader is served and one whose labels the caller is served
or not (`event_reads.judge`, faked here: `audit_label.served` has its own tests), and reads
it back: `cost.summary` on the roll-up and on the events, `session.receipt`'s ledger reads,
`erasure.export`'s ledger section, `policy.decisions`, a policy leaf for the gate and for
`policy.check`, and the admin route's alert counts. A reader serves the same shape whether
or not its window holds such a row.
"""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest

from server.core import request_work
from server.core.event_source import ROW_LABELS
from server.core.sql_literal import sql_string
from server.observability.store import event_reads
from tests.unit.clickhouse_local import CLICKHOUSE, ROOT, LocalCH, RecordedCH, ddl

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

ORG, NS = "o", "n"
# A label entry as a ledger row stores it, and one no caller here is served.
LABEL = json.dumps({"row_labels": [{"namespace": "n~derived", "label_set_id": 7}]})
OTHER = json.dumps({"row_labels": [{"namespace": "n~derived", "label_set_id": 8}]})
# A fixed instant of yesterday, so each statement's fold of the roll-up agrees with the
# last: the fold reads the clock, and clickhouse-local runs the setup again each statement.
AT = "toDateTime64(yesterday(), 3, 'UTC') + INTERVAL 1 HOUR"
EVENTS = (ddl("agent_events"), ddl("agent_events_private"))


@pytest.fixture
def served(monkeypatch: pytest.MonkeyPatch) -> Iterator[set[str]]:
    """The labels the request is served, judged as `event_reads.judge` would, inside a bound
    request (a read outside one serves no label)."""
    shown: set[str] = set()

    async def judge(org: str, labels: list[str]) -> list[str]:
        return [label for label in labels if label in shown]

    monkeypatch.setattr(event_reads, "judge", judge)
    with request_work.bind(request_work.RequestWork()):
        yield shown


def _call(agent: str, labels: str = "", *, cost: float = 1.0, at: str = AT, **columns: Any) -> str:
    """The insert of one request's ledger row in `NS` at `at`, carrying `labels`."""
    row = {
        "org": ORG,
        "namespace": NS,
        "agent": agent,
        "user_id": "u",
        "session_id": "s",
        "operation": "memory.get_by_id",
        "kind": "request",
        "request_id": f"r-{agent}",
        "upstream_cost_usd": cost,
        "latency_ms": 5,
        "success": 1,
        ROW_LABELS: labels,
        **columns,
    }
    names = ", ".join(["ts", "ingested_at", *row])
    values = ", ".join([at, at, *(repr(v) for v in row.values())])
    return f"INSERT INTO loom.agent_events ({names}) VALUES ({values})"


def _fold() -> str:
    """The roll-up's refresh as one statement: the view's query, inserted into its table."""
    schema = (ROOT / "schemas" / "schema.sql").read_text()
    head = "CREATE MATERIALIZED VIEW IF NOT EXISTS loom.agent_cost_rollup_refresh\n"
    stmt = schema.split(head, 1)[1].split(";\n", 1)[0]
    columns, query = stmt.split("\nAS WITH", 1)
    names = re.findall(r"`(\w+)`", columns)
    return f"INSERT INTO loom.agent_cost_rollup_daily ({', '.join(names)}) WITH{query}"


class _CostCH(RecordedCH):
    """A `RecordedCH` that answers the roll-up's marks typed, as the server's client does."""

    async def query_all(self, sql: str, params: dict[str, Any] | None = None, **kw: Any) -> Any:
        return [_typed(r) for r in await super().query_all(sql, params, **kw)]


def _typed(row: dict[str, Any]) -> dict[str, Any]:
    def day(v: str) -> date:
        return date.fromisoformat(v)

    def instant(v: str) -> datetime:
        return datetime.fromisoformat(v).replace(tzinfo=UTC)

    typed = dict(row)
    for key, cast in (("this_month", day), ("mark_month", day), ("mark", instant)):
        if isinstance(row.get(key), str):
            typed[key] = cast(row[key])
    if isinstance(row.get("mark_since"), str):
        typed["mark_since"] = instant(row["mark_since"])
    if "marks" in row:
        typed["marks"] = [(day(d), instant(m), instant(t)) for d, m, t in row["marks"]]
    return typed


def _summary(ch: LocalCH, **kw: Any) -> Any:
    from server.insights.api.models_cost import CostSummaryInput
    from server.insights.app import cost

    today = datetime.now(UTC).date()
    inp = CostSummaryInput(
        org=ORG, namespace=NS, from_date=today - timedelta(days=2), to_date=today, **kw
    )
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(cost, "get_client", lambda: ch)
        return asyncio.run(cost.handle_cost_summary(inp))


@pytest.mark.parametrize("by_user", [False, True], ids=["rollup", "events"])
def test_cost_summary_counts_a_labelled_call_only_for_a_caller_its_labels_serve(
    served: set[str], by_user: bool
) -> None:
    """Fails when `cost.summary` counts the spend or ops of a call whose labels the caller
    is not served, on the roll-up (which folds no such call) or on the events (a user
    filter), or leaves out one it is served, or when which read it takes, and so the shape
    of its rows, turns on whether its window holds such a call."""
    setup = [*EVENTS, ddl("agent_cost_rollup_daily"), _call("a"), _call("b", LABEL, cost=2.0)]
    kw: dict[str, Any] = {"user_id": "u"} if by_user else {}
    shapes = []
    for shown, ops, usd in ((set(), 1, 1.0), ({LABEL}, 2, 3.0)):
        served.clear()
        served.update(shown)
        ch = _CostCH(*setup, _fold())
        out = _summary(ch, **kw)
        assert (out.total_ops, float(out.total_cost_usd)) == (ops, usd)
        shapes.append([sql for sql, _, _ in ch.answers if "DISTINCT row_labels" not in sql])
    plain = _CostCH(*EVENTS, ddl("agent_cost_rollup_daily"), _call("a"), _fold())
    assert _summary(plain, **kw).total_ops == 1
    unlabelled = [sql for sql, _, _ in plain.answers if "DISTINCT row_labels" not in sql]
    assert shapes[0] == shapes[1] == unlabelled
    assert any("agent_cost_rollup_daily" in sql for sql in unlabelled) is not by_user


def test_the_roll_up_folds_no_labelled_call() -> None:
    """Fails when the roll-up's refresh folds a call that carries labels into the states
    every summary merges: the roll-up cannot judge a caller, and keeps the rows no summary
    may count for every caller apart (`labelled_ops_state`)."""
    from tests.unit import clickhouse_local

    rows = clickhouse_local.run(
        [*EVENTS, ddl("agent_cost_rollup_daily"), _call("a"), _call("b", LABEL), _fold()],
        "SELECT agent, countMerge(ops_state) AS ops, countMerge(labelled_ops_state) AS held "
        "FROM loom.agent_cost_rollup_daily WHERE org != '' GROUP BY agent ORDER BY agent",
    )
    assert [(r["agent"], int(r["ops"]), int(r["held"])) for r in rows] == [
        ("a", 1, 0),
        ("b", 0, 1),
    ]


def test_session_receipt_takes_no_namespace_or_spend_from_a_call_it_is_not_served(
    served: set[str],
) -> None:
    """Fails when `session.receipt` finds the session in a namespace whose only call of it
    carries labels, which no read judges before the namespaces are known, or counts the
    spend of a call whose labels the caller is not served."""
    from server.core.session_sql import SessionRows
    from server.insights.store import session_cost

    only_labelled = _call("c", LABEL, namespace="c", request_id="r-c")
    ch = LocalCH(*EVENTS, _call("a"), _call("b", LABEL, cost=2.0), only_labelled)
    since, until = datetime.now(UTC) - timedelta(days=3), datetime.now(UTC)
    found = asyncio.run(
        session_cost.ledger_namespaces(ORG, "s", [], since=since, until=until, ch=ch)
    )
    assert [n.namespace for n in found] == [NS]
    rows = SessionRows(ORG, "s", (), (NS,), (NS,), ("x",), since, until)
    for shown, usd in ((set(), 1.0), ({LABEL}, 3.0)):
        served.clear()
        served.update(shown)
        labels = asyncio.run(session_cost.served_labels(rows, ch=ch))
        (spent,) = asyncio.run(session_cost.ledger_cost(rows, [], [], labels, ch=ch))
        assert float(spent.usd) == usd


def test_an_erasure_export_lists_a_labelled_call_only_to_a_caller_it_serves(
    served: set[str],
) -> None:
    """Fails when `erasure.export`'s ledger section lists a call whose labels the caller is
    not served, shows a row's labels, or reads the labels of rows before the page's cursor."""
    from server.erasure.store import exports

    ch = RecordedCH(*EVENTS, _call("a"), _call("b", LABEL), _call("c", OTHER))
    served.add(LABEL)
    rows = asyncio.run(exports.export_agent_events(ORG, "namespace", NS, limit=10, ch=ch))
    assert [r["agent"] for r in rows] == ["a", "b"]
    assert all(ROW_LABELS not in r and ROW_LABELS not in r["args"] for r in rows)
    after = exports.LEDGER_KEY.of(rows[0])
    page = asyncio.run(
        exports.export_agent_events(ORG, "namespace", NS, limit=10, after=after, ch=ch)
    )
    assert [r["agent"] for r in page] == ["b"]
    (read, params, _) = [a for a in ch.answers if "DISTINCT row_labels" in a[0]][-1]
    assert exports.LEDGER_KEY.after(after)[0] in read and set(params) >= set(
        exports.LEDGER_KEY.after(after)[1]
    )


def _decision(agent: str, detail: dict[str, Any]) -> str:
    """The insert of a decision row whose detail is stored as `policy.decision_row` stores it."""
    return (
        "INSERT INTO loom.policy_decisions (ts, org, namespace, agent, operation, request_id, "
        f"decision, detail) VALUES (now(), '{ORG}', '{NS}', '{agent}', 'memory.get_by_id', "
        f"'r-{agent}', 'allow', {sql_string(json.dumps(detail, default=str))})"
    )


def test_policy_decisions_lists_a_labelled_decision_only_to_a_caller_it_serves(
    served: set[str],
) -> None:
    """Fails when `policy.decisions` lists a decision filed with labels its caller is not
    served, or hides one whose detail names the key deeper than its first one."""
    from server.identity.domain.read_scope import WHOLE_NAMESPACE
    from server.identity.store import policy

    nested = {"rules": {ROW_LABELS: "x"}}
    ch = LocalCH(
        ddl("policy_decisions"),
        _decision("a", {"rules": []}),
        _decision("b", {ROW_LABELS: LABEL, "rules": []}),
        _decision("c", nested),
    )
    for shown, agents in ((set(), ["a", "c"]), ({LABEL}, ["a", "b", "c"])):
        served.clear()
        served.update(shown)
        rows = asyncio.run(policy.list_decisions(ORG, NS, scope=WHOLE_NAMESPACE, ch=ch))
        assert sorted(r["agent"] for r in rows) == agents


@pytest.mark.parametrize(
    ("served_labels", "n"),
    [(None, 2), ((), 1), ((LABEL,), 2)],
    ids=["gate", "check-hidden", "check-served"],
)
def test_a_policy_leaf_shows_and_counts_a_labelled_call_as_its_caller_is_served(
    served_labels: tuple[str, ...] | None, n: int
) -> None:
    """Fails when the gate's verdict leaves out a call that carries labels, or the value its
    decision shows counts one, or when `policy.check` counts one its caller is not
    served: the gate counts every row and shows none that carries labels, and a dry run
    counts those its caller is served."""
    from server.identity.domain import policy_rules

    leaf = policy_rules.CountWithin(
        op="count_within", within="1h", operation=["memory.get_by_id"], cmp="gte", value=1
    )
    ctx = policy_rules.CallContext(
        org=ORG,
        namespace=NS,
        agent="a",
        user_id="-",
        session_id="-",
        operation="memory.get_by_id",
        served_labels=served_labels,
    )
    compiled = policy_rules.compile_leaf(leaf, ctx)
    assert compiled is not None
    recent = "now64(3) - INTERVAL 1 MINUTE"
    ch = LocalCH(*EVENTS, _call("a", at=recent), _call("a", LABEL, at=recent, request_id="r-2"))
    row = asyncio.run(ch.query_one(compiled.sql, compiled.params))
    assert int(row["n"]) == n
    assert ("n_shown" in row) is (served_labels is None)
    if served_labels is None:
        assert int(row["n_shown"]) == 1


def test_the_org_alerts_count_a_labelled_call_only_for_a_caller_it_serves(
    served: set[str],
) -> None:
    """Fails when the admin route's alert counts count a failing request whose labels the
    caller is not served: the namespace it was filed in shows as failing."""
    from server.observability.store import request_health

    failing = (
        "INSERT INTO loom.agent_events (ts, ingested_at, org, namespace, agent, operation, "
        f"kind, slo_class, status_class, {ROW_LABELS}) SELECT now() - INTERVAL 1 MINUTE, "
        f"now64(3) - INTERVAL 1 MINUTE, '{ORG}', '{NS}', 'a', 'memory.get_by_id', 'request', "
        f"'read', 'server', {LABEL!r} FROM numbers(25)"
    )
    ch = LocalCH(*EVENTS, failing)
    for shown, alerts in ((set(), []), ({LABEL}, [None, NS])):
        served.clear()
        served.update(shown)
        rows = asyncio.run(request_health.org_alerts(ORG, "", {}, ch=ch))
        assert [r["alert_namespace"] for r in rows] == alerts
