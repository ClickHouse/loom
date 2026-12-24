"""The fault gate's schedule (scripts/gates/testsupport/fault_gate/schedule.py): one seed
gives one op sequence and one timeline, every fault heals before the next starts, the
phases keep the order the faults depend on, the budgets fit the job, and setup's worker rule
holds every enabled worker's pass deadline at 900 s under the gate's settings."""

from __future__ import annotations

import itertools

import pytest

from scripts.gates.testsupport.fault_gate import schedule
from server.settings import Settings, settings
from server.workers import registry


def _steps(seed: int = 7) -> list[tuple[str, schedule.Step]]:
    return [(p.name, s) for p in schedule.timeline(seed) for s in p.steps]


def test_one_seed_gives_one_op_sequence_and_one_timeline() -> None:
    for org in schedule.ORGS:
        for kind in ("write", "read"):
            first = list(itertools.islice(schedule.ops(11, org, kind), 200))
            assert first == list(itertools.islice(schedule.ops(11, org, kind), 200))
    assert schedule.timeline(11) == schedule.timeline(11)
    assert list(itertools.islice(schedule.ops(11, "fg-a", "write"), 50)) != list(
        itertools.islice(schedule.ops(12, "fg-a", "write"), 50)
    )


def test_every_fault_heals_and_no_two_overlap() -> None:
    open_fault = ""
    for phase, step in _steps():
        if step.opens:
            assert not open_fault, f"{step.opens} opens while {open_fault} holds ({phase})"
            open_fault = step.opens
        if step.closes:
            assert step.closes == open_fault, f"{phase}: {step.closes} heals what is not open"
            open_fault = ""
        if step.name in ("quiesce", "oracle", "leakage"):
            assert not open_fault, f"{step.name} runs while {open_fault} holds"
    assert not open_fault
    opened = {s.opens for _, s in _steps() if s.opens}
    assert opened == {s.closes for _, s in _steps() if s.closes}


def test_steps_keep_their_order_in_time() -> None:
    """A step with no time runs as soon as the one before it ends; the timed ones are in
    order, so none waits on a time already behind it."""
    for phase in schedule.timeline(7):
        times = [s.at_s for s in phase.steps if s.at_s]
        assert times == sorted(times), phase.name


def test_the_leakage_run_precedes_f4_with_b_and_c_off_for_it() -> None:
    names = [p.name for p in schedule.timeline(7)]
    assert names.index("leakage") < names.index("F4")
    (leakage,) = [p for p in schedule.timeline(7) if p.name == "leakage"]
    steps = [(s.name, dict(s.args)) for s in leakage.steps]
    assert steps == [
        ("restart_bc", {"workers": "off"}),
        ("leakage", {}),
        ("restart_bc", {"workers": "auto"}),
    ]


def test_f1b_rebuilds_the_standby_before_its_reconcile() -> None:
    (f1b,) = [p for p in schedule.timeline(7) if p.name == "F1b"]
    names = [s.name for s in f1b.steps]
    order = ["stop_loom", "wait_two_terms", "read_replay_point", "rebuild_standby", "reconcile"]
    assert [names.index(n) for n in order] == sorted(names.index(n) for n in order)
    assert names.index("start_loom") == len(names) - 1


def test_f3_keeps_its_sender_stopped_two_lane_ttls_from_its_stop() -> None:
    """The stop waits for a held insert first, so the time counts from the stop."""
    (f3,) = [p for p in schedule.timeline(7) if p.name == "F3"]
    (step,) = [s for s in f3.steps if s.name == "cont_sender"]
    assert step.at_s == 0 and step.args == {"stopped_s": 2 * schedule.LANE_TTL_S}


def test_f4_turns_compaction_on_once_org_d_left_its_wait_never_on_a_time() -> None:
    (f4,) = [p for p in schedule.timeline(7) if p.name == "F4"]
    (step,) = [s for s in f4.steps if s.name == "restart_bc_reclaim"]
    assert step.after == "org_d_left_wait" and step.at_s == 0


def test_the_phase_budgets_fit_the_job_timeout() -> None:
    total = schedule.total_budget_min(schedule.timeline(7))
    assert total == 173 and total < schedule.JOB_TIMEOUT_MIN


def test_each_during_fault_erasure_scope_is_its_own_and_written_before() -> None:
    values = [v for f in schedule.DURING for _, v in schedule.during_scopes(f).values()]
    assert len(values) == len(set(values))
    written: dict[str, set[str]] = {org: set() for org in schedule.ORGS}
    for org in schedule.ORGS:
        for op in itertools.islice(schedule.ops(3, org, "write"), 5000):
            written[org] |= {op.namespace, op.user_id, op.session_id}
    for fault in schedule.DURING:
        for org, value in schedule.during_scopes(fault).values():
            assert org != "fg-d" and value in written[org]


def test_a_memory_key_belongs_to_one_session_and_orgs_share_keys() -> None:
    """memory.delete tombstones a key under any session of its user when the caller's holds
    none, so a key written in two sessions would lose one session's row to the other's
    delete."""
    keys: dict[str, set[str]] = {}
    for org in schedule.ORGS:
        session_of: dict[str, str] = {}
        for op in itertools.islice(schedule.ops(3, org, "write"), 5000):
            if op.op.startswith("memory."):
                assert session_of.setdefault(op.key, op.session_id) == op.session_id
        keys[org] = set(session_of)
    assert keys["fg-a"] & keys["fg-b"] & keys["fg-c"] & keys["fg-d"]


def test_sessions_share_document_keys() -> None:
    """A document is stored under no session, so its key names none and every session
    revises the same documents."""
    keys = {
        op.key
        for op in itertools.islice(schedule.ops(3, "fg-a", "write"), 5000)
        if op.op == "knowledge.upsert"
    }
    assert keys == {f"k-{n}" for n in range(schedule.KEYS_PER_SCOPE)}


@pytest.fixture
def gate_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    """The process's settings as the gate configures its servers."""
    env = {**schedule.GATE_ENV, "LOOM_PG_DSN": "postgres://loom@127.0.0.1:1/loom"}
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    fresh = Settings(_env_file=None)
    for name in type(settings).model_fields:
        if getattr(fresh, name) != getattr(settings, name):
            monkeypatch.setattr(settings, name, getattr(fresh, name))


@pytest.mark.usefixtures("gate_settings")
def test_the_worker_rule_holds_every_pass_deadline_at_900_s(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    before = {n: registry.pass_deadline_seconds(n) for n in registry.enabled_worker_names()}
    plan = schedule.worker_plan(registry, settings)
    for name, value in plan.settings.items():
        monkeypatch.setattr(settings, name, value)
    after = {n: registry.pass_deadline_seconds(n) for n in registry.enabled_worker_names()}
    assert max(after.values()) <= schedule.MAX_DEADLINE_S, after
    long = {n for n, s in before.items() if s > schedule.MAX_DEADLINE_S}
    assert set(plan.lowered) | set(plan.off) == long
    assert {"instance_transfers", "erasure_reclaim"} <= long
    assert "instance_transfers" in plan.lowered and "erasure_reclaim" in plan.off
    # A lowered pass is a positive time: none is lowered below its budgets.
    assert all(value > 0 for value in plan.settings.values() if value is not False)


def test_setting_values_become_the_environment_a_server_reads() -> None:
    env = schedule.setting_env({"erasure_reclaim_enabled": False, "x_max_pass_s": 700})
    assert env == {"LOOM_ERASURE_RECLAIM_ENABLED": "false", "LOOM_X_MAX_PASS_S": "700"}


def test_a_worker_with_no_switch_past_the_deadline_refuses_setup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    (row,) = [r for r in registry._WORKERS if r.name == "instance_transfers"]
    assert row.enabled is None
    monkeypatch.setattr(schedule, "_within", lambda info, value: False)
    with pytest.raises(schedule.SetupRefused, match="instance_transfers"):
        schedule.worker_plan(registry, settings)
