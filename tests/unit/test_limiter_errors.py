"""A rate limiter that raises meets `ratelimit_on_error` (server/core/limiter_errors.py):
`refuse`, the default, answers 503 `rate_limiter_unavailable`; `admit_interactive` admits a
person's own interactive read alone; `admit` admits every call. Each call met is counted by
op and outcome, listed per gate for `ops.incidents`, and logged once per gate per window."""

from __future__ import annotations

import dataclasses
import logging
from typing import Any

import pytest

from server.core import limiter_errors, ratelimit
from server.core.errors import BackendUnavailableError
from server.core.ratelimit import Limiter
from server.insights.app import incidents
from server.operations.registry import OPERATIONS_BY_NAME
from server.settings import settings
from server.transport import gates
from tests.unit.bot_auth_shapes import ORG, auth_shapes, person
from tests.unit.clock_fake import ManualClock


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> ManualClock:
    """A fresh record of limiter errors on a clock the test moves."""
    c = ManualClock(t=10_000.0)
    monkeypatch.setattr(limiter_errors, "_gates", {})
    monkeypatch.setattr(limiter_errors, "_totals", {})
    monkeypatch.setattr(limiter_errors.time, "monotonic", c.monotonic)
    return c


@pytest.fixture
def limiter_raising(monkeypatch: pytest.MonkeyPatch, clock: ManualClock) -> Limiter:
    """The process limiter, whose early charge and namespace tier both raise."""

    def _boom(*_a: Any, **_k: Any) -> Any:
        raise OSError("bucket table unreadable")

    limiter = Limiter()
    monkeypatch.setattr(limiter, "check_caller", _boom)
    monkeypatch.setattr(limiter, "check", _boom)
    monkeypatch.setattr(ratelimit, "get_limiter", lambda: limiter)
    monkeypatch.setattr(
        "server.identity.app.traffic_class_registry.classify_cached",
        lambda auth, org, ns, body: (str(getattr(auth, "traffic_class", "") or ""), "default"),
    )
    return limiter


def _early(op: str, auth: Any) -> ratelimit.CallerCharge:
    return gates.charge_call(op, auth, {"org": ORG, "namespace": "team"})


def _namespace_tier(op: str, auth: Any) -> Any:
    target = gates.Target(
        org=ORG, namespace="team", named_namespace="team", register_namespace="team"
    )
    return gates.rate_limit(OPERATIONS_BY_NAME[op], auth, target, "")


def test_refuse_is_the_default_and_answers_a_retryable_503(limiter_raising: Limiter) -> None:
    assert settings.ratelimit_on_error == "refuse"
    for auth in (person(), auth_shapes("b1")["own"]):
        for gate in (_early, _namespace_tier):
            with pytest.raises(BackendUnavailableError) as caught:
                gate("memory.get", auth)
            detail = caught.value.to_detail()
            assert caught.value.status_code == 503
            assert (detail["reason"], detail["retry_after_s"]) == ("rate_limiter_unavailable", 5)
            # The caller's text names no setting: an operator reads it in the log line.
            assert "ratelimit_on_error" not in caught.value.message
    assert limiter_errors.totals() == {("memory.get", "refused"): 4}


@pytest.mark.parametrize(
    ("shape", "op", "traffic_class", "admitted"),
    [
        ("person", "memory.get", "", True),
        ("own", "memory.get", "", False),
        ("delegation", "memory.get", "", False),
        ("acting_for", "memory.get", "", False),
        ("person", "memory.set", "", False),
        ("person", "memory.get", "bench", False),
    ],
)
def test_admit_interactive_admits_a_persons_own_interactive_read_alone(
    limiter_raising: Limiter,
    monkeypatch: pytest.MonkeyPatch,
    shape: str,
    op: str,
    traffic_class: str,
    admitted: bool,
) -> None:
    monkeypatch.setattr(settings, "ratelimit_on_error", "admit_interactive")
    auth = person() if shape == "person" else auth_shapes("b1")[shape]
    auth = dataclasses.replace(auth, traffic_class=traffic_class)
    if admitted:
        assert _early(op, auth).result is None
        assert limiter_errors.totals() == {(op, "admitted"): 1}
    else:
        with pytest.raises(BackendUnavailableError):
            _early(op, auth)
        assert limiter_errors.totals() == {(op, "refused"): 1}


def test_admit_admits_every_call_and_counts_each(
    limiter_raising: Limiter, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "ratelimit_on_error", "admit")
    for auth in (person(), *auth_shapes("b1").values()):
        assert _early("memory.set", auth).result is None
        assert _namespace_tier("memory.set", auth) is None
    assert limiter_errors.totals() == {("memory.set", "admitted"): 10}


def test_a_changed_setting_applies_to_the_next_error(
    limiter_raising: Limiter, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot = auth_shapes("b1")["own"]
    with pytest.raises(BackendUnavailableError):
        _early("memory.get", bot)
    monkeypatch.setattr(settings, "ratelimit_on_error", "admit")
    assert _early("memory.get", bot).result is None
    monkeypatch.setattr(settings, "ratelimit_on_error", "refuse")
    with pytest.raises(BackendUnavailableError):
        _early("memory.get", bot)
    assert limiter_errors.totals() == {("memory.get", "refused"): 2, ("memory.get", "admitted"): 1}


def test_a_gate_logs_one_line_a_window_with_the_kind_never_the_text(
    limiter_raising: Limiter, clock: ManualClock, caplog: pytest.LogCaptureFixture
) -> None:
    bot = auth_shapes("b1")["own"]
    with caplog.at_level(logging.WARNING, logger="server.core.limiter_errors"):
        for _ in range(4):
            with pytest.raises(BackendUnavailableError):
                _early("memory.get", bot)
            clock.advance(60.0)
        lines = [r.getMessage() for r in caplog.records]
        assert len(lines) == 1
        assert "early gate (ratelimit_on_error=refuse)" in lines[0] and "OSError" in lines[0]
        assert "bucket table unreadable" not in lines[0]
        clock.advance(limiter_errors.WINDOW_S)
        with pytest.raises(BackendUnavailableError):
            _early("memory.get", bot)
        # The next line counts the calls since the last one.
        assert len(caplog.records) == 2
        assert "0 admitted, 4 refused" in caplog.records[1].getMessage()
    [entry] = limiter_errors.status(limiter_errors.WINDOW_S)
    assert (entry.gate, entry.admitted, entry.refused, entry.mode) == ("early", 0, 1, "refuse")
    assert entry.last_kind == "OSError"


def test_a_route_counts_under_its_op_and_is_logged_under_its_label(
    limiter_raising: Limiter, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.WARNING, logger="server.core.limiter_errors"):
        with pytest.raises(BackendUnavailableError):
            ratelimit.admit_route(
                "knowledge.add", "team", org=ORG, actor=None, label="knowledge.upload"
            )
    assert limiter_errors.totals() == {("knowledge.add", "refused"): 1}
    [line] = [r.getMessage() for r in caplog.records]
    assert "route gate" in line and "latest knowledge.upload, OSError" in line


def test_whether_a_call_is_a_persons_read_is_asked_under_admit_interactive_alone(
    clock: ManualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked: list[str] = []

    def person_read() -> bool:
        asked.append(settings.ratelimit_on_error)
        return True

    err = RuntimeError("x")
    for mode in ("refuse", "admit", "admit_interactive"):
        monkeypatch.setattr(settings, "ratelimit_on_error", mode)
        try:
            limiter_errors.on_limiter_error("early", "memory.get", err, person_read=person_read)
        except BackendUnavailableError:
            assert mode == "refuse"
    assert asked == ["admit_interactive"]
    assert limiter_errors.totals() == {("memory.get", "refused"): 1, ("memory.get", "admitted"): 2}


def test_status_counts_the_window_and_drops_a_gate_with_no_error_in_it(clock: ManualClock) -> None:
    err = RuntimeError("x")
    for _ in range(3):
        with pytest.raises(BackendUnavailableError):
            limiter_errors.on_limiter_error("namespace", "memory.get", err)
    clock.advance(600.0)
    with pytest.raises(BackendUnavailableError):
        limiter_errors.on_limiter_error("namespace", "memory.get", err)
    limiter_errors.note("hint", "code.repos", err)
    by_gate = {g.gate: g for g in limiter_errors.status(300.0)}
    assert (by_gate["namespace"].refused, by_gate["hint"].refused) == (1, 0)
    assert by_gate["namespace"].age_s == 0.0
    assert limiter_errors.totals() == {("memory.get", "refused"): 4}
    assert {g.gate: g.refused for g in limiter_errors.status(900.0)} == {"namespace": 4, "hint": 0}
    clock.advance(900.0)
    assert limiter_errors.status(300.0) == []


def test_an_admission_incident_names_the_gate_and_counts_and_no_tenant(
    clock: ManualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    err = OSError("acme/team bucket")
    monkeypatch.setattr(settings, "ratelimit_on_error", "admit")
    limiter_errors.on_limiter_error("early", "memory.get", err)
    monkeypatch.setattr(settings, "ratelimit_on_error", "refuse")
    with pytest.raises(BackendUnavailableError):
        limiter_errors.on_limiter_error("namespace", "memory.get", err)
    found = {i.subject: i for i in incidents._admissions(900.0)}
    assert {i.kind for i in found.values()} == {"admission"}
    assert found["early"].severity == "error"
    assert found["namespace"].severity == "warn"
    assert (
        found["early"].detail == "rate limiter failed: 1 admitted, 0 refused (refuse); last OSError"
    )
    assert all("acme" not in i.detail and "team" not in i.detail for i in found.values())


def test_the_counters_observe_each_op_by_outcome(clock: ManualClock) -> None:
    from server.observability import metrics_gauges

    registered: dict[str, Any] = {}

    class _Meter:
        def create_observable_counter(self, *, name: str, callbacks: list[Any], **_k: Any) -> None:
            registered[name] = callbacks

        def __getattr__(self, _name: str) -> Any:
            return lambda *a, **k: None

    metrics_gauges._register_health_gauges(_Meter())
    limiter_errors._totals.update({("memory.get", "admitted"): 2, ("memory.set", "refused"): 3})
    admitted = registered["loom.ratelimit.admitted_on_error"][0](None)
    refused = registered["loom.ratelimit.refused_on_error"][0](None)
    assert [(o.value, o.attributes) for o in admitted] == [(2, {"op": "memory.get"})]
    assert [(o.value, o.attributes) for o in refused] == [(3, {"op": "memory.set"})]
