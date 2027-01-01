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
        # A caller's read shared with another caller: the request it went out with.
        "read_request_id",
        "error",
        "turns",
        "feedback",
        "prompts",
        "verifiers",
        "latency_ms",
        # Stop and the platform signals a turn clears: who asked, what came of it, and
        # the signal.
        "source",
        "result",
        "mark",
        # Readiness: whether the replica answers, and the names of its failing checks
        # and warnings; a day count.
        "ready",
        "failures",
        "warnings",
        "checks",
        "days",
        # Audiences and owner alerts: an alert's or a background job's kind, a warning's
        # detail.
        "kind",
        "detail",
        # History: the messages a question sent, how many the app cut and whether the
        # thread read stopped before the question, and the counts Loom read and left out.
        "items",
        "cut",
        "truncated",
        "read",
        "left_out",
        # Feedback and delete: the label recorded and where the answer was, never who
        # voted or clicked, or a note.
        "value",
        "conversation_type",
    }
)

Value = str | int | float | list[str] | None


def _write(level: str, event: str, fields: dict[str, Value]) -> None:
    unknown = fields.keys() - FIELDS
    if unknown:
        raise ValueError(f"log fields outside logs.FIELDS: {sorted(unknown)}")
    sys.stderr.write(json.dumps({"level": level, "event": event, **fields}) + "\n")


def info(event: str, **fields: Value) -> None:
    _write("info", event, fields)


def warning(event: str, **fields: Value) -> None:
    _write("warning", event, fields)


def error(event: str, **fields: Value) -> None:
    _write("error", event, fields)
