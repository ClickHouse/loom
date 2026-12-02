"""The usage-event flusher is process state a test must put back:
`_reset_for_tests` empties the buffer and stops the detached flush
task without touching any client, and the next recorder starts afresh."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from server.memory.store import usage as usage


class _CH:
    def __init__(self) -> None:
        self.inserted: list[tuple[str, list[dict[str, Any]]]] = []

    async def insert(
        self, table: str, rows: list[dict[str, Any]], settings: Any = None, **_: Any
    ) -> None:
        self.inserted.append((table, rows))


@pytest.mark.asyncio
async def test_reset_empties_the_buffer_and_stops_the_flusher(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ch = _CH()
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
    await usage.record_usage_event(memory_id="m1", org="o", namespace="n", event_type="harm")
    assert len(usage._USAGE_BUFFER) == 1
    task = usage._USAGE_FLUSH_TASK
    assert task is not None and not task.done()

    usage._reset_for_tests()
    assert usage._USAGE_BUFFER == [] and usage._USAGE_FLUSH_TASK is None
    assert usage._USAGE_BUFFER_LOCK is None
    # Let the cancelled task unwind: its drain finds an empty buffer.
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert task.cancelled() or task.done()
    await asyncio.sleep(0.7)
    assert ch.inserted == [], "a reset flusher must never write the dropped rows"


@pytest.mark.asyncio
async def test_next_recorder_starts_a_fresh_flusher(monkeypatch: pytest.MonkeyPatch) -> None:
    ch = _CH()
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
    usage._reset_for_tests()
    await usage.record_usage_event(memory_id="m2", org="o", namespace="n", event_type="recall")
    assert usage._USAGE_FLUSH_TASK is not None and not usage._USAGE_FLUSH_TASK.done()
    await usage._flush_usage_buffer_now(background=True)
    assert [r["memory_id"] for _, rows in ch.inserted for r in rows] == ["m2"]
    usage._reset_for_tests()


@pytest.mark.asyncio
async def test_the_flush_loop_tags_its_inserts(monkeypatch: pytest.MonkeyPatch) -> None:
    """The loop is started by whichever request records first, in a detached
    context; its inserts carry the flusher's own tag, not that request's and
    not the `untagged:` fallback."""
    from server.core.ch import current_query_tag, set_query_tag

    tags: list[str] = []

    class _TagCH(_CH):
        async def insert(self, table, rows, settings=None, **_):
            tags.append(current_query_tag())

    monkeypatch.setattr("server.core.ch.get_client", lambda: _TagCH())
    monkeypatch.setattr(usage, "_USAGE_FLUSH_INTERVAL_S", 0.01)
    usage._reset_for_tests()
    set_query_tag("memory.search")
    await usage.record_usage_event(memory_id="m3", org="o", namespace="n", event_type="recall")
    await asyncio.sleep(0.1)
    usage._reset_for_tests()
    assert tags == [usage.USAGE_FLUSH_QUERY_TAG]


@pytest.mark.asyncio
async def test_failed_labels_retry_outside_the_bound_a_request_waits_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A label insert that keeps failing (a table without the label columns) never fills
    the buffer a request flushes: the server's events still flush once per 100, and each
    flush retries the labels."""
    calls: list[tuple[str, int]] = []

    class _LabelsFail(_CH):
        async def insert(self, table, rows, settings=None, **_):
            labels = bool(rows[0]["actor"])
            calls.append(("labels" if labels else "events", len(rows)))
            if labels:
                raise RuntimeError("no such column actor")

    ch = _LabelsFail()
    monkeypatch.setattr(usage, "_ensure_usage_flusher_started", lambda: None)
    usage._reset_for_tests()
    try:
        for _ in range(usage._USAGE_BUFFER_MAX):
            await usage.record_usage_event(
                memory_id="m", org="o", namespace="n", event_type="used", actor="u", ch=ch
            )
        assert calls == [("labels", 100)]
        for _ in range(usage._USAGE_BUFFER_MAX - 1):
            await usage.record_usage_event(
                memory_id="m", org="o", namespace="n", event_type="recall", ch=ch
            )
        assert calls == [("labels", 100)]
        await usage.record_usage_event(
            memory_id="m", org="o", namespace="n", event_type="recall", ch=ch
        )
        assert calls[1:] == [("events", 100), ("labels", 100)]
    finally:
        usage._reset_for_tests()


@pytest.mark.asyncio
async def test_a_drain_waits_for_the_flush_already_sending_its_labels(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The flush loop has taken the buffer and its insert is in flight: a drain started
    then (a retraction about to read) answers only once that insert has landed."""
    sent = asyncio.Event()
    answer = asyncio.Event()

    class _Slow(_CH):
        async def insert(self, table, rows, settings=None, **_):
            sent.set()
            await answer.wait()
            await super().insert(table, rows, settings)

    ch = _Slow()
    monkeypatch.setattr(usage, "_ensure_usage_flusher_started", lambda: None)
    monkeypatch.setattr(usage, "_default_client", lambda: ch)
    usage._reset_for_tests()
    try:
        await usage.record_usage_event(
            memory_id="m", org="o", namespace="n", event_type="used", actor="u", ch=ch
        )
        loop_flush = asyncio.create_task(usage._flush_usage_buffer_now(background=True))
        await sent.wait()
        drain = asyncio.create_task(usage.drain(background=False))
        await asyncio.sleep(0)
        assert not drain.done()
        answer.set()
        assert await drain is True and await loop_flush is True
        assert [len(rows) for _, rows in ch.inserted] == [1]
    finally:
        usage._reset_for_tests()


@pytest.mark.asyncio
async def test_a_full_buffer_flushes_beside_a_flush_already_sending(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The flush loop's insert is in flight: the request whose event fills the buffer
    sends its own batch at once instead of waiting behind it."""
    sent = asyncio.Event()
    answer = asyncio.Event()

    class _Slow(_CH):
        async def insert(self, table, rows, settings=None, **_):
            if not sent.is_set():
                sent.set()
                await answer.wait()
            await super().insert(table, rows, settings)

    ch = _Slow()
    monkeypatch.setattr(usage, "_ensure_usage_flusher_started", lambda: None)
    monkeypatch.setattr(usage, "_default_client", lambda: ch)
    usage._reset_for_tests()
    try:
        await usage.record_usage_event(memory_id="m", org="o", namespace="n", event_type="recall")
        loop_flush = asyncio.create_task(usage._flush_usage_buffer_now(background=True))
        await sent.wait()

        async def fill() -> None:
            for _ in range(usage._USAGE_BUFFER_MAX):
                await usage.record_usage_event(
                    memory_id="m", org="o", namespace="n", event_type="recall", ch=ch
                )

        await asyncio.wait_for(fill(), timeout=5)
        assert not loop_flush.done()
        assert [len(rows) for _, rows in ch.inserted] == [usage._USAGE_BUFFER_MAX]
        answer.set()
        assert await loop_flush is True
        assert [len(rows) for _, rows in ch.inserted] == [usage._USAGE_BUFFER_MAX, 1]
    finally:
        usage._reset_for_tests()
