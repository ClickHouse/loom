"""Every writer of a `loom.agent_runs` row carries `summary` and `requirements`.

A run row is rewritten whole, and `run_row` fills a column the row lacks with its
default, so a writer that builds its row without the two columns clears them. Each
writer below starts from a stored row that holds both and must write them back as
read, unless it is the writer of that column: `run.begin` of `requirements`,
`run.complete` of `summary`, and a session brief's fill of a `summary` the run lacks or
that briefs wrote.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from datetime import datetime
from typing import Any

import pytest

from server.tasks.api.models_run import (
    RunBeginInput,
    RunCompleteInput,
    RunGradeInput,
    RunSummary,
)
from server.tasks.store import runs as runs_store
from tests.unit.ch_fake import RecordingCH, Rows
from tests.unit.test_run_ledger import _run_row

SUMMARY = '{"done":"pinned the runner image","dropped":["a retry loop"]}'
REQUIREMENTS = '[{"id":"R1","text":"CI is green"}]'
STORED = {"summary": SUMMARY, "requirements": REQUIREMENTS}


def _store(
    monkeypatch: pytest.MonkeyPatch, row: dict[str, Any] | Callable[[str, dict[str, Any]], Rows]
) -> RecordingCH:
    """A store whose run `r1` is `row` (or what a callable answers), serving the run
    handlers."""
    from server.memory import store as memory_repo

    async def record(**_: Any) -> None:
        return None

    ch = RecordingCH(strict=False).on("FROM loom.agent_runs FINAL", row if callable(row) else [row])
    monkeypatch.setattr(memory_repo, "record_usage_event", record)
    return ch.install(monkeypatch, "server.tasks.app.run")


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch):
    """The run handlers over a store whose run `r1` holds a summary and requirements."""
    from server.tasks.app import run as h

    return _store(monkeypatch, _run_row(**STORED, version=7)), h


def _written(ch: RecordingCH) -> dict[str, Any]:
    """The run row the writer inserted."""
    rows = ch.inserted("agent_runs")
    assert len(rows) == 1, rows
    return rows[0]


def _columns(row: dict[str, Any]) -> tuple[str, str]:
    return row["summary"], row["requirements"]


def _begin(h: Any, **fields: Any) -> None:
    body = {"org": "o", "namespace": "n", "agent": "claude", "run_id": "r1", "goal": "fix CI"}
    asyncio.run(h.handle_run_begin(RunBeginInput(**{**body, **fields})))


def _complete(h: Any, **fields: Any) -> None:
    asyncio.run(
        h.handle_run_complete(
            RunCompleteInput(org="o", namespace="n", run_id="r1", status="completed", **fields)
        )
    )


def test_a_begin_sent_again_keeps_both(env) -> None:
    ch, h = env
    _begin(h)
    assert _columns(_written(ch)) == (SUMMARY, REQUIREMENTS)


def test_a_begin_with_requirements_replaces_them_and_keeps_the_summary(env) -> None:
    ch, h = env
    _begin(h, requirements=[{"id": "R2", "text": "the flake is gone"}, {"id": "R3"}])
    written = _written(ch)
    assert written["summary"] == SUMMARY
    assert json.loads(written["requirements"]) == [
        {"id": "R2", "text": "the flake is gone"},
        {"id": "R3", "text": ""},
    ]


def test_a_session_runs_begin_keeps_both(env) -> None:
    ch, h = env
    asyncio.run(
        h.begin_session_run(
            RunBeginInput(org="o", namespace="n", agent="claude", run_id="r1", goal="mcp"),
            started_at=datetime(2026, 9, 11, 12, 0, 0),
        )
    )
    assert _columns(_written(ch)) == (SUMMARY, REQUIREMENTS)


def test_a_close_without_a_summary_keeps_both(env) -> None:
    ch, h = env
    _complete(h)
    assert _columns(_written(ch)) == (SUMMARY, REQUIREMENTS)


def test_a_close_with_a_summary_replaces_it_and_keeps_the_requirements(env) -> None:
    ch, h = env
    _complete(h, summary=RunSummary(done="split the job", dropped=["caching"]))
    written = _written(ch)
    assert json.loads(written["summary"]) == {"done": "split the job", "dropped": ["caching"]}
    assert written["requirements"] == REQUIREMENTS


def test_a_close_with_an_empty_summary_clears_it(env) -> None:
    ch, h = env
    _complete(h, summary=RunSummary())
    assert _columns(_written(ch)) == ("", REQUIREMENTS)


def test_the_idle_close_keeps_both(env) -> None:
    ch, h = env
    picked = {"org": "o", "namespace": "n", "run_id": "r1", "version": 7}
    assert asyncio.run(h._complete_idle_client_run(picked, 3600))
    assert _columns(_written(ch)) == (SUMMARY, REQUIREMENTS)


def test_the_idle_close_stands_over_the_brief_fills_after_its_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The sweep re-reads version 7, and before its close lands two saves fill the
    summary, the second from the row the first wrote (8, then 9): the close writes above
    both, so under FINAL the run is closed, never put back to active by a fill."""
    from server.tasks.app import run as h

    stored = _run_row(requirements=REQUIREMENTS, version=7)

    def newest(_: str, params: dict[str, Any]) -> Rows:
        top = max([stored, *ch.inserted("agent_runs")], key=lambda r: r["version"])
        return [top] if params.get("version", top["version"]) == top["version"] else []

    async def fills_land(*_: Any) -> None:
        for done in ("a", "b"):
            assert await h.fill_summary_from_brief("o", "n", "r1", [done], [])

    ch = _store(monkeypatch, newest)
    # Between the sweep's re-check and its insert.
    monkeypatch.setattr(runs_store, "last_request_at", fills_land)
    picked = {"org": "o", "namespace": "n", "run_id": "r1", "version": 7}
    assert asyncio.run(h._complete_idle_client_run(picked, 3600))
    first, second, closed = ch.inserted("agent_runs")
    assert [(r["status"], r["version"]) for r in (first, second)] == [("active", 8), ("active", 9)]
    assert json.loads(second["summary"])["done"] == "a; b"
    assert closed["status"] == "completed"
    assert closed["version"] > second["version"]


def test_a_grade_keeps_both(env, monkeypatch: pytest.MonkeyPatch) -> None:
    _, h = env
    ch = _store(monkeypatch, _run_row(**STORED, status="completed"))
    asyncio.run(
        h.handle_run_grade(RunGradeInput(org="o", namespace="n", run_id="r1", grade="pass"))
    )
    assert _columns(_written(ch)) == (SUMMARY, REQUIREMENTS)


def test_the_curator_rows_start_empty_and_keep_what_they_read(env) -> None:
    ch, h = env
    opened = asyncio.run(h.open_pass("o", "n", 1_765_000_000, {}))
    requested = asyncio.run(h.open_request("o", "n", 1_765_000_001, {}))
    stored = [runs_store.run_row(r) for r in (opened, requested)]
    assert [_columns(r) for r in stored] == [("", "[]")] * 2

    held = {**opened, **STORED}
    asyncio.run(h.close_pass(held, failed=False, metadata={}))
    asyncio.run(h.take_request({**requested, **STORED}, 1_765_000_002))
    *_, closed, taken = ch.inserted("agent_runs")
    assert [_columns(closed), _columns(taken)] == [(SUMMARY, REQUIREMENTS)] * 2


def test_a_brief_fills_a_summary_the_close_did_not_send(
    env, monkeypatch: pytest.MonkeyPatch
) -> None:
    ch, h = env
    assert not asyncio.run(h.fill_summary_from_brief("o", "n", "r1", ["a"], []))
    assert ch.inserted("agent_runs") == []

    ch = _store(monkeypatch, _run_row(requirements=REQUIREMENTS, version=7))
    assert asyncio.run(h.fill_summary_from_brief("o", "n", "r1", ["a", "b"], ["c"]))
    written = _written(ch)
    filled = {"done": "a; b", "dropped": ["c"], "from_brief": True}
    assert json.loads(written["summary"]) == filled
    assert written["requirements"] == REQUIREMENTS
    # One above the row it read: a close at the clock wins over the fill.
    assert written["version"] == 8

    ch = _store(
        monkeypatch, _run_row(requirements=REQUIREMENTS, summary=written["summary"], version=8)
    )
    assert asyncio.run(h.fill_summary_from_brief("o", "n", "r1", ["d"], []))
    written = _written(ch)
    assert json.loads(written["summary"]) == {**filled, "done": "a; b; d"}
    assert (written["requirements"], written["version"]) == (REQUIREMENTS, 9)


def test_a_brief_fills_only_a_run_inside_the_callers_scope(monkeypatch: pytest.MonkeyPatch) -> None:
    """A token narrowed to user u1 names a run filed under u2: the run is left as a missing
    one is. The same save under u2's scope fills it."""
    from server.identity.domain.read_scope import ReadFilters, read_filters_bound
    from server.tasks.app import run as h

    ch = _store(monkeypatch, _run_row(user_id="u2", version=7))
    for user, fills in (("u1", False), ("u2", True)):
        scope = ReadFilters(scope="own_user", user_id=user, session_id=None)
        with read_filters_bound(None, scope):
            assert asyncio.run(h.fill_summary_from_brief("o", "n", "r1", ["a"], [])) is fills
    assert [r["user_id"] for r in ch.inserted("agent_runs")] == ["u2"]


@pytest.mark.parametrize("run_id", ["cur-1765000000", "curq-1765000001"])
def test_a_brief_reads_and_fills_no_curator_row(
    monkeypatch: pytest.MonkeyPatch, run_id: str
) -> None:
    from server.tasks.app import run as h

    ch = _store(monkeypatch, _run_row(run_id=run_id, version=7))
    assert not asyncio.run(h.fill_summary_from_brief("o", "n", run_id, ["a"], ["b"]))
    assert ch.calls == []
