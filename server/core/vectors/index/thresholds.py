"""The scan threshold of each vector class: the rows of one namespace past which a scan
of its coded copy no longer meets the search latency bar.

Clustering an `ivf` copy, the probe clamp of an `ivf` read and every later report of a
class against its threshold read this one number, so a namespace told to move at the
threshold is clustered at the same size.
"""

from __future__ import annotations

from server.core.vectors.index.classes import VectorClass
from server.settings import settings


def setting(cls: VectorClass) -> str:
    """The name of the setting that holds the scan threshold of `cls`."""
    return f"vector_method_threshold_{cls}"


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
