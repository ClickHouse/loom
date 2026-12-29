"""The app's metrics over the OpenTelemetry API, every name under `loom.chat_app.`.

`install` exports them over OTLP/HTTP when `telemetry.otlp_endpoint` names a collector;
without it the API records nothing. Prometheus's OTLP receiver stores the series under
the job `loom/<telemetry.service_name>`, one instance per process.
"""

from __future__ import annotations

import os
import socket
from collections.abc import Sequence

from opentelemetry import metrics
from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter
from opentelemetry.metrics import Counter, Histogram, _Gauge
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader
from opentelemetry.sdk.resources import Resource

from loom_chat_app.config import TelemetryConfig

_PREFIX = "loom.chat_app."
_meter = metrics.get_meter("loom_chat_app")


def install(telemetry: TelemetryConfig) -> MeterProvider | None:
    """Export every instrument to `telemetry.otlp_endpoint` each `export_interval_s`;
    None, exporting nothing, when no endpoint is set. The caller shuts the provider down
    at exit, which exports once more."""
    if not telemetry.otlp_endpoint:
        return None
    exporter = OTLPMetricExporter(endpoint=telemetry.otlp_endpoint + "/v1/metrics")
    reader = PeriodicExportingMetricReader(
        exporter, export_interval_millis=telemetry.export_interval_s * 1000
    )
    resource = Resource.create(
        {
            "service.namespace": "loom",
            "service.name": telemetry.service_name,
            "service.instance.id": f"{socket.gethostname()}:{os.getpid()}",
        }
    )
    provider = MeterProvider(resource=resource, metric_readers=[reader])
    metrics.set_meter_provider(provider)
    return provider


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


def histogram(
    name: str, labels: Sequence[str], buckets: Sequence[float], *, unit: str = "1"
) -> Histogram:
    return _meter.create_histogram(
        _checked(name),
        unit=unit,
        description=_by(labels),
        explicit_bucket_boundaries_advisory=buckets,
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
# asked Loom or by Loom for the person, by reason.
REFUSALS = counter("loom.chat_app.refusals", ("reason",))
# Turns Loom had no room for that went back to wait, by Loom's reason.
REQUEUED = counter("loom.chat_app.requeued", ("reason",))
OPEN_TURNS = gauge("loom.chat_app.open_turns", ("state",))
# Turns in `dead`: each needs `chat-app replay` or a look at why it failed. Exported as
# loom_chat_app_dead_turns, which LoomChatAppDeadLetters reads.
DEAD_TURNS = gauge("loom.chat_app.dead_turns", unit="{turn}")
# The answer slots this replica holds.
IN_FLIGHT = gauge("loom.chat_app.in_flight")
# Open turns whose next pass is due: waiting for a slot, or for a replica to pick them.
QUEUED = gauge("loom.chat_app.queued")
# The oldest due open turn's wait since its next attempt was due.
STORE_LAG = gauge("loom.chat_app.store_lag", unit="s")
# 1 while every readiness check passes, else 0: questions get the unavailable note.
READY = gauge("loom.chat_app.ready", unit="{state}")
# 1 for each readiness check failing at the last pass, 0 for each passing one, so a
# cleared check reads 0; LoomChatAppNotReady reads it.
NOT_READY = gauge("loom.chat_app.not_ready", ("check",), unit="{check}")
# Readiness failures by check, one per failing check and pass.
READINESS_FAILURES = counter("loom.chat_app.readiness_failures", ("check",))
# Days until the app's token ends, at the last readiness pass.
TOKEN_DAYS_LEFT = gauge("loom.chat_app.token_days_left", unit="d")
# 1 for each readiness warning active at the last pass, 0 for each cleared one.
READINESS_WARNINGS = gauge("loom.chat_app.readiness_warnings", ("warning",), unit="{warning}")
# Full workspace members outside each group an audience names, as the answers count them:
# 1 while the group is unchecked.
AUDIENCE_GROUP_OUTSIDE = gauge(
    "loom.chat_app.audience_group_outside_members", ("group",), unit="{person}"
)
# Answered turns in a conversation `audience.map` lists, answered under another rule: the
# conversation is public, or its membership check failed.
AUDIENCE_MAP_FALLBACK = counter("loom.chat_app.audience_map_fallback")
# Answers refused because Loom did not echo the audience asked for, or read a namespace
# outside the answer set.
AUDIENCE_MISMATCH = counter("loom.chat_app.audience_mismatch")
# Notes telling the asker that sources they may read were left out for the audience.
WITHHELD_NOTES = counter("loom.chat_app.withheld_notes")
# Answers whose conversation, read again just before the post, no longer took an answer
# read for their audience: sent to the asker alone, or not posted for an automation.
DESTINATION_CHANGED = counter("loom.chat_app.destination_changed")
# Seconds from a question's intake until its start mark is placed, by where it was asked:
# im_thread, im_top, public or private.
FIRST_SIGNAL = histogram(
    "loom.chat_app.first_signal", ("surface",), (0.25, 0.5, 1, 2, 3, 5, 10), unit="s"
)
# Stops by source (button, platform) and result: stopped; refused, a click by someone
# other than the asker; ended, no open turn for the Stop to stop, or an answer already
# posting.
STOPS = counter("loom.chat_app.stops", ("source", "result"))
# Progress updates dropped: the platform refused one, or asked the app to wait.
PROGRESS_UPDATES_DROPPED = counter("loom.chat_app.progress_updates_dropped")
# Ended turns the sweep visited, by result: settled, retry, or abandoned with a signal
# left on the platform.
UNSETTLED_MARKS = counter("loom.chat_app.unsettled_marks", ("result",))
# The thread messages each question sent before it.
HISTORY_SENT = histogram(
    "loom.chat_app.history_messages_sent", (), (0, 1, 5, 10, 20, 50), unit="{message}"
)
# History messages cut to Loom's bound on one message.
HISTORY_CUT = counter("loom.chat_app.history_messages_cut")
# Messages past `threads.dm_message_cap` in a thread of a direct conversation, given the
# cap note in place of an answer.
DM_CAP = counter("loom.chat_app.dm_cap")
# Questions told they wait for the asker's earlier answer in the thread.
QUEUED_NOTES = counter("loom.chat_app.queued_notes")
# Answers cut to fit the messages one answer may take (answer_cut), and blocks a
# platform's renderer cut to its limit (block_cut).
RENDERER_OMISSIONS = counter("loom.chat_app.renderer_omissions", ("kind",))
# Home views by result: published (the sources, or that there are none), refused (the
# person may not use the app), unavailable (the replica is not ready) or failed (Loom or
# the platform did not answer).
HOME_VIEWS = counter("loom.chat_app.home_views", ("result",))
# Votes on answers, recorded in Loom or kept as a fallback row, by value: correct,
# unsure, wrong or partly_correct. No label names a voter, a run or a note.
ANSWER_FEEDBACK = counter("loom.chat_app.answer_feedback", ("value",))
# Clicks on an answer's Delete, by result: deleted, refused or failed.
DELETIONS = counter("loom.chat_app.deletions", ("result",))
# Charts posted as their rows, by reason: off, spec, series, values, render, timeout or
# upload.
CHART_FALLBACKS = counter("loom.chat_app.chart_fallbacks", ("reason",))
# Direct-message turns of a person, by how the answer read: delegated, under the asker's
# own token; consent_needed, acting for them while they have not consented; unavailable,
# acting for them as the exchange or the store failed; not_ready, acting for them while
# readiness finds delegation not ready.
DELEGATION = counter("loom.chat_app.delegation", ("outcome",))
# Lines sent to an asker alone after an answer, by kind: consent, renewal or connect. A
# line the interval held back is not counted.
PRIVATE_LINES = counter("loom.chat_app.private_lines", ("kind",))
