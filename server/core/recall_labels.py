"""What a hook declares about the recall it makes: the trigger that started it and what
caused it. Both are labels on the call's ledger row and grant nothing."""

from __future__ import annotations

from typing import Any, Final

# What starts a recall. A caller cannot declare another word: a reader derives what a call
# with none was.
RECALL_TRIGGERS: Final = (
    "session_start",
    "first_prompt",
    "prompt",
    "topic",
    "error",
    "file",
    "subagent",
    "compaction",
)
# The characters a stored cause keeps: a program and its subcommand, or the end of a path.
CAUSE_CHARS: Final = 80
# A longer declared cause is dropped unread.
# not a setting: cost-and-usage.md states the number for every client's hook
_CAUSE_READ_MAX: Final = 1024


def trigger_word(value: Any) -> str:
    """`value` when it is one of `RECALL_TRIGGERS`, else ''."""
    return value if isinstance(value, str) and value in RECALL_TRIGGERS else ""


def cause_text(value: Any) -> str:
    """`value` as one line of printable text, cut to `CAUSE_CHARS`; '' for anything else."""
    if not isinstance(value, str) or len(value) > _CAUSE_READ_MAX:
        return ""
    printable = "".join(c if c.isprintable() else " " for c in value)
    return " ".join(printable.split())[:CAUSE_CHARS]
