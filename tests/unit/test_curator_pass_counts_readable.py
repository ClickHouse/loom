"""What a curator pass counted, as `run.list`, `run.get` and `curator.status` serve its row.

A pass counts a namespace under the plain filter, so its counts take in rows a viewer's
labels can hide: a row carrying a removal the viewer does not hold. A viewer whose label
scope leaves out rows of the namespace is served each section in the `unreadable` form and
none of what the pass counted or named; a viewer who reads every row of the namespace is
served the row as stored. Which of the two depends on the viewer's scope alone, so a
viewer the scope narrows reads the same answer whether or not the namespace holds a row
its labels hide."""

from __future__ import annotations

import json
from datetime import datetime
from types import SimpleNamespace
from typing import Any

import pytest

from server.core import label_scope
from server.core.label_scope import LabelScope
from server.memory.app import curator_gates as gates
from server.memory.app import curator_status
from server.memory.domain import curator as codes
from server.memory.store import curator as curator_store
from server.tasks.api.models_run import RunGetInput, RunListInput
from server.tasks.app import per_item, run_progress
from server.tasks.app import run as run_app
from server.tasks.store import runs as runs_store

ORG, NS = "o", "team"
PASS = "cur-1767000000"
STARTED = datetime(2026, 12, 29, 9, 0, 0)
# The removal entry of a row the narrowed viewer's labels hide.
ENTRY = "elsewhere#1:exclude"
NARROWED = LabelScope(targets=(NS,), unheld={NS: (ENTRY,)})
WHOLE = LabelScope(targets=(NS,))
# Each way a scope leaves out rows of the namespace: a removal entry the viewer does not
# hold, a removal summary that could not be read, and a scope of the derived shadows alone.
LEAVING_OUT = {
    "unheld": NARROWED,
    "summary_unread": LabelScope(targets=(NS,), summary_unread=True),
    "shadows_only": LabelScope(targets=(NS,), shadows_only=True),
}


def _metadata(*, hidden: bool) -> dict[str, Any]:
    """What a pass in `assist` mode stores. With `hidden` the namespace holds one more
    pending proposal and one more pin candidate, which carry the removal `ENTRY`, and the
    pass counted, asked about and named them."""
    extra = int(hidden)
    opinions = [{"memory_id": "p1", "hash_prefix": "a" * 16, "verdict": "fits"}]
    if hidden:
        opinions.append({"memory_id": "p2", "hash_prefix": "b" * 16, "verdict": "fits"})
    return {
        "mode": "assist",
        "outcome": "ok",
        "counts": {"proposals": 1 + extra, "pin": 1 + extra, "stale": 0},
        "unavailable": {"flagged": "too_large"},
        "duration_ms": 120,
        "findings_stored": True,
        "prompt_version": 3,
        "model": "ok",
        "llm_calls": 1 + extra,
        "spend_usd": 0.01 * (1 + extra),
        "opinions": opinions,
        "unanswered": [],
        "questions": {"counts": {"draftable": extra}, "by_hash": {}},
        "corrections": {"counts": {"kept": 1 + extra}},
        "maintenance": {"matched": 1 + extra, "changed": 0, "skipped": 0},
    }


def _row(*, hidden: bool) -> dict[str, Any]:
    return {
        "org": ORG,
        "namespace": NS,
        "run_id": PASS,
        "agent": "loom-curator",
        "user_id": "-",
        "session_id": "-",
        "goal": "Curator pass (scheduled)",
        "environment": "worker",
        "status": "completed",
        "started_at": STARTED,
        "completed_at": STARTED,
        "duration_ms": 120,
        "metadata": json.dumps(_metadata(hidden=hidden)),
    }


def _viewer(monkeypatch: pytest.MonkeyPatch, scope: LabelScope) -> None:
    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return scope

    monkeypatch.setattr(label_scope, "_loader", load)


def _ledger(monkeypatch: pytest.MonkeyPatch, *, hidden: bool) -> None:
    """The run ledger holds the pass row, written over a namespace that does or does not
    hold the rows `ENTRY` hides."""
    row = _row(hidden=hidden)

    async def list_runs(*_: Any, **__: Any) -> list[dict[str, Any]]:
        return [dict(row)]

    async def count_runs(*_: Any, **__: Any) -> int:
        return 1

    async def fetch_run(*_: Any, **__: Any) -> dict[str, Any]:
        return dict(row)

    async def nothing(*_: Any, **__: Any) -> Any:
        return []

    async def no_count(*_: Any, **__: Any) -> int:
        return 0

    async def as_read(org: str, rows: list[Any], texts: Any, **_: Any) -> list[Any]:
        return list(rows)

    async def no_signals(*_: Any, **__: Any) -> dict[str, Any]:
        return {}

    async def no_story(*_: Any, **__: Any) -> dict[str, Any]:
        return {}

    monkeypatch.setattr(run_app, "get_client", lambda: None)
    monkeypatch.setattr(runs_store, "list_runs", list_runs)
    monkeypatch.setattr(runs_store, "count_runs", count_runs)
    monkeypatch.setattr(runs_store, "fetch_run", fetch_run)
    monkeypatch.setattr(runs_store, "written_keys", nothing)
    monkeypatch.setattr(runs_store, "observation_count", no_count)
    monkeypatch.setattr(per_item, "lines_as_read", as_read)
    monkeypatch.setattr(run_app, "_private_signals", no_signals)
    monkeypatch.setattr(run_progress, "run_story", no_story)


async def _listed(monkeypatch: pytest.MonkeyPatch, *, hidden: bool) -> dict[str, Any]:
    _ledger(monkeypatch, hidden=hidden)
    out = await run_app.handle_run_list(RunListInput(org=ORG, namespace=NS))
    (pass_row,) = out.runs
    return dict(pass_row.metadata)


async def _got(monkeypatch: pytest.MonkeyPatch, *, hidden: bool) -> dict[str, Any]:
    _ledger(monkeypatch, hidden=hidden)
    out = await run_app.handle_run_get(RunGetInput(org=ORG, namespace=NS, run_id=PASS))
    assert out.run is not None
    return dict(out.run.metadata)


# Each section the pass counted, or could not count, in the form of a count not read.
_WITHHELD = {
    "mode": "assist",
    "outcome": "ok",
    "duration_ms": 120,
    "findings_stored": True,
    "counts": {},
    "unavailable": {s: codes.UNREADABLE for s in ("flagged", "pin", "proposals", "stale")},
}


@pytest.mark.parametrize("scope", list(LEAVING_OUT.values()), ids=list(LEAVING_OUT))
@pytest.mark.parametrize("read", [_listed, _got], ids=["run.list", "run.get"])
async def test_a_narrowed_viewer_reads_no_count_a_hidden_row_moves(
    monkeypatch: pytest.MonkeyPatch, read: Any, scope: LabelScope
) -> None:
    """Fails when the ledger serves a pass's counts, its opinions or its other figures to
    a viewer whose labels hide rows the pass counted: they then differ by whether the
    namespace holds such a row."""
    _viewer(monkeypatch, scope)
    with_hidden = await read(monkeypatch, hidden=True)
    without = await read(monkeypatch, hidden=False)
    assert with_hidden == without == _WITHHELD


@pytest.mark.parametrize("read", [_listed, _got], ids=["run.list", "run.get"])
async def test_a_viewer_of_every_row_reads_the_pass_as_stored(
    monkeypatch: pytest.MonkeyPatch, read: Any
) -> None:
    _viewer(monkeypatch, WHOLE)
    assert await read(monkeypatch, hidden=True) == _metadata(hidden=True)


async def test_a_list_that_leaves_out_the_metadata_reads_no_label_scope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when `run.list` reads the viewer's label scope for a page whose `fields`
    leave out the metadata: it then spends a label state read on counts it never serves."""
    loaded: list[tuple[str, ...] | None] = []

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        loaded.append(targets)
        return NARROWED

    monkeypatch.setattr(label_scope, "_loader", load)
    _ledger(monkeypatch, hidden=True)
    out = await run_app.handle_run_list(
        RunListInput(org=ORG, namespace=NS, fields=["run_id", "status"])
    )
    assert [r.run_id for r in out.runs] == [PASS]
    assert loaded == []
    # With the metadata asked for, the scope is read once and the counts are withheld.
    out = await run_app.handle_run_list(
        RunListInput(org=ORG, namespace=NS, fields=["run_id", "metadata"])
    )
    assert loaded == [(NS,)]
    assert dict(out.runs[0].metadata) == _WITHHELD


async def _last_pass(monkeypatch: pytest.MonkeyPatch, *, hidden: bool) -> Any:
    row = _row(hidden=hidden)

    async def pass_mode(*_: Any, **__: Any) -> str:
        return "assist"

    async def pass_rows(*_: Any, **__: Any) -> list[dict[str, Any]]:
        return [dict(row)]

    async def setup(*_: Any, **__: Any) -> list[Any]:
        return [SimpleNamespace(code=code, met=True) for code in ("deployment_on", "fleet_ready")]

    async def mirrored(*_: Any, **__: Any) -> bool:
        return False

    monkeypatch.setattr(curator_store, "pass_mode", pass_mode)
    monkeypatch.setattr(run_app, "pass_rows", pass_rows)
    monkeypatch.setattr(curator_status, "_mirrored", mirrored)
    monkeypatch.setattr(gates, "setup", setup)
    return (await curator_status._running(ORG, NS)).last_pass


async def test_the_curators_status_serves_a_narrowed_admin_no_count_of_the_last_pass(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`curator.status` serves the newest pass's counts beside its live sections, which
    read under the caller's labels. Fails when the counts of the pass, which read every
    row, reach an admin whose labels hide some of them."""
    _viewer(monkeypatch, NARROWED)
    with_hidden = await _last_pass(monkeypatch, hidden=True)
    without = await _last_pass(monkeypatch, hidden=False)
    assert with_hidden == without
    assert (with_hidden.counts, with_hidden.llm_calls, with_hidden.spend_usd) == ({}, 0, 0.0)
    assert (with_hidden.questions, with_hidden.corrections, with_hidden.maintenance) == ([], [], {})
    assert (with_hidden.mode, with_hidden.outcome, with_hidden.model) == ("assist", "ok", "")
    _viewer(monkeypatch, WHOLE)
    whole = await _last_pass(monkeypatch, hidden=True)
    assert (whole.counts, whole.llm_calls, whole.model) == (
        {"proposals": 2, "pin": 2, "stale": 0},
        2,
        "ok",
    )
