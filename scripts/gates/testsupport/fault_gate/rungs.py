"""The hosted rungs the fault gate runs at (`--target hosted --rung <name>`): one row per
rung, holding the load the rung offers and the budgets its run is held to, each figure with
its source.

A rung on a cell sized for its design peak offers that peak, so the backlog after an insert
outage, the commits queued behind a failover, admission contention and the stop time and
lags the gate reports are those of the cell it validates; the local rung's four orgs at
about 20 writes and 20 reads a second would leave such a cell idle. The writes are split
over the write ops in the local rung's proportions (schedule.WRITE_OPS), the searches and
the gets over theirs (schedule.READ_OPS), over orgs that share names as the local four do.
The rung's documents are loaded beforehand by the validation ladder's loader; the gate
seeds its own memories, whose keys I1 reads back.

The oracle's budget and the job timeout come from a timed run of the rung, and the gate
refuses a rung without them, as it refuses a rung with no row.

Pure: no I/O.
"""

from __future__ import annotations

import string
from dataclasses import dataclass

from scripts.gates.testsupport.fault_gate import schedule

# Setup fails unless the owed deliveries stop growing within this long at the offered rate.
STEADY_S = 600.0
# The quiesce bound's floor; a rung adds twice the time its offered write rate takes to
# produce the deliveries owed when the writers stop, since lanes that keep up with that
# rate drain a backlog at least as fast.
QUIESCE_FLOOR_S = 600.0

_PEAK = (
    "a cell's design peak: 1,736 requests a second (docs/operations/cell-administration.md,"
    " 'Size a cell's web tier') at get 0.4, search 0.4, set 0.2 (bench/web_cpu_per_op.py)"
)
_ORGS = "the orgs a cell holds at its design peak, which its web tier is sized for"
_SEEDED = "the gate's own memory.bulk_set preload, the keys I1 reads back"
_TIMED = "a timed run of the rung"


@dataclass(frozen=True)
class Figure:
    value: float
    source: str


@dataclass(frozen=True)
class Rung:
    name: str
    documents: Figure
    seeded: Figure
    orgs: Figure
    searches_per_s: Figure
    gets_per_s: Figure
    writes_per_s: Figure
    # From a timed run of the rung; None until one ran.
    oracle_budget_min: Figure | None = None
    job_timeout_min: Figure | None = None

    def org_names(self) -> tuple[str, ...]:
        """The rung's orgs: the local four first, then more named the same way."""
        return tuple(f"fg-{_letters(i)}" for i in range(int(self.orgs.value)))

    def write_rates(self) -> dict[str, float]:
        return _split(self.writes_per_s.value, schedule.WRITE_OPS)

    def read_rates(self) -> dict[str, float]:
        searches = [(op, w) for op, w in schedule.READ_OPS if op.endswith(".search")]
        gets = [(op, w) for op, w in schedule.READ_OPS if not op.endswith(".search")]
        return {
            **_split(self.searches_per_s.value, tuple(searches)),
            **_split(self.gets_per_s.value, tuple(gets)),
        }

    def quiesce_bound_s(self, owed: int) -> float:
        """The quiesce's bound once the writers stopped with `owed` deliveries owed."""
        return QUIESCE_FLOOR_S + 2.0 * owed / self.writes_per_s.value


class RungRefused(ValueError):
    """The gate cannot run at this rung."""


def _peak(documents: float, ladder: str) -> Rung:
    return Rung(
        name=ladder,
        documents=Figure(documents, f"the validation ladder's {ladder} rung, loaded before"),
        seeded=Figure(100_000, _SEEDED),
        orgs=Figure(500, _ORGS),
        searches_per_s=Figure(694, _PEAK),
        gets_per_s=Figure(694, _PEAK),
        writes_per_s=Figure(347, _PEAK),
    )


RUNGS: dict[str, Rung] = {
    "1e8": _peak(1e8, "1e8"),
    "1e9": _peak(1e9, "1e9"),
}


def rung(name: str, rows: dict[str, Rung] | None = None) -> Rung:
    """The row of rung `name`, refused when there is none or it lacks a timed budget."""
    row = (RUNGS if rows is None else rows).get(name)
    if row is None:
        raise RungRefused(f"rung {name!r} has no row in rungs.py: its load is unknown")
    missing = [
        field for field in ("oracle_budget_min", "job_timeout_min") if getattr(row, field) is None
    ]
    if missing:
        raise RungRefused(f"rung {name!r} has no {' or '.join(missing)}: each comes from {_TIMED}")
    return row


def _split(total: float, table: tuple[tuple[str, int], ...]) -> dict[str, float]:
    weights = sum(w for _, w in table)
    return {op: total * w / weights for op, w in table}


def _letters(i: int) -> str:
    """0 -> a, 25 -> z, 26 -> aa: names the sentinel pattern (oracle.SENTINEL) reads."""
    out = ""
    i += 1
    while i:
        i, r = divmod(i - 1, 26)
        out = string.ascii_lowercase[r] + out
    return out
