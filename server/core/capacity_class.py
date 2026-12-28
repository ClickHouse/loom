"""The search bounds each vector class is sized to: the p95 latency and the CPU time one
search of a scope may take at its method threshold.

The threshold report projects a scope's latency and CPU from its share of its method
threshold, linearly from these bounds: a scope at its threshold is projected at them.
"""

from __future__ import annotations

from collections.abc import Mapping
from types import MappingProxyType
from typing import Final, NamedTuple

from server.core.vectors.index.classes import VectorClass


class Target(NamedTuple):
    """One search's bounds at the method threshold."""

    p95_ms: float
    cpu_s: float


TARGETS: Final[Mapping[VectorClass, Target]] = MappingProxyType(
    {
        "documents": Target(p95_ms=250.0, cpu_s=1.0),
        "memory": Target(p95_ms=250.0, cpu_s=0.5),
        "code": Target(p95_ms=250.0, cpu_s=1.0),
        "conversations": Target(p95_ms=250.0, cpu_s=0.5),
        "entities": Target(p95_ms=250.0, cpu_s=0.5),
        "tracker": Target(p95_ms=250.0, cpu_s=0.5),
        "other": Target(p95_ms=250.0, cpu_s=0.5),
    }
)
# The write-time conflict check's p95 bound, in milliseconds: a memory scope whose
# conflict check's wall time passes it reads past its threshold.
# not a setting: the capacity class's target, which the report's words name as 200 ms
CONFLICT_P95_MS: Final = 200.0
