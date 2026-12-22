"""One JSON object per line on stderr.

A line carries ids, enums, counts and exception class names only: never message,
question or answer text, the requester's id or an exception's message. A field outside
`FIELDS` is refused, so a new one is chosen here, not at a call site.
"""

from __future__ import annotations

import json
import sys

FIELDS = frozenset(
    {
        "turn_id",
        "state",
        "attempts",
        "reason",
        "outcome",
        "run_id",
        "request_id",
        "error",
        "turns",
        "feedback",
        "latency_ms",
    }
)


def _write(level: str, event: str, fields: dict[str, str | int | float | None]) -> None:
    unknown = fields.keys() - FIELDS
    if unknown:
        raise ValueError(f"log fields outside logs.FIELDS: {sorted(unknown)}")
    sys.stderr.write(json.dumps({"level": level, "event": event, **fields}) + "\n")


def info(event: str, **fields: str | int | float | None) -> None:
    _write("info", event, fields)


def warning(event: str, **fields: str | int | float | None) -> None:
    _write("warning", event, fields)


def error(event: str, **fields: str | int | float | None) -> None:
    _write("error", event, fields)
