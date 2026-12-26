"""bench/erasure_scale.py — the corpus a leg seeds, how it follows a saga and runs the
recovery worker's part, the calls it times, and the server seams it drives: no two turns
read alike, held and quoted meetings spread over every namespace, a saga's end is seen at
once, a timed function is put back however the block ends, a call that sets a run up is
sent again only when the server says to retry, a continued run adds to its earlier record,
continues no org a phase changed and places no hold twice, a phase's window leaves its
sampler's connection out, a pass that leaves no cursor keeps the last, a recovery pass
resumes and abandons the run's own saga alone, and the private names the harness calls
still exist."""

from __future__ import annotations

import argparse
import inspect
import json
import threading
import types
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest

from bench import erasure_scale as es


def test_turns_and_quoted_decisions_read_unlike_each_other() -> None:
    said = {es.words(m, t) for m in range(1000) for t in range(3)}
    assert len(said) == 3000
    assert es.words(7, 0) == es.words(7, 0)  # a decision's quote is its meeting's turn


def test_meetings_span_two_years_so_retention_passes_half() -> None:
    now = datetime(2026, 1, 1, tzinfo=UTC)
    cut = now - timedelta(days=es.RETENTION_DAYS)
    times = [es.meeting_at(m, 1000, now) for m in range(1000)]
    past = sum(1 for t in times if t < cut)
    assert 450 <= past <= 550
    assert min(times) >= now - timedelta(days=es.SPAN_DAYS)


@pytest.mark.parametrize(
    ("meetings", "spread"), [(100, 1), (1000, 10), (100, 100), (1000, 500), (10_000, 100)]
)
def test_held_and_quoted_meetings_spread_over_the_namespaces(meetings: int, spread: int) -> None:
    held = [i for i in range(meetings) if es.is_held(i, spread)]
    quoted = [i for i in range(meetings) if es.is_quoted(i, spread, es.QUOTED_EVERY)]
    assert len(held) == meetings // es.HELD_EVERY
    assert len(quoted) == meetings // es.QUOTED_EVERY
    # As many namespaces as there are such meetings, up to all of them.
    assert len({i % spread for i in held}) == min(spread, len(held))
    assert len({i % spread for i in quoted}) == min(spread, len(quoted))
    assert not any(es.is_quoted(i, spread, 0) for i in range(meetings))


def test_runs_are_filed_by_leg_and_size() -> None:
    def key(**kw: object) -> str:
        return es._key(argparse.Namespace(**({"turns": 0, "namespaces": 0, "documents": 0} | kw)))

    assert key(leg="speaker", turns=10_000, namespaces=10) == "speaker/10000/10"
    assert key(leg="org-preview", namespaces=100_000) == "org-preview/100000"
    assert key(leg="purge", documents=1000) == "purge/1000"
    assert es.namespaces_of(3) == ["ns000", "ns001", "ns002"]


def test_a_seed_continues_only_an_org_of_its_own_leg() -> None:
    def org(*argv: str) -> str:
        return es._org(es.parser().parse_args(list(argv)))

    assert org("purge", "--documents", "10").startswith("scale-erasure-purge-10-1-")
    assert org("purge", "--org", "scale-erasure-purge-x", "--first", "5") == "scale-erasure-purge-x"
    assert org("speaker", "--quoted-every", "2").startswith("scale-erasure-speaker-")
    for argv in (
        ("purge", "--first", "5"),
        ("purge", "--org", "scale-erasure-retention-x"),
        ("org-preview", "--org", "scale-erasure-org-preview-x"),
        ("retention", "--quoted-every", "2"),
        ("purge", "--org", "scale-erasure-purge-x", "--quoted-every", "2"),
    ):
        with pytest.raises(SystemExit):
            org(*argv)


def test_a_setup_call_is_sent_again_only_while_the_server_says_to_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    waits: list[float] = []
    monkeypatch.setattr(es.time, "sleep", waits.append)
    answers = [
        httpx.Response(503, json={"detail": {"code": "AUTH_UNAVAILABLE", "retryable": True}}),
        httpx.Response(503, json={"detail": {"reason": "holds_not_ready", "retry_after_s": 30}}),
        httpx.Response(200, json={"hold_id": "h"}),
    ]
    srv: Any = types.SimpleNamespace(call=lambda op, body, role: answers.pop(0))
    assert es.Server.setup(srv, "knowledge.legal_hold.place", {}) == {"hold_id": "h"}
    assert waits == [es.SETUP_WAIT_S, 30.0]
    refused = httpx.Response(503, json={"detail": {"code": "OVERLOADED"}})
    srv = types.SimpleNamespace(call=lambda op, body, role: refused)
    with pytest.raises(SystemExit):
        es.Server.setup(srv, "knowledge.legal_hold.place", {})
    assert len(waits) == 2  # a refusal with no hint to retry is not sent again


def test_a_continued_run_places_a_hold_only_where_none_is(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(es, "in_process", lambda make: {"ns000"})
    placed: list[str] = []
    srv: Any = types.SimpleNamespace(
        org="scale-erasure-speaker-x", setup=lambda op, body: placed.append(body["namespace"])
    )
    es.place_holds(srv, ["ns000", "ns001"])
    assert placed == ["ns001"]


ORG = "scale-erasure-speaker-1000000-100-abc123"
SEED = {"through": 5000, "seconds": 900.0, "retries": 7, "chunks": 2}


def _carried(tmp_path: Any, phases: dict[str, Any], *argv: str) -> dict[str, Any]:
    """`carried` for a continued 1,000,000-turn run whose earlier record holds `phases`."""
    out = tmp_path / "runs.json"
    earlier = {"org": ORG, "args": {"quoted_every": 5}, "seed": SEED, "restarts": 3}
    out.write_text(json.dumps({"speaker/1000000/100": earlier | {"phases": phases}}))
    sized = ("speaker", "--turns", "1000000", "--namespaces", "100", "--out", str(out))
    return es.carried(es.parser().parse_args([*sized, *argv]))


def test_a_continued_seed_adds_to_its_earlier_record(tmp_path: Any) -> None:
    phases = {"seed 0-2500": {"seconds": 400.0}, "preview 1": {"seconds": 9.0}}
    assert _carried(tmp_path, phases, "--org", ORG, "--first", "5000") == {
        "seed": SEED,
        "restarts": 3,
        "phases": {"seed 0-2500": {"seconds": 400.0}},
    }
    assert _carried(tmp_path, phases, "--org", ORG + "x") == {}  # another org's
    assert _carried(tmp_path, phases) == {}  # a new seed


def test_a_seed_continues_no_org_changed_since_and_keeps_its_quotes(tmp_path: Any) -> None:
    erased = {"seed 0-2500": {"seconds": 400.0}, "erasure 1": {"seconds": 90.0}}
    assert es.changed_since_seed(erased) == ["erasure 1"]
    assert es.changed_since_seed(["seed 0-100", "preview 1", "preview"]) == []
    with pytest.raises(SystemExit, match="erasure 1"):
        _carried(tmp_path, erased, "--org", ORG)
    with pytest.raises(SystemExit, match="--quoted-every 5"):
        _carried(tmp_path, {"seed 0-2500": {}}, "--org", ORG, "--quoted-every", "2")


def test_a_sampler_keeps_the_host_loads_mean_and_peak(monkeypatch: pytest.MonkeyPatch) -> None:
    loads = iter([3.0, 9.0, 6.0])
    monkeypatch.setattr("os.getloadavg", lambda: (next(loads), 0.0, 0.0))
    sampler = es.Sampler.__new__(es.Sampler)
    sampler.server_pid, sampler.loads = 0, []
    sampler.peaks = {"clickhouse_mib": 0.0, "server_mib": 0.0, "harness_mib": 0.0}
    sampler.ch = types.SimpleNamespace(
        query=lambda sql, settings: types.SimpleNamespace(result_rows=[[2**20]])
    )
    for _ in range(3):
        sampler.sample()
    assert sampler.host_load() == {"mean": 6.0, "max": 9.0}
    assert sampler.peaks["clickhouse_mib"] == 1.0


def test_decision_mutations_group_into_bursts_by_their_creation() -> None:
    rows = [(100, 130, 1), (101, 140, 1), (400, 0, 0), (420, 425, 1)]
    assert es.bursts(rows, 90) == [
        {"at_s": 10, "mutations": 2, "finished_s": 40},
        {"at_s": 310, "mutations": 2, "finished_s": None},
    ]


def test_a_phase_window_opens_after_its_sampler_connects(monkeypatch: pytest.MonkeyPatch) -> None:
    events: list[str] = []
    window = es.Phase

    class Sampler:
        peaks: dict[str, float] = {}
        done = threading.Event()

        def __init__(self, env: dict[str, str], server_pid: int) -> None:
            events.append("sampler connects")

        def sample(self) -> None: ...
        def start(self) -> None: ...
        def join(self) -> None: ...
        def host_load(self) -> dict[str, float]:
            return {}

    def phase(name: str) -> es.Phase:
        events.append("window opens")
        return window(name)

    monkeypatch.setattr(es, "Sampler", Sampler)
    monkeypatch.setattr(es, "Phase", phase)
    monkeypatch.setattr(es, "flush_logs", lambda ch, log: None)
    monkeypatch.setattr(es, "statements", lambda ch, a, b: {})
    probe = es.Probe.__new__(es.Probe)
    probe.env, probe.ch, probe.server_pid, probe.phases = {}, None, 0, {}
    with probe.phase("preview 1", drain=False):
        pass
    assert events == ["sampler connects", "window opens"]


async def test_a_pass_that_leaves_no_cursor_keeps_the_last(monkeypatch: pytest.MonkeyPatch) -> None:
    sent: list[str] = []
    left = iter(["c1", "", "c2"])

    async def supervised(name: str, run_pass: Any, cursor: str = "") -> tuple[Any, Any]:
        sent.append(cursor)
        return None, types.SimpleNamespace(cursor=next(left), behind=False)

    async def run_pass() -> None: ...

    passes = iter([False, False, False, True, True])

    async def done() -> bool:
        return next(passes)

    monkeypatch.setattr(es, "supervised", supervised)
    out = await es.worker_passes([("w", run_pass)], done)
    assert sent == ["", "c1", "c1"]
    assert (out["rounds"], out["finished"]) == (3, True)


class Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def sleep(self, seconds: float) -> None:
        self.now += seconds


class Saga:
    """A scripted ledger row: each recovery pass is noted with its time and moves the row
    to the next of `after`, (whether the pass resumed it, the row then)."""

    def __init__(
        self, clock: Clock, first: dict[str, Any], after: list[tuple[bool, dict[str, Any]]]
    ) -> None:
        self.clock, self.row, self.after = clock, first, after
        self.passes_at: list[float] = []

    def read(self) -> dict[str, Any]:
        return self.row

    def recover(self) -> bool:
        self.passes_at.append(self.clock.now)
        resumed, row = self.after.pop(0) if self.after else (False, self.row)
        self.row = row
        return resumed


def _row(status: str, reason: str = "", attempts: int = 1, idle_s: int = 0) -> dict[str, Any]:
    return {
        "status": status,
        "current_step": 3,
        "attempts": attempts,
        "failure_reason": reason,
        "idle_s": idle_s,
    }


def _follow(saga: Saga, clock: Clock) -> dict[str, Any]:
    return es.follow_saga(saga.read, saga.recover, clock=lambda: clock.now, sleep=clock.sleep)


def _timing() -> tuple[float, float]:
    from server.erasure.workers import recovery
    from server.settings import settings

    interval = settings.erasure_recovery_interval_seconds
    return interval, recovery.RecoveryConfig().stale_threshold_seconds + 2 * interval


def test_a_handed_off_run_gets_a_pass_at_once_and_the_next_an_interval_later() -> None:
    from server.erasure.domain.failure_reason import SPEAKER_HANDED_OFF

    interval, _ = _timing()
    clock = Clock()
    handed_off = _row("in_progress", SPEAKER_HANDED_OFF)
    saga = Saga(clock, handed_off, [(True, handed_off), (True, _row("completed", attempts=1))])
    out = _follow(saga, clock)
    assert saga.passes_at == [0.0, interval]
    assert (out["recovery_passes"], out["resumes"], out["failures"]) == (2, 2, [])


def test_an_abandoned_saga_ends_the_follow_at_once() -> None:
    from server.erasure.domain.failure_reason import ABANDONED_REASON_PREFIX

    interval, _ = _timing()
    clock = Clock()
    abandoned = _row("failed", f"{ABANDONED_REASON_PREFIX}5) exceeded", attempts=5)
    saga = Saga(clock, _row("failed", "SpeakerPurgeIncomplete", 4), [(True, abandoned)])
    out = _follow(saga, clock)
    assert clock.now == interval  # no wait for a pass that would never come
    assert out["attempts"] == 5 and out["resumes"] == 1
    assert out["failures"] == [
        {"at_s": 0.0, "attempt": 4, "reason": "SpeakerPurgeIncomplete", "resumed_after_s": interval}
    ]


def test_a_run_that_stopped_checkpointing_gets_a_pass_as_a_failed_one() -> None:
    interval, _ = _timing()
    clock = Clock()
    stalled = _row("in_progress", idle_s=300)
    saga = Saga(clock, stalled, [(True, _row("completed", attempts=2))])
    out = _follow(saga, clock)
    assert saga.passes_at == [interval]
    assert out["failures"] == [
        {"at_s": 0.0, "attempt": 1, "reason": es.STALLED, "resumed_after_s": interval}
    ]
    reads = iter([_row("in_progress", idle_s=30), _row("completed")])
    live = es.follow_saga(
        lambda: next(reads), lambda: pytest.fail("a live run got a pass"), sleep=clock.sleep
    )
    assert live["recovery_passes"] == 0


def test_a_failed_saga_no_pass_resumes_is_left_after_the_stale_wait() -> None:
    interval, give_up_s = _timing()
    clock = Clock()
    saga = Saga(clock, _row("failed", "SpeakerPurgeIncomplete", 2), [])
    out = _follow(saga, clock)
    assert give_up_s < clock.now <= give_up_s + interval
    assert out["resumes"] == 0 and out["recovery_passes"] == len(saga.passes_at) > 1


async def test_a_recovery_pass_resumes_and_abandons_only_the_runs_own_saga(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.erasure.store import ledger
    from server.erasure.workers import recovery

    def scan(*ids: str) -> Any:
        async def read(**kw: Any) -> list[dict[str, Any]]:
            assert kw["batch_size"] == es.RECOVERY_SCAN
            return [{"id": i} for i in ids]

        return read

    seen: dict[str, list[str]] = {}

    async def run_pass() -> Any:
        """The worker's pass as far as it goes here: its two scans, through the module."""
        for name in es.RECOVERY_SCANS:
            rows = await getattr(ledger, name)(
                stale_threshold_seconds=300, max_attempts=5, batch_size=10
            )
            seen[name] = [r["id"] for r in rows]
        return recovery.RecoveryResult(resumed=len(seen["list_stuck_in_progress"]))

    monkeypatch.setattr(ledger, "list_stuck_in_progress", scan("other", "mine"))
    monkeypatch.setattr(ledger, "list_unabandoned_exhausted", scan("mine", "other"))
    monkeypatch.setattr(recovery, "run_pass", run_pass)
    stuck = ledger.list_stuck_in_progress
    assert await es.recover_own("mine") is True
    assert seen == {"list_stuck_in_progress": ["mine"], "list_unabandoned_exhausted": ["mine"]}
    assert ledger.list_stuck_in_progress is stuck  # the scans are the module's own again
    assert await es.recover_own("gone") is False


async def test_timed_calls_put_the_functions_back_however_the_block_ends() -> None:
    async def purge(org: str, namespace: str, uris: list[str], *, cause: str = "") -> int:
        return len(uris)

    module = types.SimpleNamespace(purge=purge)
    with pytest.raises(RuntimeError), es.timed_calls((module, "purge", "uris")) as calls:
        assert await module.purge("o", "n", ["a"]) == 1
        assert await module.purge("o", "n", uris=["a", "b"], cause="c") == 2
        raise RuntimeError
    assert module.purge is purge
    assert [n for n, _ in calls["purge"]] == [1, 2]


def test_the_server_seams_the_harness_drives_are_there() -> None:
    from server.auth import machines
    from server.core import instances
    from server.erasure.domain import failure_reason
    from server.erasure.store import ledger
    from server.erasure.workers import recovery
    from server.knowledge.app import attribution_optout, document_removals, source_sync, suppression
    from server.knowledge.store import document_purge as purge_store
    from server.knowledge.workers import document_purge
    from server.memory.app import decision_cascade, decision_purge
    from server.memory.store import decision_purge as decision_tables
    from server.settings import Settings
    from server.workers import pass_context, registry

    def params(fn: Any) -> set[str]:
        return set(inspect.signature(fn).parameters)

    for scan in es.RECOVERY_SCANS:
        assert {"stale_threshold_seconds", "max_attempts", "batch_size"} <= params(
            getattr(ledger, scan)
        )
    assert "cfg" in params(recovery.run_pass)
    assert {"ch", "migration"} <= params(machines.fleet_state)
    assert instances.schema_version() > 0
    assert instances.TABLE == "loom.instances"  # its `heartbeat_at` tells a beat since a restart
    assert recovery.RecoveryResult().resumed == 0
    assert failure_reason.ABANDONED_REASON_PREFIX and failure_reason.SPEAKER_HANDED_OFF
    ctx = pass_context.PassContext("w")
    assert (ctx.deadline_at, ctx.cursor, ctx.behind, ctx.stopped.is_set()) == (
        None,
        "",
        False,
        False,
    )
    for worker in (
        "erasure_recovery",
        "knowledge_source_governance",
        source_sync.WORKER,
        decision_cascade.WORKER,
        document_purge.WORKER,
    ):
        assert registry.pass_deadline_seconds(worker) > 0
    assert "uris" in params(document_removals.privacy_remove)
    assert "uris" in params(purge_store.purge_documents)
    assert "keys" in params(decision_purge.purge_decisions)
    assert decision_tables.MUTATION_TABLES
    # The refusals a seeding write is tried again after.
    assert issubclass(suppression.SuppressionUnreadable, Exception)
    assert issubclass(attribution_optout.OptOutUnreadable, Exception)
    assert Settings.model_fields[es.ORG_PREVIEW_SETTING].default >= 10_000
