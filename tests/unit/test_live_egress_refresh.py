"""Every process reads the hosts of each org's live sources whose spec is approved into
the outbound host check: a read replaces them, a failed read keeps the last ones, and the
loop tags its statements."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

import pytest

from server.core import hosts
from server.core.ch import current_query_tag
from server.live.app import egress_hosts, registrations


@pytest.fixture(autouse=True)
def _no_hosts_read(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(hosts, "_registered", {})


async def test_a_read_installs_what_the_store_holds(monkeypatch: pytest.MonkeyPatch) -> None:
    held = {"acme": frozenset({"db.example.com", "db2.example.com"})}
    clients: list[Any] = []

    async def approved_hosts(ch: Any = None) -> dict[str, frozenset[str]]:
        clients.append(ch)
        return held

    monkeypatch.setattr(registrations, "approved_hosts", approved_hosts)
    client = object()
    await egress_hosts.refresh(client)
    assert hosts._registered == held and clients == [client]


async def test_a_failed_read_keeps_the_last_hosts_and_logs_its_error_type(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    hosts.set_registered_hosts({"acme": ["db.example.com"]})

    async def approved_hosts(ch: Any = None) -> dict[str, frozenset[str]]:
        raise ConnectionError("db.example.com:8443 refused the connection")

    monkeypatch.setattr(registrations, "approved_hosts", approved_hosts)
    with caplog.at_level(logging.WARNING, logger=egress_hosts.__name__):
        await egress_hosts.refresh()
    assert hosts._registered == {"acme": frozenset({"db.example.com"})}
    assert [r.getMessage() for r in caplog.records] == [
        "live: the approved hosts were not read: ConnectionError"
    ]


async def test_the_loop_reads_at_once_and_again_under_its_tag(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tags: list[str] = []
    second = asyncio.Event()

    async def approved_hosts(ch: Any = None) -> dict[str, frozenset[str]]:
        tags.append(current_query_tag())
        if len(tags) == 2:
            second.set()
        return {}

    monkeypatch.setattr(registrations, "approved_hosts", approved_hosts)
    monkeypatch.setattr(egress_hosts, "REFRESH_S", 0.01)
    task = egress_hosts.start_refresher(object())
    try:
        await asyncio.wait_for(second.wait(), 5)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    assert tags[:2] == ["live.egress_hosts_refresh"] * 2
