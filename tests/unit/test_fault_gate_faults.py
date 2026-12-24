"""The fault gate's stop times (scripts/gates/testsupport/fault_gate/faults.py
`stop_times`): each fault's refusals and resumption counted within its own window."""

from __future__ import annotations

from scripts.gates.testsupport.fault_gate.faults import stop_times
from scripts.gates.testsupport.fault_gate.oracle import Write


def _write(n: int, sent: float, status: int) -> Write:
    return Write(
        n, "memory.set", "fg-a", "ns-1", "k-1", sent=sent, answered=sent + 0.5, status=status
    )


def test_stop_times_count_each_fault_within_its_own_window() -> None:
    """A refusal counts for the fault that held when it was sent, a resumption for the
    heal before the next fault opened."""
    marks = [("F1", "open", 10.0), ("F1", "heal", 20.0), ("F2", "open", 30.0), ("F2", "heal", 40.0)]
    writes = [_write(1, 21.0, 200), _write(2, 32.0, 0), _write(3, 41.0, 200)]
    out = stop_times(marks, writes)
    assert out["F1"]["stop_s"] == 0.0 and out["F2"]["stop_s"] == 9.0
    out = stop_times(marks, [_write(1, 12.0, 503), _write(2, 41.0, 200)])
    assert out["F1"] == {"stop_s": 0.0, "5xx": {"503": 1}}
