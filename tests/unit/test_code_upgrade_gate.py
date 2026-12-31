"""Failure boundaries of the code index upgrade drill."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from scripts.gates import code_upgrade as gate


def test_wrong_store_and_live_mirror_settings_stay_out_of_both_builds(tmp_path, monkeypatch):
    monkeypatch.setenv("LOOM_CH_HOST", "outside")
    monkeypatch.setenv("LOOM_CODE_MIRROR_WARMUP", "true")
    monkeypatch.setenv("LOOM_BACKGROUND_WORKERS", "on")
    for path in (tmp_path, gate.ROOT):
        server = gate.CodeServer("probe", path, 18124, tmp_path)
        env = server.env()
        assert env["LOOM_ENV_FILE"] == ""
        assert env["PYTHONPATH"] == str(path)
        assert env["LOOM_CH_HOST"] == "127.0.0.1" and env["LOOM_CH_PORT"] == "18124"
        assert env["LOOM_CODE_MIRROR_WARMUP"] == "false"
        assert env["LOOM_BACKGROUND_WORKERS"] == "off"
        assert env["LOOM_AUTH_REQUIRED"] == "true"


def test_a_base_that_already_writes_ranges_stops_before_any_seed(monkeypatch):
    old, new = Mock(), Mock()
    monkeypatch.setattr(gate, "columns", lambda port: 2)
    with pytest.raises(AssertionError, match="without migration"):
        gate.exercise(old, new)
    old.worker.assert_not_called()
    new.start.assert_not_called()
    old.stop.assert_called_once()


@pytest.mark.parametrize("status, text", [(503, ""), (403, "src/probe.py")])
def test_a_refusal_that_leaks_the_path_or_a_failed_service_fails_the_gate(
    status, text, monkeypatch
):
    monkeypatch.setattr(gate, "mint", lambda *args, **kwargs: "reader")
    monkeypatch.setattr(gate, "read", lambda *args: None)
    refused = SimpleNamespace(status_code=status, text=text)
    monkeypatch.setattr(gate, "post", lambda *args: refused)
    with pytest.raises(AssertionError):
        gate.revoke(Mock(), Mock())


@pytest.mark.parametrize("failure_at", [0, 1])
def test_a_failed_busy_reader_releases_the_others_and_keeps_its_error(monkeypatch, failure_at):
    import httpx

    barrier = Mock(wraps=gate.Barrier(4, timeout=2))
    monkeypatch.setattr(gate, "Barrier", lambda *args, **kwargs: barrier)
    monkeypatch.setattr(gate, "mint", lambda *args, subject: subject)
    attempts = 0

    def serve(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        reader = request.headers["authorization"]
        if reader == "Bearer sa:reader-2":
            if attempts == failure_at:
                raise httpx.ReadError("reader 2 failed")
            attempts += 1
        name = "neighbor" if reader.endswith("-0") else "run"
        edge = {"path": "src/probe.py", "from_symbol": f"probe::{name}"}
        return httpx.Response(200, json={"edges": [edge]})

    client = httpx.Client
    transport = httpx.MockTransport(serve)
    monkeypatch.setattr(
        gate.httpx, "Client", lambda **kwargs: client(transport=transport, **kwargs)
    )
    with pytest.raises(httpx.ReadError, match="reader 2 failed"):
        gate.contention(Mock(url="http://test"), 2)
    barrier.abort.assert_called_once()
