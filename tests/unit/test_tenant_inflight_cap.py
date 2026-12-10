"""One org may have at most its share of LOOM_TENANT_MAX_CONCURRENT_REQUESTS
running in a process, never fewer than LOOM_TENANT_MIN_IN_FLIGHT_PER_PROCESS, and
at most its share of LOOM_TENANT_MAX_CONCURRENT_HELD held calls: a slot is
released however the call ends, and a held call takes no request slot."""

from __future__ import annotations

from contextlib import ExitStack

import pytest

from server.auth.jwt import AuthInfo
from server.core import admission, tenant_slots
from server.core.errors import RateLimitedError
from server.operations.base import Role
from server.settings import settings
from server.tasks.api.ops_task import OPERATIONS as TASK_OPERATIONS
from server.transport import gates

_TARGET = gates.Target(org="acme", namespace="n", named_namespace="n", register_namespace="n")
_PULL = next(op for op in TASK_OPERATIONS if op.name == "task.pull")


def _auth(org: str = "acme") -> AuthInfo:
    return AuthInfo(
        subject="alice", org=org, namespaces=("n",), roles=(Role.VIEWER,), is_service_account=False
    )


def _processes(monkeypatch: pytest.MonkeyPatch, replicas: int, workers: int) -> None:
    monkeypatch.setattr(settings, "replica_count", replicas)
    monkeypatch.setattr(settings, "web_workers", workers)


@pytest.fixture(autouse=True)
def _one_process(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "tenant_max_concurrent_requests", 2)
    monkeypatch.setattr(settings, "tenant_min_in_flight_per_process", 1)
    monkeypatch.setattr(settings, "tenant_max_concurrent_held", 256)
    _processes(monkeypatch, 1, 1)
    monkeypatch.setattr(tenant_slots, "_IN_FLIGHT", {})
    monkeypatch.setattr(tenant_slots, "_HELD", {})


def test_admits_the_cap_and_refuses_one_more() -> None:
    with gates.tenant_slot(_auth(), _TARGET), gates.tenant_slot(_auth(), _TARGET):
        with pytest.raises(RateLimitedError) as caught:
            with gates.tenant_slot(_auth(), _TARGET):
                pass
        assert caught.value.status_code == 429 and caught.value.code == "RATE_LIMITED"
        assert caught.value.extra["retry_after_s"] == 1
        # another org has its own slots
        with gates.tenant_slot(_auth("other"), _TARGET):
            pass
    assert tenant_slots._IN_FLIGHT == {}


def test_a_failing_handler_releases_its_slot() -> None:
    for _ in range(3):
        with pytest.raises(ValueError), gates.tenant_slot(_auth(), _TARGET):
            raise ValueError("handler failed")
    assert tenant_slots._IN_FLIGHT == {}


def test_the_org_is_the_tokens_not_the_requests() -> None:
    foreign = gates.Target(org="victim", namespace="n", named_namespace="n", register_namespace="n")
    with gates.tenant_slot(_auth(), foreign):
        assert tenant_slots._IN_FLIGHT == {"acme": 1}


def test_the_request_cap_keeps_mains_figure_on_one_replica(monkeypatch: pytest.MonkeyPatch) -> None:
    """256, 64 and 32 per org at 1, 4 and 8 web workers, as before the floor."""
    monkeypatch.setattr(settings, "tenant_max_concurrent_requests", 256)
    monkeypatch.setattr(settings, "tenant_min_in_flight_per_process", 16)
    for workers, cap in ((1, 256), (4, 64), (8, 32)):
        _processes(monkeypatch, 1, workers)
        assert tenant_slots.inflight_cap() == cap
    _processes(monkeypatch, 2, 8)
    assert tenant_slots.inflight_cap() == 16


def test_at_320_processes_an_org_keeps_16_requests_per_process(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """main gave max(1, 256 // 320) = 1: an org's second concurrent request on a process
    got 429. The floor admits 16, and the 17th is refused."""
    monkeypatch.setattr(settings, "tenant_max_concurrent_requests", 256)
    monkeypatch.setattr(settings, "tenant_min_in_flight_per_process", 16)
    _processes(monkeypatch, 40, 8)
    assert tenant_slots.inflight_cap() == 16
    with ExitStack() as running:
        for _ in range(16):
            running.enter_context(gates.tenant_slot(_auth(), _TARGET))
        with pytest.raises(RateLimitedError), gates.tenant_slot(_auth(), _TARGET):
            pass
    assert tenant_slots._IN_FLIGHT == {}


def test_zero_turns_the_cap_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "tenant_max_concurrent_requests", 0)
    assert tenant_slots.inflight_cap() == 0
    with gates.tenant_slot(_auth(), _TARGET), gates.tenant_slot(_auth(), _TARGET):
        with gates.tenant_slot(_auth(), _TARGET):
            pass
    assert tenant_slots._IN_FLIGHT == {}


def test_the_held_cap_is_divided_with_no_floor(monkeypatch: pytest.MonkeyPatch) -> None:
    for (replicas, workers), cap in (((1, 1), 256), ((1, 4), 64), ((1, 8), 32), ((40, 8), 1)):
        _processes(monkeypatch, replicas, workers)
        assert tenant_slots.held_cap() == cap
    monkeypatch.setattr(settings, "tenant_max_concurrent_held", 0)
    assert tenant_slots.held_cap() == 0


def test_a_long_poll_moves_to_the_held_counts_and_frees_its_request_slot() -> None:
    """16 of an org's task.pull calls waiting on one process leave its request cap whole."""
    payload = _PULL.input_model.model_validate(
        {"org": "acme", "namespace": "n", "inbox": "i", "wait_seconds": 30}
    )
    adm = admission.Admission()
    with admission.admitted(adm):
        adm.take(admission.REQUESTS)
        with gates.tenant_slot(_auth(), None):
            tenant_slots.hold_long_poll(_PULL, payload)
            assert adm.slot == admission.HELD
            assert tenant_slots._HELD == {"acme": 1} and tenant_slots._IN_FLIGHT == {}
            # The org's request cap (2) is whole for its other ops.
            with gates.tenant_slot(_auth(), _TARGET), gates.tenant_slot(_auth(), _TARGET):
                pass
    assert tenant_slots._HELD == {} and tenant_slots._IN_FLIGHT == {}


def test_a_long_poll_past_the_held_cap_waits_as_a_request(monkeypatch: pytest.MonkeyPatch) -> None:
    """At 4 web workers the cap is 64: the org's 65th long-poll is not refused, it stays in
    the request pools, and another org's long-poll still moves."""
    _processes(monkeypatch, 1, 4)
    monkeypatch.setitem(tenant_slots._HELD, "acme", 64)
    payload = _PULL.input_model.model_validate(
        {"org": "acme", "namespace": "n", "inbox": "i", "wait_seconds": 30}
    )
    for org, moves in (("acme", False), ("other", True)):
        adm = admission.Admission()
        with admission.admitted(adm):
            adm.take(admission.REQUESTS)
            with gates.tenant_slot(_auth(org), None):
                tenant_slots.hold_long_poll(_PULL, payload)
                assert adm.slot == (admission.HELD if moves else admission.REQUESTS)
    assert tenant_slots._HELD == {"acme": 64}


def test_a_stream_past_the_held_cap_gets_429_and_closing_frees_its_slot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _processes(monkeypatch, 1, 4)  # cap 64
    monkeypatch.setitem(tenant_slots._HELD, "acme", 63)
    first = admission.Admission()
    with admission.admitted(first):
        first.take(admission.HELD)
        tenant_slots.hold_until_answered("acme")
        assert tenant_slots._HELD["acme"] == 64
        second = admission.Admission()
        with admission.admitted(second):
            second.take(admission.HELD)
            with pytest.raises(RateLimitedError):
                tenant_slots.hold_until_answered("acme")
            tenant_slots.hold_until_answered("other")  # another org's own share
    # The answers have been sent: their slots are back.
    assert tenant_slots._HELD == {"acme": 63}


def test_an_answer_in_flight_holds_a_held_slot_and_no_request_slot() -> None:
    """The assistant's answer arrives on a held process slot, so its org slot is a held one."""
    adm = admission.Admission()
    with admission.admitted(adm):
        adm.take(admission.HELD)
        with tenant_slots.hold("acme"):
            assert tenant_slots._HELD == {"acme": 1} and tenant_slots._IN_FLIGHT == {}
    assert tenant_slots._HELD == {}


def test_a_sleeping_refusal_moves_both_slots_and_back() -> None:
    adm = admission.Admission()
    with admission.admitted(adm), gates.tenant_slot(_auth(), None):
        adm.take(admission.REQUESTS)
        assert tenant_slots.to_held()
        assert tenant_slots._HELD == {"acme": 1} and tenant_slots._IN_FLIGHT == {}
        tenant_slots.to_request()
        assert tenant_slots._IN_FLIGHT == {"acme": 1} and tenant_slots._HELD == {}


def test_with_no_request_cap_a_long_poll_still_counts_against_the_held_cap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "tenant_max_concurrent_requests", 0)
    _processes(monkeypatch, 1, 4)  # held cap 64
    monkeypatch.setitem(tenant_slots._HELD, "acme", 64)
    payload = _PULL.input_model.model_validate(
        {"org": "acme", "namespace": "n", "inbox": "i", "wait_seconds": 30}
    )
    for org, moves in (("acme", False), ("other", True)):
        adm = admission.Admission()
        with admission.admitted(adm):
            adm.take(admission.REQUESTS)
            with gates.tenant_slot(_auth(org), None):
                tenant_slots.hold_long_poll(_PULL, payload)
                assert adm.slot == (admission.HELD if moves else admission.REQUESTS)
                if moves:
                    assert tenant_slots._HELD["other"] == 1
                    tenant_slots.to_request()  # back to no request count at all
                    assert tenant_slots._IN_FLIGHT == {} and "other" not in tenant_slots._HELD
    assert tenant_slots._HELD == {"acme": 64} and tenant_slots._IN_FLIGHT == {}
