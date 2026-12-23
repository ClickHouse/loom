"""The app's metrics over the OpenTelemetry API, every name under `loom.chat_app.`.

With no meter provider installed the API records nothing.
"""

from __future__ import annotations

from collections.abc import Sequence

from opentelemetry import metrics
from opentelemetry.metrics import Counter, Histogram, _Gauge

_PREFIX = "loom.chat_app."
_meter = metrics.get_meter("loom_chat_app")


def _checked(name: str) -> str:
    if not name.startswith(_PREFIX):
        raise ValueError(f"a chat app metric is named under {_PREFIX}")
    return name


def _by(labels: Sequence[str]) -> str:
    return f"by {', '.join(labels)}" if labels else ""


def counter(name: str, labels: Sequence[str] = ()) -> Counter:
    return _meter.create_counter(_checked(name), description=_by(labels))


def gauge(name: str, labels: Sequence[str] = (), *, unit: str = "1") -> _Gauge:
    return _meter.create_gauge(_checked(name), unit=unit, description=_by(labels))


def histogram(name: str, labels: Sequence[str], buckets: Sequence[float]) -> Histogram:
    return _meter.create_histogram(
        _checked(name), description=_by(labels), explicit_bucket_boundaries_advisory=buckets
    )


# Turns by event: stored, duplicate, posted, failed, requeued, lease_lost.
TURNS = counter("loom.chat_app.turns", ("event",))
# Settled turns by outcome and reason.
ANSWERS = counter("loom.chat_app.answers", ("outcome", "reason"))
# Questions Loom refused because an answer with the same turn key ran or completed.
LOOM_DUPLICATES = counter("loom.chat_app.loom_duplicates", ("reason",))
# Turns that ended on a note telling the asker the team has been told: this counter is
# how the team is told.
MISCONFIGURED_TURNS = counter("loom.chat_app.misconfigured_turns", ("reason",))
# Turns refused for their conversation, their person or a limit, by the app before it
# asked Loom or by Loom for the person, by reason. A question outside a direct
# conversation counts only in `answers`.
REFUSALS = counter("loom.chat_app.refusals", ("reason",))
# Turns Loom had no room for that went back to wait, by Loom's reason.
REQUEUED = counter("loom.chat_app.requeued", ("reason",))
OPEN_TURNS = gauge("loom.chat_app.open_turns", ("state",))
# Turns in `dead`: each needs `chat-app replay` or a look at why it failed.
DEAD_TURNS = gauge("loom.chat_app.dead_turns")
# The answer slots this replica holds.
IN_FLIGHT = gauge("loom.chat_app.in_flight")
# Open turns whose next pass is due: waiting for a slot, or for a replica to pick them.
QUEUED = gauge("loom.chat_app.queued")
# The oldest due open turn's wait since its next attempt was due.
STORE_LAG = gauge("loom.chat_app.store_lag", unit="s")
