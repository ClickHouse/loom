"""What a call meets when the rate limiter itself fails, under `ratelimit_on_error`:
`refuse` (the default) answers 503 BACKEND_UNAVAILABLE with reason
`rate_limiter_unavailable`, `admit_interactive` admits a person's own interactive read and
refuses every other call, and `admit` admits every call.

Each error is counted per (op, outcome) since the process started, once at each gate that
meets it, so a call admitted at one gate and met again at the next counts at both
(`loom.ratelimit.admitted_on_error`, `loom.ratelimit.refused_on_error`); a route served outside
the op dispatcher counts under the op whose buckets it draws. It is kept by
minute for `ops.incidents` (an `admission` entry per gate), and logged at WARNING once per
gate per WINDOW_S with the counts since its last line and the error's kind, never its text. An
error that admits nothing (a lost refund, an unread hint) is logged and listed the same way
(`note`). The setting is read on every error, so a change applies to the next one.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Final, Literal

from server.core.errors import BackendUnavailableError
from server.settings import settings

log = logging.getLogger(__name__)

# Where a limiter error is met: the request's early charge, the namespace tier, a route's
# buckets or its org's, an MCP session end, an MCP handshake, and the budget of a refusal's
# hint (which admits nothing either way).
type Gate = Literal["early", "namespace", "route", "route_org", "session_end", "initialize", "hint"]
# Whether a call is a person's own interactive read (`server.auth.agents.person_read`),
# asked only under `admit_interactive`; None for a call that is none.
type PersonRead = Callable[[], bool] | None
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

    gate: Gate
    admitted: int
    refused: int
    mode: str  # ratelimit_on_error now
    last_kind: str  # the latest error's class name
    age_s: float  # seconds since the latest error


type _Outcome = Literal["admitted", "refused", "noted"]


@dataclass(slots=True)
class _Counts:
    admitted: int = 0
    refused: int = 0
    noted: int = 0  # an error that admits nothing either way (`note`)


@dataclass(slots=True)
class _Gate:
    # minute (monotonic // 60) -> its admitted and refused calls, the oldest first
    minutes: dict[int, _Counts] = field(default_factory=dict)
    unlogged: _Counts = field(default_factory=_Counts)  # since the last log line
    logged_at: float | None = None
    last_at: float = 0.0
    last_kind: str = ""


_gates: dict[Gate, _Gate] = {}
_totals: dict[tuple[str, str], int] = {}


def on_limiter_error(
    gate: Gate,
    op_name: str,
    exc: BaseException,
    *,
    person_read: PersonRead = None,
    label: str = "",
) -> None:
    """Admit or refuse a call whose limiter raised: `admit` admits; `admit_interactive`
    admits only a call `person_read` says is a person's own interactive read; `refuse`
    admits none. The error counts under `op_name`, and the log line names `label` (a route
    served outside the op dispatcher) or the op. A refused call raises
    BackendUnavailableError(REFUSED, reason='rate_limiter_unavailable', retry_after_s=5),
    which the gates let reach the transport."""
    mode = settings.ratelimit_on_error
    admitted = mode == "admit" or (
        mode == "admit_interactive" and person_read is not None and person_read()
    )
    outcome: _Outcome = "admitted" if admitted else "refused"
    _totals[(op_name, outcome)] = _totals.get((op_name, outcome), 0) + 1
    _record(gate, label or op_name, exc, mode, outcome)
    if not admitted:
        raise BackendUnavailableError(
            REFUSED, reason="rate_limiter_unavailable", retry_after_s=REFUSED_RETRY_S
        )


def note(gate: Gate, op_name: str, exc: BaseException) -> None:
    """A limiter error that admits nothing (a lost refund, an unread hint): logged and
    listed as `on_limiter_error`'s are, counted in neither outcome."""
    _record(gate, op_name, exc, settings.ratelimit_on_error, "noted")


def _bump(counts: _Counts, outcome: _Outcome) -> None:
    setattr(counts, outcome, getattr(counts, outcome) + 1)


def _record(gate: Gate, name: str, exc: BaseException, mode: str, outcome: _Outcome) -> None:
    """Count one error of the gate, and log the gate's counts since its last line, naming
    `name` as the latest call, once WINDOW_S has passed since that line."""
    now = time.monotonic()
    g = _gates.setdefault(gate, _Gate())
    g.last_at, g.last_kind = now, type(exc).__name__
    _bump(g.unlogged, outcome)
    if outcome != "noted":
        minute = int(now // 60)
        if minute not in g.minutes:  # once a minute: drop the minutes no window reads
            g.minutes = {m: c for m, c in g.minutes.items() if m > minute - _KEPT_MINUTES}
            g.minutes[minute] = _Counts()
        _bump(g.minutes[minute], outcome)
    if g.logged_at is not None and now - g.logged_at < WINDOW_S:
        return
    counts, g.unlogged, g.logged_at = g.unlogged, _Counts(), now
    log.warning(
        "rate limiter failed at the %s gate (ratelimit_on_error=%s): %d admitted, %d refused "
        "and %d other error(s) since the last line; latest %s, %s",
        gate,
        mode,
        counts.admitted,
        counts.refused,
        counts.noted,
        name,
        g.last_kind,
    )


def totals() -> dict[tuple[str, str], int]:
    """(op, 'admitted' | 'refused') -> errors met since the process started, one per gate."""
    return dict(_totals)


def status(window_s: float) -> list[GateErrors]:
    """Per gate with an error within `window_s`: the calls it admitted and refused in the
    window, the mode now, the latest error's kind and its age."""
    now = time.monotonic()
    since = int((now - window_s) // 60)
    mode = settings.ratelimit_on_error
    out: list[GateErrors] = []
    for gate, g in _gates.items():
        if now - g.last_at > window_s:
            continue
        counts = [c for m, c in g.minutes.items() if m >= since]
        out.append(
            GateErrors(
                gate,
                sum(c.admitted for c in counts),
                sum(c.refused for c in counts),
                mode,
                g.last_kind,
                round(now - g.last_at, 1),
            )
        )
    return out
