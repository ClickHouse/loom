"""run.get and run.list serve the memory keys a run's row stores (`memories_used` with its
`used_versions`, `misled`, `likely_used`, and on run.list `memories_written`) by the rule of a
key that names no row: none to a caller whose labels may hide a row of the namespace, and to
any other each key only while every row stored at it is one the caller reads.

A run's report and close store the keys their caller named or wrote; a later reader may
not read those rows: a labelled row in the derived shadow, a row under a removal, or
another writer's row in an own-rows scope. A hidden key answers as one the list never
held: the answer, its counts, the statements counted on the request and the logs are
those of a run whose list never named it, and so are run.list's memory-activity fold, its
`total` and its relied-on orders. The handlers run against the scripted ClickHouse of
`test_run_ledger`, with the label judgment faked at the store reads it makes.
"""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import UTC, datetime, timedelta
from functools import partial
from typing import Any

import pytest

from server.core import label_scope
from server.core.label_scope import LabelScope
from server.memory.domain.decision_scope import item_key
from server.tasks.api.models_run import RunGetInput, RunListInput, RunRelianceInput
from server.tasks.store import runs as runs_store
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl
from tests.unit.test_run_ledger import (
    T0,
    _counted_judgment,
    _FakeCH,
    _labels_hide,
    _run_row,
    _shadow_holds_no_label_set,  # noqa: F401 — autouse: the shadow's live sets, none
    env,  # noqa: F401 — the fixture `ledger` takes
)


@pytest.fixture
def ledger(env: Any) -> Any:  # noqa: F811 — `test_run_ledger`'s fixture, imported above
    """`test_run_ledger`'s scripted ClickHouse, usage events and run handlers."""
    return env


# A per-item decision's key: the judgment also reads whether the namespace holds a live
# row at it the caller reads (`keys_held`), a read only such a key starts.
ITEM = item_key("ci", "flaky retry", "channel-a")
# The keys at which the caller's labels read no row.
HIDDEN = {"secret:used", "secret:misled", "secret:likely", "secret:wrote", ITEM}


def _keys_judged(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    """The keys of each label read the judgment makes, kept beside what the fake already
    installed for `hidden_keys` answers and counts."""
    from server.memory import store as memory_repo

    judged: list[list[str]] = []
    answer = memory_repo.hidden_keys

    async def hidden_keys(org: str, namespace: str, keys: Any, **kw: Any) -> Any:
        judged.append(sorted(keys))
        return await answer(org, namespace, keys, **kw)

    monkeypatch.setattr(memory_repo, "hidden_keys", hidden_keys)
    return judged


def _reads_with_keys(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The name of each label read the judgment sends a statement for, kept beside what
    the fake already installed answers: the store sends none for no key."""
    from server.memory import store as memory_repo

    made: list[str] = []
    for name in ("hidden_keys", "rows_at_keys"):
        answer = getattr(memory_repo, name)

        async def read(org: str, namespace: str, keys: Any, *, _n=name, _a=answer, **kw: Any):
            if keys:
                made.append(_n)
            return await _a(org, namespace, keys, **kw)

        monkeypatch.setattr(memory_repo, name, read)
    return made


def _may_hide(monkeypatch: pytest.MonkeyPatch) -> None:
    """The caller's labels may hide a row of `n`: the shadow holds a label set (9) they do
    not read beside one they do (7)."""
    scope = LabelScope(
        targets=("n",), shadows={"n~derived": (7,)}, loaded={"n~derived": frozenset({7, 9})}
    )
    assert not label_scope.keeps_every_row(scope, "n")

    async def load(org: str, targets: Any) -> LabelScope:
        return scope

    monkeypatch.setattr(label_scope, "_loader", load)


def _report_row(used: list[str], versions: list[int], misled: list[str], likely: list[str]):
    """A closed run's row that stores a report of those keys."""
    metadata = {"k": 1, "memories_misled": misled, "memories_likely_used": likely}
    return _run_row(
        status="completed",
        completed_at=datetime(2026, 9, 11, 12, 0, 30),
        memories_used=used,
        used_versions=versions,
        metadata=json.dumps(metadata),
    )


# Each case: a row whose report also names hidden keys, then the same row had its report
# never named them. Versions are stored for every key or for none, and a report whose kept
# keys name no version stores none.
HELD_AND_NEVER = {
    "versions": (
        _report_row(
            ["ci:flaky", "secret:used", ITEM, "ci:retry"],
            [3, 7, 9, 0],
            ["secret:misled", "ci:bad"],
            ["ci:maybe", "secret:likely"],
        ),
        _report_row(["ci:flaky", "ci:retry"], [3, 0], ["ci:bad"], ["ci:maybe"]),
    ),
    "hidden-versions-only": (
        _report_row(["ci:flaky", "secret:used"], [0, 7], ["secret:misled"], ["secret:likely"]),
        _report_row(["ci:flaky"], [], [], []),
    ),
}


def _counted(call: Any, caplog: pytest.LogCaptureFixture) -> tuple[Any, tuple[int, int, int], Any]:
    """What `call` returns, the statements, rows and bytes it counts on its request, and
    the records it logs."""
    from server.core import request_work

    caplog.clear()
    bag = request_work.begin()
    try:
        out = asyncio.run(call())
    finally:
        request_work._current.set(None)
    logged = [(r.name, r.levelno, r.getMessage()) for r in caplog.records]
    return out, (bag.ch_statements, bag.ch_read_rows, bag.ch_read_bytes), logged


def _served(call: Any, caplog: pytest.LogCaptureFixture) -> tuple[Any, tuple[int, int, int], Any]:
    """What `call` answers, the statements, rows and bytes it counts on its request, and
    the records it logs."""
    out, counted, logged = _counted(call, caplog)
    return out.model_dump(), counted, logged


@pytest.mark.parametrize("traced", [None, ["ci:flaky", "ci:trace"]], ids=["log-off", "log-on"])
@pytest.mark.parametrize("case", list(HELD_AND_NEVER), ids=list(HELD_AND_NEVER))
def test_run_get_serves_no_stored_key_the_callers_labels_hide(
    ledger, monkeypatch, caplog, traced, case
) -> None:
    """Fails when run.get serves, in `memories_used`, `misled` or `likely_used`, a key the
    run's report stored at which the caller's labels do not read every row, or a version
    stored beside such a key, or when its answer, statements or logs differ from those of
    the run had its report never named the key. The stored keys are judged in the one read
    that judges the run's recalled keys."""
    fake, _, h = ledger
    caplog.set_level(logging.DEBUG)
    _labels_hide(monkeypatch, HIDDEN, traced)
    made = _counted_judgment(monkeypatch, HIDDEN)
    judged = _keys_judged(monkeypatch)
    answers = []
    for row in HELD_AND_NEVER[case]:
        fake.one.append(row)
        call = partial(h.handle_run_get, RunGetInput(org="o", namespace="n", run_id="r1"))
        answers.append(_served(call, caplog))
    assert answers[0] == answers[1]
    run = answers[0][0]["run"]
    held, never = HELD_AND_NEVER[case]
    assert run["memories_used"] == never["memories_used"]
    assert run["used_versions"] == [str(v) for v in never["used_versions"]]
    stored = json.loads(never["metadata"])
    assert (run["misled"], run["likely_used"]) == (
        stored["memories_misled"],
        stored["memories_likely_used"],
    )
    # One label read a call, which holds every key the row's report stores.
    assert made.count("hidden_keys") == len(judged) == 2
    reported = json.loads(held["metadata"])
    lists = (held["memories_used"], reported["memories_misled"], reported["memories_likely_used"])
    assert {k for keys in lists for k in keys} - {ITEM} <= set(judged[0])


def test_run_get_serves_no_stored_key_to_labels_that_may_hide_a_row(
    ledger, monkeypatch, caplog
) -> None:
    """Fails when run.get serves a key the run's report stored to a caller whose labels may
    hide a row of the namespace, or reads a row to judge it: such a key names no row, so
    the rows stored at it cannot tell the caller whether the row it named is one they read.
    The run answers as one whose report named none."""
    fake, _, h = ledger
    caplog.set_level(logging.DEBUG)
    _may_hide(monkeypatch)
    _counted_judgment(monkeypatch, set())
    made = _reads_with_keys(monkeypatch)
    answers = []
    for row in (HELD_AND_NEVER["versions"][0], _report_row([], [], [], [])):
        fake.one.append(row)
        call = partial(h.handle_run_get, RunGetInput(org="o", namespace="n", run_id="r1"))
        answers.append(_served(call, caplog))
    assert answers[0] == answers[1]
    run = answers[0][0]["run"]
    assert (run["memories_used"], run["used_versions"], run["misled"], run["likely_used"]) == (
        [],
        [],
        [],
        [],
    )
    assert made == []


def _page(fake: _FakeCH, rows: list[dict[str, Any]]) -> None:
    fake.all.append(rows)
    fake.one.append({"n": len(rows)})


def _listed_rows(hidden: bool) -> list[dict[str, Any]]:
    """A page of two closed runs, each storing a report and what its close counted as
    written; with `hidden`, every list of the second also names keys hidden from the
    caller, a per-item decision's among them."""
    plain = dict(HELD_AND_NEVER["hidden-versions-only"][1], run_id="r2")
    plain["memories_written"] = ["ci:note"]
    named = dict(HELD_AND_NEVER["versions"][0 if hidden else 1])
    named["memories_written"] = ["ci:fix", "secret:wrote"] if hidden else ["ci:fix"]
    return [plain, named]


# Each projection, and the keys its page judgment reads: those of the lists it serves.
LISTED = {
    "whole": (None, {"ci:note", "ci:fix", "secret:wrote", "secret:misled", "secret:likely"}),
    "dashboard": (["run_id", "memories_used", "memories_written", "metadata"], {"secret:wrote"}),
    "versions": (["run_id", "used_versions"], {"ci:flaky", "secret:used"}),
    "signals": (["run_id", "misled", "likely_used"], {"ci:bad", "secret:likely"}),
}


@pytest.mark.parametrize("case", list(LISTED), ids=list(LISTED))
def test_run_list_serves_no_stored_key_the_callers_labels_hide(
    ledger, monkeypatch, caplog, case
) -> None:
    """Fails when run.list serves, in `memories_used`, `used_versions`, `misled`,
    `likely_used` or `memories_written`, a key a run's row stores at which the caller's
    labels do not read every row, or a version stored beside one, or when its answer,
    statements or logs differ from those of a page whose rows never named such a key. A
    page's keys are judged in one read, whatever its number of runs, and only those of the
    lists its fields serve."""
    fake, _, h = ledger
    fields, judged_keys = LISTED[case]
    caplog.set_level(logging.DEBUG)
    _labels_hide(monkeypatch, HIDDEN)
    made = _counted_judgment(monkeypatch, HIDDEN)
    judged = _keys_judged(monkeypatch)
    answers = []
    for hidden in (True, False):
        _page(fake, _listed_rows(hidden))
        listed = RunListInput(org="o", namespace="n", fields=fields)
        answers.append(_served(partial(h.handle_run_list, listed), caplog))
    assert answers[0] == answers[1]
    runs = answers[0][0]["runs"]
    if fields is None:
        assert [r["memories_written"] for r in runs] == [["ci:note"], ["ci:fix"]]
        assert [r["used_versions"] for r in runs] == [[], ["3", "0"]]
        assert [r["misled"] for r in runs] == [[], ["ci:bad"]]
    # One label read a page, of the keys of the lists it serves of every run on it.
    assert made.count("hidden_keys") == len(judged) == 2
    assert judged_keys <= set(judged[0])
    if fields is not None and "misled" not in fields:
        assert "secret:misled" not in judged[0]


def test_run_list_serves_no_stored_key_to_labels_that_may_hide_a_row(
    ledger, monkeypatch, caplog
) -> None:
    """Fails when run.list serves a key a run's row stores to a caller whose labels may
    hide a row of the namespace, or reads a row to judge one: every run on the page answers
    as one whose lists are empty."""
    fake, _, h = ledger
    caplog.set_level(logging.DEBUG)
    _may_hide(monkeypatch)
    _counted_judgment(monkeypatch, set())
    made = _reads_with_keys(monkeypatch)
    answers = []
    for rows in (_listed_rows(True), [_run_row(run_id="r2"), _run_row()]):
        _page(fake, rows)
        listed = RunListInput(org="o", namespace="n", fields=["run_id", "memories_used"])
        answers.append(_served(partial(h.handle_run_list, listed), caplog))
    assert answers[0] == answers[1]
    assert [r["memories_used"] for r in answers[0][0]["runs"]] == [[], []]
    assert made == []


def test_run_list_judges_no_key_while_its_fields_leave_every_key_list_out(
    ledger, monkeypatch
) -> None:
    """Fails when run.list judges the keys a page stores, or waits for Postgres to, while
    the request's `fields` serve none of the lists that name them: the read would cost a
    statement on every page for nothing served."""
    from server.memory.app.search import pg_validation

    fake, _, h = ledger
    made = _counted_judgment(monkeypatch, HIDDEN)
    waits: list[Any] = []

    async def admit(org: str, namespaces: Any, *_: Any, **__: Any) -> bool:
        waits.append(list(namespaces))
        return False

    monkeypatch.setattr(pg_validation, "admit", admit)
    _page(fake, _listed_rows(True))
    projected = RunListInput(org="o", namespace="n", fields=["run_id", "status", "metadata"])
    listed = asyncio.run(h.handle_run_list(projected))
    assert [r.run_id for r in listed.runs] == ["r2", "r1"]
    assert (made, waits) == ([], [])


def _behind(monkeypatch: pytest.MonkeyPatch) -> type[Exception]:
    """The wait for Postgres refuses: ClickHouse is behind. Its error is answered."""
    from server.memory.app.pg_admission import ProjectionBehindError
    from server.memory.app.search import pg_validation

    async def admit(*_: Any, **__: Any) -> bool:
        raise ProjectionBehindError("ClickHouse is behind")

    monkeypatch.setattr(pg_validation, "admit", admit)
    return ProjectionBehindError


# A run whose every stored key is hidden from the caller, and one storing none.
HIDDEN_ONLY_AND_NONE = (
    dict(
        _report_row(["secret:used"], [], ["secret:misled"], []), memories_written=["secret:wrote"]
    ),
    dict(_report_row([], [], [], []), memories_written=[]),
)


def test_run_get_whose_wait_for_postgres_fails_answers_nothing(ledger, monkeypatch) -> None:
    """Fails when run.get answers while the wait for Postgres before the judgment of a
    run's stored keys fails, or refuses only a run whose stored keys are hidden: either
    would serve keys judged by labels ClickHouse may not hold yet, or tell hidden keys
    from none. It refuses with the wait's 503, whatever the row stores."""
    fake, _, h = ledger
    _labels_hide(monkeypatch, HIDDEN)
    behind = _behind(monkeypatch)
    for row in HIDDEN_ONLY_AND_NONE:
        fake.one.append(row)
        with pytest.raises(behind):
            asyncio.run(h.handle_run_get(RunGetInput(org="o", namespace="n", run_id="r1")))


async def _noted_list(h: Any, listed: RunListInput) -> tuple[Any, list[str]]:
    """What run.list answers for `listed`, and the notes its `degraded` lists."""
    from server.observability import degradations

    degradations.begin()
    out = await h.handle_run_list(listed)
    return out.model_dump(), degradations.current()


def _listed_with_notes(h: Any, listed: RunListInput) -> tuple[Any, list[str]]:
    """What run.list answers for `listed`, and the notes its `degraded` lists."""
    return asyncio.run(_noted_list(h, listed))


def test_run_list_whose_wait_for_postgres_fails_answers_its_lists_unread(
    ledger, monkeypatch
) -> None:
    """Fails when run.list serves a stored key while the wait for Postgres before the
    page's judgment fails, or answers a page whose keys are hidden otherwise than one
    storing none: the lists answer empty and `degraded` names them unread, whatever the
    rows store, and the page still answers."""
    fake, _, h = ledger
    _labels_hide(monkeypatch, HIDDEN)
    _behind(monkeypatch)
    answers = []
    for row in HIDDEN_ONLY_AND_NONE:
        _page(fake, [row])
        answers.append(_listed_with_notes(h, RunListInput(org="o", namespace="n")))
    assert answers[0] == answers[1]
    (run,), notes = answers[0][0]["runs"], answers[0][1]
    assert [run[name] for name in ("memories_used", "misled", "memories_written")] == [[]] * 3
    assert [note.split(" (")[0] for note in notes] == ["run.list: stored_keys_unread"]


def test_run_list_serves_no_stored_key_its_judgment_did_not_read_within_the_budget(
    ledger, monkeypatch
) -> None:
    """Fails when run.list waits past the op's latency budget for the judgment of a page's
    stored keys, or serves a key it did not judge once the budget is spent: the read is
    cut, every list the fields serve answers empty, readable keys too, and `degraded`
    names them unread."""
    from server.memory import store as memory_repo

    fake, _, h = ledger
    _labels_hide(monkeypatch, HIDDEN)
    cut: list[bool] = []

    async def slow(*_: Any, **__: Any) -> Any:
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            cut.append(True)
            raise

    monkeypatch.setattr(memory_repo, "hidden_keys", slow)
    # The op's budget is spent before the judgment starts: it is given the least time.
    monkeypatch.setattr(h, "judged_budget_ms", lambda *_, **__: 0)
    monkeypatch.setattr(h, "_STORED_KEYS_MIN_S", 0.05)
    _page(fake, _listed_rows(False))
    out, notes = _listed_with_notes(h, RunListInput(org="o", namespace="n"))
    assert cut == [True]
    lists = ("memories_used", "used_versions", "misled", "likely_used", "memories_written")
    assert {name: [] for name in lists} == {
        name: [k for run in out["runs"] for k in run[name]] for name in lists
    }
    assert [note.split(" (")[0] for note in notes] == ["run.list: stored_keys_unread"]


def test_run_list_judges_its_stored_keys_within_what_is_left_of_the_judged_budget(
    ledger, monkeypatch
) -> None:
    """Fails when the judgment of a page's stored keys is given other than what is left of
    run.list's judged budget (`judged_budget_ms`, which adds back the gates' waits the op's
    budget does not price) once the request's time so far (`request_work.age_s`) is taken
    off, or less than `_STORED_KEYS_MIN_S` once that is spent."""
    from contextlib import contextmanager

    from server.core import request_work

    fake, _, h = ledger
    given: list[float] = []
    real = h.statement_timeout

    @contextmanager
    def timed(seconds: float) -> Any:
        given.append(seconds)
        with real(seconds):
            yield

    monkeypatch.setattr(h, "statement_timeout", timed)
    monkeypatch.setattr(h, "judged_budget_ms", lambda op, declared: 1_000)
    for age, left in ((0.4, 0.6), (5.0, h._STORED_KEYS_MIN_S)):
        monkeypatch.setattr(request_work, "age_s", lambda age=age: age)
        _page(fake, _listed_rows(False))
        asyncio.run(h.handle_run_list(RunListInput(org="o", namespace="n")))
        assert given.pop() == pytest.approx(left)
    assert given == []


@pytest.mark.parametrize("case", ["served", "set-unread", "pool-busy", "may-hide", "behind"])
def test_run_list_judges_no_key_of_a_page_past_its_bound(ledger, monkeypatch, case) -> None:
    """Fails when run.list judges the stored keys of a page holding more than
    `STORED_KEYS_JUDGED_MAX` distinct keys, whose judgment's work on the event loop no
    deadline cuts, serves one of them, or reads anything to tell how to answer them. Such a
    page answers every list empty and unread (`degraded` names `stored_keys_unread`): for a
    caller served stored keys, for one the rule for every key of the namespace serves none
    (a label set of the shadow it does not read), while the shadow's live-set read would
    find the Postgres pool busy, and while ClickHouse lags behind Postgres. A caller whose
    labels may hide a row is handed no key at all, so its lists answer empty with no note,
    as judged ones do."""
    from server.auth import namespace_labels
    from server.core import pg
    from server.memory.app import key_holders

    fake, _, h = ledger
    made = _counted_judgment(monkeypatch, set())
    monkeypatch.setattr(h, "STORED_KEYS_JUDGED_MAX", 3)
    if case == "set-unread":
        _shadow_holds(monkeypatch, "set-stored-since")
    elif case == "pool-busy":

        async def busy(*_: Any, **__: Any) -> Any:
            raise pg.PgPoolBusyError("every pooled Postgres connection is in use")

        monkeypatch.setattr(namespace_labels, "live_set_ids", busy)
    elif case == "may-hide":
        _may_hide(monkeypatch)
    elif case == "behind":
        _behind(monkeypatch)
    checked: list[str] = []

    async def names_served(org: str, namespace: str) -> bool:
        checked.append(namespace)
        return True

    monkeypatch.setattr(key_holders, "names_served", names_served)
    rows = _listed_rows(False)
    assert len(h._stored_keys([h._row_to_model(r) for r in rows], h._STORED_LISTS)) > 3
    _page(fake, rows)
    out, notes = _listed_with_notes(h, RunListInput(org="o", namespace="n"))
    lists = ("memories_used", "used_versions", "misled", "likely_used", "memories_written")
    assert {name: [] for name in lists} == {
        name: [k for run in out["runs"] for k in run[name]] for name in lists
    }
    assert (made, checked) == ([], [])
    unread = [] if case == "may-hide" else ["run.list: stored_keys_unread"]
    assert [note.split(" (")[0] for note in notes] == unread


def test_run_list_judges_a_page_of_as_many_keys_as_its_bound(ledger, monkeypatch) -> None:
    """Fails when a page storing exactly `STORED_KEYS_JUDGED_MAX` distinct keys is not
    judged: the bound leaves out only the pages past it."""
    fake, _, h = ledger
    _counted_judgment(monkeypatch, set())
    judged = _keys_judged(monkeypatch)
    rows = _listed_rows(False)
    keys = h._stored_keys([h._row_to_model(r) for r in rows], h._STORED_LISTS)
    monkeypatch.setattr(h, "STORED_KEYS_JUDGED_MAX", len(keys))
    _page(fake, rows)
    out, notes = _listed_with_notes(h, RunListInput(org="o", namespace="n"))
    assert judged == [sorted(keys)]
    assert notes == []
    assert [k for run in out["runs"] for k in run["memories_used"]]


def test_run_list_answers_its_lists_unread_when_its_key_read_passes_its_ceiling(
    ledger, monkeypatch
) -> None:
    """Fails when a page whose key read answers more rows than its keys' ceiling
    (`KeyRowsPastCeiling`) fails the op, which would fail every load of the page until its
    runs page off, or serves a key: its lists answer empty and unread."""
    from server.memory import store as memory_repo
    from server.memory.domain.search_types import KeyRowsPastCeiling

    fake, _, h = ledger

    async def past(*_: Any, **__: Any) -> Any:
        raise KeyRowsPastCeiling("4 keys answered more than 20000 label rows")

    monkeypatch.setattr(memory_repo, "hidden_keys", past)
    _page(fake, _listed_rows(False))
    out, notes = _listed_with_notes(h, RunListInput(org="o", namespace="n"))
    lists = ("memories_used", "used_versions", "misled", "likely_used", "memories_written")
    assert {name: [] for name in lists} == {
        name: [k for run in out["runs"] for k in run[name]] for name in lists
    }
    assert [note.split(" (")[0] for note in notes] == ["run.list: stored_keys_unread"]


def test_run_list_folds_as_unserved_while_clickhouse_lags_behind_postgres(
    ledger, monkeypatch
) -> None:
    """Fails when run.list's fold and relied-on order read the stored lists while the wait
    for Postgres before the fold's check fails, or answer so with no note: the check would
    miss a shadow row of an erased label set that Postgres committed and ClickHouse does not
    hold yet. The fold reads every run's lists as empty, as the rows answer them then, the
    check reads nothing, `degraded` names `stored_keys_unread`, and the page still
    answers."""
    from server.auth import namespace_labels

    fake, _, h = ledger
    _behind(monkeypatch)
    read: list[str] = []

    async def live_set_ids(org: str, shadow: str) -> frozenset[int]:
        read.append(shadow)
        return frozenset()

    monkeypatch.setattr(namespace_labels, "live_set_ids", live_set_ids)
    _page(fake, [])
    listed = RunListInput(org="o", namespace="n", memory_activity="with", fields=["run_id"])
    _, notes = _listed_with_notes(h, listed)
    page = _page_statement(fake)
    assert runs_store.MEMORY_ACTIVE_UNSERVED in page
    assert runs_store.MEMORY_ACTIVE not in page
    assert read == []
    assert [note.split(" (")[0] for note in notes] == ["run.list: stored_keys_unread"]


@pytest.mark.parametrize("behind", [False, True], ids=["published", "behind"])
def test_run_list_waits_for_postgres_once_for_its_fold_and_its_lists(
    ledger, monkeypatch, behind
) -> None:
    """Fails when a run.list request whose fold and fields both read the stored lists waits
    for Postgres more than once, or waits again once its wait failed: the fold's check and
    the page's judgment share one wait for the namespace and its shadow, and its failure
    answers both, the fold as unserved and the lists unread, with one note."""
    from server.memory.app.pg_admission import ProjectionBehindError
    from server.memory.app.search import pg_validation

    fake, _, h = ledger
    made = _counted_judgment(monkeypatch, set())
    waits: list[list[str]] = []

    async def admit(org: str, namespaces: Any, *_: Any, **__: Any) -> bool:
        waits.append(list(namespaces))
        if behind:
            raise ProjectionBehindError("ClickHouse is behind")
        return False

    monkeypatch.setattr(pg_validation, "admit", admit)
    _page(fake, _listed_rows(False))
    out, notes = _listed_with_notes(h, RunListInput(org="o", namespace="n", memory_activity="with"))
    assert waits == [["n", "n~derived"]]
    page = _page_statement(fake)
    assert (runs_store.MEMORY_ACTIVE_UNSERVED in page) is behind
    assert bool(made) is not behind
    served = [k for run in out["runs"] for k in run["memories_used"]]
    assert bool(served) is not behind
    unread = ["run.list: stored_keys_unread"] if behind else []
    assert [note.split(" (")[0] for note in notes] == unread


@pytest.mark.parametrize("failure", ["pool-busy", "postgres-down", "slow"])
def test_run_list_answers_its_lists_unread_when_its_wait_for_postgres_fails(
    ledger, monkeypatch, failure
) -> None:
    """Fails when a run.list request whose fold and fields read the stored lists fails,
    serves a key or folds by the lists when its one wait for Postgres finds this process's
    pool busy or Postgres down, or runs past what is left of the op's judged budget
    (`_judged_left`), which cuts it: the page answers with its lists empty and its fold as
    unserved, and `degraded` names `stored_keys_unread` once."""
    from server.memory.app.search import pg_validation

    fake, _, h = ledger
    made = _counted_judgment(monkeypatch, set())
    cut: list[bool] = []

    async def admit(*_: Any, **__: Any) -> bool:
        if failure != "slow":
            raise _failed_read("admit", failure)
        try:
            await asyncio.sleep(2)
        except asyncio.CancelledError:
            cut.append(True)
            raise
        return False

    monkeypatch.setattr(pg_validation, "admit", admit)
    # The op's budget is spent before the wait starts: it is given the least time.
    monkeypatch.setattr(h, "judged_budget_ms", lambda *_, **__: 0)
    monkeypatch.setattr(h, "_STORED_KEYS_MIN_S", 0.05)
    _page(fake, _listed_rows(False))
    out, notes = _listed_with_notes(h, RunListInput(org="o", namespace="n", memory_activity="with"))
    assert cut == ([True] if failure == "slow" else [])
    assert runs_store.MEMORY_ACTIVE_UNSERVED in _page_statement(fake)
    assert made == []
    lists = ("memories_used", "used_versions", "misled", "likely_used", "memories_written")
    assert {name: [] for name in lists} == {
        name: [k for run in out["runs"] for k in run[name]] for name in lists
    }
    assert [note.split(" (")[0] for note in notes] == ["run.list: stored_keys_unread"]


@pytest.mark.parametrize("spent", [False, True], ids=["left", "spent"])
def test_run_list_caps_its_wait_for_postgres_short_of_what_is_left_of_its_budget(
    ledger, monkeypatch, spent
) -> None:
    """Fails when run.list's wait for Postgres is not capped at what is left of the op's
    judged budget less `_STORED_KEYS_WAIT_RESERVE_S`, with the budget left or spent (what
    is left then `_STORED_KEYS_MIN_S`): the request's deadline would cut a wait that runs
    past it, and `loom.pg.search_wait_ms` records only a wait that ends on its own."""
    from server.core import request_work
    from server.memory.app.search import pg_validation

    fake, _, h = ledger
    caps: list[Any] = []

    async def admit(*_: Any, **kwargs: Any) -> bool:
        caps.append(kwargs.get("cap_s"))
        return False

    monkeypatch.setattr(pg_validation, "admit", admit)
    monkeypatch.setattr(h, "judged_budget_ms", lambda op, declared: 1_000)
    monkeypatch.setattr(request_work, "age_s", lambda: 5.0 if spent else 0.4)
    _page(fake, _listed_rows(False))
    asyncio.run(h.handle_run_list(RunListInput(org="o", namespace="n")))
    left = h._STORED_KEYS_MIN_S if spent else 0.6
    assert caps == [pytest.approx(left - h._STORED_KEYS_WAIT_RESERVE_S)]


def test_run_list_records_a_wait_for_postgres_that_ends_at_its_cap(ledger, monkeypatch) -> None:
    """Fails when a wait for Postgres that ClickHouse never catches up with runs on to the
    request's deadline, which cuts it unrecorded, rather than ending at its cap: past the
    barrier's statement, which saw a revision of the namespace owed, `admit_seen` runs as it
    is and records the wait in `loom.pg.search_wait_ms` as "deadline", and the page answers
    its lists unread with one note. The cap and the record are the barrier's part alone: a
    name the scope reads in part waits through `admit_readable`, which records nothing and
    moves its end on, so the deadline bounds it. The reserve is widened here, so a loaded
    machine's late timer cannot let the deadline cut first; its own size is a timing bound a
    unit test cannot prove."""
    from server.core import request_work
    from server.memory.app import pg_delivery
    from server.memory.app.search import pg_validation
    from server.memory.store import pg_memory
    from server.observability import pg_pipeline

    fake, _, h = ledger
    recorded: list[tuple[str, float]] = []
    seen_as_is = pg_validation.admit_seen

    async def admit(org: str, namespaces: Any, cap_s: float | None = None, **_: Any) -> bool:
        barrier = pg_memory.Barrier(behind={namespaces[0]: 5})
        return await seen_as_is(org, namespaces, barrier, None, cap_s)

    async def owed(*_: Any, **__: Any) -> bool:
        return True

    async def delivered(*_: Any, **__: Any) -> int:
        return 0

    monkeypatch.setattr(pg_validation, "admit", admit)
    monkeypatch.setattr(pg_memory, "search_backlog", owed)
    monkeypatch.setattr(pg_delivery, "deliver_namespace", delivered)
    monkeypatch.setattr(
        pg_pipeline, "record_search_wait", lambda outcome, ms: recorded.append((outcome, ms))
    )
    monkeypatch.setattr(h, "judged_budget_ms", lambda op, declared: 400)
    monkeypatch.setattr(request_work, "age_s", lambda: 0.0)
    monkeypatch.setattr(h, "_STORED_KEYS_WAIT_RESERVE_S", 0.2)
    _page(fake, _listed_rows(False))
    out, notes = _listed_with_notes(h, RunListInput(org="o", namespace="n"))
    assert [outcome for outcome, _ in recorded] == ["deadline"]
    assert 200 <= recorded[0][1] < 400
    assert not [k for run in out["runs"] for k in run["memories_used"]]
    assert [note.split(" (")[0] for note in notes] == ["run.list: stored_keys_unread"]


@pytest.mark.parametrize("sequential", [True, False], ids=["sequential", "plain"])
def test_run_list_pages_and_counts_sequentially_when_its_wait_says_so(
    ledger, monkeypatch, sequential
) -> None:
    """Fails when the statements that page and count run.list's runs do not carry
    `select_sequential_consistency` once the request's wait for Postgres asks for it (a
    delivery owed or an unconfirmed marker), or carry it when it does not: a replica that
    has not shown a run's latest row could fold, order or count it by stored lists older
    than the labels the judgment read."""
    from server.core import ch
    from server.memory.app.search import pg_validation

    fake, _, h = ledger
    seen: dict[str, list[Any]] = {}
    one, every = fake.query_one, fake.query_all

    def carries(statement: str, sql: str) -> None:
        if "FROM loom.agent_runs" in sql:
            settings = ch.query_settings()
            seen.setdefault(statement, []).append(settings.get("select_sequential_consistency"))

    async def query_one(sql: str, params: Any = None) -> Any:
        carries("count", sql)
        return await one(sql, params)

    async def query_all(sql: str, params: Any = None) -> Any:
        carries("page", sql)
        return await every(sql, params)

    async def admit(*_: Any, **__: Any) -> bool:
        return sequential

    monkeypatch.setattr(fake, "query_one", query_one)
    monkeypatch.setattr(fake, "query_all", query_all)
    monkeypatch.setattr(pg_validation, "admit", admit)
    _page(fake, _listed_rows(False))
    asyncio.run(h.handle_run_list(RunListInput(org="o", namespace="n", memory_activity="with")))
    carried = 1 if sequential else None
    assert seen == {"page": [carried], "count": [carried]}


class _ReadFailed(Exception):
    """A read of the fold's check failed."""


def _failed_read(read: str, error: str) -> Exception:
    from server.core import pg

    return {
        "read": _ReadFailed(read),
        "pool-busy": pg.PgPoolBusyError("every pooled Postgres connection is in use"),
        "postgres-down": pg.PostgresUnavailableError("Postgres did not answer"),
    }[error]


@pytest.mark.parametrize("asks", ["fold", "lists"])
@pytest.mark.parametrize(
    ("read", "error"),
    [
        ("live_set_ids", "read"),
        ("live_set_ids", "pool-busy"),
        ("live_set_ids", "postgres-down"),
        ("shadow_holds_other_sets", "read"),
    ],
)
def test_run_list_fails_when_a_read_of_its_folds_check_fails(
    ledger, monkeypatch, asks, read, error
) -> None:
    """Fails when a failed read of the rule for every key of the namespace (the shadow's
    live label sets, or its rows of other sets) answers the page: the fold as one that
    reads the stored lists would count keys the rows answer empty, and as one served none,
    or lists answered as served none, would say no run used or wrote a memory. Under the
    Postgres authority the live-set read fails as a wait for Postgres does (a busy pool, or
    Postgres down), and is no wait's failure. The op fails instead, whether the fold's
    check or the page's judgment made the read."""
    from server.auth import namespace_labels
    from server.memory import store

    fake, _, h = ledger
    failure = _failed_read(read, error)

    async def failed(*_: Any, **__: Any) -> Any:
        raise failure

    monkeypatch.setattr(namespace_labels if read == "live_set_ids" else store, read, failed)
    if asks == "fold":
        _page(fake, [])
        listed = RunListInput(org="o", namespace="n", memory_activity="with", fields=["run_id"])
    else:
        _counted_judgment(monkeypatch, set())
        _page(fake, _listed_rows(False))
        listed = RunListInput(org="o", namespace="n")
    with pytest.raises(type(failure)):
        asyncio.run(h.handle_run_list(listed))
    if asks == "fold":
        assert not [sql for _, sql, _ in fake.calls if "ORDER BY" in sql]


@pytest.mark.parametrize("case", list(HELD_AND_NEVER), ids=list(HELD_AND_NEVER))
def test_run_reliance_serves_no_reported_key_run_get_leaves_out(ledger, monkeypatch, case) -> None:
    """Fails when run.reliance answers a key of the run's stored report that run.get leaves
    out for the same caller, the version reported beside it, or a `misled` or `likely_used`
    mark it stored: the report's keys name no row, so they take run.get's rule there too.
    Its answer is that of the run whose report never named them. The receipts of such a
    key are left out too (`test_run_reliance_keys`)."""
    from server.tasks.app import run_as_served
    from server.tasks.store import runs as runs_store_module

    fake, _, h = ledger
    _labels_hide(monkeypatch, HIDDEN)
    _counted_judgment(monkeypatch, HIDDEN)
    held, never = HELD_AND_NEVER[case]
    fake.one.append(held)
    got = asyncio.run(h.handle_run_get(RunGetInput(org="o", namespace="n", run_id="r1")))
    assert got.run is not None
    left_out = set(held["memories_used"]) - set(got.run.memories_used)
    assert left_out and left_out <= HIDDEN

    async def receipted(*_: Any, **__: Any) -> Any:
        # No receipt: each reported key answers as one the record does not hold.
        return []

    async def kept(*_: Any) -> bool:
        return True

    monkeypatch.setattr(runs_store_module, "receipted_items", receipted)
    monkeypatch.setattr(runs_store_module, "receipts_kept_by", kept)
    # The answer's clock, which both reads share.
    monkeypatch.setattr(run_as_served, "utc_now", lambda: T0.replace(tzinfo=UTC))
    answers = []
    for row in (held, never):
        fake.one.append(row)
        out = asyncio.run(
            h.handle_run_reliance(RunRelianceInput(org="o", namespace="n", run_id="r1"))
        )
        answers.append(out.model_dump())
    assert answers[0] == answers[1]
    keys = {item["key"] for item in answers[0]["items"]}
    assert keys == set(got.run.memories_used) and not keys & HIDDEN


def _page_statement(fake: _FakeCH) -> str:
    """The statement that paged the runs of the last run.list call: the one with an
    ORDER BY."""
    return [sql for _, sql, _ in fake.calls if "ORDER BY" in sql][-1]


@pytest.mark.parametrize("hides", [False, True], ids=["hides-none", "may-hide"])
def test_run_list_folds_counts_and_orders_by_the_lists_the_caller_is_served(
    ledger, monkeypatch, hides
) -> None:
    """Fails when run.list's memory-activity fold, its `total` or a relied-on order reads
    the stored lists for a caller whose labels may hide a row of the namespace: a run whose
    lists hold only keys hidden from it would sit under `with`, be counted there and rank
    first by `relied_on_desc`, telling of those keys, where its rows answer it empty. Such a
    caller's page, count and order read every run's lists as empty; any other caller's read
    them as stored. Whether the rule for every key of the namespace is asked at all
    (`key_holders.names_served`) follows the request's filter and order alone."""
    from server.memory.app import key_holders

    fake, _, h = ledger
    if hides:
        _may_hide(monkeypatch)
    asked: list[str] = []
    judge = key_holders.names_served

    async def names_served(org: str, namespace: str) -> bool:
        asked.append(namespace)
        return await judge(org, namespace)

    monkeypatch.setattr(key_holders, "names_served", names_served)
    expected = {
        "with": runs_store.MEMORY_ACTIVE_UNSERVED if hides else runs_store.MEMORY_ACTIVE,
        "without": runs_store.HOLLOW_UNSERVED if hides else runs_store.HOLLOW,
    }
    for activity, fold in expected.items():
        _page(fake, [])
        listed = RunListInput(org="o", namespace="n", memory_activity=activity, fields=["run_id"])
        asyncio.run(h.handle_run_list(listed))
        page = _page_statement(fake)
        count = [sql for _, sql, _ in fake.calls if "count()" in sql][-1]
        assert fold in page and fold in count
        other = runs_store.MEMORY_ACTIVE if activity == "with" else runs_store.HOLLOW
        assert hides is (other not in page)
    for order, fallen in runs_store.UNSERVED_ORDERS.items():
        _page(fake, [])
        listed = RunListInput(org="o", namespace="n", order_by=order, fields=["run_id"])
        asyncio.run(h.handle_run_list(listed))
        used = runs_store.LIST_ORDERS[fallen if hides else order]
        assert f"ORDER BY {used}" in " ".join(_page_statement(fake).split())
    assert asked == ["n"] * 4
    # A request whose filter, order and fields read no list asks nothing of the rule.
    asked.clear()
    _page(fake, [])
    asyncio.run(h.handle_run_list(RunListInput(org="o", namespace="n", fields=["run_id"])))
    assert asked == []


def _shadow_holds(monkeypatch: pytest.MonkeyPatch, case: str) -> list[Any]:
    """The shadow's label sets as `case` stores them, past the caller's cached copy, which
    holds none: a set stored since the copy was cached, more sets than one read lists, or
    no live set but a memory row of a set an erasure took. Returns the tables each read of
    the shadow's rows of other sets names."""
    from server.auth import namespace_labels
    from server.memory import store

    tables: list[Any] = []

    async def live_set_ids(org: str, shadow: str) -> frozenset[int] | None:
        return {"set-stored-since": frozenset({9}), "too-many-sets": None}.get(case, frozenset())

    async def other_sets(org: str, shadow: str, sets: Any, read: Any, **_: Any) -> bool:
        tables.append(sorted(read))
        return case == "erased-set-rows"

    monkeypatch.setattr(namespace_labels, "live_set_ids", live_set_ids)
    monkeypatch.setattr(store, "shadow_holds_other_sets", other_sets)
    return tables


@pytest.mark.parametrize("case", ["set-stored-since", "too-many-sets", "erased-set-rows"])
def test_run_list_folds_as_unserved_while_the_shadow_holds_rows_no_cached_set_reads(
    ledger, monkeypatch, case
) -> None:
    """Fails when run.list's fold and relied-on order read the stored lists while a key of
    them is served to no one by the rule its rows take: a label set of the shadow stored
    since the caller's copy of the sets was cached, a shadow with more sets than one read
    lists, or a shadow row of a set an erasure took leaves every stored key unserved, so its
    rows answer each list empty. The fold and order must read them as empty too, or a run
    whose keys the caller is served none of sits under `with` and ranks first by them."""
    fake, _, h = ledger
    tables = _shadow_holds(monkeypatch, case)
    _page(fake, [])
    listed = RunListInput(org="o", namespace="n", memory_activity="with", fields=["run_id"])
    asyncio.run(h.handle_run_list(listed))
    page = _page_statement(fake)
    assert runs_store.MEMORY_ACTIVE_UNSERVED in page
    assert runs_store.MEMORY_ACTIVE not in page
    _page(fake, [])
    listed = RunListInput(org="o", namespace="n", order_by="relied_on_desc", fields=["run_id"])
    asyncio.run(h.handle_run_list(listed))
    fallen = runs_store.LIST_ORDERS[runs_store.UNSERVED_ORDERS["relied_on_desc"]]
    assert f"ORDER BY {fallen}" in " ".join(_page_statement(fake).split())
    # The rows of other sets are read in the memory table alone, once each list read finds
    # every live set read.
    assert tables == ([] if case != "erased-set-rows" else [["loom.memory"]] * 2)
    # The served lists answer as the fold reads them.
    _page(fake, _listed_rows(hidden=False))
    out = asyncio.run(h.handle_run_list(RunListInput(org="o", namespace="n")))
    assert out.runs and all(run.memories_used == [] for run in out.runs)


@pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")
def test_a_run_storing_only_hidden_keys_folds_and_ranks_as_one_storing_none() -> None:
    """The folds and orders of a caller served no stored key, on the production table: a
    closed run whose lists hold only keys hidden from the caller is not under `with`, is
    under `without`, and is ranked by `relied_on_desc` by the keys it is served, none, as a
    run storing no key is; the stored fold and order would list it under `with` and rank it
    first. The page and its count agree."""
    rows = [
        # run_id, status, started, memories_used, memories_written, metadata
        ("hidden-only", "completed", T0, "['secret:used']", "['secret:wrote']", "{}"),
        ("none", "completed", T0 + timedelta(minutes=1), "[]", "[]", "{}"),
        ("off", "completed", T0 + timedelta(minutes=2), "[]", "[]", '{"off_record":true}'),
        ("open", "active", T0 + timedelta(minutes=3), "[]", "[]", "{}"),
    ]
    values = ", ".join(
        f"('o', 'n', 'a', '{run_id}', 'g', '{status}', '{started:%Y-%m-%d %H:%M:%S}', {used},"
        f" {written}, '{meta}')"
        for run_id, status, started, used, written, meta in rows
    )
    ch = LocalCH(
        ddl("agent_runs"),
        "INSERT INTO loom.agent_runs (org, namespace, agent, run_id, goal, status, started_at,"
        f" memories_used, memories_written, metadata) VALUES {values}",
    )

    def listed(fold: str, order: str = "started_desc") -> tuple[list[str], int]:
        page = asyncio.run(
            runs_store.list_runs(
                ch,
                "o",
                "n",
                where=[fold],
                params={},
                limit=10,
                offset=0,
                order_by=order,
                pass_figures=True,
            )
        )
        n = asyncio.run(runs_store.count_runs(ch, "o", "n", where=[fold], params={}))
        return [r["run_id"] for r in page], n

    assert listed(runs_store.MEMORY_ACTIVE_UNSERVED) == (["open", "off"], 2)
    assert listed(runs_store.HOLLOW_UNSERVED) == (["none", "hidden-only"], 2)
    assert listed(runs_store.MEMORY_ACTIVE) == (["open", "off", "hidden-only"], 3)
    every = "1 = 1"
    fallen = runs_store.UNSERVED_ORDERS["relied_on_desc"]
    assert listed(every, fallen) == (["open", "off", "none", "hidden-only"], 4)
    assert listed(every, "relied_on_desc")[0][0] == "hidden-only"


# The runs each item's receipts name, for run.list by a served key: a memory key hidden from
# the caller that two runs read and one the caller reads that one run read; a document the
# derived shadow holds under a label set the caller does not read, and one the caller
# reads; a skill hidden the same way, one withdrawn, which a reader below writer is not
# served, and one published. No other item has a receipt.
RECEIPTS = {
    "secret:used": ["r2", "r1"],
    "ci:flaky": ["r1"],
    "kb://secret.md": ["r2", "r1"],
    "kb://plan.md": ["r1"],
    "secret-deploy": ["r2", "r1"],
    "retired": ["r2", "r1"],
    "deploy": ["r1"],
}
# The documents of `n` and its derived shadow, by (namespace, address), with the label set
# each head carries (`_items_stored`).
DOCUMENTS = {("n", "kb://plan.md"): 0, ("n~derived", "kb://secret.md"): 7}
SHA = "a" * 64


def _act(name: str, namespace: str, seq: int, act: str, label: int = 0) -> dict[str, Any]:
    return {
        "name": name,
        "namespace": namespace,
        "seq": seq,
        "act": act,
        "revision": 1,
        "content_sha256": SHA,
        "at": T0,
        "label_set_id": label,
        "input_namespaces": [],
        "reach_removed": [],
    }


# The acts on each skill of `n` and its derived shadow, by name.
SKILL_ACTS = {
    "deploy": [_act("deploy", "n", 1, "save"), _act("deploy", "n", 2, "publish")],
    "secret-deploy": [
        _act("secret-deploy", "n~derived", 1, "save", 7),
        _act("secret-deploy", "n~derived", 2, "publish", 7),
    ],
    "retired": [
        _act("retired", "n", 1, "save"),
        _act("retired", "n", 2, "publish"),
        _act("retired", "n", 3, "delete"),
    ],
}


def _receipts_answered(monkeypatch: pytest.MonkeyPatch, fake: _FakeCH) -> dict[str, list[str]]:
    """`fake` answers run.list's read of an item's receipts from a copy of `RECEIPTS`,
    returned for a case to change, and the page and count of a list by a served item from
    the runs its `served` parameter names, and counts each of those statements on the
    request as the client counts its summary, a row read for each row it answers and one
    more. The answer's clock is fixed, as two calls share it."""
    from server.core import request_work
    from server.tasks.app import run_as_served

    receipts = dict(RECEIPTS)
    runs = {r: _run_row(run_id=r, status="completed") for r in ("r1", "r2")}
    one, every = fake.query_one, fake.query_all

    def counted(sql: str, params: dict[str, Any], rows: list[dict[str, Any]]) -> Any:
        fake.calls.append(("all", sql, params))
        n = len(rows) + 1
        request_work.note_ch_summary({"read_rows": n, "read_bytes": 10 * n, "elapsed_ns": 1000})
        return rows

    async def query_all(sql: str, params: Any = None) -> Any:
        params = params or {}
        if "FROM loom.read_receipts" in sql:
            named = receipts.get(params["key"], [])
            return counted(sql, params, [{"run_id": r, "last_served": T0} for r in named])
        if "served" in params:
            return counted(sql, params, [runs[r] for r in params["served"]])
        return await every(sql, params)

    async def query_one(sql: str, params: Any = None) -> Any:
        params = params or {}
        if "served" in params:
            return counted(sql, params, [{"n": len(params["served"])}])[0]
        return await one(sql, params)

    monkeypatch.setattr(fake, "query_all", query_all)
    monkeypatch.setattr(fake, "query_one", query_one)
    monkeypatch.setattr(run_as_served, "utc_now", lambda: T0.replace(tzinfo=UTC))
    return receipts


def _listed_by(
    h: Any, listed: RunListInput, caplog: pytest.LogCaptureFixture
) -> tuple[Any, tuple[int, int, int], list[str], Any]:
    """What run.list answers for `listed`, the statements, rows and bytes it counts on its
    request, the notes its `degraded` lists and the records it logs."""
    (out, notes), counted, logged = _counted(partial(_noted_list, h, listed), caplog)
    return out, counted, notes, logged


def _receipt_reads(fake: _FakeCH) -> list[str]:
    """The key of each read of an item's receipts made so far."""
    return [p["key"] for _, sql, p in fake.calls if "FROM loom.read_receipts" in sql]


# The coverage gap of a served item whose judgment did not run.
UNCHECKED = [{"kind": "receipts", "reason": "access_unchecked", "count": None}]


def _gaps(out: dict[str, Any]) -> tuple[bool, list[dict[str, Any]]]:
    return out["coverage"]["complete"], out["coverage"]["gaps"]


def test_run_list_lists_no_run_for_a_served_key_the_callers_labels_hide(
    ledger, monkeypatch, caplog
) -> None:
    """Fails when run.list by `served_key` lists a run whose receipts name a memory key at
    which the caller's labels do not read every row, or answers such a key otherwise than
    one no run read: its runs, `total`, `coverage`, `degraded`, the statements, rows and
    bytes counted on its request and its logs are those of the key nobody read, so they
    tell no receipt of the hidden key. A key the caller reads lists the runs its receipts
    name, and the key is judged in one read, as a page's stored keys are."""
    fake, _, h = ledger
    caplog.set_level(logging.DEBUG)
    _labels_hide(monkeypatch, HIDDEN)
    _receipts_answered(monkeypatch, fake)
    judged = _keys_judged(monkeypatch)
    answers = {
        key: _listed_by(h, RunListInput(org="o", namespace="n", served_key=key), caplog)
        for key in ("secret:used", "ci:never", "ci:flaky")
    }
    assert answers["secret:used"] == answers["ci:never"]
    out, _, notes, _ = answers["secret:used"]
    assert (out["runs"], out["total"], notes, _gaps(out)) == ([], 0, [], (True, []))
    assert [run["run_id"] for run in answers["ci:flaky"][0]["runs"]] == ["r1"]
    assert answers["ci:flaky"][0]["total"] == 1
    # Each key is judged alone, before its receipts are read, and only a key served has
    # them read.
    assert [keys for keys in judged if keys] == [["secret:used"], ["ci:never"], ["ci:flaky"]]
    assert _receipt_reads(fake) == ["ci:never", "ci:flaky"]


def test_run_list_lists_no_run_for_a_served_key_to_labels_that_may_hide_a_row(
    ledger, monkeypatch, caplog
) -> None:
    """Fails when run.list by `served_key` lists a run for a caller whose labels may hide a
    row of the namespace, reads a row or a receipt to tell, or answers otherwise than for a
    key no run read: the key names no row, so the rows stored at it cannot tell the caller
    whether the run read one it reads. Its coverage says the key's access was not checked,
    whatever the key."""
    fake, _, h = ledger
    caplog.set_level(logging.DEBUG)
    _may_hide(monkeypatch)
    _counted_judgment(monkeypatch, set())
    made = _reads_with_keys(monkeypatch)
    _receipts_answered(monkeypatch, fake)
    held, never = (
        _listed_by(h, RunListInput(org="o", namespace="n", served_key=key), caplog)
        for key in ("ci:flaky", "ci:never")
    )
    assert held == never
    assert (held[0]["runs"], held[0]["total"], held[2]) == ([], 0, [])
    assert _gaps(held[0]) == (False, UNCHECKED)
    assert (made, _receipt_reads(fake)) == ([], [])


@pytest.mark.parametrize("fields", [None, ["run_id"]], ids=["lists", "no-list"])
@pytest.mark.parametrize("failure", ["behind", "slow", "ceiling"])
def test_run_list_lists_no_run_for_a_served_key_its_judgment_cannot_read(
    ledger, monkeypatch, caplog, failure, fields
) -> None:
    """Fails when run.list by `served_key` lists a run, or reads the key's receipts, while
    the wait for Postgres before the key's judgment fails, the judgment runs past what is
    left of the op's judged budget or its key read answers past its ceiling, or when it
    judges the key without that wait because its fields serve no stored list: the key is
    never served unjudged. It lists no run, as a key no run read under the same failure,
    `degraded` names `stored_keys_unread` and its coverage says the key's access was not
    checked."""
    from server.memory import store as memory_repo
    from server.memory.domain.search_types import KeyRowsPastCeiling

    fake, _, h = ledger
    caplog.set_level(logging.DEBUG)
    _labels_hide(monkeypatch, HIDDEN)
    if failure == "behind":
        _behind(monkeypatch)
    elif failure == "slow":

        async def slow(*_: Any, **__: Any) -> Any:
            await asyncio.sleep(30)

        monkeypatch.setattr(memory_repo, "hidden_keys", slow)
        monkeypatch.setattr(h, "judged_budget_ms", lambda *_, **__: 0)
        monkeypatch.setattr(h, "_STORED_KEYS_MIN_S", 0.05)
    else:

        async def past(*_: Any, **__: Any) -> Any:
            raise KeyRowsPastCeiling("1 key answered more than 20000 label rows")

        monkeypatch.setattr(memory_repo, "hidden_keys", past)
    _receipts_answered(monkeypatch, fake)
    held, never = (
        _listed_by(h, RunListInput(org="o", namespace="n", served_key=key, fields=fields), caplog)
        for key in ("ci:flaky", "ci:never")
    )
    assert held == never
    out, _, notes, _ = held
    assert (out["runs"], out["total"], _gaps(out)) == ([], 0, (False, UNCHECKED))
    assert [note.split(" (")[0] for note in notes] == ["run.list: stored_keys_unread"]
    assert _receipt_reads(fake) == []


def _items_judged(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    """The caller reads `n` below writer, and of its derived shadow the label set 8 alone;
    `n`'s documents are those of `DOCUMENTS` (their head read), its skills' acts those of
    `SKILL_ACTS` (their act read, which leaves out a skill with an act the request's label
    scope hides), and no erasure fences them. Each read of the judgment counts one
    statement on the request, a row for each row it answers and one more, as the client
    counts its summary. The namespaces of each wait for Postgres are kept."""
    from server.core import request_work
    from server.identity.app import past_reads, skills
    from server.identity.store import skills as skills_repo
    from server.knowledge.store import documents as documents_repo
    from server.memory.app.search import pg_validation

    scope = LabelScope(
        targets=("n",), shadows={"n~derived": (8,)}, loaded={"n~derived": frozenset({8})}
    )

    async def load(org: str, targets: Any) -> LabelScope:
        return scope

    def counted(rows: int) -> None:
        n = rows + 1
        request_work.note_ch_summary({"read_rows": n, "read_bytes": 10 * n, "elapsed_ns": 1000})

    async def head_reach(org: str, namespace: str, uris: list[str], **_: Any) -> Any:
        found = {
            uri: {
                "namespace": namespace,
                "version": 2,
                "revision": 2,
                "superseded_at": None,
                "label_set_id": label,
                "input_namespaces": [],
                "reach_removed": [],
            }
            for uri in uris
            if (label := DOCUMENTS.get((namespace, uri))) is not None
        }
        counted(len(found))
        return found

    async def acts_of(org: str, namespace: str, names: Any, **_: Any) -> Any:
        label = await label_scope.scope(org, [namespace])
        acts = [act for name in names for act in SKILL_ACTS.get(name, [])]
        counted(len(acts))
        out: dict[str, list[dict[str, Any]]] = {}
        for act in skills_repo._readable(acts, label):
            out.setdefault(act["name"], []).append(act)
        return out

    async def reach(org: str, namespaces: Any, **_: Any) -> Any:
        return list(namespaces), set(), set()

    async def fenced(*_: Any) -> bool:
        counted(0)
        return False

    waits: list[list[str]] = []

    async def admit(org: str, namespaces: Any, *_: Any, **__: Any) -> bool:
        waits.append(list(namespaces))
        return False

    monkeypatch.setattr(label_scope, "_loader", load)
    monkeypatch.setattr(documents_repo, "head_reach", head_reach)
    monkeypatch.setattr(skills, "reach", reach)
    monkeypatch.setattr(past_reads, "fenced", fenced)
    monkeypatch.setattr(skills_repo, "acts_of", acts_of)
    monkeypatch.setattr(pg_validation, "admit", admit)
    return waits


# By kind: the item the caller is served, and those it is not.
ITEMS = {
    "document": ("kb://plan.md", ["kb://secret.md"]),
    "skill": ("deploy", ["secret-deploy", "retired"]),
}


@pytest.mark.parametrize("kind", list(ITEMS))
def test_run_list_lists_no_run_for_a_document_or_skill_the_caller_cannot_read(
    ledger, monkeypatch, caplog, kind
) -> None:
    """Fails when run.list by the `served_key` of a document or a skill lists a run for one
    the caller is not served, as run.reliance judges it: a document whose every head the
    caller's labels hide, a skill an act of which they hide, or a withdrawn skill to a
    caller below writer. Each answers as one nobody read, whether or not a run read it:
    its runs, `total`, `coverage`, `degraded`, the statements, rows and bytes counted on
    its request and its logs. One the caller is served lists the runs its receipts name,
    and only its receipts are read. A document is judged after one wait for Postgres for
    the namespace and its shadow; a skill waits for none, so a request whose fields serve
    no stored list waits for nothing."""
    fake, _, h = ledger
    caplog.set_level(logging.DEBUG)
    waits = _items_judged(monkeypatch)
    receipts = _receipts_answered(monkeypatch, fake)
    readable, hidden = ITEMS[kind]

    def listed(key: str) -> Any:
        by = RunListInput(
            org="o", namespace="n", served_key=key, served_kind=kind, fields=["run_id"]
        )
        return _listed_by(h, by, caplog)

    never = listed("never")
    out, _, notes, _ = never
    assert (out["runs"], out["total"], notes, _gaps(out)) == ([], 0, [], (True, []))
    for key in hidden:
        assert listed(key) == never
        del receipts[key]
        assert listed(key) == never
    out = listed(readable)[0]
    assert ([run["run_id"] for run in out["runs"]], out["total"]) == (["r1"], 1)
    assert _receipt_reads(fake) == [readable]
    asked = 2 + 2 * len(hidden)
    assert waits == ([["n", "n~derived"]] * asked if kind == "document" else [])


@pytest.mark.parametrize(
    ("kind", "failure"), [("document", "behind"), ("document", "slow"), ("skill", "slow")]
)
def test_run_list_lists_no_run_for_a_document_or_skill_its_judgment_cannot_read(
    ledger, monkeypatch, caplog, kind, failure
) -> None:
    """Fails when run.list by the `served_key` of a document or a skill lists a run, or
    reads the item's receipts, while the wait for Postgres before a document's judgment
    fails or the judgment runs past what is left of the op's judged budget: it lists no
    run, as an item nobody read under the same failure, `degraded` names
    `stored_keys_unread` and its coverage says the item's access was not checked."""
    from server.identity.app import skills

    fake, _, h = ledger
    caplog.set_level(logging.DEBUG)
    _items_judged(monkeypatch)
    if failure == "behind":
        _behind(monkeypatch)
    else:

        async def slow(*_: Any, **__: Any) -> Any:
            await asyncio.sleep(30)

        if kind == "document":
            monkeypatch.setattr(h.source_claims, "served_heads", slow)
        else:
            monkeypatch.setattr(skills, "stored_names", slow)
        monkeypatch.setattr(h, "judged_budget_ms", lambda *_, **__: 0)
        monkeypatch.setattr(h, "_STORED_KEYS_MIN_S", 0.05)
    _receipts_answered(monkeypatch, fake)
    readable, _ = ITEMS[kind]
    held, never = (
        _listed_by(
            h,
            RunListInput(
                org="o", namespace="n", served_key=key, served_kind=kind, fields=["run_id"]
            ),
            caplog,
        )
        for key in (readable, "never")
    )
    assert held == never
    out, _, notes, _ = held
    assert (out["runs"], out["total"], _gaps(out)) == ([], 0, (False, UNCHECKED))
    assert [note.split(" (")[0] for note in notes] == ["run.list: stored_keys_unread"]
    assert _receipt_reads(fake) == []


@pytest.mark.parametrize("fields", [["run_id"], None], ids=["no-list", "default-fields"])
def test_run_list_judges_a_skill_whatever_its_wait_for_postgres(
    ledger, monkeypatch, caplog, fields
) -> None:
    """Fails when run.list by a skill's `served_key` lists no run for a skill the caller is
    served while the wait for Postgres fails, or names a gap for it: a skill's rows are
    ClickHouse's alone, so its judgment reads what Postgres commits of none. Fields that
    serve no stored list wait for nothing; the default fields serve them, so their wait
    fails, `degraded` names `stored_keys_unread` and the page serves none of the lists,
    while the skill still lists its run."""
    fake, _, h = ledger
    _items_judged(monkeypatch)
    _behind(monkeypatch)
    _receipts_answered(monkeypatch, fake)
    listed = RunListInput(
        org="o", namespace="n", served_key="deploy", served_kind="skill", fields=fields
    )
    out, _, notes, _ = _listed_by(h, listed, caplog)
    noted = [note.split(" (")[0] for note in notes]
    assert ([run["run_id"] for run in out["runs"]], noted, _gaps(out)) == (
        ["r1"],
        [] if fields else ["run.list: stored_keys_unread"],
        (True, []),
    )
