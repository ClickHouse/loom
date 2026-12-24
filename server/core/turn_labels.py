"""What a coding client says of a turn it ran: its plugin's version, when it recalled and
the arm of its recall holdout, on `cost.record_turns` and in a run's metadata. Every
reader takes a stored or sent value through these functions, never raw."""

from __future__ import annotations

import re
from typing import Any, Final

# When the client recalls memory by itself: on a session's first prompt, on a new topic, on
# every prompt, or never.
RECALL_MODES: Final = ("first", "topic", "on", "off")
RECALL_ARMS: Final = ("on", "holdout")
_VERSION = re.compile(r"[0-9A-Za-z.+-]{1,32}")
# What a cut run metadata keeps of a client's `recall_gate.silent` (`silent_counts`).
_REASON = re.compile(r"[a-z_]{1,32}")
_MAX_REASONS = 16  # not a setting: the cut run metadata's documented shape (runs.md)
_MAX_COUNT = 100_000  # not a setting: the cut run metadata's documented shape (runs.md)


def mode_word(value: Any) -> str:
    """`value` when it is one of `RECALL_MODES`, else ''."""
    return value if value in RECALL_MODES else ""


def arm_word(value: Any) -> str:
    """`value` when it is one of `RECALL_ARMS`, else ''."""
    return value if value in RECALL_ARMS else ""


def plugin_version_text(value: Any) -> str:
    """`value` when it reads as a version, else ''."""
    return value if isinstance(value, str) and _VERSION.fullmatch(value) else ""


def silent_counts(gate: Any) -> dict[str, int]:
    """How often the client stayed silent, by reason, from a run's `recall_gate`: the first
    16 valid ones in the order sent, each reason a name matching `_REASON` and each count a
    whole number from 1 to 100,000. Anything else is left out."""
    silent = gate.get("silent") if isinstance(gate, dict) else None
    if not isinstance(silent, dict):
        return {}
    counts = {
        reason: n
        for reason, n in silent.items()
        # a bool is no number
        if isinstance(reason, str)
        and _REASON.fullmatch(reason)
        and type(n) is int
        and 1 <= n <= _MAX_COUNT
    }
    return dict(list(counts.items())[:_MAX_REASONS])
