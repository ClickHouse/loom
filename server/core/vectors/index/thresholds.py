"""The method thresholds of each vector class: the rows of one scope past which a scan of
it no longer meets the search latency bar.

The scan threshold (`scan_rows`) is that of a codes-first scan of the coded copy, the
exact threshold (`exact_rows`) that of a full-precision one. Clustering an `ivf` copy,
the probe clamp of an `ivf` read and every report of a class against its threshold read
these numbers, so a scope told to move at the threshold is clustered and measured at the
same size. The levels the threshold watch's last pass found are kept here for the
gauges.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Final

from server.core.vectors.index.classes import VectorClass
from server.settings import settings

# Three of the threshold watch's intervals: a watch with no completed pass since reads as
# stale, and a process whose passes stopped completing stops reporting its last levels.
# not a setting: three of the 300-second interval the watch's registry row sets
FRESH_S: Final = 900.0


def setting(cls: VectorClass) -> str:
    """The name of the setting that holds the scan threshold of `cls`."""
    return f"vector_method_threshold_{cls}"


def exact_setting(cls: VectorClass) -> str:
    """The name of the setting that holds the exact-scan threshold of `cls`."""
    return f"vector_method_threshold_exact_{cls}"


def scan_rows(cls: VectorClass) -> int:
    """The scan threshold of `cls`, read at call time: the seven settings are live."""
    match cls:
        case "documents":
            return settings.vector_method_threshold_documents
        case "memory":
            return settings.vector_method_threshold_memory
        case "code":
            return settings.vector_method_threshold_code
        case "conversations":
            return settings.vector_method_threshold_conversations
        case "entities":
            return settings.vector_method_threshold_entities
        case "tracker":
            return settings.vector_method_threshold_tracker
        case "other":
            return settings.vector_method_threshold_other
    raise ValueError(f"unknown vector class {cls!r}")


def exact_rows(cls: VectorClass) -> int:
    """The exact-scan threshold of `cls`, read at call time: the seven settings are live."""
    match cls:
        case "documents":
            return settings.vector_method_threshold_exact_documents
        case "memory":
            return settings.vector_method_threshold_exact_memory
        case "code":
            return settings.vector_method_threshold_exact_code
        case "conversations":
            return settings.vector_method_threshold_exact_conversations
        case "entities":
            return settings.vector_method_threshold_exact_entities
        case "tracker":
            return settings.vector_method_threshold_exact_tracker
        case "other":
            return settings.vector_method_threshold_exact_other
    raise ValueError(f"unknown vector class {cls!r}")


@dataclass(frozen=True)
class Levels:
    """What the threshold watch's last pass in this process found, for the gauges: the
    largest share and the rows by (class, serving method), and the scopes whose graph is
    not helping by class."""

    share: dict[tuple[str, str], float]
    rows: dict[tuple[str, str], int]
    not_helping: dict[str, int]
    at: float = field(default_factory=time.monotonic)


_levels: Levels | None = None


def record_levels(levels: Levels | None) -> None:
    """Keep the levels of this process's last pass; None when its pass stood aside for
    another process's lease, so only the lease holder reports."""
    global _levels
    _levels = levels


def levels() -> Levels | None:
    """The levels of this process's last pass, while it completed one within `FRESH_S`."""
    found = _levels
    return found if found is not None and time.monotonic() - found.at < FRESH_S else None
