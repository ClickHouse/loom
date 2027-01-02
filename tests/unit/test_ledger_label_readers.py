"""The readers of the ledger that serve who called, which op, when and what it cost count a
row that carries labels (`event_source.ROW_LABELS`) only for a caller those labels serve,
on clickhouse-local over the production table definitions.

Each case files one call every reader is served and one whose labels the caller is served
or not (`event_reads.judged`, over a fake of `audit_label.served`, which has its own
tests), and reads it back: `cost.summary` on the roll-up and on the events,
`session.receipt`'s ledger reads, `erasure.export`'s ledger section, `policy.decisions`, a
policy leaf for the gate and for `policy.check`, and the admin route's alert counts. A
reader serves the same shape whether or not its window holds such a row, and reports the
same store figures. Past the label sets it judges, a reader counts no labelled call and
says so, and an export's page reads no further than the labelled calls it judged.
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
from server.core.event_source import ROW_LABELS, label_hash_sql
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
    """The labels the request is served, judged as `audit_label.served` would, inside a
    bound request (a read outside one serves no label)."""
    from server.core import audit_label

    shown: set[str] = set()

    async def judge(org: str, labels: list[str]) -> list[bool]:
        return [label in shown for label in labels]

    monkeypatch.setattr(audit_label, "served", judge)
    with request_work.bind(request_work.RequestWork()):
        yield shown


def _hashed(labels: str) -> int:
    """The hash a statement binds `labels` by (`event_source.label_hash_sql`), as ClickHouse
    computes it."""
    from tests.unit import clickhouse_local

    (row,) = clickhouse_local.run([], f"SELECT {label_hash_sql('{l:String}')} AS h", {"l": labels})
    return int(row["h"])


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
    rows, reach = asyncio.run(exports.export_agent_events(ORG, "namespace", NS, limit=10, ch=ch))
    assert [r["agent"] for r in rows] == ["a", "b"] and reach is None
    assert all(ROW_LABELS not in r and ROW_LABELS not in r["args"] for r in rows)
    after = exports.LEDGER_KEY.of(rows[0])
    page, _ = asyncio.run(
        exports.export_agent_events(ORG, "namespace", NS, limit=10, after=after, ch=ch)
    )
    assert [r["agent"] for r in page] == ["b"]
    (read, params, _) = [a for a in ch.answers if f"request_id, {ROW_LABELS}, " in a[0]][-1]
    assert exports.LEDGER_KEY.after(after)[0] in read and set(params) >= set(
        exports.LEDGER_KEY.after(after)[1]
    )


def test_an_erasure_export_loses_no_served_call_past_the_labels_a_page_judges(
    served: set[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when `erasure.export`'s ledger section, with more labelled calls ahead than a
    page judges, leaves out a call it is served or moves its cursor past one it has not
    judged, or lists one it is not served: each page reads no row past the last labelled
    one it judged (its reach), and a page that ends before its reach takes the reach as
    its cursor."""
    from server.erasure.app import handlers
    from server.erasure.store import exports

    third = json.dumps({"row_labels": [{"namespace": "n~derived", "label_set_id": 9}]})
    monkeypatch.setattr(event_reads, "LABELS_MAX", 2)
    calls = [("a", ""), ("b", LABEL), ("c", OTHER), ("d", LABEL), ("e", ""), ("f", third)]
    ch = RecordedCH(*EVENTS, *(_call(agent, labels) for agent, labels in calls), _call("g", LABEL))
    served.add(LABEL)
    monkeypatch.setattr(exports, "_default_client", lambda: ch)

    async def walk() -> list[tuple[list[str], Any]]:
        pages: list[tuple[list[str], Any]] = []
        after = None
        while True:
            rows, after = await handlers._export_agent_events(
                ORG, "namespace", NS, limit=10, shown=exports._EVERY, after=after
            )
            pages.append(([r["agent"] for r in rows], after and after[1]))
            if after is None:
                return pages

    assert asyncio.run(walk()) == [(["a", "b"], "c"), (["d", "e"], "f"), (["g"], None)]


def _decision(agent: str, detail: dict[str, Any], *, at: str = "now()") -> str:
    """The insert of a decision row filed at `at` whose detail is stored as
    `policy.decision_row` stores it."""
    return (
        "INSERT INTO loom.policy_decisions (ts, org, namespace, agent, operation, request_id, "
        f"decision, detail) VALUES ({at}, '{ORG}', '{NS}', '{agent}', 'memory.get_by_id', "
        f"'r-{agent}', 'allow', {sql_string(json.dumps(detail, default=str))})"
    )


def _recorded(agent: str, held: dict[str, Any], monkeypatch: pytest.MonkeyPatch, **kw: Any) -> str:
    """The insert of the decision row the gate files (`policy_gate._record`) for a call of
    `agent` whose other rows carry `held` (`audit_label.held_fields`), with `kw` in the
    decision; the row's detail checked to start with its labels, less the key."""
    from server.core import audit_label
    from server.identity.app import policy_gate
    from server.identity.domain import policy_rules
    from server.identity.store import policy
    from tests.fixtures.ledger_rows import insert_sql

    rows: list[dict[str, Any]] = []

    async def insert(row: dict[str, Any], *, ch: Any = None) -> None:
        rows.append(row)

    monkeypatch.setattr(policy, "insert_decision", insert)
    monkeypatch.setattr(audit_label, "held_fields", lambda org, namespace: held)
    ctx = policy_rules.CallContext(
        org=ORG, namespace=NS, agent=agent, user_id="-", session_id="-", operation="memory.get"
    )
    decision = policy_rules.PolicyDecision(
        decision="allow", determining_rules=[], errors=[], verdicts=[], **kw
    )

    async def record() -> None:
        policy_gate._record(
            ctx=ctx, request_id=f"r-{agent}", mode="shadow", decision=decision, enforced=False
        )
        await policy_gate.drain()

    asyncio.run(record())
    (row,) = rows
    labels = {k: v for k, v in held.items() if k != "memory_key"}
    assert row["detail"].startswith(f'{{"{ROW_LABELS}": ')
    assert "memory_key" not in row["detail"]
    if len(row["detail"]) < 8000:
        assert json.loads(row["detail"])[ROW_LABELS] == json.dumps(labels, sort_keys=True)
    return insert_sql("loom.policy_decisions", [row])


def test_policy_decisions_lists_a_labelled_decision_only_to_a_caller_it_serves(
    served: set[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the gate files a decision without the labels of the row the call reached,
    first in its detail, or with a per-item decision's key, which the table keeps past
    every erasure; when `policy.decisions` lists such a decision to a caller those labels
    do not serve, or lists a decision whose detail was cut to any caller; or when it hides
    one whose detail names the key deeper than its first one."""
    from server.identity.domain.read_scope import WHOLE_NAMESPACE
    from server.identity.store import policy

    held = {"memory_key": "decisions/one", **json.loads(LABEL)}
    nested = {"rules": {ROW_LABELS: "x"}}
    long = ["x" * 390] * 30
    ch = LocalCH(
        ddl("policy_decisions"),
        _decision("a", {"rules": []}),
        _recorded("b", held, monkeypatch),
        _decision("c", nested),
        _recorded("d", held, monkeypatch, enforcing_rules=long),
    )
    stored = json.dumps(json.loads(LABEL), sort_keys=True)
    for shown, agents in ((set(), ["a", "c"]), ({stored}, ["a", "b", "c"])):
        served.clear()
        served.update(shown)
        rows = asyncio.run(policy.list_decisions(ORG, NS, scope=WHOLE_NAMESPACE, ch=ch))
        assert sorted(r["agent"] for r in rows) == agents


def test_policy_decisions_list_none_past_the_decisions_a_page_judges(
    served: set[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a page of `policy.decisions` lists a decision older than the newest ones
    it judged, so that what it lists turns on decisions its caller cannot read, or stops
    short of its size there with no note in `degraded`: the page judges the labels among
    the newest decisions, as many as it judges at once, and lists none past them, so its
    read stops there however few of them carry labels."""
    from server.identity.domain.read_scope import WHOLE_NAMESPACE
    from server.identity.store import policy
    from server.observability import degradations

    ch = LocalCH(
        ddl("policy_decisions"),
        *(
            _decision(agent, detail, at=f"{AT} - INTERVAL {age} SECOND")
            for age, (agent, detail) in enumerate(
                [
                    ("a", {"rules": []}),
                    ("b", {ROW_LABELS: LABEL}),
                    ("c", {ROW_LABELS: OTHER}),
                    ("d", {ROW_LABELS: LABEL}),
                    ("e", {"rules": []}),
                ]
            )
        ),
    )
    served.add(LABEL)
    for bound, limit, agents, notes in (
        (6, 10, ["a", "b", "d", "e"], []),
        (3, 10, ["a", "b"], ["policy"]),
        (3, 2, ["a", "b"], []),
        (5, 10, ["a", "b", "d"], ["policy"]),
    ):
        monkeypatch.setattr(event_reads, "LABELS_MAX", bound)
        with degradations.scoped():
            rows = asyncio.run(
                policy.list_decisions(ORG, NS, limit=limit, scope=WHOLE_NAMESPACE, ch=ch)
            )
            noted = degradations.current()
        assert [r["agent"] for r in rows] == agents
        assert [note.split(":")[0] for note in noted] == notes
        assert all("decisions_left_out" in note for note in noted)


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
        served_labels=None if served_labels is None else tuple(map(_hashed, served_labels)),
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


@pytest.mark.parametrize("by_user", [False, True], ids=["rollup", "events"])
def test_a_reader_past_the_labels_it_judges_counts_no_labelled_call_and_says_so(
    served: set[str], by_user: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a reader that finds more label sets in its window than it judges counts a
    labelled call, served or not, or leaves them out with no note in `degraded`: past the
    bound whether a served call counts would turn on calls its caller cannot read, so none
    counts and the answer says so. Under the bound, the served call counts and no note is
    made."""
    from server.observability import degradations

    setup = [
        *EVENTS,
        ddl("agent_cost_rollup_daily"),
        _call("a"),
        _call("b", LABEL, cost=2.0),
        _call("c", OTHER, cost=4.0),
    ]
    kw: dict[str, Any] = {"user_id": "u"} if by_user else {}
    served.add(LABEL)
    for bound, ops, usd, notes in ((2, 2, 3.0, []), (1, 1, 1.0, ["ledger"])):
        monkeypatch.setattr(event_reads, "LABELS_MAX", bound)
        with degradations.scoped():
            out = _summary(_CostCH(*setup, _fold()), **kw)
            noted = degradations.current()
        assert (out.total_ops, float(out.total_cost_usd)) == (ops, usd)
        assert [note.split(":")[0] for note in noted] == notes
        assert all("labelled_calls_left_out" in note for note in noted)


def test_the_labels_a_reader_serves_bind_within_one_form_field(served: set[str]) -> None:
    """Fails when the labels a reader binds as served (`SERVED_PARAM`), as many as it
    judges, take more than one HTTP form field carries (`ch_params.FIELD_BYTES`, half of
    ClickHouse's default): a per-item label runs to hundreds of bytes, a decision's key and
    its item's keyed hash among them, so the labels themselves would fill the field at a
    few hundred and the statement would fail."""
    from server.core.ch_params import fits
    from server.core.event_source import SERVED_PARAM

    labels = [
        json.dumps(
            {
                "memory_key": f"decisions/topic-{k:05d}",
                "row_labels": [
                    {
                        "input_namespaces": [],
                        "items": [{"address_hmac": f"{k:064x}", "mirror": f"mirror-{k % 20}"}],
                        "label_set_id": 0,
                        "namespace": "n~derived",
                        "reach_removed": [],
                    }
                ],
            },
            sort_keys=True,
        )
        for k in range(event_reads.LABELS_MAX)
    ]
    # In statements of 200 labels, within clickhouse-local's statement size.
    calls = [
        "INSERT INTO loom.agent_events (ts, ingested_at, org, namespace, agent, operation, "
        f"kind, request_id, {ROW_LABELS}) SELECT {AT}, {AT}, '{ORG}', '{NS}', 'a', "
        "'memory.get_by_id', 'request', toString(cityHash64(l)), l "
        f"FROM (SELECT arrayJoin([{', '.join(map(sql_string, labels[i : i + 200]))}]) AS l)"
        for i in range(0, len(labels), 200)
    ]
    served.update(labels)
    bound = asyncio.run(
        event_reads.served_labels(
            ORG, "org = {org:String}", {"org": ORG}, ch=LocalCH(*EVENTS, *calls)
        )
    )[SERVED_PARAM]
    assert len(bound) == event_reads.LABELS_MAX
    assert fits(bound)


class _FoldedCH(LocalCH):
    """A `LocalCH` that folds each statement's rows and bytes read into the request, as the
    server's client folds a response summary."""

    async def query_all(self, sql: str, params: dict[str, Any] | None = None, **_: Any) -> Any:
        from tests.unit.clickhouse_local import summarized

        rows, summary = summarized(self.setup, sql, params)
        request_work.note_ch_summary({**summary, "elapsed_ns": 1_000_000})
        return rows

    async def query_one(self, sql: str, params: dict[str, Any] | None = None, **kw: Any) -> Any:
        rows = await self.query_all(sql, params, **kw)
        return rows[0] if rows else None


async def _alerts(ch: LocalCH) -> Any:
    from server.observability.store import request_health

    return await request_health.org_alerts(ORG, "", {}, ch=ch)


async def _export(ch: LocalCH) -> Any:
    from server.erasure.store import exports

    return await exports.export_agent_events(ORG, "namespace", NS, limit=10, ch=ch)


async def _session_spend(ch: LocalCH) -> Any:
    from server.core.session_sql import SessionRows
    from server.insights.store import session_cost

    since, until = datetime.now(UTC) - timedelta(days=3), datetime.now(UTC)
    rows = SessionRows(ORG, "s", (), (NS,), (NS,), ("x",), since, until)
    labels = await session_cost.served_labels(rows, ch=ch)
    return await session_cost.ledger_cost(rows, [], [], labels, ch=ch)


async def _gate_leaf(ch: LocalCH) -> Any:
    from server.identity.app import history_policy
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
    )
    return await history_policy._eval_leaf(leaf, ctx, ch, [])


async def _breadth_leaf(ch: LocalCH) -> Any:
    from server.identity.app import history_policy
    from server.identity.domain import policy_rules

    leaf = policy_rules.BreadthWithin(
        op="breadth_within", within="1h", key="user", cmp="gte", value=1
    )
    ctx = policy_rules.CallContext(
        org=ORG,
        namespace=NS,
        agent="a",
        user_id="u",
        session_id="-",
        operation="memory.get_by_id",
    )
    exposures = _FoldedCH(ddl("memory_exposures"), *ch.setup)
    return await history_policy._eval_leaf(leaf, ctx, exposures, [])


async def _unjudged(ch: LocalCH) -> Any:
    return await ch.query_all(
        f"SELECT count() AS n FROM {event_reads.MASKED_EVENTS} WHERE org = {{org:String}}",
        {"org": ORG, **event_reads.hold_serving_none()},
    )


@pytest.mark.parametrize(
    "read",
    [_alerts, _export, _session_spend, _gate_leaf, _breadth_leaf, _unjudged],
    ids=[
        "org-alerts",
        "erasure-export",
        "session-receipt",
        "policy-gate",
        "policy-breadth",
        "none-served",
    ],
)
def test_a_judging_reader_reports_the_same_figures_with_a_call_its_caller_is_not_served(
    read: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a reader that tests its window's rows for labels reports, in the `ch`
    part of `Server-Timing` or in the figures of its own ledger row, store figures that
    tell a window holding a labelled call its caller is not served from one that holds
    none: the rows and bytes its statements read grow with that call, so every such reader
    holds its figures back, decided by the read alone."""
    from server.core import audit_label
    from server.observability.event_args import request_work_columns
    from server.transport.http import server_timing_header

    async def judge(org: str, labels: list[str]) -> list[bool]:
        return [label == LABEL for label in labels]

    monkeypatch.setattr(audit_label, "served", judge)
    recent = "now64(3) - INTERVAL 1 MINUTE"
    plain = [*EVENTS, _call("a", at=recent, status_class="server")]
    hidden = _call("b", OTHER, at=recent, status_class="server")
    reported = []
    for setup in (plain, [*plain, hidden]):

        async def answer(setup: list[str] = setup) -> tuple[str, dict[str, str]]:
            work = request_work.begin()
            await read(_FoldedCH(*setup))
            return server_timing_header(1, narrowed=False), request_work_columns(work)

        with request_work.http_owner({}):
            reported.append(asyncio.run(answer()))
    assert reported[0] == reported[1]
    assert "ch;" not in reported[0][0]
    assert not any(key.startswith("out_ch_") for key in reported[0][1])


def test_an_insights_report_over_an_event_view_holds_its_figures_by_the_table() -> None:
    """Fails when an `insights.query` report over an event view answers its store figures:
    the view tests each row of its window for labels and leaves out those that carry them,
    so its rows and bytes read grow with a call its caller is not served. The hold is
    decided by the table: a report that reads no table keeps them."""
    from server.insights.app import analysis
    from server.insights.domain import analysis as boundary
    from server.insights.domain.report import Report
    from server.transport.http import server_timing_header

    tables = {t.name: t for t in boundary.TABLES}
    asked: Any = type("Asked", (), {"org": ORG, "namespace": NS})()
    shown = {}
    for name in (*boundary.EVENT_VIEWS, None):

        async def answer(name: str | None = name) -> str:
            request_work.begin()
            report = Report(table=tables[name] if name else None)
            assert await analysis._label_scope(asked, report) is None
            request_work.note_ch_summary({"read_rows": 5, "read_bytes": 50, "elapsed_ns": 10})
            return server_timing_header(1, narrowed=False)

        with request_work.http_owner({}):
            shown[name] = "ch;" in asyncio.run(answer())
    assert shown == {**dict.fromkeys(boundary.EVENT_VIEWS, False), None: True}
