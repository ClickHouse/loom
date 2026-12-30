"""run.get and run.list serve the memory keys a run's row stores (`memories_used` with its
`used_versions`, `misled`, `likely_used`, and on run.list `memories_written`) only while the
caller's labels read a row at each now.

A run's report and close store the keys their caller named or wrote; a later reader may
read none of those rows: a labelled row in the derived shadow, a row under a removal, or
another writer's row in an own-rows scope. A hidden key answers as one the list never
held: the answer, its counts, the statements counted on the request and the logs are
those of a run whose list never named it. The handlers run against the scripted ClickHouse
of `test_run_ledger`, with the label judgment faked at the store reads it makes.
"""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime
from functools import partial
from typing import Any
from unittest.mock import patch

import pytest

from server.memory.domain.decision_scope import item_key
from server.tasks.api.models_run import RunGetInput, RunListInput
from tests.unit.test_run_ledger import _FakeCH, _run_row

# A per-item decision's key: the judgment also reads whether the namespace holds a live
# row at it the caller reads (`keys_held`), a read only such a key starts.
ITEM = item_key("ci", "flaky retry", "channel-a")
# The keys the caller's labels read no row of.
HIDDEN = frozenset({"secret:used", "secret:misled", "secret:likely", "secret:wrote", ITEM})


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch) -> Any:
    from server.tasks.app import run as h
    from server.tasks.app import run_progress

    fake = _FakeCH()

    async def none_of(*_: Any, **__: Any) -> dict[str, Any]:
        return {}

    async def no_code(*_: Any, **__: Any) -> Any:
        from server.tasks.api.models_run import RunCode

        return RunCode()

    async def no_questions(*_: Any, **__: Any) -> list[Any]:
        return []

    monkeypatch.setattr(run_progress, "decisions_for_runs", none_of)
    monkeypatch.setattr(run_progress.run_links, "for_run", no_code)
    monkeypatch.setattr(run_progress, "questions_for_run", no_questions)
    monkeypatch.setattr(h, "_now", lambda: datetime(2026, 9, 11, 12, 0, 42, 500000))
    with patch.object(h, "get_client", return_value=fake):
        yield fake, h


def _labels_hide(monkeypatch: pytest.MonkeyPatch, hidden: frozenset[str]) -> list[list[str]]:
    """The caller's labels read a row at every key but `hidden`. Each store read the
    judgment makes notes one statement, as the client notes each statement's summary,
    which counts on the request only when the read runs outside private work. The keys of
    each label read are kept."""
    from server.core import request_work
    from server.memory import store as memory_repo
    from server.memory.store import HiddenKeys

    asked: list[list[str]] = []

    def note() -> None:
        request_work.note_ch_summary({"read_rows": 10, "read_bytes": 100, "elapsed_ns": 1000})

    async def hidden_keys(org: str, namespace: str, keys: Any, **_: Any) -> HiddenKeys:
        note()
        asked.append(sorted(keys))
        read = {k: [{"memory_key": k}] for k in keys if k not in hidden}
        return HiddenKeys(hidden & set(keys), set(keys), read)

    async def rows_at_keys(org: str, namespace: str, keys: Any, **_: Any) -> list[Any]:
        note()
        return [{"memory_key": k, "tombstoned_at": None} for k in keys if k not in hidden]

    monkeypatch.setattr(memory_repo, "hidden_keys", hidden_keys)
    monkeypatch.setattr(memory_repo, "rows_at_keys", rows_at_keys)
    return asked


def _trace_on(monkeypatch: pytest.MonkeyPatch, keys: list[str]) -> None:
    """The trace log is on and holds `keys` under the run."""
    from server.memory import store as memory_repo
    from server.settings import settings

    monkeypatch.setattr(settings, "search_trace_log_enabled", True)

    async def run_trace_keys(org: str, ns: str, run_id: str, after: str, limit: int, **_: Any):
        return [k for k in keys if k > after][:limit]

    monkeypatch.setattr(memory_repo, "run_trace_keys", run_trace_keys)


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


# Each case: the keys and versions a row stores beside the hidden ones, then those of the
# same row had its report never named them. Versions are stored for every key or for none,
# and a report whose kept keys name no version stores none.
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


def _served(call: Any, caplog: pytest.LogCaptureFixture) -> tuple[Any, tuple[int, int, int], Any]:
    """What `call` answers, the statements, rows and bytes it counts on its request, and
    the records it logs."""
    from server.core import request_work

    caplog.clear()
    bag = request_work.begin()
    try:
        out = asyncio.run(call())
    finally:
        request_work._current.set(None)
    logged = [(r.name, r.levelno, r.getMessage()) for r in caplog.records]
    return out.model_dump(), (bag.ch_statements, bag.ch_read_rows, bag.ch_read_bytes), logged


@pytest.mark.parametrize("traced", [None, ["ci:flaky", "ci:trace"]], ids=["log-off", "log-on"])
@pytest.mark.parametrize("case", list(HELD_AND_NEVER), ids=list(HELD_AND_NEVER))
def test_run_get_serves_no_stored_key_the_callers_labels_hide(
    env, monkeypatch, caplog, traced, case
) -> None:
    """Fails when run.get serves, in `memories_used`, `misled` or `likely_used`, a key the
    run's report stored that the caller's labels read no row of now, or a version stored
    beside such a key, or when its answer, statements or logs differ from those of the
    run had its report never named the key. The stored keys are judged in the one read
    that judges the run's recalled keys."""
    fake, h = env
    caplog.set_level(logging.DEBUG)
    asked = _labels_hide(monkeypatch, HIDDEN)
    if traced is not None:
        _trace_on(monkeypatch, traced)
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
    # One judgment a call, of every key the row's report stores beside the trace's.
    assert len(asked) == 2
    reported = json.loads(held["metadata"])
    lists = (held["memories_used"], reported["memories_misled"], reported["memories_likely_used"])
    assert {k for keys in lists for k in keys} <= set(asked[0])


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


@pytest.mark.parametrize(
    "fields",
    [
        None,
        ["run_id", "memories_used", "memories_written", "metadata"],
        ["run_id", "used_versions"],
        ["run_id", "misled", "likely_used"],
    ],
    ids=["whole", "dashboard", "versions", "signals"],
)
def test_run_list_serves_no_stored_key_the_callers_labels_hide(
    env, monkeypatch, caplog, fields
) -> None:
    """Fails when run.list serves, in `memories_used`, `used_versions`, `misled`,
    `likely_used` or `memories_written`, a key a run's row stores that the caller's labels
    read no row of now, or a version stored beside one, or when its answer, statements or
    logs differ from those of a page whose rows never named such a key. A page's keys are
    judged in one read, whatever its number of runs."""
    fake, h = env
    caplog.set_level(logging.DEBUG)
    asked = _labels_hide(monkeypatch, HIDDEN)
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
    # One judgment a page, of the keys of every list of every run on it.
    assert len(asked) == 2
    assert HIDDEN | {"ci:note", "ci:fix"} <= set(asked[0])


def test_run_list_judges_no_key_while_its_fields_leave_every_key_list_out(env, monkeypatch) -> None:
    """Fails when run.list judges the keys a page stores, or waits for Postgres to, while
    the request's `fields` serve none of the lists that name them: the read would cost a
    statement on every page for nothing served."""
    from server.memory.app.search import pg_validation

    fake, h = env
    asked = _labels_hide(monkeypatch, HIDDEN)
    waits: list[Any] = []

    async def admit(org: str, namespaces: Any, *_: Any, **__: Any) -> bool:
        waits.append(list(namespaces))
        return False

    monkeypatch.setattr(pg_validation, "admit", admit)
    _page(fake, _listed_rows(True))
    projected = RunListInput(org="o", namespace="n", fields=["run_id", "status", "metadata"])
    listed = asyncio.run(h.handle_run_list(projected))
    assert [r.run_id for r in listed.runs] == ["r2", "r1"]
    assert (asked, waits) == ([], [])


@pytest.mark.parametrize("op", ["run.get", "run.list"])
def test_run_reads_whose_wait_for_postgres_fails_answer_nothing(env, monkeypatch, op) -> None:
    """Fails when run.get or run.list answers while the wait for Postgres before the
    judgment of a run's stored keys fails, or refuses only a run whose stored keys are
    hidden: either would serve keys judged by labels ClickHouse may not hold yet, or tell
    hidden keys from none. Both refuse with the wait's 503, whatever the rows store."""
    from server.memory.app.pg_admission import ProjectionBehindError
    from server.memory.app.search import pg_validation

    fake, h = env
    _labels_hide(monkeypatch, HIDDEN)

    async def admit(*_: Any, **__: Any) -> bool:
        raise ProjectionBehindError("ClickHouse is behind")

    monkeypatch.setattr(pg_validation, "admit", admit)
    hidden_only = _report_row(["secret:used"], [], ["secret:misled"], [])
    for row in (dict(hidden_only, memories_written=["secret:wrote"]), _run_row()):
        if op == "run.get":
            fake.one.append(row)
            call: Any = h.handle_run_get(RunGetInput(org="o", namespace="n", run_id="r1"))
        else:
            _page(fake, [row])
            call = h.handle_run_list(RunListInput(org="o", namespace="n"))
        with pytest.raises(ProjectionBehindError):
            asyncio.run(call)
