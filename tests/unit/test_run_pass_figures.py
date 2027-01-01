"""A curator pass's row in the run ledger. The worker has no caller and reads every row of
the namespace, so what its row records (how the pass ended, when it closed and how long it
ran, what it counted, the model calls and their cost, the opinions with their proposal ids,
the questions and corrections) counts rows a caller may not be served. `run.get` and
`run.list` serve those figures only to a caller whose label scope keeps every row of the
namespace and of its shadow, the rule `curator.status` applies to the same row
(`curator.pass_figures_served`), and to any other caller the row's id, agent, goal,
status, start and mode with `counts_withheld`."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any
from unittest.mock import patch

import pytest

from server.core import label_scope, naming, request_work
from server.core.label_scope import LabelScope
from server.settings import settings
from server.tasks.api.models_run import RunGetInput, RunListInput
from server.tasks.app import run as h
from server.tasks.domain.session_runs import (
    PASS_AGENT,
    PASS_ENVIRONMENT,
    PASS_GOAL,
    PASS_VERSION_BASE,
    pass_run_id,
)
from server.tasks.store import runs as runs_store
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl
from tests.unit.principals import acting_as, principal

needs_clickhouse = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

ORG, NS = "o", "n"
SHADOW, READ_SET, REMOVAL = naming.shadow_of(NS), 7, "finance#0:default_label"
STARTED = datetime(2026, 9, 11, 12, 0, 0)
PASS = pass_run_id(int((STARTED - datetime(1970, 1, 1)).total_seconds()))
NO_ROW_PASS = pass_run_id(int((STARTED - datetime(1970, 1, 1)).total_seconds()) + 1)
AGENT_RUN = "r-of-an-agent"

# Scopes that may hide a row of the namespace: a lapsed removal the caller does not hold,
# a label state that could not be read, a set of the shadow the caller does not read, and
# a shadow none of whose sets the caller reads. The last reads no label column, so no
# other read of `run.get` holds its store figures back.
HIDES_REMOVAL = LabelScope(targets=(NS,), shadows={SHADOW: (READ_SET,)}, unheld={NS: (REMOVAL,)})
UNREAD = LabelScope(targets=(NS,), shadows_unread=True, summary_unread=True)
MISSES_SET = LabelScope(
    targets=(NS,),
    shadows={SHADOW: (READ_SET,)},
    loaded={SHADOW: frozenset({READ_SET, READ_SET + 1})},
)
READS_NO_SET = LabelScope(targets=(NS,), loaded={SHADOW: frozenset({READ_SET})})
READS_EVERY_SET = LabelScope(
    targets=(NS,), shadows={SHADOW: (READ_SET,)}, loaded={SHADOW: frozenset({READ_SET})}
)
PLAIN = LabelScope(targets=(NS,))


@pytest.fixture(autouse=True)
def _auth_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)


def _scoped(monkeypatch: pytest.MonkeyPatch, scope: LabelScope | None) -> list[str]:
    """Every read takes `scope` as the request's label scope; None installs no loader, the
    plain filter a request with no caller reads. Returns the targets each load named."""
    loads: list[str] = []

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        assert scope is not None and org == ORG
        loads.extend(targets or ())
        return scope

    monkeypatch.setattr(label_scope, "_loader", None if scope is None else load)
    return loads


def _pass_row(hidden: bool) -> dict[str, Any]:
    """A closed pass in assist mode, with `hidden` one more pending proposal, one the
    caller may not be served: the pass counts it, asks the model about it, pays for the
    call, names it among its opinions and runs longer."""
    n = 1 + int(hidden)
    took = 1500 + 15_000 * (n - 1)
    metadata = {
        "mode": "assist",
        "outcome": "time_bound" if hidden else "ok",
        "counts": {"proposals": n},
        "unavailable": {},
        "duration_ms": took - 20,
        "findings_stored": not hidden,
        "maintenance": {"preview": 1, "matched": n},
        "prompt_version": 1,
        "model": "ok",
        "llm_calls": n,
        "spend_usd": 0.002 * n,
        "opinions": [
            {
                "memory_id": f"00000000-0000-0000-0000-00000000000{i}",
                "hash_prefix": "ab" * 8,
                "verdict": "keep",
                "reason": "clear",
                "guide_revision": 1,
            }
            for i in range(n)
        ],
        "unanswered": [],
        "questions": {"counts": {"draftable": n}, "by_hash": {}, "shown": {}},
        "corrections": {"counts": {"not_needed": n}},
    }
    return {
        "org": ORG,
        "namespace": NS,
        "agent": PASS_AGENT,
        "user_id": "-",
        "session_id": "-",
        "run_id": PASS,
        "goal": PASS_GOAL,
        "user_request": "",
        "expected_outcome": "",
        "environment": PASS_ENVIRONMENT,
        "model": "",
        "consumer": "",
        "status": "completed",
        "started_at": STARTED,
        "completed_at": STARTED + timedelta(milliseconds=took),
        "duration_ms": took,
        "final_response": "",
        "confidence": 0.0,
        "memories_used": [],
        "memories_written": [],
        "metadata": json.dumps(metadata),
        "version": PASS_VERSION_BASE + 1,
    }


def _agent_row() -> dict[str, Any]:
    """An agent's closed run in the same namespace, whose figures are its own."""
    return {
        **_pass_row(False),
        "agent": "claude-code",
        "run_id": AGENT_RUN,
        "goal": "fix CI",
        "environment": "",
        "duration_ms": 9000,
        "completed_at": STARTED + timedelta(seconds=9),
        "metadata": json.dumps({"pr": 7}),
        "version": 1,
    }


class _FakeCH:
    """Answers a read of the run ledger from `rows`, every other read with nothing."""

    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows = rows

    async def query_one(self, sql: str, params: Any = None) -> dict[str, Any] | None:
        if "FROM loom.agent_runs" in sql and "run_id = {rid:String}" in sql:
            return next((r for r in self.rows if r["run_id"] == params["rid"]), None)
        return {"n": len(self.rows)}

    async def query_all(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
        return self.rows if "FROM loom.agent_runs" in sql else []


@dataclass(frozen=True)
class _Answers:
    """What `run.list` and `run.get` of the pass answered, whole, and whether each held
    its store figures back (`request_work.store_parts_withheld`)."""

    listed: dict[str, Any]
    got: dict[str, Any]
    held: tuple[bool, bool]

    def rows(self) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
        """The pass's row as `run.list` serves it, the agent's run beside it, and the
        pass as `run.get` serves it."""
        passed, agent = self.listed["runs"]
        return passed, agent, self.got["run"]


async def _served(hidden: bool, caller: bool = True) -> _Answers:
    """Each op called in a request of its own, as the transport binds one."""
    ch = _FakeCH([_pass_row(hidden), _agent_row()])
    viewer = principal("viewer", org=ORG, namespaces=(NS,)) if caller else None
    with patch.object(h, "get_client", return_value=ch), acting_as(viewer):
        with request_work.bind(request_work.RequestWork()):
            listed = await h.handle_run_list(RunListInput(org=ORG, namespace=NS))
            list_held = request_work.store_parts_withheld()
        with request_work.bind(request_work.RequestWork()):
            got = await h.handle_run_get(RunGetInput(org=ORG, namespace=NS, run_id=PASS))
            get_held = request_work.store_parts_withheld()
    assert got.run is not None
    return _Answers(
        listed.model_dump(mode="json"), got.model_dump(mode="json"), (list_held, get_held)
    )


@pytest.mark.parametrize(
    "scope",
    [HIDES_REMOVAL, UNREAD, MISSES_SET, READS_NO_SET],
    ids=["removal unheld", "label state unread", "a shadow set unread", "no shadow set read"],
)
async def test_a_pass_row_serves_no_figure_where_labels_may_hide_a_row(
    monkeypatch: pytest.MonkeyPatch, scope: LabelScope
) -> None:
    """Two worlds, with and without a pending proposal the caller is not served: fails
    when `run.list` or `run.get` tells the caller how the pass ended, when it closed, how
    long it ran, what it counted, the model calls and their cost, the proposals its
    opinions name, or its questions and corrections, in any field of either answer, or
    when either keeps its store figures, which grow with the metadata the ledger read
    takes. Each differs between the two worlds, so a caller whose label scope may hide a
    row reads the same answers in both: the pass's id, agent, goal, status, start and
    mode, marked `counts_withheld`. The agent's run beside it keeps its own figures."""
    _scoped(monkeypatch, scope)
    with_hidden = await _served(hidden=True)
    without = await _served(hidden=False)
    assert with_hidden == without
    assert with_hidden.held == (True, True)
    assert with_hidden.listed["total"] == 2
    passed, agent, got = with_hidden.rows()
    for row in (passed, got):
        assert row["counts_withheld"] is True
        assert (row["completed_at"], row["duration_ms"]) == ("", 0)
        assert row["metadata"] == {"mode": "assist"}
        assert (row["run_id"], row["agent"], row["goal"]) == (PASS, PASS_AGENT, PASS_GOAL)
        assert (row["status"], row["started_at"]) == ("completed", "2026-09-11T12:00:00.000Z")
    assert with_hidden.got["elapsed_seconds"] == 0
    assert "counts_withheld" not in agent
    assert (agent["duration_ms"], agent["metadata"]) == (9000, {"pr": 7})


@pytest.mark.parametrize(
    "scope", [READS_EVERY_SET, PLAIN, None], ids=["reads every set", "no label set", "no caller"]
)
async def test_a_caller_whose_labels_hide_no_row_reads_the_pass_figures(
    monkeypatch: pytest.MonkeyPatch, scope: LabelScope | None
) -> None:
    """Fails when the figures are withheld from a caller whose label scope keeps every row
    of the namespace and of its shadow, or from a request with no caller: each reads the
    row as the worker wrote it, with no `counts_withheld`, and the decision holds no
    store figure back. `run.get`'s read of the run's decisions holds them back by its own
    rule under a scope that reads a label column."""
    _scoped(monkeypatch, scope)
    answers = await _served(hidden=True, caller=scope is not None)
    assert answers.held == (False, scope is not None and scope.reads_labels)
    passed, _agent, got = answers.rows()
    stored = json.loads(_pass_row(True)["metadata"])
    for row in (passed, got):
        assert "counts_withheld" not in row
        assert row["metadata"] == stored
        assert (row["completed_at"], row["duration_ms"]) == ("2026-09-11T12:00:16.500Z", 16_500)
    assert answers.got["elapsed_seconds"] == 16


async def test_a_label_state_that_fails_to_load_withholds(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when a label scope that cannot be loaded for the decision serves the figures
    or the store figures, or fails the read: the answer is the one for a caller whose
    labels may hide a row, even where a later load would have kept every row."""
    calls: list[str] = []

    async def failing_once(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        calls.append(org)
        if len(calls) == 1:
            raise RuntimeError("label state read failed")
        return PLAIN

    for read in ("list", "get"):
        calls.clear()
        monkeypatch.setattr(label_scope, "_loader", failing_once)
        ch = _FakeCH([_pass_row(True), _agent_row()])
        viewer = principal("viewer", org=ORG, namespaces=(NS,))
        with (
            patch.object(h, "get_client", return_value=ch),
            acting_as(viewer),
            request_work.bind(request_work.RequestWork()),
        ):
            if read == "list":
                listed = await h.handle_run_list(RunListInput(org=ORG, namespace=NS))
                row, agent = listed.runs
                assert agent.duration_ms == 9000
            else:
                got = await h.handle_run_get(RunGetInput(org=ORG, namespace=NS, run_id=PASS))
                assert got.run is not None
                row = got.run
            assert request_work.store_parts_withheld(), read
        assert row.counts_withheld, read
        assert (row.metadata, row.duration_ms, row.completed_at) == ({"mode": "assist"}, 0, "")


async def test_a_projected_list_keeps_the_mark(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when `fields` drops `counts_withheld` from a withheld pass's row: a reader
    that asks for `duration_ms` alone would read 0 as a pass that took no time."""
    _scoped(monkeypatch, HIDES_REMOVAL)
    ch = _FakeCH([_pass_row(True), _agent_row()])
    with (
        patch.object(h, "get_client", return_value=ch),
        acting_as(principal("viewer", org=ORG, namespaces=(NS,))),
    ):
        listed = await h.handle_run_list(
            RunListInput(org=ORG, namespace=NS, fields=["duration_ms"])
        )
    rows = [r.model_dump(mode="json") for r in listed.runs]
    assert rows == [
        {"run_id": PASS, "duration_ms": 0, "counts_withheld": True},
        {"run_id": AGENT_RUN, "duration_ms": 9000},
    ]


@pytest.mark.parametrize("labelled", [True, False], ids=["labelled org", "no labelled row"])
async def test_a_served_read_holds_store_figures_where_a_request_row_may_sit_beside(
    monkeypatch: pytest.MonkeyPatch, labelled: bool
) -> None:
    """Fails when `run.list`, or `run.get` of a pass, of a pass id no row holds, of an
    agent's run or of another id no row holds, keeps its store figures for a caller served
    the pass's figures in an org that may hold a labelled row: the ledger read takes the
    metadata of a request row in the granules it reads before it drops the row, and a
    request counts the proposals its filer chose, including one under a label set removed
    since, so `curator.status` withholds a request's figures there from every caller. A
    read that finds no row reads no decision of the run, whose read holds the figures
    back on its own. In an org that holds no labelled row every read keeps them."""
    _scoped(monkeypatch, PLAIN)

    async def labels_possible(org: str) -> bool:
        return labelled

    monkeypatch.setattr(label_scope, "_labels_possible", labels_possible)
    ch = _FakeCH([_pass_row(True), _agent_row()])
    held: list[bool] = []
    with (
        patch.object(h, "get_client", return_value=ch),
        acting_as(principal("viewer", org=ORG, namespaces=(NS,))),
    ):
        with request_work.bind(request_work.RequestWork()):
            listed = await h.handle_run_list(RunListInput(org=ORG, namespace=NS))
            held.append(request_work.store_parts_withheld())
        for run_id in (PASS, NO_ROW_PASS, AGENT_RUN, "r-of-no-row"):
            with request_work.bind(request_work.RequestWork()):
                await h.handle_run_get(RunGetInput(org=ORG, namespace=NS, run_id=run_id))
                held.append(request_work.store_parts_withheld())
    assert held == [labelled] * 5
    assert [r.counts_withheld for r in listed.runs] == [False, False]


class _RecordingCH(_FakeCH):
    """`_FakeCH`, keeping each statement `query_all` is asked."""

    def __init__(self, rows: list[dict[str, Any]]) -> None:
        super().__init__(rows)
        self.statements: list[str] = []

    async def query_all(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
        self.statements.append(sql)
        return await super().query_all(sql, params)


@pytest.mark.parametrize("withheld", [True, False], ids=["withheld", "served"])
async def test_run_list_sorts_by_the_duration_it_serves(
    monkeypatch: pytest.MonkeyPatch, withheld: bool
) -> None:
    """Fails when `run.list(order_by="duration_desc")` hands the ledger read another
    decision than the one it serves the rows by: a withheld caller's statement sorts a
    pass as 0 (`runs._WITHHELD_DURATION`), a served caller's by the stored duration."""
    _scoped(monkeypatch, HIDES_REMOVAL if withheld else PLAIN)
    duration = runs_store._WITHHELD_DURATION if withheld else "duration_ms"
    ch = _RecordingCH([_pass_row(True), _agent_row()])
    with (
        patch.object(h, "get_client", return_value=ch),
        acting_as(principal("viewer", org=ORG, namespaces=(NS,))),
    ):
        await h.handle_run_list(RunListInput(org=ORG, namespace=NS, order_by="duration_desc"))
    (page,) = [s for s in ch.statements if "FROM loom.agent_runs" in s and "ORDER BY" in s]
    order = " ".join(page.split("ORDER BY", 1)[1].split())
    assert order.startswith(f"{duration} DESC,"), order


def _insert(run_id: str, started: str, duration_ms: int) -> str:
    return (
        "INSERT INTO loom.agent_runs (org, namespace, agent, run_id, goal, status,"
        f" started_at, duration_ms, version) VALUES ('{ORG}', '{NS}', 'a', '{run_id}', 'g',"
        f" 'completed', '{started}', {duration_ms}, 1)"
    )


@needs_clickhouse
async def test_a_withheld_pass_sorts_by_the_duration_it_is_served() -> None:
    """Fails when a caller not served the passes' figures reads their durations from the
    order of a page sorted by duration: on clickhouse-local, each pass sorts as 0, the
    duration its row serves, among the agents' runs, and a caller served the figures reads
    the passes in the order of their durations."""
    ch = LocalCH(
        ddl("agent_runs"),
        _insert("cur-1700000000", "2026-01-01 00:00:00.000", 90_000),
        _insert("cur-1700000600", "2026-01-01 00:10:00.000", 1_000),
        _insert("r-long", "2026-01-01 00:20:00.000", 50_000),
        _insert("r-short", "2026-01-01 00:30:00.000", 10),
    )

    async def page(order_by: str, *, pass_figures: bool) -> list[str]:
        rows = await runs_store.list_runs(
            ch,
            ORG,
            NS,
            where=[runs_store.NOT_A_REQUEST],
            params={},
            limit=10,
            offset=0,
            order_by=order_by,
            pass_figures=pass_figures,
        )
        return [str(r["run_id"]) for r in rows]

    served = await page("duration_desc", pass_figures=True)
    assert served == ["cur-1700000000", "r-long", "cur-1700000600", "r-short"]
    withheld = await page("duration_desc", pass_figures=False)
    assert withheld == ["r-long", "r-short", "cur-1700000600", "cur-1700000000"]
    assert await page("duration_asc", pass_figures=False) == withheld[::-1]
    # The other orders read no duration and are the same for both callers.
    assert await page("started_desc", pass_figures=False) == await page(
        "started_desc", pass_figures=True
    )
