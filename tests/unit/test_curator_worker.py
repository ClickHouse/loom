"""The curator's scheduled pass: which namespaces a tick takes and in what order, what
stops a pass before it reads, and what the pass row holds.

The tick runs over a run ledger kept in a list, with the registry, the lease, the
classification, the erasure ledger and the clock answered by the test. The rule that
lives in SQL, the version floor of `pass_rows`, is run on clickhouse-local against the
real `loom.agent_runs`.
"""

from __future__ import annotations

import json
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pytest

from server.auth.directory import ClassificationUnavailable
from server.core.leases import LeaseBusy
from server.memory.app import curator_gates as gates
from server.memory.app import curator_opinions, curator_status
from server.memory.domain import curator as codes
from server.memory.workers import curator as worker
from server.settings import Settings, settings
from server.tasks.app import run
from server.tasks.domain.session_runs import (
    PASS_AGENT,
    PASS_VERSION_BASE,
    is_pass_run_id,
    pass_run_id,
)
from server.tasks.store import runs as runs_store
from server.workers import pass_context
from server.workers.registry import enabled_worker_names
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl
from tests.unit.clock_fake import ManualClock

needs_clickhouse = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

# The run ledger's own statements, which the `world` fixture replaces with a list.
_INSERT_RUNS, _PASS_ROWS = runs_store.insert_runs, runs_store.pass_rows

ORG = "o"
NOW = 1_800_000_000
DAY = 86_400
COUNTS = {"proposals": 3, "flagged": 2, "stale": 1, "pin": 4, "primer": 0, "unpin": 5}


class _Ledger:
    """`loom.agent_runs` as the pass statements see it: every version written, read as
    `pass_rows` reads it (the newest version of a row, the id range, the version floor)."""

    def __init__(self) -> None:
        self.versions: list[dict[str, Any]] = []

    async def insert_runs(self, ch: Any, rows: list[Any]) -> None:
        self.versions += [dict(r) for r in rows]

    def final(self) -> list[dict[str, Any]]:
        newest: dict[tuple[str, str, str], dict[str, Any]] = {}
        for v in self.versions:
            key = (v["org"], v["namespace"], v["run_id"])
            if key not in newest or v["version"] >= newest[key]["version"]:
                newest[key] = v
        return list(newest.values())

    async def pass_rows(
        self, ch: Any, org: str, namespaces: list[str], lower: int, limit: int
    ) -> list[dict[str, Any]]:
        rows = [
            r
            for r in self.final()
            if r["org"] == org
            and r["namespace"] in namespaces
            and pass_run_id(max(lower, 0)) <= r["run_id"] < "cur."
            and r["version"] >= PASS_VERSION_BASE
        ]
        return sorted(rows, key=lambda r: r["run_id"], reverse=True)[:limit]

    def plant(self, namespace: str, age_s: int, status: str = "completed") -> str:
        """A pass row that started `age_s` seconds ago, at the version floor."""
        run_id = pass_run_id(NOW - age_s)
        self.versions.append(
            {
                "org": ORG,
                "namespace": namespace,
                "run_id": run_id,
                "status": status,
                "started_at": run.UNIX_EPOCH,
                "metadata": "{}",
                "version": PASS_VERSION_BASE,
            }
        )
        return run_id

    def passes(self, namespace: str) -> list[dict[str, Any]]:
        """The namespace's pass rows, oldest first, each with its metadata parsed."""
        rows = [r for r in self.final() if r["namespace"] == namespace]
        return [
            {**r, "metadata": json.loads(r["metadata"])}
            for r in sorted(rows, key=lambda r: r["run_id"])
        ]


class _World:
    """What a tick reads besides the ledger, set by the test."""

    def __init__(self) -> None:
        # The worker's clock: wall and monotonic time move together, by hand.
        self.clock = ManualClock(float(NOW))
        self.ledger = _Ledger()
        self.fleet = True
        # namespace -> the mode its registry row holds
        self.modes: dict[str, str] = {}
        self.unreadable: set[str] = set()
        self.restricted: set[str] = set()
        self.busy: set[str] = set()
        self.erasing: set[str] = set()
        self.failing: set[str] = set()
        # section -> the code it answers in place of a count
        self.unavailable: dict[str, str] = {}
        # Seconds one step of a pass takes on the clock.
        self.step_s = 0.0
        # Called before each step of a pass with its namespace.
        self.before_step: Any = lambda namespace: None
        # In order: ("lease" | "audit" | "step", namespace).
        self.events: list[tuple[str, str]] = []

    def started(self) -> list[str]:
        """The namespaces whose pass took the lease, in order."""
        return [ns for what, ns in self.events if what == "lease"]


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> _World:
    w = _World()

    async def fleet_at(ch: Any, migration: int) -> bool:
        assert migration == codes.CURATOR_MODE_MIGRATION
        return w.fleet

    async def opted_in(*, limit: int, **_: Any) -> list[dict[str, str]]:
        assert w.fleet, "a namespace was read before the fleet was ready"
        rows = [
            {"org": ORG, "namespace": ns, "mode": mode}
            for ns, mode in sorted(w.modes.items())
            if mode != codes.MODE_OFF
        ]
        return rows[:limit]

    async def pass_mode(org: str, namespace: str, **_: Any) -> str:
        return w.modes.get(namespace, codes.MODE_OFF)

    @asynccontextmanager
    async def cluster_lease(name: str, *, ttl_s: float) -> Any:
        prefix, org, namespace = name.split(":")
        assert (prefix, org, ttl_s) == ("curator", ORG, 120)
        if namespace in w.busy:
            raise LeaseBusy(name)
        w.events.append(("lease", namespace))
        yield None

    async def is_restricted(org: str, namespace: str) -> bool:
        if namespace in w.unreadable:
            raise ClassificationUnavailable("no snapshot")
        return namespace in w.restricted

    async def emit_strict(event_type: str, *, namespace: str, actor: str, **_: Any) -> str:
        assert (event_type, actor) == ("namespace.restricted_access", "worker:curator")
        w.events.append(("audit", namespace))
        return "hash"

    async def erasure_since(org: str, namespace: str, since_s: int, askers: Any) -> bool:
        assert askers == set()
        return namespace in w.erasing

    async def count_sections(
        org: str, namespace: str, sections: tuple[str, ...], limit: int
    ) -> dict[str, tuple[int, str]]:
        assert limit == codes.PASS_SECTION_LIMIT
        w.before_step(namespace)
        w.events.append(("step", namespace))
        w.clock.advance(w.step_s)
        if namespace in w.failing:
            raise RuntimeError("a section read failed")
        return {
            s: (0, w.unavailable[s]) if s in w.unavailable else (COUNTS[s], "") for s in sections
        }

    async def no_walk(org: str, namespace: str, began: float) -> None:
        # The question walk of an `assist` pass has its own tests
        # (tests/unit/test_curator_questions.py), which put it back.
        return None

    from server.observability import audit

    monkeypatch.setattr(worker.curator_questions, "walk", no_walk)
    monkeypatch.setattr(worker, "time", w.clock)
    monkeypatch.setattr(gates, "get_client", lambda: None)
    monkeypatch.setattr(run, "get_client", lambda: None)
    monkeypatch.setattr(gates, "fleet_at", fleet_at)
    monkeypatch.setattr(worker.store, "opted_in", opted_in)
    monkeypatch.setattr(worker.store, "pass_mode", pass_mode)
    monkeypatch.setattr(worker, "cluster_lease", cluster_lease)
    monkeypatch.setattr(gates.namespace_classification, "is_restricted", is_restricted)
    monkeypatch.setattr(audit, "emit_strict", emit_strict)
    monkeypatch.setattr(worker.gaps, "erasure_since", erasure_since)
    monkeypatch.setattr(curator_status, "count_sections", count_sections)
    monkeypatch.setattr(runs_store, "insert_runs", w.ledger.insert_runs)
    monkeypatch.setattr(runs_store, "pass_rows", w.ledger.pass_rows)
    monkeypatch.setattr(settings, "curator_cadence_seconds", DAY)
    monkeypatch.setattr(settings, "restricted_serve", True)
    return w


def test_the_worker_runs_only_with_the_deployments_switch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A namespace's mode is its admin's choice and the switch is the operator's: a
    worker on without it would read namespaces on a deployment whose operator never
    chose to run passes."""
    assert Settings.model_fields["curator_enabled"].default is False
    monkeypatch.setattr(settings, "curator_enabled", False)
    assert worker.WORKER not in enabled_worker_names()
    monkeypatch.setattr(settings, "curator_enabled", True)
    assert worker.WORKER in enabled_worker_names()


@pytest.mark.asyncio
async def test_no_pass_before_the_fleet_is_ready(world: _World) -> None:
    """A replica without the mode's migration cannot read the column and does not
    reserve the pass id: a tick that read a namespace then would fail or forge a row."""
    world.modes = {"team": "findings"}
    world.fleet = False
    assert await worker.run_pass() == {"due": 0, "passes": 0, "skipped": 0, "busy": 0, "failed": 0}
    assert world.ledger.versions == []
    # The same namespace gets its pass once the fleet is ready.
    world.fleet = True
    assert (await worker.run_pass())["passes"] == 1
    assert [p["status"] for p in world.ledger.passes("team")] == ["completed"]


@pytest.mark.asyncio
async def test_a_tick_with_no_namespace_opted_in_reads_no_pass(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A deployment where nobody set a mode pays one read a tick, not one a namespace."""

    async def no_read(*_: Any, **__: Any) -> Any:
        raise AssertionError("the ledger was read with no namespace opted in")

    world.modes = {"quiet": "off"}
    monkeypatch.setattr(runs_store, "pass_rows", no_read)
    assert (await worker.run_pass())["due"] == 0


@pytest.mark.asyncio
async def test_due_namespaces_run_oldest_first_and_none_starts_after_the_bound(
    world: _World,
) -> None:
    """Order by name would starve the namespaces late in the alphabet of a backlog, and
    a pass started past 720 s would be cut by the supervisor's 900 s deadline."""
    world.modes = {n: "findings" for n in ("a", "b", "c", "d", "e")}
    world.ledger.plant("a", DAY + 60)  # due, the newest of the due
    world.ledger.plant("c", DAY + 3600)  # due, older
    world.ledger.plant("d", DAY - 60)  # inside the cadence: not due
    world.ledger.plant("e", 3 * DAY)  # outside the lookback: sorts as never
    done = await worker.run_pass()
    assert world.started() == ["b", "e", "c", "a"]
    assert (done["due"], done["passes"]) == (4, 4)
    assert len(world.ledger.passes("d")) == 1

    # Each pass now runs to its own bound, 120 s: the tick starts one at 0, 120, ...
    # 720 s and none after.
    world.clock.advance(DAY + 1)
    world.modes = {f"n{i:02d}": "findings" for i in range(10)}
    world.step_s = 60.0
    world.events.clear()
    began = world.clock.t
    done = await worker.run_pass()
    assert world.started() == [f"n{i:02d}" for i in range(7)]
    assert (done["due"], done["passes"]) == (10, 7)
    assert world.clock.t - began == 7 * 120


@pytest.mark.asyncio
async def test_a_second_tick_inside_the_cadence_writes_nothing(world: _World) -> None:
    """Dueness is read from the ledger: a tick that forgot the pass it just wrote would
    write one every 300 s."""
    world.modes = {"team": "findings"}
    await worker.run_pass()
    world.clock.advance(300)
    assert (await worker.run_pass())["due"] == 0
    world.clock.advance(DAY)
    assert (await worker.run_pass())["passes"] == 1
    assert len(world.ledger.passes("team")) == 2


@pytest.mark.asyncio
async def test_a_namespace_set_to_assist_is_due_at_the_next_tick(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Its newest pass ran as `findings` and asked no model: left to the cadence, a
    namespace set to `assist` would show no opinion for up to a day while its state
    reads `ok`."""
    steps: list[str] = []

    async def run_step(org: str, namespace: str, began: float) -> Any:
        steps.append(namespace)
        # A step that got no answer: the pass still ran as `assist`.
        return curator_opinions.ModelWork(code=codes.MODEL_UNAVAILABLE)

    monkeypatch.setattr(curator_opinions, "run_step", run_step)
    # A pass that still runs is its writer's, whatever mode the namespace holds now.
    world.modes = {"running": "assist"}
    world.ledger.plant("running", 60, "active")
    assert (await worker.run_pass())["due"] == 0

    world.modes = {"switched": "findings", "kept": "findings"}
    assert (await worker.run_pass())["passes"] == 2
    world.clock.advance(300)
    world.modes["switched"] = "assist"
    done = await worker.run_pass()
    assert (done["due"], done["passes"], steps) == (1, 1, ["switched"])
    ran_as = [p["metadata"]["mode"] for p in world.ledger.passes("switched")]
    assert ran_as == ["findings", "assist"]
    assert len(world.ledger.passes("kept")) == 1
    # The pass that ran as `assist` is the namespace's pass of the cadence, however its
    # model step ended, and a mode set back to `findings` makes none due.
    world.clock.advance(300)
    assert (await worker.run_pass())["due"] == 0
    world.modes["switched"] = "findings"
    world.clock.advance(300)
    assert (await worker.run_pass())["due"] == 0
    assert steps == ["switched"]


@pytest.mark.asyncio
async def test_a_busy_lease_skips_the_namespace(world: _World) -> None:
    """Another replica's tick is in the namespace: failing the tick would stop the other
    namespaces, and running the pass would count the namespace twice."""
    world.modes = {"held": "findings", "free": "findings"}
    world.busy = {"held"}
    done = await worker.run_pass()
    assert (done["busy"], done["passes"], done["failed"]) == (1, 1, 0)
    assert world.ledger.passes("held") == []
    assert len(world.ledger.passes("free")) == 1


@pytest.mark.asyncio
async def test_a_namespace_that_changed_under_the_lease_is_skipped(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Between the selection and the lease another replica can finish the namespace's
    pass, or its admin can turn the mode off: either leaves nothing to do."""
    world.modes = {"closed": "findings", "turned-off": "findings", "same": "findings"}

    @asynccontextmanager
    async def lease(name: str, *, ttl_s: float) -> Any:
        namespace = name.rsplit(":", 1)[1]
        if namespace == "closed":
            world.ledger.plant("closed", 1)
        if namespace == "turned-off":
            world.modes["turned-off"] = "off"
        yield None

    monkeypatch.setattr(worker, "cluster_lease", lease)
    done = await worker.run_pass()
    assert (done["passes"], done["skipped"]) == (1, 2)
    assert len(world.ledger.passes("closed")) == 1
    assert world.ledger.passes("turned-off") == []
    assert [p["status"] for p in world.ledger.passes("same")] == ["completed"]


@pytest.mark.asyncio
async def test_the_pass_row_is_the_servers_own(world: _World) -> None:
    """The row is what `run.list` serves of a pass and what every later read finds it
    by: a caller's identity, an id off the shape or a version under the floor would hide
    it from `pass_rows` or file it under somebody."""
    world.modes = {"team": "findings"}
    world.step_s = 0.25
    await worker.run_pass()
    opened, closed = world.ledger.versions
    assert (opened["status"], json.loads(opened["metadata"])["outcome"]) == ("active", "")
    assert opened["version"] >= PASS_VERSION_BASE and closed["version"] > opened["version"]
    assert closed["run_id"] == opened["run_id"] == pass_run_id(NOW)
    assert is_pass_run_id(closed["run_id"])
    assert {k: closed[k] for k in ("org", "namespace", "agent", "user_id", "session_id")} == {
        "org": ORG,
        "namespace": "team",
        "agent": PASS_AGENT,
        "user_id": "-",
        "session_id": "-",
    }
    assert (closed["environment"], closed["goal"]) == ("worker", "Curator pass (scheduled)")
    assert (closed["status"], closed["memories_used"], closed["memories_written"]) == (
        "completed",
        [],
        [],
    )
    assert json.loads(closed["metadata"]) == {
        "mode": "findings",
        "outcome": "ok",
        "counts": COUNTS,
        "unavailable": {},
        "duration_ms": 1250,
    }


@pytest.mark.asyncio
async def test_a_section_that_cannot_be_computed_stores_its_code_and_no_count(
    world: _World,
) -> None:
    """A 0 under `counts` reads as nothing to find: stored for a section over its scan
    cap, it would report a namespace with too many findings to list as clean."""
    world.modes = {"team": "findings"}
    world.unavailable = {"flagged": codes.TOO_LARGE}
    await worker.run_pass()
    (row,) = world.ledger.passes("team")
    assert (row["status"], row["metadata"]["outcome"]) == ("completed", "ok")
    assert row["metadata"]["unavailable"] == {"flagged": codes.TOO_LARGE}
    assert row["metadata"]["counts"] == {k: v for k, v in COUNTS.items() if k != "flagged"}


@pytest.mark.asyncio
async def test_the_pass_row_holds_no_content(monkeypatch: pytest.MonkeyPatch) -> None:
    """The row is readable by every viewer of the namespace through `run.get`: a key,
    an id or a link of a finding in it would show a viewer what the admin's report
    holds. It stays small, counts and codes only, however many findings there are."""
    limit = 50  # the most a section lists
    secret = "customer-key-1"
    listed = tuple(
        curator_status._Listed(f"00000000-0000-0000-0000-{n:012d}", "code", n, f"{secret}/{n}")
        for n in range(limit)
    )

    async def section(org: str, ns: str, limit: int) -> curator_status._Section:
        return curator_status._Section(listed)

    async def too_large(org: str, ns: str, limit: int) -> curator_status._Section:
        return curator_status._Section(unavailable=codes.TOO_LARGE)

    async def proposals(org: str, ns: str) -> Any:
        return curator_status.CuratorProposals(pending=2**32, oldest_days=9999)

    async def pinned(org: str, ns: str, limit: int, *, primer: bool, unpin: bool) -> Any:
        over = curator_status.CuratorPrimer(
            guide_tokens=2**32,
            guide_budget_tokens=200,
            pinned=2**32,
            pinned_tokens=2**32,
            pinned_budget_tokens=500,
            over=True,
        )
        return (over if primer else None), (curator_status._Section(listed) if unpin else None)

    monkeypatch.setattr(curator_status, "_proposals", proposals)
    for name in ("_flagged", "_pin"):
        monkeypatch.setattr(curator_status, name, section)
    monkeypatch.setattr(curator_status, "_stale", too_large)
    monkeypatch.setattr(curator_status, "_pinned", pinned)

    counted: dict[str, tuple[int, str]] = {}
    for sections in codes.PASS_STEPS:
        counted |= await curator_status.count_sections(ORG, "team", sections, limit)
    assert counted == {
        "proposals": (2**32, ""),
        "flagged": (limit, ""),
        # A section that cannot be computed answers its code, which the pass stores.
        "stale": (0, codes.TOO_LARGE),
        "pin": (limit, ""),
        "primer": (1, ""),
        "unpin": (limit, ""),
    }
    # The largest row: every count at its most, and every section unavailable under
    # the longest code a section answers.
    counts = {name: count for name, (count, _) in counted.items()} | {"stale": limit}
    longest = max((codes.TOO_LARGE, codes.NO_USAGE_LABELS), key=len)
    unavailable = dict.fromkeys(codes.SECTIONS, longest)
    for outcome in (
        codes.OUTCOME_OK,
        codes.OUTCOME_TIME_BOUND,
        codes.OUTCOME_ERASURE,
        codes.OUTCOME_MODE_CHANGED,
        codes.OUTCOME_ABANDONED,
        codes.OUTCOME_ERROR,
    ):
        text = run._dumps(worker._metadata(outcome, counts, unavailable, 0.0))
        assert len(text) < codes.PASS_METADATA_MAX
        assert secret not in text and "00000000-0000" not in text
        assert set(json.loads(text)) == {"mode", "outcome", "counts", "unavailable", "duration_ms"}
    assert set(counts) == set(codes.SECTIONS) == {s for step in codes.PASS_STEPS for s in step}


@pytest.mark.asyncio
async def test_an_unavailable_classification_skips_and_a_restricted_namespace_is_audited_once(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A pass over a restricted namespace is a read of it: without the audit row nobody
    can tell it happened, and with an unreadable classification nobody can tell whether
    the namespace is restricted at all."""
    world.modes = {"plain": "findings", "secret": "findings", "unknown": "findings"}
    world.restricted = {"secret"}
    world.unreadable = {"unknown"}
    done = await worker.run_pass()
    assert (done["passes"], done["skipped"]) == (2, 1)
    assert world.ledger.passes("unknown") == []
    assert ("lease", "unknown") not in world.events
    assert [e for e in world.events if e[0] == "audit"] == [("audit", "secret")]
    # The audit row comes before the pass reads anything of the namespace.
    of_secret = [what for what, ns in world.events if ns == "secret"]
    assert of_secret[:3] == ["lease", "audit", "step"]
    assert len(world.ledger.passes("secret")) == len(world.ledger.passes("plain")) == 1

    # With restricted namespaces not served, the restricted one is not read or audited.
    world.clock.advance(DAY + 1)
    world.events.clear()
    monkeypatch.setattr(settings, "restricted_serve", False)
    done = await worker.run_pass()
    assert (done["passes"], done["skipped"]) == (1, 2)
    assert world.started() == ["plain"]
    assert len(world.ledger.passes("secret")) == 1


@pytest.mark.asyncio
async def test_an_erasure_during_the_pass_stores_no_counts(world: _World) -> None:
    """A count taken while an erasure of the namespace ran can count facts the erasure
    has since deleted: the closing row must not keep it."""
    world.modes = {"erased": "findings", "kept": "findings"}
    world.erasing = {"erased"}
    await worker.run_pass()
    (erased,), (kept,) = world.ledger.passes("erased"), world.ledger.passes("kept")
    assert (erased["status"], erased["metadata"]["outcome"]) == ("completed", "erasure")
    assert (erased["metadata"]["counts"], erased["metadata"]["unavailable"]) == ({}, {})
    # The counts are there to lose: the other namespace's pass kept its own.
    assert (kept["metadata"]["outcome"], kept["metadata"]["counts"]) == ("ok", COUNTS)


@pytest.mark.asyncio
async def test_a_pass_past_its_time_closes_with_what_it_counted(world: _World) -> None:
    """A pass that ran on would hold its lease past the age at which another tick
    closes it as abandoned."""
    world.modes = {"slow": "findings"}
    world.step_s = 50.0
    await worker.run_pass()
    (row,) = world.ledger.passes("slow")
    assert (row["status"], row["metadata"]["outcome"]) == ("completed", "time_bound")
    # Three steps fit in 120 s: proposals, flagged, stale.
    assert row["metadata"]["counts"] == {k: COUNTS[k] for k in ("proposals", "flagged", "stale")}


@pytest.mark.asyncio
async def test_a_mode_set_to_off_during_the_pass_closes_it(world: _World) -> None:
    """An admin who turns the curator off expects the namespace not to be read further."""
    world.modes = {"team": "findings"}
    steps: list[str] = []

    def turn_off_after_two(namespace: str) -> None:
        steps.append(namespace)
        if len(steps) == 2:
            world.modes[namespace] = "off"

    world.before_step = turn_off_after_two
    await worker.run_pass()
    (row,) = world.ledger.passes("team")
    assert (row["status"], row["metadata"]["outcome"]) == ("completed", "mode_changed")
    assert len(steps) == 2 and set(row["metadata"]["counts"]) == {"proposals", "flagged"}


@pytest.mark.asyncio
async def test_a_failed_read_closes_the_pass_as_failed_and_the_tick_goes_on(
    world: _World,
) -> None:
    """A row left active would be closed as abandoned and the pass repeated every tick;
    a raised error would leave the namespaces after it without their pass."""
    world.modes = {"broken": "findings", "fine": "findings"}
    world.failing = {"broken"}
    done = await worker.run_pass()
    assert (done["failed"], done["passes"]) == (1, 1)
    (broken,) = world.ledger.passes("broken")
    assert (broken["status"], broken["metadata"]["outcome"]) == ("failed", "error")
    assert broken["metadata"]["counts"] == {}
    assert world.ledger.passes("fine")[0]["metadata"]["outcome"] == "ok"
    # The failed pass is the namespace's pass of this cadence.
    world.clock.advance(300)
    assert (await worker.run_pass())["due"] == 0


@pytest.mark.asyncio
async def test_a_stopped_pass_writes_nothing_more(world: _World) -> None:
    """The supervisor stops a pass, or its replica's lease went stale and another
    replica may hold the namespace by now: a closing row from the stopped pass would be
    written beside the new holder's."""
    world.modes = {"team": "findings"}

    def stop(namespace: str) -> None:
        raise pass_context.PassStopped

    world.before_step = stop
    with pytest.raises(pass_context.PassStopped):
        await worker.run_pass()
    (opened,) = world.ledger.versions
    assert (opened["status"], json.loads(opened["metadata"])["outcome"]) == ("active", "")

    # The row is closed as any dead pass's is, by a later tick.
    world.before_step = lambda namespace: None
    world.clock.advance(codes.PASS_ABANDONED_SECONDS + 1)
    assert (await worker.run_pass())["passes"] == 1
    closed, again = world.ledger.passes("team")
    assert (closed["status"], closed["metadata"]["outcome"]) == ("failed", "abandoned")
    assert (again["status"], again["metadata"]["outcome"]) == ("completed", "ok")


@pytest.mark.asyncio
async def test_an_abandoned_pass_is_closed_and_the_namespace_is_due(world: _World) -> None:
    """A pass whose process died leaves its row active. Read as a pass in progress it
    would block the namespace for good; left active it would read as running for ever."""
    world.modes = {"dead": "findings", "running": "findings"}
    dead = world.ledger.plant("dead", codes.PASS_ABANDONED_SECONDS + 1, status="active")
    running = world.ledger.plant("running", codes.PASS_ABANDONED_SECONDS - 1, status="active")
    done = await worker.run_pass()
    assert (done["due"], done["passes"]) == (1, 1)
    closed, again = world.ledger.passes("dead")
    assert (closed["run_id"], closed["status"]) == (dead, "failed")
    assert closed["metadata"]["outcome"] == "abandoned"
    assert (again["status"], again["metadata"]["outcome"]) == ("completed", "ok")
    assert again["run_id"] == pass_run_id(NOW)
    # A pass young enough to be alive is left alone.
    (alive,) = world.ledger.passes("running")
    assert (alive["run_id"], alive["status"]) == (running, "active")


@pytest.mark.asyncio
async def test_a_dead_pass_older_than_the_lookback_is_closed(world: _World) -> None:
    """The dueness read looks two cadences back. A pass that died before a longer time
    without a tick over its namespace (the switch off, the mode `off`) is outside it:
    the namespace reads as never passed, and the dead row would stay active for good."""
    world.modes = {"dead": "findings", "done": "findings"}
    dead = world.ledger.plant("dead", 3 * DAY, status="active")
    done = world.ledger.plant("done", 3 * DAY)
    assert (await worker.run_pass())["passes"] == 2
    closed, again = world.ledger.passes("dead")
    assert (closed["run_id"], closed["status"]) == (dead, "failed")
    assert closed["metadata"]["outcome"] == "abandoned"
    assert (again["status"], again["metadata"]["outcome"]) == ("completed", "ok")
    # A closed pass of that age is left as it is.
    old, _ = world.ledger.passes("done")
    assert (old["run_id"], old["status"], old["metadata"]) == (done, "completed", {})


@pytest.mark.asyncio
async def test_a_rerun_that_opens_no_row_leaves_the_namespace_due(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Closing the dead row and opening the next pass's are two writes. When the second
    fails, the closed row is the namespace's newest: held to the cadence, it would keep
    the namespace without a pass for a cadence after one that counted nothing."""
    world.modes = {"dead": "findings"}
    dead = world.ledger.plant("dead", codes.PASS_ABANDONED_SECONDS + 1, status="active")

    async def no_insert(*_: Any, **__: Any) -> Any:
        raise RuntimeError("the insert failed")

    with monkeypatch.context() as m:
        m.setattr(run, "open_pass", no_insert)
        done = await worker.run_pass()
    assert (done["passes"], done["failed"]) == (0, 1)
    (closed,) = world.ledger.passes("dead")
    assert (closed["run_id"], closed["status"]) == (dead, "failed")
    assert closed["metadata"]["outcome"] == "abandoned"

    world.clock.advance(300)
    done = await worker.run_pass()
    assert (done["due"], done["passes"]) == (1, 1)
    _, again = world.ledger.passes("dead")
    assert (again["status"], again["metadata"]["outcome"]) == ("completed", "ok")
    # The pass that ran is the namespace's pass of this cadence.
    world.clock.advance(300)
    assert (await worker.run_pass())["due"] == 0


@pytest.mark.asyncio
async def test_a_cut_read_does_not_make_a_namespace_due(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The dueness read asks for a few rows a namespace. A namespace with many abandoned
    passes fills it, and one the cut hides would then run a pass every tick."""
    world.modes = {"crashing": "findings", "steady": "findings"}
    monkeypatch.setattr(worker, "_ROWS_A_NAMESPACE", 1)
    world.ledger.plant("steady", 3600)
    for age in (60, 120):  # two rows, newer than the other namespace's pass
        world.ledger.plant("crashing", age, status="failed")
    assert (await worker.run_pass())["due"] == 0


@pytest.mark.asyncio
async def test_a_mode_this_build_does_not_know_runs_a_findings_pass(world: _World) -> None:
    """A later build's mode stored on the row: this build cannot do more than count,
    and must neither skip the namespace nor fail the tick over the word."""
    world.modes = {"newer": "later"}
    done = await worker.run_pass()
    assert (done["passes"], done["failed"]) == (1, 0)
    (row,) = world.ledger.passes("newer")
    assert (row["status"], row["metadata"]["mode"], row["metadata"]["outcome"]) == (
        "completed",
        "findings",
        "ok",
    )


@needs_clickhouse
@pytest.mark.asyncio
async def test_a_planted_pass_shaped_row_changes_nothing(
    world: _World, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A build that does not reserve the id shape lets a writer open a run under
    `cur-<a second far ahead>`. Read as the newest pass it would keep the namespace from
    ever being due, and every later reader of passes would take its metadata for a
    pass's. Its version is a request path's, under the floor `pass_rows` applies."""
    ch = KeptCH(tmp_path, ddl("agent_runs"))
    monkeypatch.setattr(runs_store, "insert_runs", _INSERT_RUNS)
    monkeypatch.setattr(runs_store, "pass_rows", _PASS_ROWS)
    monkeypatch.setattr(run, "get_client", lambda: ch)
    planted = pass_run_id(NOW + 400 * DAY)
    request_path_version = NOW * 1_000_000_000
    await ch.insert(
        "loom.agent_runs",
        [
            {
                "org": ORG,
                "namespace": "team",
                "agent": PASS_AGENT,
                "run_id": planted,
                "goal": "forged",
                "status": "completed",
                "metadata": '{"outcome":"ok","counts":{"proposals":999}}',
                "version": request_path_version,
            }
        ],
    )
    assert request_path_version < PASS_VERSION_BASE
    assert await run.pass_rows(ORG, ["team"], 0, 10) == []

    world.modes = {"team": "findings"}
    assert (await worker.run_pass())["passes"] == 1
    (newest,) = await run.pass_rows(ORG, ["team"], 0, 10)
    assert newest["run_id"] == pass_run_id(NOW) != planted
    assert json.loads(newest["metadata"])["counts"] == COUNTS
    # The pass is the namespace's newest: the next tick finds nothing due.
    assert (await worker.run_pass())["due"] == 0
