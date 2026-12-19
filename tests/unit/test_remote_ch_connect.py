"""The one client builder for another ClickHouse sends `readonly = 2` by default and none
when asked, and fixes no transport setting on the client."""

from __future__ import annotations

from typing import Any

import clickhouse_connect
import pytest

from server.core.remote_ch import connect


@pytest.fixture
def built(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []

    async def get_async_client(**kwargs: Any) -> object:
        calls.append(kwargs)
        return object()

    monkeypatch.setattr(clickhouse_connect, "get_async_client", get_async_client)
    return calls


async def _connect(**kw: Any) -> None:
    await connect(
        "db.example.com",
        address="203.0.113.10",
        port=8443,
        secure=True,
        database="default",
        user="reader",
        password="p",
        client_name="probe",
        send_receive_timeout=10,
        **kw,
    )


async def test_the_default_sends_readonly_2(built: list[dict[str, Any]]) -> None:
    await _connect(query_settings={"max_execution_time": 5})
    assert built[0]["settings"] == {"readonly": 2, "max_execution_time": 5}
    assert built[0]["host"] == "203.0.113.10" and built[0]["server_host_name"] == "db.example.com"
    assert "transport_settings" not in built[0]


async def test_readonly_none_sends_none(built: list[dict[str, Any]]) -> None:
    await _connect(readonly=None)
    assert built[0]["settings"] == {}
    assert "transport_settings" not in built[0]
