"""`metrics.install` exports to the collector's /v1/metrics as `service.namespace` loom and
`service.name` the configured one: the job loom/<service_name> the alert rules select."""

from __future__ import annotations

import subprocess
import sys
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import pytest
from loom_chat_app import metrics
from loom_chat_app.config import TelemetryConfig
from opentelemetry.proto.collector.metrics.v1.metrics_service_pb2 import (
    ExportMetricsServiceRequest,
)


class Collector:
    """An OTLP/HTTP collector on a free port, keeping each request's path and body."""

    def __init__(self) -> None:
        self.received: list[tuple[str, bytes]] = []
        received = self.received

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                body = self.rfile.read(int(self.headers["Content-Length"]))
                received.append((self.path, body))
                self.send_response(200)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, format: str, *args: Any) -> None:
                return None

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self._server.server_port}"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join()


@pytest.fixture
def collector() -> Iterator[Collector]:
    running = Collector()
    yield running
    running.stop()


def test_install_exports_under_the_job_the_alert_rules_select(
    collector: Collector, monkeypatch: pytest.MonkeyPatch
) -> None:
    installed: list[Any] = []
    # The test reads the provider install builds; the process's own is left unset.
    monkeypatch.setattr(metrics.metrics, "set_meter_provider", installed.append)
    telemetry = TelemetryConfig(otlp_endpoint=collector.url + "/", service_name="chat-a")
    provider = metrics.install(telemetry)
    assert provider is not None and installed == [provider]
    provider.get_meter("test").create_gauge("loom.chat_app.ready").set(1)
    provider.shutdown()  # exports once more
    [(path, body)] = collector.received
    assert path == "/v1/metrics"
    [exported] = ExportMetricsServiceRequest.FromString(body).resource_metrics
    attributes = {a.key: a.value.string_value for a in exported.resource.attributes}
    assert (attributes["service.namespace"], attributes["service.name"]) == ("loom", "chat-a")
    assert attributes["service.instance.id"]
    assert [m.name for scope in exported.scope_metrics for m in scope.metrics] == [
        "loom.chat_app.ready"
    ]


# The module's instruments, made at import through the API's proxy meter before any
# provider exists, set once `install` set the process's provider.
_EXPORT_AT_EXIT = """
import sys
from loom_chat_app import metrics
from loom_chat_app.config import TelemetryConfig

provider = metrics.install(TelemetryConfig(otlp_endpoint=sys.argv[1]))
metrics.READY.set(1)
metrics.DEAD_TURNS.set(2)
provider.shutdown()
"""


def test_install_exports_the_instruments_made_at_import(collector: Collector) -> None:
    # The API sets a process's provider once, so the install runs in a process of its own.
    subprocess.run([sys.executable, "-c", _EXPORT_AT_EXIT, collector.url], check=True, timeout=60)
    exported = {
        m.name: m
        for _, body in collector.received
        for resource in ExportMetricsServiceRequest.FromString(body).resource_metrics
        for scope in resource.scope_metrics
        for m in scope.metrics
    }
    ready, dead = exported["loom.chat_app.ready"], exported["loom.chat_app.dead_turns"]
    assert [p.as_int for p in ready.gauge.data_points] == [1]
    assert (dead.unit, [p.as_int for p in dead.gauge.data_points]) == ("{turn}", [2])


def test_install_without_an_endpoint_exports_nothing() -> None:
    assert metrics.install(TelemetryConfig()) is None
