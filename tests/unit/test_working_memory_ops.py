"""Unit tests for working_memory.* handlers."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import HTTPException

from server.core import lease_writes, request_work
from server.core.ch import sequential_reads_active
from server.core.errors import BackendUnavailableError
from server.memory.api.models_working_memory import (
    DEFAULT_CHAR_LIMIT,
    WorkingMemoryAppendInput,
    WorkingMemoryDeleteInput,
    WorkingMemoryRenderInput,
    WorkingMemoryReplaceInput,
    WorkingMemorySetInput,
)
from server.memory.app import working_memory as wm_handlers
from server.memory.domain.labels import LabelSet
from server.settings import settings
from server.transport._common import _busy_lease
from tests.unit.clock_fake import ManualClock, idle_time

# The label of a write that read nothing restricted.
UNLABELLED = LabelSet((), (), "person", "person")

# Taken before the autouse `memory_insert_keeper` fixture replaces it with a zero wait.
_SETTING_WAIT = wm_handlers._admission_wait_s


class StubCH:
    """`block_rows` answers the reads of one block's rows under both its names, in order;
    `query_all_returns` every other read."""

    def __init__(self) -> None:
        self.block_rows: list[list[dict[str, Any]]] = []
        self.query_all_returns: list[list[dict[str, Any]]] = []
        self.block_reads: list[tuple[str, dict[str, Any]]] = []
        self.query_all_calls: list[tuple[str, dict[str, Any]]] = []
        self.insert_calls: list[tuple[str, list[dict[str, Any]]]] = []
        self.insert_raises: BaseException | None = None
        self.events: list[tuple[Any, ...]] = []

    async def query_all(self, sql: str, params: dict[str, Any] | None = None):
        if "{names:Array(String)}" in sql:
            self.block_reads.append((sql, params or {}))
            self.events.append(("read", sequential_reads_active(), "tombstoned_at IS NULL" in sql))
            return self.block_rows.pop(0) if self.block_rows else []
        self.query_all_calls.append((sql, params or {}))
        return self.query_all_returns.pop(0) if self.query_all_returns else []

    async def insert(self, table: str, rows: list[dict[str, Any]]):
        self.events.append(("insert", rows[0]))
        if self.insert_raises is not None:
            raise self.insert_raises
        self.insert_calls.append((table, rows))


def _patch_ch(monkeypatch: pytest.MonkeyPatch, ch: StubCH) -> None:
    monkeypatch.setattr(wm_handlers, "get_client", lambda: ch)


def _set_input(**overrides: Any) -> WorkingMemorySetInput:
    data = {
        "org": "o",
        "namespace": "n",
        "agent": "agent-a",
        "user_id": "u",
        "session_id": "s",
        "run_id": "r",
        "block_key": "scratchpad",
        "content": "current task state",
    }
    data.update(overrides)
    return WorkingMemorySetInput(**data)


@pytest.mark.asyncio
async def test_working_memory_set_inserts_table_row_identity(monkeypatch) -> None:
    ch = StubCH()
    _patch_ch(monkeypatch, ch)

    out = await wm_handlers.handle_working_memory_set(_set_input(char_limit=512), label=UNLABELLED)

    assert out.block_key == "scratchpad"
    assert out.char_limit == 512
    table, rows = ch.insert_calls[0]
    row = rows[0]
    assert table == "loom.working_memory"
    assert row["namespace"] == "n"
    assert row["user_id"] == "u"
    assert row["run_id"] == "r"
    assert row["content"] == "current task state"
    assert "ns" not in row
    assert "uid" not in row


@pytest.mark.asyncio
async def test_working_memory_append_preserves_existing_char_limit(monkeypatch) -> None:
    ch = StubCH()
    ch.block_rows.append(
        [
            {
                "namespace": "n",
                "block_key": "scratchpad",
                "content": "one",
                "char_limit": 64,
                "version": 1,
                "updated_at": None,
            }
        ]
    )
    _patch_ch(monkeypatch, ch)

    out = await wm_handlers.handle_working_memory_append(
        WorkingMemoryAppendInput(
            org="o",
            namespace="n",
            agent="agent-a",
            user_id="u",
            session_id="s",
            run_id="r",
            block_key="scratchpad",
            addition="two",
        ),
        label=UNLABELLED,
    )

    assert out.value_length == len("one\ntwo")
    # The pressure number rides every mutation: 7 of 64 chars used.
    assert out.fill_ratio == round(7 / 64, 3)
    row = ch.insert_calls[0][1][0]
    assert row["content"] == "one\ntwo"
    assert row["char_limit"] == 64


@pytest.mark.asyncio
async def test_working_memory_get_reports_fill_ratio(monkeypatch) -> None:
    """A caller sees the block filling before the 422 at char_limit."""
    ch = StubCH()
    ch.block_rows.append(
        [
            {
                "namespace": "n",
                "block_key": "scratchpad",
                "content": "x" * 3000,
                "char_limit": 4096,
                "version": 1,
                "updated_at": None,
            }
        ]
    )
    _patch_ch(monkeypatch, ch)
    from server.memory.api.models_working_memory import WorkingMemoryGetInput

    out = await wm_handlers.handle_working_memory_get(
        WorkingMemoryGetInput(
            org="o",
            namespace="n",
            agent="agent-a",
            user_id="u",
            session_id="s",
            run_id="r",
            block_key="scratchpad",
        )
    )
    assert out.found and out.fill_ratio == round(3000 / 4096, 3)
    assert wm_handlers.fill_ratio(10, 0) == 0.0


@pytest.mark.asyncio
async def test_working_memory_append_missing_block_creates_it(monkeypatch) -> None:
    ch = StubCH()
    ch.block_rows.append([])
    _patch_ch(monkeypatch, ch)

    await wm_handlers.handle_working_memory_append(
        WorkingMemoryAppendInput(
            org="o",
            namespace="n",
            agent="agent-a",
            user_id="u",
            session_id="s",
            run_id="r",
            addition="first",
        ),
        label=UNLABELLED,
    )

    row = ch.insert_calls[0][1][0]
    assert row["block_key"] == "scratchpad"
    assert row["content"] == "first"
    assert row["char_limit"] == DEFAULT_CHAR_LIMIT


@pytest.mark.asyncio
async def test_working_memory_replace_missing_substring_returns_422(monkeypatch) -> None:
    ch = StubCH()
    ch.block_rows.append(
        [
            {
                "namespace": "n",
                "block_key": "scratchpad",
                "content": "seed",
                "char_limit": DEFAULT_CHAR_LIMIT,
                "version": 1,
                "updated_at": None,
            }
        ]
    )
    _patch_ch(monkeypatch, ch)

    with pytest.raises(HTTPException) as excinfo:
        await wm_handlers.handle_working_memory_replace(
            WorkingMemoryReplaceInput(
                org="o",
                namespace="n",
                agent="agent-a",
                user_id="u",
                session_id="s",
                old="absent",
                new="new",
            ),
            label=UNLABELLED,
        )

    assert excinfo.value.status_code == 422
    assert ch.insert_calls == []


@pytest.mark.asyncio
async def test_working_memory_render_filters_and_escapes_xml(monkeypatch) -> None:
    ch = StubCH()
    ch.query_all_returns.append(
        [
            {
                "namespace": "n",
                "block_key": 'plan"',
                "content": "A & B < C",
                "char_limit": DEFAULT_CHAR_LIMIT,
                "version": 1,
                "updated_at": None,
            }
        ]
    )
    _patch_ch(monkeypatch, ch)

    out = await wm_handlers.handle_working_memory_render(
        WorkingMemoryRenderInput(
            org="o",
            namespace="n",
            agent="agent-a",
            user_id="u",
            session_id="s",
            block_keys=["plan"],
        )
    )

    sql, params = ch.query_all_calls[0]
    assert "block_key IN {keys:Array(String)}" in sql
    assert params["keys"] == ["plan"]
    assert 'block="plan&quot;"' in out.rendered
    assert "A &amp; B &lt; C" in out.rendered
    assert out.block_count == 1
    assert out.total_chars == len("A & B < C")


@pytest.mark.asyncio
async def test_working_memory_delete_writes_tombstone_row(monkeypatch) -> None:
    ch = StubCH()
    ch.block_rows.append(
        [
            {
                "namespace": "n",
                "block_key": "scratchpad",
                "content": "done",
                "char_limit": DEFAULT_CHAR_LIMIT,
                "version": 1,
                "updated_at": None,
            }
        ]
    )
    _patch_ch(monkeypatch, ch)

    out = await wm_handlers.handle_working_memory_delete(
        WorkingMemoryDeleteInput(
            org="o",
            namespace="n",
            agent="agent-a",
            user_id="u",
            session_id="s",
        )
    )

    assert out.deleted is True
    row = ch.insert_calls[0][1][0]
    assert row["tombstoned_at"] is not None
    assert row["content"] == "done"


def test_working_memory_input_allows_full_server_cap() -> None:
    inp = _set_input(content="x" * 5000, char_limit=5000)
    assert len(inp.content) == 5000
    assert inp.char_limit == 5000


# ---- one writer of a block at a time ----

_IDENTITY = {
    "org": "o",
    "namespace": "n",
    "agent": "agent-a",
    "user_id": "u",
    "session_id": "s",
    "run_id": "r",
    "block_key": "scratchpad",
}
_KEY = ["o", "n", "agent-a", "u", "s", "r", "scratchpad"]
_DIGEST = hashlib.sha256(json.dumps(_KEY, separators=(",", ":")).encode()).hexdigest()
_LEASE = f"working_memory/{_DIGEST}/0"
_FENCE = _DIGEST[:8] + "/0"


def _head(version: int = 1, *, content: str = "old", tombstoned: bool = False) -> dict[str, Any]:
    return {
        "namespace": "n",
        "block_key": "scratchpad",
        "content": content,
        "char_limit": DEFAULT_CHAR_LIMIT,
        "version": version,
        "created_at": "first-write",
        "updated_at": None,
        "tombstoned_at": "deleted" if tombstoned else None,
    }


def _record_lease(monkeypatch: pytest.MonkeyPatch, ch: StubCH) -> None:
    """Replaces the block lease with one that records into `ch.events`."""

    @asynccontextmanager
    async def fenced_many(names: list[str], *, ch: Any = None, wait_s: float = 0.0):
        (name,) = names
        events.append(("take", name, wait_s))
        try:
            yield lambda value: events.append(("uncertain", value))
        finally:
            events.append(("release",))

    events = ch.events
    monkeypatch.setattr(lease_writes, "fenced_many", fenced_many)


def _call(op: str) -> Any:
    if op == "set":
        return wm_handlers.handle_working_memory_set(_set_input(content="new"), label=UNLABELLED)
    if op == "append":
        return wm_handlers.handle_working_memory_append(
            WorkingMemoryAppendInput(**_IDENTITY, addition="more"), label=UNLABELLED
        )
    if op == "replace":
        return wm_handlers.handle_working_memory_replace(
            WorkingMemoryReplaceInput(**_IDENTITY, old="old", new="new"), label=UNLABELLED
        )
    return wm_handlers.handle_working_memory_delete(WorkingMemoryDeleteInput(**_IDENTITY))


_OPS = ["set", "append", "replace", "delete"]


@pytest.mark.parametrize("fails", [False, True])
@pytest.mark.parametrize("op", _OPS)
async def test_a_block_write_is_accepted_once_its_insert_returns(monkeypatch, op, fails) -> None:
    """loom.write_trace's acceptance: stamped when the insert returns, never for a send that
    failed."""
    ch = StubCH()
    ch.block_rows.append([_head()])
    ch.insert_raises = RuntimeError("send failed") if fails else None
    _patch_ch(monkeypatch, ch)
    _record_lease(monkeypatch, ch)
    with request_work.http_owner({}):
        bag = request_work.begin()
        if fails:
            with pytest.raises(BackendUnavailableError):
                await _call(op)
        else:
            await _call(op)
    assert (bag.accepted_at is None) is fails
    assert {"working_memory.head", "working_memory.insert"} <= set(bag.span_ms)


@pytest.mark.parametrize("op", _OPS)
async def test_each_block_write_reads_its_top_row_inside_the_block_lease(monkeypatch, op) -> None:
    ch = StubCH()
    ch.block_rows.append([_head()])
    _patch_ch(monkeypatch, ch)
    _record_lease(monkeypatch, ch)
    monkeypatch.setattr(wm_handlers, "_admission_wait_s", _SETTING_WAIT)
    monkeypatch.setattr(settings, "working_memory_lease_wait_s", 0.75)

    await _call(op)

    assert lease_writes.fence_id(_LEASE) == _FENCE
    row = ch.insert_calls[0][1][0]
    assert ch.events == [
        ("take", _LEASE, 0.75),
        ("read", True, False),
        ("uncertain", True),
        ("insert", row),
        ("uncertain", False),
        ("release",),
    ]
    assert row["created_at"] == "first-write"


async def test_a_write_over_a_tombstone_stamps_above_it(monkeypatch) -> None:
    top = _head(10**19, tombstoned=True)
    ch = StubCH()
    _patch_ch(monkeypatch, ch)
    _record_lease(monkeypatch, ch)

    ch.block_rows.append([top])
    await _call("append")
    (row,) = ch.insert_calls[0][1]
    assert row["content"] == "more" and row["char_limit"] == DEFAULT_CHAR_LIMIT
    assert row["version"] >= 10**19 + 2
    assert row["created_at"] == row["updated_at"]

    ch.insert_calls.clear()
    ch.block_rows.append([top])
    with pytest.raises(HTTPException) as missing:
        await _call("replace")
    assert missing.value.status_code == 404

    ch.block_rows.append([top])
    out = await _call("delete")
    assert out.deleted is False
    assert ch.insert_calls == []
    assert ch.events.count(("release",)) == 3


@pytest.mark.parametrize("op", _OPS)
async def test_a_write_over_a_head_from_a_clock_ahead_stamps_two_above(monkeypatch, op) -> None:
    ch = StubCH()
    ch.block_rows.append([_head(10**19)])
    _patch_ch(monkeypatch, ch)
    _record_lease(monkeypatch, ch)

    await _call(op)

    assert ch.insert_calls[0][1][0]["version"] == 10**19 + 2


@pytest.mark.parametrize(
    "failure", [TimeoutError(), BackendUnavailableError(), RuntimeError("send broke")]
)
async def test_a_failed_send_answers_outcome_unknown_and_leaves_the_lease_uncertain(
    monkeypatch, failure
) -> None:
    ch = StubCH()
    ch.block_rows.append([_head()])
    ch.insert_raises = failure
    _patch_ch(monkeypatch, ch)
    _record_lease(monkeypatch, ch)

    with pytest.raises(BackendUnavailableError) as failed:
        await _call("append")

    assert failed.value.extra["outcome_unknown"] is True
    assert [e[0] for e in ch.events[-3:]] == ["uncertain", "insert", "release"]
    assert ("uncertain", False) not in ch.events


async def test_a_failed_send_leaves_the_block_lease_to_expire_and_logs_its_id(
    monkeypatch, memory_insert_keeper, caplog
) -> None:
    ch = StubCH()
    ch.block_rows.append([_head()])
    ch.insert_raises = TimeoutError()
    _patch_ch(monkeypatch, ch)

    with caplog.at_level(logging.WARNING, logger="server.core.lease_writes"):
        with pytest.raises(BackendUnavailableError):
            await _call("append")

    assert f"ids={_FENCE} " in caplog.text
    assert _LEASE in memory_insert_keeper.keys


@pytest.mark.parametrize("op", ["replace", "append"])
async def test_a_failed_check_sends_nothing_inside_the_lease(monkeypatch, op) -> None:
    ch = StubCH()
    ch.block_rows.append([_head()])
    _patch_ch(monkeypatch, ch)
    _record_lease(monkeypatch, ch)

    with pytest.raises(HTTPException) as refused:
        if op == "replace":
            await wm_handlers.handle_working_memory_replace(
                WorkingMemoryReplaceInput(**_IDENTITY, old="absent", new="new"), label=UNLABELLED
            )
        else:
            await wm_handlers.handle_working_memory_append(
                WorkingMemoryAppendInput(**_IDENTITY, addition="y" * DEFAULT_CHAR_LIMIT),
                label=UNLABELLED,
            )

    assert refused.value.status_code == 422
    assert ch.events == [("take", _LEASE, 0.0), ("read", True, False), ("release",)]


@pytest.mark.parametrize("option", ["error", "compact"])
async def test_an_addition_over_the_default_limit_to_a_missing_block_is_refused_and_stores_nothing(
    monkeypatch, option: str
) -> None:
    """Fails when an addition one character over the default `char_limit`, sent to a
    missing block, is stored, or is refused with a `detail` other than the size
    refusal's: a missing block has nothing to archive, so the message names no
    `on_overflow` option, whatever the one sent. Fails too when one of exactly the
    default limit is refused."""
    limit = DEFAULT_CHAR_LIMIT
    ch = StubCH()
    _patch_ch(monkeypatch, ch)

    def append(length: int) -> Any:
        return wm_handlers.handle_working_memory_append(
            WorkingMemoryAppendInput(**_IDENTITY, addition="y" * length, on_overflow=option),
            label=UNLABELLED,
        )

    with pytest.raises(HTTPException) as over:
        await append(limit + 1)
    assert over.value.status_code == 422
    assert over.value.detail == {
        "code": "WORKING_MEMORY_LIMIT_EXCEEDED",
        "message": f"working-memory content length {limit + 1} exceeds char_limit {limit}",
        "value_length": limit + 1,
        "char_limit": limit,
    }
    assert ch.insert_calls == []

    await append(limit)
    (row,) = ch.insert_calls[0][1]
    assert (len(row["content"]), row["char_limit"]) == (limit, limit)


async def test_a_set_over_its_own_limit_is_refused_before_the_lease(monkeypatch) -> None:
    ch = StubCH()
    _patch_ch(monkeypatch, ch)
    _record_lease(monkeypatch, ch)

    with pytest.raises(HTTPException) as refused:
        await wm_handlers.handle_working_memory_set_op(_set_input(content="x" * 9, char_limit=8))

    assert refused.value.detail["code"] == "WORKING_MEMORY_LIMIT_EXCEEDED"
    assert ch.events == []


@pytest.mark.parametrize("op", _OPS)
async def test_a_contended_block_is_refused_after_the_lease_wait(
    monkeypatch, memory_insert_keeper, op
) -> None:
    ch = StubCH()
    ch.block_rows.append([_head()])
    _patch_ch(monkeypatch, ch)
    monkeypatch.setattr(wm_handlers, "_admission_wait_s", lambda: 0.3)
    memory_insert_keeper.seed(_LEASE, "another-writer")
    # The admission reads its wait on the loop's clock and on `lease_writes.time`. Both are
    # one clock that moves only while the call waits, so the wait is 0.3 s on any host.
    loop = asyncio.get_running_loop()
    clock = ManualClock(t=loop.time())
    started = clock.t
    monkeypatch.setattr(lease_writes, "time", SimpleNamespace(monotonic=clock.monotonic))

    with idle_time(loop, clock), pytest.raises(lease_writes.FenceUnavailableError) as refused:
        await _call(op)

    assert clock.t - started == pytest.approx(0.3)
    assert (refused.value.kind, refused.value.fence) == ("admission_deadline", _FENCE)
    # The op.refused line names the lease and its holder.
    busy = _busy_lease(refused.value)
    assert busy is not None and (busy.name, busy.holder) == (_LEASE, "another-writer")
    assert refused.value.extra["outcome_unknown"] is False
    # Refused before any write, so the same call may be sent again, append included.
    assert refused.value.extra["retryable"] is True
    assert ch.insert_calls == [] and ch.block_reads == []


async def test_a_resend_after_an_uncertain_send_is_refused_and_writes_nothing(
    monkeypatch, memory_insert_keeper
) -> None:
    ch = StubCH()
    ch.block_rows.append([_head()])
    ch.insert_raises = TimeoutError()
    _patch_ch(monkeypatch, ch)
    monkeypatch.setattr(wm_handlers, "_admission_wait_s", lambda: 0.3)

    with pytest.raises(BackendUnavailableError) as first:
        await _call("replace")
    assert first.value.extra["outcome_unknown"] is True

    ch.insert_raises = None
    ch.events.clear()
    with pytest.raises(lease_writes.FenceUnavailableError) as resent:
        await _call("replace")
    assert resent.value.extra["outcome_unknown"] is False
    assert (resent.value.kind, resent.value.fence) == ("admission_deadline", _FENCE)
    assert ch.events == []
