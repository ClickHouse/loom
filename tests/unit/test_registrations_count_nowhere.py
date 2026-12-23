"""Where a function is registered, and which call may reach it through that, is in no count
and no verdict: a callers answer is the same but for the blocks that list them, and no
other answer reads them, so fan-in, impact, test selection and risk cannot take them in."""

from __future__ import annotations

import ast
from pathlib import Path
from typing import Any

import pytest

from tests.unit.test_code_callers_candidates import _callers, _event_repo, _Repo, intel

__all__ = ["intel"]  # the fixture

SERVER = Path(__file__).parents[2] / "server"
LISTED = {"registrations", "candidate_sites", "note", "trace_run_id"}


async def test_a_callers_answer_counts_no_registration(
    intel: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    traces: list[dict[str, Any]] = []
    monkeypatch.setattr(intel, "schedule_code_trace", lambda **kw: traces.append(kw))

    async def answer(repo: _Repo) -> dict[str, Any]:
        out = await _callers(intel, repo, name="app.jobs::on_paid", depth=2)
        assert bool(repo.registrations) == bool(out.registrations)
        return {k: v for k, v in out.model_dump().items() if k not in LISTED}

    without = _event_repo()
    without.registrations = []
    assert await answer(_event_repo()) == await answer(without)
    with_rows, plain = (
        {k: t[k] for k in ("returned_ids", "returned_paths", "abstain", "retrieval_risk", "reason")}
        for t in traces
    )
    assert with_rows == plain and plain["abstain"], "the trace still says that no caller is known"


def test_only_the_callers_and_symbol_answers_read_them() -> None:
    reads = {"seed_registrations", "registrations_of", "registrations_at"}
    readers = set()
    for path in SERVER.rglob("*.py"):
        text = path.read_text()
        if any(name in text for name in reads):
            called = {
                getattr(n.func, "attr", getattr(n.func, "id", ""))
                for n in ast.walk(ast.parse(text))
                if isinstance(n, ast.Call)
            }
            if called & reads:
                readers.add(path.relative_to(SERVER).as_posix())
    assert readers == {
        "code/app/registrations.py",
        "code/app/symbol/graph.py",
        "code/app/symbol/symbol.py",
    }
