"""A client built with `require_write_labels` sends an op that stores content only once
`ops.capabilities` reads `write_labels: enforced`. Until then it raises the not-applied
error and sends nothing; `enforced` is kept for the client's life, `pending` for 30 s."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import httpx
import loom.transport
import pytest
from loom import Agent, NotAppliedError
from loom.capabilities import Capabilities
from loom.ops import STORES_CONTENT
from loom.transport import WRITE_LABELS_PENDING_S, WRITE_LABELS_PENDING_TEXT, Transport

SET = {"memory_key": "k", "value": "v", "memory_type": "semantic"}
SET_ANSWER = {"memory_key": "k", "memory_id": "m", "version": 1, "content_sha256": "s"}


class _Server:
    """A fake Loom answering `ops.capabilities` with `write_labels` (None: no such key),
    a `memory.bulk_set` of entries with a row for each, and every other call with
    `SET_ANSWER`, keeping each request's op name."""

    def __init__(self, write_labels: str | None) -> None:
        self.write_labels = write_labels
        self.seen: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        op = request.url.path.rsplit("/", 1)[-1]
        self.seen.append(op)
        if op == "ops.capabilities":
            caps: dict[str, Any] = {"ops": [], "build_commit": "", "schema_version": ""}
            if self.write_labels is not None:
                caps["write_labels"] = self.write_labels
            return httpx.Response(200, json=caps)
        entries = json.loads(request.content).get("entries")
        if op == "memory.bulk_set" and entries is not None:
            return httpx.Response(200, json={"written": [{"version": 1} for _ in entries]})
        return httpx.Response(200, json=SET_ANSWER)


def _transport(server: _Server, *, require: bool = True) -> Transport:
    t = Transport(
        "http://loom.test", retry={"max_attempts": 1}, pacing=False, require_write_labels=require
    )
    t._client._transport = httpx.MockTransport(server)
    return t


async def _send(t: Transport, op: str = "memory.set") -> dict[str, Any]:
    return await t.post(f"/v1/{op}", dict(SET))


@pytest.mark.parametrize("answer", ["pending", None, "unknown"])
def test_a_write_is_refused_unsent_while_labels_are_not_enforced(answer: str | None) -> None:
    """Fails when a client that requires labelled writes sends `memory.set` to a server
    that stores it unlabelled, or answers anything but the not-applied error: a server
    that answers no `write_labels` key, or another value, reads as `pending`."""
    server = _Server(answer)

    async def run() -> NotAppliedError:
        t = _transport(server)
        try:
            with pytest.raises(NotAppliedError) as raised:
                await _send(t)
            return raised.value
        finally:
            await t.close()

    err = asyncio.run(run())
    assert (err.fields, err.stored, str(err)) == (
        ("write_labels",),
        False,
        f"memory.set: {WRITE_LABELS_PENDING_TEXT}",
    )
    assert (err.category, err.retryable) == ("dependency", True)
    assert server.seen == ["ops.capabilities"]


def test_an_enforced_server_is_sent_every_write_after_one_read() -> None:
    """Fails when an enforced answer is not kept for the client's life: each write would
    read `ops.capabilities` again."""
    server = _Server("enforced")

    async def run() -> list[dict[str, Any]]:
        t = _transport(server)
        try:
            return [await _send(t, op) for op in sorted(STORES_CONTENT)]
        finally:
            await t.close()

    assert asyncio.run(run()) == [SET_ANSWER] * len(STORES_CONTENT)
    assert server.seen == ["ops.capabilities", *sorted(STORES_CONTENT)]


def test_a_pending_answer_is_read_again_once_it_lapses(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when `pending` is kept past 30 s (a finished rollout would refuse every write)
    or read again sooner (each write would cost a capabilities read)."""
    now = [1000.0]
    monkeypatch.setattr(loom.transport.time, "monotonic", lambda: now[0])
    server = _Server("pending")

    async def run() -> None:
        t = _transport(server)
        try:
            for _ in range(2):
                with pytest.raises(NotAppliedError):
                    await _send(t)
            now[0] += WRITE_LABELS_PENDING_S
            server.write_labels = "enforced"
            assert await _send(t) == SET_ANSWER
        finally:
            await t.close()

    asyncio.run(run())
    assert server.seen == ["ops.capabilities", "ops.capabilities", "memory.set"]


@pytest.mark.parametrize(("require", "op"), [(False, "memory.set"), (True, "memory.get")])
def test_no_capabilities_read_without_the_option_or_for_an_op_that_stores_none(
    require: bool, op: str
) -> None:
    """Fails when a client without the option, or a call of an op that stores no content,
    reads `ops.capabilities` or is refused."""
    server = _Server("pending")

    async def run() -> dict[str, Any]:
        t = _transport(server, require=require)
        try:
            return await _send(t, op)
        finally:
            await t.close()

    assert asyncio.run(run()) == SET_ANSWER
    assert server.seen == [op]


def test_the_stored_content_ops_are_the_registrys() -> None:
    """Fails when the generated table drifts from the ops the server labels."""
    from server.operations.registry import ALL_OPERATIONS

    assert {op.name for op in ALL_OPERATIONS if op.stores_content} == STORES_CONTENT


@pytest.mark.parametrize(
    ("answer", "expected"),
    [
        ({"write_labels": "enforced"}, "enforced"),
        ({"write_labels": "pending"}, "pending"),
        ({}, "pending"),
    ],
)
def test_capabilities_read_write_labels(answer: dict[str, Any], expected: str) -> None:
    """Fails when `Capabilities.write_labels` reads a missing key as anything but pending."""
    assert Capabilities.from_response(answer, None).write_labels == expected


def test_an_agent_that_requires_labels_sends_each_set_alone() -> None:
    """Fails when a burst of sets from such a client is coalesced into `memory.bulk_set`,
    which stores its rows unlabelled, or when an agent drops the option."""
    server = _Server("enforced")

    async def run() -> None:
        agent = Agent(
            "acme",
            "team",
            "bot",
            base_url="http://loom.test",
            api_key="k",
            pacing=False,
            require_write_labels=True,
        )
        agent.transport._client._transport = httpx.MockTransport(server)
        try:
            assert agent.transport.require_write_labels
            await agent.memory.set("k", "v")
            # A burst a client without the option gathers into one `memory.bulk_set`.
            await asyncio.gather(*(agent.memory.set(f"k{i}", "v") for i in range(4)))
        finally:
            await agent.close()

    asyncio.run(run())
    assert server.seen == ["ops.capabilities", *["memory.set"] * 5]
