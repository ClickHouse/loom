"""A run's checks end to end: `run.progress` and `run.complete` store them, `run.get`
answers each check name's summary and the run's newest checks, and a check naming a
requirement covers it.

Pins: a resent check id stores one check; a check text the namespace's blacklist
matches is stored empty and named in `skipped`; checks land on a closed run; failures in
a row read the run as stuck and a pass resets the streak; a call past the run's limit
stores nothing of itself.

Needs LOOM_BASE_URL.
"""

from __future__ import annotations

import sys
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "sdk" / "python"))
sys.path.insert(0, str(ROOT))

from tests.integration._resources import unique_org  # noqa: E402

TOKEN = "ghp_" + "a" * 36


async def _got(agent: Any, run_id: str) -> dict[str, Any]:
    got = await agent.run.get(run_id)
    assert got["found"] is True, got
    return got


async def _begun(agent: Any, **fields: Any) -> str:
    begun = await agent.run.begin(goal="Fix the flaky billing test", **fields)
    return str(begun["run_id"])


def _ago(minutes: int) -> str:
    return (datetime.now(UTC) - timedelta(minutes=minutes)).isoformat()


@pytest.fixture
async def agent(control_plane_url: str, mint_test_token: Any) -> Any:
    from loom import Agent

    org = unique_org("run-checks")
    async with Agent(
        org=org,
        namespace="ns",
        agent="w",
        base_url=control_plane_url,
        api_key=mint_test_token(org=org, namespaces=["ns"]),
    ) as a:
        yield a


@pytest.mark.asyncio
async def test_a_check_reads_back_every_field_and_covers_its_requirement(agent: Any) -> None:
    run_id = await _begun(agent, requirements=[{"id": "R1", "text": "billing tests pass"}])
    ran_at = datetime.now(UTC).replace(microsecond=123_000) - timedelta(minutes=5)
    sent = {
        "check_id": "ci-4821-pytest",
        "name": "pytest",
        "result": "pass",
        "command": f"GH_TOKEN={TOKEN} pytest tests/billing",
        "summary": "212 passed",
        "requirement": "R1",
        "source": "ci",
        "ran_at": ran_at.isoformat(),
        "duration_ms": 41_250,
        "subagent": "tester",
        "commit_sha": "ABCDEF0123",
    }
    out = await agent.run.progress(run_id, checks=[sent])
    # The run's own person: its activity is written, and a check is no live signal.
    assert out["checks_recorded"] == 1 and out["state_recorded"] is True

    got = await _got(agent, run_id)
    assert (got["state"]["state"], got["state"]["live_signal_at"]) == ("unknown", "")
    (row,) = got["check_runs"]
    assert TOKEN not in row["command"] and row["command"].endswith(" pytest tests/billing")
    for field in ("check_id", "name", "result", "summary", "requirement", "source", "subagent"):
        assert row[field] == sent[field], field
    assert row["duration_ms"] == 41_250 and row["actor"]
    assert row["commit_sha"] == "abcdef0123", "stored lower-cased"
    assert datetime.fromisoformat(row["ran_at"]).replace(tzinfo=UTC) == ran_at
    (summary,) = got["checks"]
    assert summary == {
        "name": "pytest",
        "latest": "pass",
        "streak": 1,
        "failures": 0,
        "last_ran_at": row["ran_at"],
        "requirements": ["R1"],
        "latest_source": "ci",
        "latest_commit_sha": "abcdef0123",
        "stale": False,
    }
    # The run reported no head: a known commit is not stale against one not known.
    assert got["requirements"] == [
        {
            "id": "R1",
            "text": "billing tests pass",
            "covered": True,
            "observed_covered": True,
            "stale": False,
            "latest_check_commit_sha": "abcdef0123",
            "latest_check_source": "ci",
        }
    ]


A, B, C = "a" * 40, "b" * 40, "c" * 40


@pytest.mark.asyncio
async def test_a_requirement_checked_on_an_older_commit_reads_stale(agent: Any) -> None:
    """The agent says pytest passed for R1 on A; the run moves to C with no check since:
    R1 is covered by the agent's word alone, and stale. CI's pass on C clears both."""
    run_id = await _begun(agent, requirements=[{"id": "R1", "text": "it ships"}], head_sha=A)
    await agent.run.progress(
        run_id, checks=[{"name": "pytest", "result": "pass", "requirement": "R1"}]
    )
    await agent.run.progress(run_id, head_sha=B)
    await agent.run.progress(run_id, head_sha=C)
    got = await _got(agent, run_id)
    assert got["state"]["head_sha"] == C
    (r1,) = got["requirements"]
    assert (r1["covered"], r1["observed_covered"], r1["stale"]) == (True, False, True)
    assert (r1["latest_check_commit_sha"], r1["latest_check_source"]) == (A, "agent")
    active = await agent.run.active()
    (listed,) = [r for r in active["runs"] if r["run_id"] == run_id]
    assert (listed["head_sha"], listed["checks"][0]["stale"]) == (C, True)
    (row,) = got["check_runs"]
    assert row["commit_sha"] == A, "a check that names no commit ran on the run's head"
    assert got["checks"][0]["stale"] is True

    check = {"name": "pytest", "result": "pass", "requirement": "R1", "source": "ci"}
    await agent.run.progress(run_id, checks=[{**check, "commit_sha": C}])
    (r1,) = (await _got(agent, run_id))["requirements"]
    assert (r1["covered"], r1["observed_covered"], r1["stale"]) == (True, True, False)
    assert (r1["latest_check_commit_sha"], r1["latest_check_source"]) == (C, "ci")


@pytest.mark.asyncio
async def test_a_resent_check_keeps_the_commit_it_was_stored_with(agent: Any) -> None:
    """A plugin's close sends the session's checks again with no commit, after the run
    moved on: each keeps the commit it was first stored with, so R1 stays stale."""
    run_id = await _begun(agent, requirements=[{"id": "R1", "text": "it ships"}], head_sha=A)
    check = {"check_id": "hook-1:0", "name": "pytest", "result": "pass", "requirement": "R1"}
    await agent.run.progress(run_id, checks=[{**check, "source": "hook"}])
    await agent.run.progress(run_id, head_sha=C)
    await agent.run.complete(run_id, status="completed", checks=[{**check, "source": "hook"}])
    got = await _got(agent, run_id)
    (row,) = got["check_runs"]
    assert row["commit_sha"] == A
    (r1,) = got["requirements"]
    assert (r1["covered"], r1["stale"], r1["latest_check_commit_sha"]) == (True, True, A)


@pytest.mark.asyncio
async def test_a_close_stores_its_checks_on_the_runs_head(agent: Any) -> None:
    run_id = await _begun(agent, head_sha=B)
    await agent.run.complete(
        run_id, status="completed", checks=[{"name": "ruff", "result": "pass"}]
    )
    (row,) = (await _got(agent, run_id))["check_runs"]
    assert row["commit_sha"] == B


@pytest.mark.asyncio
async def test_a_resent_check_is_stored_once(agent: Any) -> None:
    from loom.run import check

    run_id = await _begun(agent)
    failed = check("pytest", "fail", summary="1 failed", ran_at=_ago(3))
    for _ in range(2):
        out = await agent.run.progress(run_id, checks=[failed])
        assert out["checks_recorded"] == 1
    got = await _got(agent, run_id)
    assert [r["check_id"] for r in got["check_runs"]] == [failed["check_id"]]
    assert got["checks"][0]["failures"] == 1


@pytest.mark.asyncio
async def test_a_blacklisted_check_text_is_stored_empty_and_named(
    control_plane_url: str, mint_test_token: Any
) -> None:
    from loom import Agent
    from loom.run import check

    org = unique_org("run-checks-bl")
    async with Agent(
        org=org,
        namespace="ns",
        agent="w",
        base_url=control_plane_url,
        api_key=mint_test_token(org=org, namespaces=["ns"], roles=["admin"]),
    ) as admin:
        await admin.blacklist.add("codename", scope="namespace", reason="t", created_by="t")
        run_id = await _begun(admin)
        out = await admin.run.progress(
            run_id,
            checks=[check("ruff", "pass"), check("pytest", "pass", summary="codename passed")],
        )
        assert out["checks_recorded"] == 2
        assert out["skipped"] == ["checks[1].summary: blacklisted"]
        got = await _got(admin, run_id)
        assert {r["name"]: r["summary"] for r in got["check_runs"]} == {"ruff": "", "pytest": ""}


@pytest.mark.asyncio
async def test_checks_land_on_a_closed_run(agent: Any) -> None:
    from loom.run import check

    run_id = await _begun(agent)
    closed = await agent.run.complete(
        run_id, status="completed", checks=[check("ruff", "pass", ran_at=_ago(2))]
    )
    assert closed["checks_recorded"] == 1
    late = await agent.run.progress(run_id, checks=[check("pytest", "pass", source="ci")])
    assert late["checks_recorded"] == 1
    assert late["state_recorded"] is False and late["skipped"] == []
    got = await _got(agent, run_id)
    assert sorted(c["name"] for c in got["checks"]) == ["pytest", "ruff"]
    assert got["state"]["state"] == "completed"


@pytest.mark.asyncio
async def test_failures_in_a_row_read_stuck_and_a_pass_resets_the_streak(agent: Any) -> None:
    from loom.run import check

    run_id = await _begun(agent)
    await agent.run.progress(run_id, turn_open=True, signal_seq=10)
    for minutes in (9, 8):
        await agent.run.progress(run_id, checks=[check("pytest", "fail", ran_at=_ago(minutes))])
    got = await _got(agent, run_id)
    assert (got["checks"][0]["latest"], got["checks"][0]["streak"]) == ("fail", 2)
    assert got["state"]["state"] == "working"

    await agent.run.progress(run_id, checks=[check("pytest", "error", ran_at=_ago(7))])
    got = await _got(agent, run_id)
    assert (got["state"]["state"], got["state"]["reason"]) == ("stuck", "repeated_failure")
    assert got["checks"][0]["streak"] == 1  # an error ends the run of fails

    await agent.run.progress(run_id, checks=[check("pytest", "pass", ran_at=_ago(6))])
    got = await _got(agent, run_id)
    (summary,) = got["checks"]
    assert (summary["latest"], summary["streak"], summary["failures"]) == ("pass", 1, 3)
    assert got["state"]["state"] == "working"


@pytest.mark.asyncio
async def test_a_call_past_the_runs_limit_stores_nothing(agent: Any) -> None:
    from loom.errors import PreconditionFailed
    from loom.run import check

    run_id = await _begun(agent)
    held = [check("pytest", "pass", check_id=f"c{i:04d}") for i in range(2_000)]
    for at in range(0, len(held), 50):
        await agent.run.progress(run_id, checks=held[at : at + 50])
    with pytest.raises(PreconditionFailed) as refused:
        await agent.run.progress(run_id, doing="one check too many", checks=[check("ruff", "pass")])
    assert refused.value.code == "RUN_CHECKS_LIMIT" and refused.value.detail["held"] == 2_000
    got = await _got(agent, run_id)
    assert got["state"]["doing"] == ""
    assert [c["name"] for c in got["checks"]] == ["pytest"]
    # Resending ids the run holds is stored.
    again = await agent.run.progress(run_id, checks=held[:50])
    assert again["checks_recorded"] == 50


@pytest.mark.asyncio
async def test_an_unknown_run_is_not_found(agent: Any) -> None:
    from loom.errors import NotFound
    from loom.run import check

    with pytest.raises(NotFound):
        await agent.run.progress(f"run-{uuid.uuid4().hex[:12]}", checks=[check("ruff", "pass")])
