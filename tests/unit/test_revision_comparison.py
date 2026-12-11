"""run.compare_revisions: two revisions of one item compared by the runs each was served.

The statement that joins the two revisions' run labels to the run rows counts every
side (`run_comparison` of `server/memory/store/receipt_reads.py`); the tests that check
a count run it on clickhouse-local over the production table definitions. `comparison`
adds the pass share, its Wilson interval and the sentences, and the handler names the
two revisions from the record and fails whole when a read fails.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import patch

import pytest
from pydantic import BaseModel
from pydantic import ValidationError as ModelError

import server.core.ch as ch_core
from server.core.errors import AuthInsufficientError, BackendUnavailableError, ValidationError
from server.memory.domain.read_receipts import DOCUMENT, MEMORY, ComparedRuns
from server.memory.store import receipt_reads
from server.tasks.api.models_revision import (
    RunCompareRevisionsInput,
    RunCompareRevisionsOutput,
)
from server.tasks.domain import revision_comparison as rc
from server.tasks.domain.revision_outcomes import PAIR_CAP
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl
from tests.unit.test_run_ledger import _FakeCH

needs_clickhouse = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

KEY = "metric/active-users"
TEAM = "team-metrics"
HOME = "alice-home"
ANY: dict[str, list[str]] = {field: [] for field in rc.TASK_SET_FIELDS}


def _run(run_id: str, namespace: str = TEAM, grade: str = "", **columns: Any) -> str:
    """One run row; `columns` are other columns of `loom.agent_runs` by name."""
    row = {
        "org": "o",
        "namespace": namespace,
        "agent": "a",
        "run_id": run_id,
        "goal": "g",
        "status": "completed",
        "grade": grade,
        **columns,
    }
    values = ", ".join(repr(value) for value in row.values())
    return f"INSERT INTO loom.agent_runs ({', '.join(row)}) VALUES ({values})"


def _compared(
    served: list[tuple[str, int]],
    runs: list[str],
    *,
    read: tuple[str, ...] = (TEAM,),
    kind: str = MEMORY,
    task_set: dict[str, list[str]] | None = None,
) -> rc.Comparison:
    """The answer for version 1 against version 2 of `KEY` in `TEAM`. `served` holds
    one (run label, version) for each receipt, `runs` the run rows stored, `read` the
    namespaces whose run rows are read."""
    now = datetime.now(UTC).replace(tzinfo=None, microsecond=0)
    values = ", ".join(
        f"('{now}', 'o', '{TEAM}', '{kind}', '{KEY}', {version}, '{label}')"
        for label, version in served
    )
    receipts = (
        "INSERT INTO loom.read_receipts (ts, org, namespace, kind, item_key, version, run_id)"
        f" VALUES {values}"
    )
    ch = LocalCH(ddl("read_receipts"), ddl("agent_runs"), receipts, *runs)
    rows = asyncio.run(
        receipt_reads.run_comparison(
            ch,
            "o",
            TEAM,
            kind,
            KEY,
            since=now - timedelta(hours=1),
            until=now + timedelta(seconds=1),
            groups=[[(1, "")], [(2, "")]],
            run_namespaces=list(read),
            task_set={**ANY, **(task_set or {})},
            listed=rc.VALUES_LISTED,
        )
    )
    return rc.comparison(kind, ((1,), (2,)), rows, (0, 0))


def _counted(served: int, **counts: Any) -> ComparedRuns:
    """One row of the read as the store returns it, every count 0 unless given."""
    row = rc._NO_RUNS._replace(served=served, **counts)
    return row._replace(labels=counts.get("labels", row.runs))


def _sums_hold(kind: str, answer: rc.Comparison) -> None:
    for side in (answer.baseline, answer.compared):
        assert set(side.grades) == {"pass", "fail", "ungraded"}
        assert sum(side.grades.values()) == side.runs
        reliance = (side.reported, side.retrieved_only, side.reliance_unknown)
        if kind == MEMORY:
            assert sum(n for n in reliance if n is not None) == side.runs
        else:
            assert reliance == (None, None, None)
    sides = (answer.baseline, answer.compared)
    assert sum(s.runs_examined for s in sides) == (
        sum(s.runs for s in sides)
        + answer.outside_task_set
        + sum(s.runs_elsewhere for s in sides)
        + sum(s.runs_ambiguous for s in sides)
    )


# ------------------------------------------------------------------ the counts


@needs_clickhouse
def test_ungraded_runs_are_counted_and_take_no_share() -> None:
    """Fails when the share's denominator holds an ungraded run, or the share is 0
    where no run is graded."""
    answer = _compared(
        [("a", 1), ("b", 1), ("c", 1), ("d", 1), ("e", 2), ("f", 2)],
        [
            _run("a", grade="pass"),
            _run("b", grade="fail"),
            _run("c"),
            _run("d", grade="skipped"),
            _run("e"),
            _run("f"),
        ],
    )

    baseline, compared = answer.baseline, answer.compared
    assert (baseline.runs, baseline.grades) == (4, {"pass": 1, "fail": 1, "ungraded": 2})
    assert baseline.pass_share == 0.5
    assert (compared.runs, compared.grades) == (2, {"pass": 0, "fail": 0, "ungraded": 2})
    assert compared.pass_share is None and compared.pass_share_interval is None
    assert answer.statement.endswith("Compared, version 2: 2 runs, none graded, so no pass share.")


def test_the_interval_is_wilson() -> None:
    answer = rc.comparison(
        MEMORY,
        ((3,), (4,)),
        [
            _counted(1, runs=12, passed=8, failed=2, ungraded=2),
            _counted(2, runs=1, passed=1),
        ],
        (0, 0),
    )

    assert (answer.baseline.pass_share, answer.baseline.pass_share_interval) == (
        0.8,
        (0.4902, 0.9433),
    )
    assert (answer.compared.pass_share, answer.compared.pass_share_interval) == (
        1.0,
        (0.2065, 1.0),
    )
    none = rc.comparison(MEMORY, ((3,), (4,)), [_counted(1, runs=2, ungraded=2)], (0, 0))
    assert none.baseline.pass_share_interval is None
    assert none.compared.pass_share_interval is None


@needs_clickhouse
def test_a_run_served_both_revisions_is_in_neither_side() -> None:
    """Fails when a label served both revisions is counted on a side, by either order
    of its two reads."""
    answer = _compared(
        [("a", 1), ("both", 1), ("both", 2), ("b", 2), ("again", 2), ("again", 1)],
        [_run(label, grade="pass") for label in ("a", "b", "both", "again")],
    )

    assert answer.served_both == 2
    assert (answer.baseline.runs, answer.compared.runs) == (1, 1)
    assert (answer.baseline.runs_examined, answer.compared.runs_examined) == (1, 1)
    assert answer.baseline.grades["pass"] + answer.compared.grades["pass"] == 2
    assert "2 runs were served both revisions and are in neither side." in answer.statement
    _sums_hold(MEMORY, answer)


@needs_clickhouse
def test_the_task_set_filters_both_sides_and_counts_what_it_left_out() -> None:
    """Fails when an empty list filters, an empty string does not match a run with no
    value, or `outside_task_set` misses a run."""
    served = [("a", 1), ("b", 1), ("c", 1), ("d", 2), ("e", 2)]
    runs = [
        _run("a", model="m-large", environment="ci"),
        _run("b", model="m-small", environment="ci"),
        _run("c", environment="ci"),
        _run("d", model="m-large", environment="prod"),
        _run("e", model="m-small"),
    ]

    everything = _compared(served, runs)
    large = _compared(served, runs, task_set={"model": ["m-large"]})
    unnamed = _compared(served, runs, task_set={"model": ["", "m-large"], "environment": ["ci"]})

    assert (everything.baseline.runs, everything.compared.runs) == (3, 2)
    assert everything.outside_task_set == 0
    assert (large.baseline.runs, large.compared.runs, large.outside_task_set) == (1, 1, 3)
    assert (unnamed.baseline.runs, unnamed.compared.runs, unnamed.outside_task_set) == (2, 0, 3)
    assert "3 readable runs are outside the task set." in large.statement
    for answer in (everything, large, unnamed):
        _sums_hold(MEMORY, answer)


@needs_clickhouse
def test_differs_names_the_fields_whose_values_differ() -> None:
    """Fails when a field with equal value sets is named, or `differs` is not empty
    with an empty side."""
    runs = [
        _run("a", model="m-large", environment="ci", consumer="cli"),
        _run("b", model="m-small", environment="ci", consumer="cli"),
        # The same two models at other frequencies: the sets are equal.
        _run("c", model="m-large", environment="prod", consumer="cli"),
        _run("d", model="m-small", environment="prod", consumer="cli"),
        _run("e", model="m-small", environment="prod", consumer="cli"),
    ]

    answer = _compared([("a", 1), ("b", 1), ("c", 2), ("d", 2), ("e", 2)], runs)
    one_sided = _compared([("a", 1), ("b", 1)], runs)

    assert answer.differs == ("environment",)
    assert answer.statement.endswith("The two sides differ in environment.")
    assert one_sided.differs == () and "differ" not in one_sided.statement
    both = _compared([("a", 1), ("e", 2)], runs)
    assert both.differs == ("environment", "model")
    assert both.statement.endswith("The two sides differ in environment and model.")


@needs_clickhouse
def test_values_list_the_ten_most_frequent_and_count_the_rest() -> None:
    """Twelve models: `m-00` three times, `m-01` twice, the rest once. Fails when the
    list is not the ten most frequent, ties are not by value, or `other` is not the
    runs of the two left out."""
    labels = ["m-00"] * 3 + ["m-01"] * 2 + [f"m-{n:02d}" for n in range(2, 12)]
    served = [(f"run-{n}", 1) for n in range(len(labels))]
    runs = [_run(f"run-{n}", model=model) for n, model in enumerate(labels)]

    side = _compared(served, runs).baseline

    assert side.runs == 15
    assert side.top["model"] == (
        ("m-00", 3),
        ("m-01", 2),
        *((f"m-{n:02d}", 1) for n in range(2, 10)),
    )
    assert side.other["model"] == 2
    # A field no run recorded lists the empty value, with every run.
    assert (side.top["environment"], side.other["environment"]) == ((("", 15),), 0)
    assert (side.top["agent"], side.other["agent"]) == ((("a", 15),), 0)


@needs_clickhouse
def test_a_run_with_no_duration_takes_no_percentile() -> None:
    """Fails when a duration of 0 moves a quantile, or a side with no duration reads 0."""
    served = [(f"run-{n}", 1) for n in range(6)] + [("slow", 2)]
    runs = [_run(f"run-{n}", duration_ms=n * 100) for n in range(1, 6)]
    runs += [_run("run-0"), _run("slow")]

    answer = _compared(served, runs)

    baseline, compared = answer.baseline, answer.compared
    assert (baseline.runs, baseline.runs_without_duration) == (6, 1)
    # The exact quantiles of 100..500: the durations at positions 2 and 4, from 0.
    assert (baseline.duration_ms_p50, baseline.duration_ms_p90) == (300, 500)
    assert (compared.runs, compared.runs_without_duration) == (1, 1)
    assert (compared.duration_ms_p50, compared.duration_ms_p90) == (None, None)


@needs_clickhouse
@pytest.mark.parametrize("kind", [MEMORY, DOCUMENT])
def test_each_side_sums(kind: str) -> None:
    """Pass, fail and ungraded sum to `runs`; the three reliance counts do for a memory
    and are null for a document; and the labels examined over both sides are the runs,
    the runs the task set left out, and the labels with no row or two."""
    served = [
        ("used", 1),
        ("unused", 1),
        ("home", 1),
        ("gone", 1),
        ("twice", 1),
        ("small", 1),
        ("after", 2),
        ("both", 1),
        ("both", 2),
    ]
    runs = [
        _run("used", grade="pass", memories_used=[KEY], model="m-large"),
        _run("unused", grade="fail", model="m-large"),
        _run("home", HOME, model="m-large"),
        _run("twice", model="m-large"),
        _run("twice", HOME, model="m-large"),
        _run("small", grade="pass", model="m-small"),
        _run("after", grade="pass", memories_used=[KEY], model="m-large"),
        _run("both", grade="pass", model="m-large"),
    ]

    answer = _compared(served, runs, read=(TEAM, HOME), kind=kind, task_set={"model": ["m-large"]})

    baseline, compared = answer.baseline, answer.compared
    assert (baseline.runs, baseline.runs_examined) == (3, 6)
    assert (baseline.runs_elsewhere, baseline.runs_ambiguous) == (1, 1)
    assert (compared.runs, compared.runs_examined) == (1, 1)
    assert (answer.outside_task_set, answer.served_both) == (1, 1)
    if kind == MEMORY:
        assert (baseline.reported, baseline.retrieved_only, baseline.reliance_unknown) == (1, 1, 1)
        assert (compared.reported, compared.retrieved_only, compared.reliance_unknown) == (1, 0, 0)
    _sums_hold(kind, answer)


@needs_clickhouse
def test_a_label_with_no_row_or_two_rows_is_in_no_side() -> None:
    """One label no run opened, one whose failed run is in a namespace the call does not
    read, and one that two namespaces read hold. Fails when any takes a grade, a value
    or a duration on a side."""
    served = [("never-opened", 1), ("at-home", 1), ("twice", 2)]
    runs = [
        _run("at-home", HOME, grade="fail", model="m-large", duration_ms=900),
        _run("twice", grade="pass", duration_ms=900),
        _run("twice", "other-team", grade="pass", duration_ms=900),
    ]

    answer = _compared(served, runs, read=(TEAM, "other-team"))

    baseline, compared = answer.baseline, answer.compared
    assert (baseline.runs, baseline.runs_examined, baseline.runs_elsewhere) == (0, 2, 2)
    assert (compared.runs, compared.runs_examined, compared.runs_ambiguous) == (0, 1, 1)
    for side in (baseline, compared):
        assert side.grades == {"pass": 0, "fail": 0, "ungraded": 0}
        assert side.top == {field: () for field in rc.TASK_SET_FIELDS}
        assert (side.duration_ms_p50, side.runs_without_duration) == (None, 0)
    assert answer.statement == (
        "Baseline, version 1: no readable run in the task set."
        " Compared, version 2: no readable run in the task set."
        " Baseline: 2 runs are not shown: their rows are in a namespace this call did not"
        " read, were erased, or were never opened."
        " Compared: 1 run label matched a run in more than one namespace read and took no"
        " grade."
    )
    _sums_hold(MEMORY, answer)


@needs_clickhouse
def test_a_run_row_written_twice_counts_once() -> None:
    """A run's row is written again when it is graded. Fails when the earlier version
    of the row counts as a second run."""
    answer = _compared(
        [("a", 1), ("a", 1)], [_run("a", version=1), _run("a", grade="pass", version=2)]
    )

    assert (answer.baseline.runs, answer.baseline.grades["pass"]) == (1, 1)


# ------------------------------------------------------------------ the sentences


def test_the_statement_says_each_count_and_names_no_winner() -> None:
    answer = rc.comparison(
        MEMORY,
        ((3, 5), (7,)),
        [
            _counted(
                1,
                labels=15,
                runs=12,
                passed=8,
                failed=2,
                ungraded=2,
                outside=2,
                elsewhere=1,
                differing=("agent", "model", "consumer"),
            ),
            _counted(2, labels=9, runs=4, ungraded=4, outside=3, ambiguous=2),
            _counted(3, labels=2),
        ],
        (0, 3),
        cut=True,
    )

    assert answer.statement == (
        "Baseline, versions 3, 5: 12 runs; 8 passed, 2 failed, 2 ungraded; pass share 0.8"
        " of 10 graded runs, 95% interval 0.4902 to 0.9433."
        " Compared, version 7: 4 runs, none graded, so no pass share."
        " 2 runs were served both revisions and are in neither side."
        " 5 readable runs are outside the task set."
        " Baseline: 1 run is not shown: its row is in a namespace this call did not read,"
        " was erased, or was never opened."
        " Compared: 2 run labels matched a run in more than one namespace read and took no"
        " grade."
        " Compared: 3 MCP sessions read it under the session's own run, which holds no"
        " grade."
        " The two sides differ in agent, model and consumer."
        " The oldest served versions in this window were cut from the read; a run served"
        " only those is in no side."
    )
    one = rc.comparison(
        MEMORY,
        ((3,), (7,)),
        [_counted(1, runs=1, passed=1, outside=1), _counted(3, labels=1)],
        (0, 0),
    )
    assert one.statement == (
        "Baseline, version 3: 1 run; 1 passed, 0 failed, 0 ungraded; pass share 1.0 of 1"
        " graded run, 95% interval 0.2065 to 1.0."
        " Compared, version 7: no readable run in the task set."
        " 1 run was served both revisions and is in neither side."
        " 1 readable run is outside the task set."
    )
    said = " ".join([answer.statement, one.statement, rc.NOTE]).lower()
    for word in _VERDICT_WORDS:
        assert word not in said, word
    assert rc.NOTE == (
        "The counts describe the runs listed. A difference between the two sides is an"
        " association, not a cause: the runs differ in more than the revision they were"
        " served."
    )
    assert rc.missing_statement([7, 9], cut=True) == (
        "The read record holds no read of version 7 of this item in this window."
        " The read record holds no read of version 9 of this item in this window."
        " The oldest served versions in this window were cut from the read; a shorter"
        " window may hold the version."
    )


_VERDICT_WORDS = ("winner", "better", "worse", "lift", "improv", "regress", "verdict", "significan")


def _field_names(model: type[BaseModel], seen: set[type[BaseModel]]) -> set[str]:
    """Every field name of `model` and of the models its fields hold."""
    if model in seen:
        return set()
    seen.add(model)
    names = set(model.model_fields)
    for field in model.model_fields.values():
        nested = [field.annotation, *getattr(field.annotation, "__args__", ())]
        for held in nested:
            if isinstance(held, type) and issubclass(held, BaseModel):
                names |= _field_names(held, seen)
    return names


def test_the_answer_has_no_verdict_field() -> None:
    names = _field_names(RunCompareRevisionsOutput, set())

    # The walk reaches the sides and what they hold.
    assert {"baseline", "pass_share_interval", "low", "values", "top", "runs"} <= names
    for name in names:
        for word in _VERDICT_WORDS:
            assert word not in name, name


# ------------------------------------------------------------------ the handler

NOW = datetime(2026, 6, 1, 9, 30, 15)
T0 = datetime(2026, 5, 20, 8, 0, 0)
V1 = 1_780_000_000_000_000_001
V2 = 1_780_000_000_000_000_002
V3 = 1_780_000_000_000_000_003
H1 = "a" * 64
H2 = "b" * 64


@pytest.fixture
def env():
    from server.tasks.app import revision_compare as h

    fake = _FakeCH()
    with patch.object(h, "get_client", return_value=fake), patch.object(h, "_now", lambda: NOW):
        yield fake, h


def _pair(version: int, sha256: str, at: int = 0) -> dict[str, Any]:
    return {
        "version": version,
        "content_sha256": sha256,
        "receipts": 1,
        "last_served": T0 + timedelta(seconds=at),
    }


def _revision(rev: int, **changed: Any) -> dict[str, Any]:
    row = {
        "rev": rev,
        "receipts": 2,
        "unlabelled": 0,
        "runs": 1,
        "session_runs": 0,
        "readers": 1,
        "first_served": T0,
        "last_served": T0 + timedelta(seconds=30),
    }
    return {**row, **changed}


def _set(served: int, **changed: Any) -> dict[str, Any]:
    """One row of the comparison read: a set with one ungraded run of the item's
    namespace that holds no value and no duration."""
    row: dict[str, Any] = {
        "served": served,
        "labels": 1,
        "elsewhere": 0,
        "ambiguous": 0,
        "outside": 0,
        "runs": 1,
        "passed": 0,
        "failed": 0,
        "ungraded": 1,
        "reported": 0,
        "retrieved_only": 1,
        "reliance_unknown": 0,
        "untimed": 1,
        "durations": [0, 0],
    }
    for field in rc.TASK_SET_FIELDS:
        row |= {f"{field}_top": [("", 1)], f"{field}_other": 0, f"{field}_differs": 0}
    return {**row, **changed}


def _call(h: Any, **fields: Any) -> RunCompareRevisionsOutput:
    body = {
        "org": "o",
        "namespace": "n",
        "key": KEY,
        "baseline": str(V1),
        "compared": str(V2),
        **fields,
    }
    return asyncio.run(h.handle_run_compare_revisions(RunCompareRevisionsInput(**body)))


def test_the_three_reads_bind_the_item_the_two_revisions_and_the_task_set(env) -> None:
    fake, h = env
    fake.all.append([_pair(V2, H2, at=20), _pair(V1, H1, at=10), _pair(V3, H1, at=5)])
    fake.all.append([_revision(1, session_runs=2), _revision(2)])
    fake.all.append(
        [
            _set(1, passed=1, ungraded=0, durations=[700, 900], untimed=0, model_differs=1),
            _set(2, model_top=[("m-large", 1)], model_differs=1),
            _set(3, labels=4, model_differs=1),
        ]
    )

    out = _call(h, task_set={"model": ["m-large", ""]}, run_namespaces=["team"])

    assert [kind for kind, _, _ in fake.calls] == ["all", "all", "all"]
    (_, _, pairs), (_, _, counts), (_, sql, read) = fake.calls
    assert pairs["lim"] == PAIR_CAP + 1
    # The baseline's content was served at two versions: both pairs are its group.
    assert counts["pairs"] == [(V1, H1), (V3, H1), (V2, H2)]
    assert counts["revs"] == [1, 1, 2]
    assert (read["pairs"], read["revs"]) == (counts["pairs"], counts["revs"])
    assert (read["nss"], read["listed"]) == (["n", "team"], rc.VALUES_LISTED)
    assert [read[f"set_{field}"] for field in rc.TASK_SET_FIELDS] == [
        [],
        [],
        ["m-large", ""],
        [],
    ]
    assert "FROM loom.agent_runs FINAL" in sql and "namespace IN {nss:Array(String)}" in sql
    assert (out.found, out.missing, out.truncated) == (True, [], False)
    assert out.baseline is not None and out.compared is not None
    assert out.baseline.versions == [str(V1), str(V3)] and out.compared.versions == [str(V2)]
    assert (out.baseline.pass_share, out.baseline.session_runs) == (1.0, 2)
    assert out.baseline.pass_share_interval is not None
    assert out.baseline.pass_share_interval.model_dump() == {"low": 0.2065, "high": 1.0}
    assert (out.baseline.duration_ms_p50, out.baseline.duration_ms_p90) == (700, 900)
    assert out.compared.values.model.model_dump() == {
        "top": [{"value": "m-large", "runs": 1}],
        "other": 0,
    }
    assert (out.served_both, out.differs, out.note) == (4, ["model"], rc.NOTE)
    assert (out.since, out.until) == ("2026-05-02T09:30:15.000Z", "2026-06-01T09:30:15.000Z")
    # The answer names no run, no reader and no content hash.
    text = out.model_dump_json()
    assert H1 not in text and H2 not in text and "run_id" not in text


def test_an_execution_in_the_run_ledger_and_a_procedure_ledger_counts_once(env) -> None:
    """An execution recorded as a run and in a procedure's own ledger is one run of a
    side: the reads take the run ledger alone. Fails when any statement names the
    procedure ledger, or the side reads 2 runs."""
    fake, h = env
    fake.all.append([_pair(V2, H2, at=20), _pair(V1, H1, at=10)])
    fake.all.append([_revision(1), _revision(2)])
    fake.all.append([_set(1), _set(2)])

    out = _call(h)

    assert out.baseline is not None and out.baseline.runs == 1
    assert len(fake.calls) == 3
    for _, sql, _ in fake.calls:
        assert "procedure_runs" not in sql
        assert "FROM loom.read_receipts" in sql


@pytest.mark.parametrize("failing", [1, 2, 3], ids=["the_pairs", "the_counts", "the_runs"])
def test_a_failed_statement_fails_the_call(env, failing: int) -> None:
    """Each read refused in turn. Fails on any answer: one built without the read would
    print a side with zero runs."""
    fake, h = env
    fake.all.append([_pair(V2, H2, at=20), _pair(V1, H1, at=10)])
    fake.all.append([_revision(1), _revision(2)])
    fake.all.append([_set(1), _set(2)])
    answered = fake.query_all
    seen: list[str] = []

    async def refusing(sql, params=None):
        seen.append(sql)
        if len(seen) == failing:
            raise BackendUnavailableError("ClickHouse refused the read; retry")
        return await answered(sql, params)

    fake.query_all = refusing

    with pytest.raises(BackendUnavailableError) as refused:
        _call(h)

    assert refused.value.status_code == 503
    assert len(seen) == failing


def test_a_version_the_record_does_not_hold_is_missing_and_reads_no_run(env) -> None:
    fake, h = env
    pairs = [_pair(V1, H1, at=10)]
    fake.all.append(pairs)

    out = _call(h)

    assert len(fake.calls) == 1
    assert (out.found, out.missing, out.truncated) == (False, ["compared"], False)
    assert out.baseline is None and out.compared is None
    assert out.statement == (
        f"The read record holds no read of version {V2} of this item in this window."
    )
    # An item never served answers the same sentences as one that does not exist.
    fake.all.append([])
    nothing = _call(h)
    assert nothing.missing == ["baseline", "compared"]
    assert nothing.statement == (
        f"The read record holds no read of version {V1} of this item in this window."
        f" The read record holds no read of version {V2} of this item in this window."
    )


def test_a_version_past_the_pair_cap_is_missing_and_says_truncated(env) -> None:
    fake, h = env
    cut = [_pair(V1 + 10 + n, f"{n:064x}", at=1000 - n) for n in range(PAIR_CAP)]
    fake.all.append([*cut, _pair(V1, H1, at=0)])

    out = _call(h, compared=str(V1 + 10))

    assert (out.found, out.missing, out.truncated) == (False, ["baseline"], True)
    assert out.statement.endswith(
        " The oldest served versions in this window were cut from the read; a shorter"
        " window may hold the version."
    )


def test_a_revision_whose_receipts_left_between_the_reads_is_missing(env) -> None:
    fake, h = env
    fake.all.append([_pair(V2, H2, at=20), _pair(V1, H1, at=10)])
    fake.all.append([_revision(2)])

    out = _call(h)

    assert len(fake.calls) == 2
    assert (out.found, out.missing) == (False, ["baseline"])


def test_two_versions_of_one_content_and_a_version_two_revisions_hold_are_refused(env) -> None:
    fake, h = env
    fake.all.append([_pair(V1, H1, at=10), _pair(V2, H1, at=20)])
    with pytest.raises(ValidationError) as one_content:
        _call(h)
    assert str(one_content.value) == (
        "baseline and compared name two versions of one content; a comparison needs two revisions"
    )

    fake.all.append([_pair(V1, H1, at=10), _pair(V1, H2, at=20), _pair(V2, H2, at=30)])
    with pytest.raises(ValidationError) as two_hold:
        _call(h, compared=str(V3))
    assert str(two_hold.value) == (
        f"version {V1} is held by more than one revision in this window; name another"
        " version of the revision"
    )
    assert one_content.value.status_code == two_hold.value.status_code == 422
    # Each call stopped at the pairs.
    assert len(fake.calls) == 2


def test_revisions_no_run_read_make_no_read_of_the_run_rows(env) -> None:
    fake, h = env
    fake.all.append([_pair(V2, H2, at=20), _pair(V1, H1, at=10)])
    fake.all.append([_revision(1, runs=0, session_runs=1), _revision(2, runs=0)])

    out = _call(h)

    assert len(fake.calls) == 2
    assert out.baseline is not None and out.compared is not None
    assert (out.baseline.runs, out.baseline.runs_examined, out.baseline.session_runs) == (0, 0, 1)
    assert out.baseline.grades == {"pass": 0, "fail": 0, "ungraded": 0}
    assert (out.baseline.reported, out.baseline.pass_share) == (0, None)
    assert out.baseline.values.agent.model_dump() == {"top": [], "other": 0}
    assert out.statement == (
        f"Baseline, version {V1}: no readable run in the task set."
        f" Compared, version {V2}: no readable run in the task set."
        " Baseline: 1 MCP session read it under the session's own run, which holds no grade."
    )


def test_a_document_has_no_reliance_counts(env) -> None:
    fake, h = env
    fake.all.append([_pair(4, H2, at=20), _pair(3, H1, at=10)])
    fake.all.append([_revision(1), _revision(2)])
    fake.all.append([_set(1), _set(2)])

    out = _call(h, kind="document", key="doc://handbook", baseline="3", compared="4")

    assert out.baseline is not None and out.baseline.versions == ["3"]
    for side in (out.baseline, out.compared):
        assert side is not None
        assert (side.reported, side.retrieved_only, side.reliance_unknown) == (None, None, None)


def test_every_read_runs_under_the_caller_shaped_ceilings_and_says_what_narrows_it(env) -> None:
    fake, h = env
    fake.all.append([_pair(V2, H2, at=20), _pair(V1, H1, at=10)])
    fake.all.append([_revision(1), _revision(2)])
    fake.all.append([_set(1), _set(2)])
    shaped: list[tuple[bool, str]] = []
    answered = fake.query_all

    async def watching(sql, params=None):
        shaped.append((ch_core.caller_shaped_var.get(), ch_core._narrow_var.get()))
        return await answered(sql, params)

    fake.query_all = watching
    _call(h)
    assert shaped == [
        (True, "a shorter window"),
        (True, "a shorter window"),
        (True, "fewer run namespaces or a shorter window"),
    ]

    over = RuntimeError(
        "Code: 158. DB::Exception: Limit for rows (controlled by 'max_rows_to_read' setting)"
        " exceeded, max rows: 1.00 thousand, current rows: 8.19 thousand. (TOO_MANY_ROWS)"
    )

    async def capped(sql, params=None):
        ch_core._raise_if_caller_cap(over)
        raise over

    fake.query_all = capped
    with pytest.raises(ValidationError) as refused:
        _call(h)
    assert str(refused.value).endswith("narrow it (a shorter window)")


def test_a_run_namespace_the_caller_may_not_read_refuses_the_call_before_any_read(env) -> None:
    fake, h = env

    async def refusing(org: str, namespace: str, names: list[str]) -> list[str]:
        raise AuthInsufficientError("viewer on alice-home is required")

    with patch.object(h, "readable_namespaces", refusing), pytest.raises(AuthInsufficientError):
        _call(h, run_namespaces=["alice-home"])

    assert fake.calls == []


def test_a_refused_window_is_a_validation_error_and_reads_nothing(env) -> None:
    fake, h = env

    with pytest.raises(ValidationError) as refused:
        _call(h, since="2026-06-02T00:00:00Z")

    assert str(refused.value) == "since must be before until and before now"
    assert fake.calls == []


# ------------------------------------------------------------------ the input and the op


@pytest.mark.parametrize(
    "versions",
    [
        {"baseline": 3},
        {"compared": V2},
        {"baseline": "0"},
        {"compared": "000"},
        {"baseline": ""},
        {"baseline": "3.0"},
        {"baseline": "-3"},
        {"baseline": " 3"},
        {"baseline": "1" * 21},
        {"baseline": "٣"},
        {"baseline": "7", "compared": "07"},
    ],
    ids=[
        "a_number",
        "a_memory_version_as_a_number",
        "zero",
        "zeros",
        "empty",
        "a_fraction",
        "negative",
        "padded",
        "21_digits",
        "other_digits",
        "one_version_twice",
    ],
)
def test_a_version_given_as_a_number_or_as_zero_is_refused(versions: dict[str, Any]) -> None:
    body = {"org": "o", "namespace": "n", "key": KEY, "baseline": "3", "compared": "4"}

    with pytest.raises(ModelError):
        RunCompareRevisionsInput(**{**body, **versions})

    assert RunCompareRevisionsInput(**body).task_set.model_dump() == ANY
    # A memory version is 19 or 20 digits, above what a JSON number carries exactly.
    assert RunCompareRevisionsInput(**{**body, "compared": str(2**64 - 1)}).compared


def test_a_task_set_takes_twenty_values_of_256_characters_a_field() -> None:
    body = {"org": "o", "namespace": "n", "key": KEY, "baseline": "3", "compared": "4"}
    most = {"model": ["m" * 256] * rc.TASK_SET_VALUES}

    assert RunCompareRevisionsInput(**body, task_set=most).task_set.model == most["model"]
    for over in ({"model": ["m"] * (rc.TASK_SET_VALUES + 1)}, {"agent": ["a" * 257]}):
        with pytest.raises(ModelError):
            RunCompareRevisionsInput(**body, task_set=over)
    with pytest.raises(ModelError):
        RunCompareRevisionsInput(**body, task_set={"repo": ["loom"]})


def test_the_op_is_viewer_read_only_experimental_unlisted_and_refused_to_narrowed_tokens() -> None:
    from server.identity.domain.read_scope import honours_read_scope
    from server.operations.base import Role
    from server.operations.dashboard import NOT_IN_DASHBOARD
    from server.operations.registry import OPERATIONS_BY_NAME
    from server.operations.toolsets import _MCP_HIDDEN_OPS, listed_under_all

    op = OPERATIONS_BY_NAME["run.compare_revisions"]
    assert op.required_role == Role.VIEWER and op.read_only and op.idempotent and not op.audit
    assert op.maturity == "experimental"
    # Callable by name through `loom_op`, in no listing.
    assert not listed_under_all(op) and op.name not in _MCP_HIDDEN_OPS
    # An item's receipts count reads other users made: a narrowed token is refused.
    assert not honours_read_scope(op.name)
    assert op.name in NOT_IN_DASHBOARD
    assert op.budget_p99_ms == 800
