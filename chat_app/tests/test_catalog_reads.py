"""A person's catalogue view takes one read of each part of the answer set at a time: a
second caller waits for the read under way, and a part that fails stops the others."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from typing import Any

import pytest
from loom_chat_app.adapters.testing import MemoryPlatform
from loom_chat_app.audience import Directory
from loom_chat_app.catalog import Catalog, CatalogView, Reader
from loom_chat_app.config import ChatAppConfig
from loom_chat_app.loom_client import Asker, LoomFailure

ADA = Reader("workspace-1", "ada", Asker("person", "ada@example.com"))


class Reads:
    """`LoomClient.call` for `knowledge.catalog`: each read waits for `gate`, and a read
    naming `failing` first refuses at once."""

    def __init__(self, failing: str = "") -> None:
        self.failing = failing
        self.gate = asyncio.Event()
        self.started = 0
        self.cancelled = 0

    async def call(self, op: str, body: dict[str, Any], **headers: Any) -> dict[str, Any]:
        self.started += 1
        if self.failing and body["namespaces"][:1] == [self.failing]:
            raise LoomFailure("BACKEND_UNAVAILABLE", status=503)
        try:
            await self.gate.wait()
        except asyncio.CancelledError:
            self.cancelled += 1
            raise
        return {"sources": [{"namespace": "handbook", "name": "Team wiki"}]}


def catalog(cfg: ChatAppConfig, reads: Reads) -> Catalog:
    return Catalog(cfg, reads, Directory(MemoryPlatform(), cfg.audience))  # type: ignore[arg-type]


async def test_two_callers_of_one_person_s_view_share_one_read(
    make_config: Callable[..., ChatAppConfig],
) -> None:
    reads = Reads()
    view = catalog(make_config(), reads)
    both = asyncio.gather(*(view.view(ADA, request_id=f"req-{n}") for n in (1, 2)))
    await asyncio.sleep(0.01)
    reads.gate.set()
    first, second = await both
    assert isinstance(first, CatalogView) and first == second
    assert reads.started == 1


async def test_each_caller_of_a_shared_read_that_fails_logs_it_under_its_own_request(
    make_config: Callable[..., ChatAppConfig], capsys: pytest.CaptureFixture[str]
) -> None:
    reads = Reads(failing="ns-0")
    view = catalog(make_config(loom={"namespaces": ["ns-0"]}), reads)
    both = asyncio.gather(*(view.view(ADA, request_id=f"req-{n}") for n in (1, 2)))
    assert await both == [None, None]
    assert reads.started == 1
    logged = [json.loads(line) for line in capsys.readouterr().err.splitlines()]
    # The second caller's reply names its own request; its line names the read's.
    assert [line for line in logged if line["event"] == "catalog_read_failed"] == [
        {
            "level": "warning",
            "event": "catalog_read_failed",
            "request_id": "req-1",
            "error": "BACKEND_UNAVAILABLE",
        },
        {
            "level": "warning",
            "event": "catalog_read_failed",
            "request_id": "req-2",
            "read_request_id": "req-1",
        },
    ]


async def test_a_read_that_fails_stops_the_others_of_the_view(
    make_config: Callable[..., ChatAppConfig],
) -> None:
    # Twenty-five namespaces past the home one take two reads.
    names = [f"ns-{n}" for n in range(25)]
    reads = Reads(failing="ns-0")
    view = catalog(make_config(loom={"namespaces": names}), reads)
    assert await view.view(ADA, request_id="req-1") is None
    await asyncio.sleep(0)
    assert (reads.started, reads.cancelled) == (2, 1)
