"""What a call meets when the rate limiter itself fails, under `ratelimit_on_error`:
`refuse` (the default) answers 503 BACKEND_UNAVAILABLE with reason
`rate_limiter_unavailable`, `admit_interactive` admits a person's own interactive read and
refuses every other call, and `admit` admits every call.

Each call met is counted per (op, outcome) since the process started
(`loom.ratelimit.admitted_on_error`, `loom.ratelimit.refused_on_error`), kept by minute for
`ops.incidents` (an `admission` entry per gate), and logged at WARNING once per gate per
WINDOW_S with the counts since its last line and the error's kind, never its text. An
error that admits nothing (a lost refund, an unread hint) is logged and listed the same way
(`note`). The setting is read on every error, so a change applies to the next one.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from typing import Final

from server.core.errors import BackendUnavailableError
from server.settings import settings

log = logging.getLogger(__name__)

# Where a limiter error is met: the request's early charge, the namespace tier, a route's
# buckets or its org's, an MCP session end, an MCP handshake, and the budget of a refusal's
# hint (which admits nothing either way).
GATES: Final = ("early", "namespace", "route", "route_org", "session_end", "initialize", "hint")
WINDOW_S: Final = 900.0  # not a setting: one log line and one incident entry per gate per window
REFUSED: Final = (
    "the rate limiter failed, and this server refuses calls it cannot count against their "
    "rate limits; retry in a few seconds"
)
REFUSED_RETRY_S: Final = 5  # not a setting: long enough not to hammer a failed shared table
# not a setting: the longest window ops.incidents reads (ops_incidents_window_minutes)
_KEPT_MINUTES: Final = 1440


@dataclass(frozen=True, slots=True)
class GateErrors:
    """One gate's limiter errors within a window, as `ops.incidents` lists them."""

    gate: str
    admitted: int
    refused: int
    mode: str  # ratelimit_on_error now
    last_kind: str  # the latest error's class name
    age_s: float  # seconds since the latest error


@dataclass(slots=True)
class _Gate:
    # minute (monotonic // 60) -> [admitted, refused], the oldest first
    minutes: dict[int, list[int]] = field(default_factory=dict)
    # admitted, refused and noted since the last log line
    unlogged: list[int] = field(default_factory=lambda: [0, 0, 0])
    logged_at: float | None = None
    last_at: float = 0.0
    last_kind: str = ""


_gates: dict[str, _Gate] = {}
_totals: dict[tuple[str, str], int] = {}


def on_limiter_error(gate: str, op_name: str, exc: BaseException, *, person_read: bool) -> None:
    """Admit or refuse a call whose limiter raised: `admit` admits; `admit_interactive`
    admits only `person_read`; `refuse` admits none. A refused call raises
    BackendUnavailableError(REFUSED, reason='rate_limiter_unavailable', retry_after_s=5),
    which no caller catches, so the refusal reaches the transport."""
    mode = str(settings.ratelimit_on_error)
    admitted = mode == "admit" or (mode == "admit_interactive" and person_read)
    outcome = "admitted" if admitted else "refused"
    _totals[(op_name, outcome)] = _totals.get((op_name, outcome), 0) + 1
    _record(gate, op_name, exc, mode, 0 if admitted else 1)
    if not admitted:
        raise BackendUnavailableError(
            REFUSED, reason="rate_limiter_unavailable", retry_after_s=REFUSED_RETRY_S
        )


def note(gate: str, op_name: str, exc: BaseException) -> None:
    """A limiter error that admits nothing (a lost refund, an unread hint): logged and
    listed as `on_limiter_error`'s are, counted in neither outcome."""
    _record(gate, op_name, exc, str(settings.ratelimit_on_error), 2)


def _record(gate: str, op_name: str, exc: BaseException, mode: str, slot: int) -> None:
    """Count one error of the gate in `slot` (0 admitted, 1 refused, 2 noted), and log the
    gate's counts since its last line once WINDOW_S has passed since that line."""
    now = time.monotonic()
    g = _gates.setdefault(gate, _Gate())
    g.last_at, g.last_kind = now, type(exc).__name__
    g.unlogged[slot] += 1
    if slot < 2:
        minute = int(now // 60)
        if minute not in g.minutes:  # once a minute: drop the minutes no window reads
            g.minutes = {m: c for m, c in g.minutes.items() if m > minute - _KEPT_MINUTES}
            g.minutes[minute] = [0, 0]
        g.minutes[minute][slot] += 1
    if g.logged_at is not None and now - g.logged_at < WINDOW_S:
        return
    admitted, refused, noted = g.unlogged
    g.unlogged, g.logged_at = [0, 0, 0], now
    log.warning(
        "rate limiter failed at the %s gate (ratelimit_on_error=%s): %d admitted, %d refused "
        "and %d other error(s) since the last line; latest %s, %s",
        gate,
        mode,
        admitted,
        refused,
        noted,
        op_name,
        g.last_kind,
    )


def totals() -> dict[tuple[str, str], int]:
    """(op, 'admitted' | 'refused') -> calls met since the process started."""
    return dict(_totals)


def status(window_s: float) -> list[GateErrors]:
    """Per gate with an error within `window_s`: the calls it admitted and refused in the
    window, the mode now, the latest error's kind and its age."""
    now = time.monotonic()
    since = int((now - window_s) // 60)
    mode = str(settings.ratelimit_on_error)
    out: list[GateErrors] = []
    for gate, g in _gates.items():
        if now - g.last_at > window_s:
            continue
        counts = [c for m, c in g.minutes.items() if m >= since]
        out.append(
            GateErrors(
                gate,
                sum(c[0] for c in counts),
                sum(c[1] for c in counts),
                mode,
                g.last_kind,
                round(now - g.last_at, 1),
            )
        )
    return out
