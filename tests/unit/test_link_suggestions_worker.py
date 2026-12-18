"""The suggestion worker's pass: idle while the pass is off or its model has no key; jobs of
an org not active on the cell never read; a job of a namespace over the pass's cap, or of
an org whose model calls are off, ended skipped; a claim read back before the call, and a
lost one left alone; a hold leaving the job owed with no attempt spent; an error backing
off until the attempts run out; one cost event per job run; stale jobs ended."""

from __future__ import annotations

import asyncio
from datetime import datetime
from typing import Any

import pytest

from server.core import org_registry
from server.llm import customer
from server.memory.app import link_suggestions as suggestions
from server.memory.domain import link_suggestions as domain
from server.memory.store import link_suggestions as store
from server.memory.workers import link_suggestions as worker
from server.observability import budget, events
from server.settings import settings
from server.workers import cost_event

AT = datetime(2026, 12, 1, 9, 0, 0)


def job_row(cid: str, org: str = "acme", ns: str = "team", **over: Any) -> dict[str, Any]:
    return (
        store.job_row(
            org=org,
            namespace=ns,
            agent="claude-code",
            user_id="-",
            session_id="sess-1",
            run_id="-",
            capture_id=cid,
            memory_ids=["m1"],
            line_tags=[],
            owner="human:ana",
            enqueued_by="human:ana",
            capture_origin="",
            read_scope='{"scope": "namespace", "user_id": null, "session_id": null}',
            now=AT,
        )
        | over
    )


class _Emitter:
    async def flush_now(self) -> None:
        return None


class Queue:
    """The job table as the pass sees it: the newest version of each job wins."""

    def __init__(self, *rows: dict[str, Any]) -> None:
        self.versions: list[dict[str, Any]] = list(rows)
        self.due_reads: list[dict[str, Any]] = []
        self.stale: list[dict[str, Any]] = []
        self.lost: set[str] = set()
        self.erased: set[str] = set()

    def current(self, cid: str) -> dict[str, Any] | None:
        mine = [v for v in self.versions if v["capture_id"] == cid]
        return max(mine, key=lambda v: v["version"]) if mine else None

    def written(self, cid: str) -> list[dict[str, Any]]:
        return [v for v in self.versions if v["capture_id"] == cid][1:]


@pytest.fixture
def wired(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    q = Queue(job_row("c1"), job_row("c2", ns="other"), job_row("c3", org="gone"))
    seen: dict[str, Any] = {
        "q": q,
        "refused": [],
        "over": {},
        "over_one": False,
        "off": frozenset(),
        "outcome": suggestions.JobOutcome("done", "", n=2, model="m", tokens_in=10),
        "run": [],
        "costs": [],
        "cap_args": [],
    }

    async def due_jobs(*, limit: int, exclude_orgs: list[str], now: datetime, **_: Any):
        q.due_reads.append({"exclude_orgs": exclude_orgs, "limit": limit})
        return [
            q.current(v["capture_id"])
            for v in q.versions
            if v["version"] == q.current(v["capture_id"])["version"]  # type: ignore[index]
            and v["org"] not in exclude_orgs
            and v["state"] == "owed"
        ]

    async def stale_jobs(*, now: datetime, **_: Any) -> list[dict[str, Any]]:
        return list(q.stale)

    async def put_jobs(rows: list[dict[str, Any]], **_: Any) -> None:
        q.versions.extend(rows)

    async def job(org: str, ns: str, cid: str, **_: Any) -> dict[str, Any] | None:
        if cid in q.erased:
            return None
        current = q.current(cid)
        if cid in q.lost and current is not None:
            return current | {"version": current["version"] + 1}
        return current

    async def work_refused() -> list[str] | None:
        return seen["refused"]

    async def namespaces_over_cap(pairs: Any, **kw: Any) -> dict[tuple[str, str], bool]:
        seen["cap_args"].append(kw)
        return {p: seen["over"].get(p, False) for p in pairs}

    async def namespace_over_cap(org: str, ns: str, **kw: Any) -> bool:
        seen["cap_args"].append(kw)
        return bool(seen["over_one"])

    async def switched_off_orgs() -> frozenset[str]:
        return frozenset(seen["off"])

    async def run_job(job: Any) -> suggestions.JobOutcome:
        seen["run"].append(job)
        outcome = seen["outcome"]
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    monkeypatch.setattr(settings, "memory_link_suggestions_enabled", True)
    monkeypatch.setattr(store, "due_jobs", due_jobs)
    monkeypatch.setattr(store, "stale_jobs", stale_jobs)
    monkeypatch.setattr(store, "put_jobs", put_jobs)
    monkeypatch.setattr(store, "job", job)
    monkeypatch.setattr(org_registry, "work_refused", work_refused)
    monkeypatch.setattr(org_registry, "takes_work", lambda org, refused: org not in refused)
    monkeypatch.setattr(budget, "namespaces_over_cap", namespaces_over_cap)
    monkeypatch.setattr(budget, "namespace_over_cap", namespace_over_cap)
    monkeypatch.setattr(customer, "switched_off_orgs", switched_off_orgs)
    monkeypatch.setattr(suggestions, "model_missing", lambda: None)
    monkeypatch.setattr(suggestions, "run_job", run_job)
    monkeypatch.setattr(events, "get_emitter", lambda: _Emitter())
    monkeypatch.setattr(
        cost_event, "emit_worker_cost_event_for", lambda **kw: seen["costs"].append(kw)
    )
    return seen


def run_pass() -> dict[str, Any]:
    return asyncio.run(worker.run_pass())


def test_a_pass_runs_each_due_job_once(wired: dict[str, Any]) -> None:
    out = run_pass()
    q = wired["q"]
    assert out == {"done": 3, "skipped": 0, "failed": 0, "suggested": 6, "capped_namespaces": 0}
    ended = q.current("c1")
    assert (ended["state"], ended["attempts"], ended["suggested"], ended["tokens_in"]) == (
        "done",
        1,
        2,
        10,
    )
    claim = q.written("c1")[0]
    assert claim["state"] == "running" and claim["lease_until"] > AT


def test_idle_without_model(wired: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when a pass with no key for the model reads the queue."""
    monkeypatch.setattr(suggestions, "model_missing", lambda: "no key for gpt-6.1-sol")
    assert run_pass()["done"] == 0
    assert wired["q"].due_reads == [] and wired["run"] == []


def test_idle_while_switched_off(wired: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "memory_link_suggestions_enabled", False)
    run_pass()
    assert wired["q"].due_reads == [] and wired["run"] == []


def test_refused_orgs_not_read(wired: dict[str, Any]) -> None:
    """Fails when the due read takes an org not active on the cell, or a shut gate reads."""
    wired["refused"] = ["gone"]
    run_pass()
    assert wired["q"].due_reads[0]["exclude_orgs"] == ["gone"]
    assert {j.org for j in wired["run"]} == {"acme"}
    wired["refused"] = None
    wired["q"].due_reads.clear()
    run_pass()
    assert wired["q"].due_reads == []


def test_capped_namespace_jobs_skip(wired: dict[str, Any]) -> None:
    """Fails when a job of a namespace over the pass's cap costs a call, or is not ended
    skipped `capped`; or when a cap check reads other than the pass's own arguments."""
    wired["over"] = {("acme", "other"): True}
    out = run_pass()
    assert wired["q"].current("c2")["skip_reason"] == "capped"
    assert {j.capture_id for j in wired["run"]} == {"c1", "c3"}
    assert out["capped_namespaces"] == 1 and out["skipped"] == 1
    assert all(kw == suggestions.cap_args(fail_open=False) for kw in wired["cap_args"][:1])
    assert all(kw["operation"] == suggestions.OPERATION for kw in wired["cap_args"])


def test_cap_reached_mid_pass_skips_before_the_call(wired: dict[str, Any]) -> None:
    wired["over_one"] = True
    run_pass()
    assert wired["run"] == []
    assert wired["q"].current("c1")["skip_reason"] == "capped"


def test_model_calls_off_skip(wired: dict[str, Any]) -> None:
    wired["off"] = frozenset({"gone"})
    run_pass()
    current = wired["q"].current("c3")
    assert (current["state"], current["skip_reason"]) == ("skipped", "model_calls_off")
    assert "c3" not in {j.capture_id for j in wired["run"]}


@pytest.mark.parametrize("hold", [*customer.HOLDS, *customer.GROUP_HOLDS])
def test_holds_leave_owed_without_attempt(wired: dict[str, Any], hold: type[Exception]) -> None:
    """Fails when a held call spends an attempt, or leaves the job other than owed and due."""
    wired["outcome"] = hold("held")
    run_pass()
    current = wired["q"].current("c1")
    assert (current["state"], current["attempts"]) == ("owed", 0)
    assert current["lease_until"] <= wired["q"].written("c1")[0]["updated_at"]


def test_transient_error_backs_off_then_fails(wired: dict[str, Any]) -> None:
    """Fails when an error does not back off, or a job past its attempts is not failed."""
    wired["outcome"] = ConnectionError("provider")
    run_pass()
    current = wired["q"].current("c1")
    assert (current["state"], current["attempts"]) == ("owed", 1)
    assert current["lease_until"] > wired["q"].written("c1")[0]["updated_at"]
    # The fake due read takes an owed job whatever its lease.
    for _ in range(domain.MAX_ATTEMPTS - 1):
        run_pass()
    current = wired["q"].current("c1")
    assert (current["state"], current["skip_reason"]) == ("failed", "error")


def test_job_failed_ends_at_once(wired: dict[str, Any]) -> None:
    wired["outcome"] = suggestions.JobFailed("parse")
    out = run_pass()
    current = wired["q"].current("c1")
    assert (current["state"], current["skip_reason"], current["attempts"]) == ("failed", "parse", 1)
    assert out["failed"] == 3


def test_claim_lost_skips(wired: dict[str, Any]) -> None:
    """Fails when a job another replica claimed since the read is run here too."""
    wired["q"].lost = {"c1"}
    run_pass()
    assert "c1" not in {j.capture_id for j in wired["run"]}


def test_lost_job_is_a_lost_claim(wired: dict[str, Any]) -> None:
    """Fails when a job erased since the due read costs a call or an error."""
    wired["q"].erased = {"c1"}
    out = run_pass()
    assert "c1" not in {j.capture_id for j in wired["run"]}
    assert out["failed"] == 0


def test_cost_event_per_job(wired: dict[str, Any]) -> None:
    """Fails when a job run emits no cost event, or one not named for its writer."""
    run_pass()
    assert len(wired["costs"]) == 3
    assert {c["operation"] for c in wired["costs"]} == {"worker.link_suggestions"}
    assert {(c["org"], c["namespace"], c["session_id"]) for c in wired["costs"]} == {
        ("acme", "team", "sess-1"),
        ("acme", "other", "sess-1"),
        ("gone", "team", "sess-1"),
    }


def test_stale_jobs_end_skipped(wired: dict[str, Any]) -> None:
    """Fails when a job past the due window is left owed, or one of an inactive org ended."""
    wired["q"].stale = [job_row("old"), job_row("old-gone", org="gone")]
    wired["refused"] = ["gone"]
    run_pass()
    ended = [v for v in wired["q"].versions if v["capture_id"] == "old"]
    assert [(v["state"], v["skip_reason"]) for v in ended] == [("skipped", "stale")]
    assert not [v for v in wired["q"].versions if v["capture_id"] == "old-gone"]
