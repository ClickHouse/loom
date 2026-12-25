"""Where a function is registered, and which call may reach it through that, is in no count
and no verdict: a callers or an impact answer and its trace are the same but for the fields
that list them, and only the answers that list them read them, so fan-in, test selection and
review briefs cannot take them in."""

from __future__ import annotations

import ast
from pathlib import Path
from typing import Any

import pytest

from server.code.app.symbol import impact
from tests.unit.test_code_callers_candidates import _callers, _event_repo, _Repo, intel
from tests.unit.test_code_epistemic_envelope import intel as impact_intel
from tests.unit.test_code_impact_dispatch import TableRepo, table_impact

__all__ = ["impact_intel", "intel"]  # the fixtures

SERVER = Path(__file__).parents[2] / "server"
LISTED = {"registrations", "candidate_sites", "note", "trace_run_id"}
TRACED = ("returned_ids", "returned_paths", "abstain", "retrieval_risk", "reason")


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
    with_rows, plain = ({k: t[k] for k in TRACED} for t in traces)
    assert with_rows == plain and plain["abstain"], "the trace still says that no caller is known"


@pytest.mark.parametrize("asked", [{"name": "DB::A::insert"}, {"files": ["src/A.cpp"]}])
async def test_an_impact_answer_counts_no_registration(
    impact_intel: Any, monkeypatch: pytest.MonkeyPatch, asked: dict[str, Any]
) -> None:
    traces: list[dict[str, Any]] = []
    monkeypatch.setattr(impact, "schedule_code_trace", lambda **kw: traces.append(kw))

    async def answer(repo: TableRepo) -> dict[str, Any]:
        out = await table_impact(monkeypatch, repo, **asked)
        assert bool(repo.registrations) == bool(out.registrations)
        return {k: v for k, v in out.model_dump().items() if k not in LISTED}

    without = TableRepo()
    without.registrations = []
    listed = await answer(TableRepo())
    assert listed == await answer(without)
    assert listed["verdict"] == "no_static_callers" and listed["epistemic"] == "exact"
    with_rows, plain = ({k: t[k] for k in TRACED} for t in traces)
    assert with_rows == plain


def test_only_the_answers_that_list_them_read_them() -> None:
    reads = {
        "seed_registrations",
        "spanned_registrations",
        "registrations_of",
        "registrations_at",
    }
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
        "code/app/symbol/impact.py",
        "code/app/symbol/symbol.py",
        "code/app/symbol/verify.py",
    }
