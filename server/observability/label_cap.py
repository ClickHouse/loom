"""A bound on metric label values an admin names (a relation, a rule): the first values a
family sees in a process keep their own label, and the rest share `other`, so an admin's
naming never grows a metric's series without bound."""

from __future__ import annotations

import threading
from typing import Final

# not a setting: the distinct admin-named label values of one family in one process
RULE_LABELS_MAX: Final = 64
OTHER: Final = "other"

_seen: dict[str, set[str]] = {}
_lock = threading.Lock()


def capped(family: str, value: str, *, cap: int = RULE_LABELS_MAX) -> str:
    """`value` while the family has seen fewer than `cap` distinct values in this process,
    or a value it has seen; "other" for the rest."""
    with _lock:
        seen = _seen.setdefault(family, set())
        if value in seen:
            return value
        if len(seen) < cap:
            seen.add(value)
            return value
    return OTHER
