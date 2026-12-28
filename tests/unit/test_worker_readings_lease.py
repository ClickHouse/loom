"""The gauge readers that drop a process's last readings once it no longer runs the passes
(`leader.lost_workers_lease`), against the real leases: a workers child, which never holds
the lease, reports while its parent's deadline is ahead and stops past it, and an `on`
process, whose lease is fresh whatever `held` says, stops once its cell gate shuts."""

from __future__ import annotations

import time
from collections.abc import Callable
from types import SimpleNamespace
from typing import Any

import pytest

from server.observability import credential_age, metrics_gauges
from server.workers import governance_journal_drainer, leader
from server.workers.child import ChildLease

Read = Callable[[], list[Any]]


def _capture_inbox(monkeypatch: pytest.MonkeyPatch) -> Read:
    monkeypatch.setattr(metrics_gauges, "_capture_inbox", [])
    metrics_gauges.set_capture_inbox(3, 0.5)
    return lambda: metrics_gauges._capture_inbox_entries(None)


def _erasure_sagas(monkeypatch: pytest.MonkeyPatch) -> Read:
    monkeypatch.setattr(metrics_gauges, "_erasure_sagas", {})
    monkeypatch.setattr(metrics_gauges, "_erasure_sagas_at", 0.0)
    metrics_gauges.set_erasure_sagas([("namespace", "failed", 1, 0.0)])
    return lambda: metrics_gauges._erasure_saga_counts(None)


def _compaction(monkeypatch: pytest.MonkeyPatch) -> Read:
    monkeypatch.setattr(metrics_gauges, "_compaction_due", 0.0)
    monkeypatch.setattr(metrics_gauges, "_compaction_due_until", 0.0)
    metrics_gauges.set_compaction_due(0.0, fresh_for=60.0)
    return lambda: metrics_gauges._compaction_overdue(None)


def _live_probe(monkeypatch: pytest.MonkeyPatch) -> Read:
    monkeypatch.setattr(metrics_gauges, "_live_probe_failing", 0)
    monkeypatch.setattr(metrics_gauges, "_live_probe_failing_until", 0.0)
    metrics_gauges.set_live_probe_failing_operations(2, fresh_for=600.0)
    return lambda: metrics_gauges._live_probe_failing_reading(None)


def _derived_shares(monkeypatch: pytest.MonkeyPatch) -> Read:
    monkeypatch.setattr(metrics_gauges, "_derived_shares", {})
    metrics_gauges.set_derived_share("item_links", 0.15, 200_000)
    return metrics_gauges._fresh_derived_shares


def _credentials(monkeypatch: pytest.MonkeyPatch) -> Read:
    monkeypatch.setattr(credential_age, "_counts", {})
    monkeypatch.setattr(credential_age, "_at", None)
    credential_age.set_overdue({"source": 2}, at=time.monotonic())
    return lambda: credential_age.reading(None)


def _governance_journal(monkeypatch: pytest.MonkeyPatch) -> Read:
    found: dict[str, Callable[[Any], list[Any]]] = {}

    class Meter:
        def create_observable_gauge(self, *, name: str, callbacks: Any, **_: Any) -> None:
            found[name] = callbacks[0]

        create_observable_counter = create_observable_gauge

    metrics_gauges._register_governance_journal_gauges(Meter())
    state = SimpleNamespace(measured=True, undrained=4)
    monkeypatch.setattr(governance_journal_drainer, "state", lambda: state)
    return lambda: found["loom.governance.outbox_undrained"](None)


READERS: dict[str, Callable[[pytest.MonkeyPatch], Read]] = {
    "capture_inbox": _capture_inbox,
    "erasure_sagas": _erasure_sagas,
    "compaction": _compaction,
    "live_probe": _live_probe,
    "derived_shares": _derived_shares,
    "credentials": _credentials,
    "governance_journal": _governance_journal,
}


@pytest.mark.parametrize("reader", READERS.values(), ids=READERS.keys())
def test_a_workers_child_reports_while_its_parent_s_lease_is_fresh(
    monkeypatch: pytest.MonkeyPatch, reader: Callable[[pytest.MonkeyPatch], Read]
) -> None:
    """Fails when a reader reads `held`: the child, where the passes run by default, would
    report nothing."""
    lease = ChildLease()
    lease.deadline = time.monotonic() + 60.0
    monkeypatch.setattr(leader, "_CURRENT", lease)
    read = reader(monkeypatch)
    assert read()
    lease.deadline = time.monotonic() - 1.0
    assert read() == []


@pytest.mark.parametrize("reader", READERS.values(), ids=READERS.keys())
def test_an_on_process_reports_until_its_cell_gate_shuts(
    monkeypatch: pytest.MonkeyPatch, reader: Callable[[pytest.MonkeyPatch], Read]
) -> None:
    """Fails when a reader reads `fresh` alone: the stopped process would keep reporting its
    last reading."""
    lease = leader.SupervisorLease("on")
    lease.held = True
    monkeypatch.setattr(leader, "_CURRENT", lease)
    read = reader(monkeypatch)
    assert read()
    lease.held = False  # the cell gate shut, and the lease loop stopped the workers
    assert lease.fresh() and read() == []
