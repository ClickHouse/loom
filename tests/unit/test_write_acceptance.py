"""loom.write_trace's acceptance stamp at the ClickHouse memory insert, a shared copy's row
(sent only when the retirement fence sends it), a conversation message's insert and a
record's write, in both modes: stamped once the durable write returned, never for one that
failed nor for a publication lane's send. The working memory and Postgres memory commit
sites are pinned beside their own tests (`test_working_memory_ops.py`,
`test_working_memory_pg.py`, `test_pg_authority.py`)."""

from __future__ import annotations

import contextlib
from typing import Any

import pytest

from server.core import pg, request_work
from server.knowledge.store import conversations
from server.memory.api.models_records import MemoryRecordWriteInput
from server.memory.app import record_publish, records
from server.memory.store import inserts, pg_records, refusals, shared, write_fence
from server.memory.store.rows import SHARED_PERSISTED_COLS

pytestmark = pytest.mark.asyncio

_FIELDS = [{"field_name": "outcome", "field_type": "string", "required": True}]


class _Inserts:
    """A client whose inserts land, or raise when `fails`."""

    def __init__(self, *, fails: bool = False) -> None:
        self.fails = fails
        self.tables: list[str] = []

    async def insert(self, table: str, rows: list[dict[str, Any]], **_: Any) -> None:
        if self.fails:
            raise RuntimeError("insert refused")
        self.tables.append(table)


async def _written(write: Any, *, fails: bool) -> request_work.RequestWork:
    """The work bag of a bound request that ran `write()`."""
    with request_work.http_owner({}):
        bag = request_work.begin()
        if fails:
            with pytest.raises(RuntimeError):
                await write()
        else:
            await write()
    return bag


async def _accepted(write: Any, *, fails: bool) -> bool:
    """Whether running `write()` in a bound request stamped an acceptance."""
    return (await _written(write, fails=fails)).accepted_at is not None


@pytest.mark.parametrize(
    ("published", "fails", "accepted"),
    [(False, False, True), (False, True, False), (True, False, False)],
)
async def test_a_memory_insert_is_accepted_once_it_returns_and_a_publication_is_not(
    monkeypatch: pytest.MonkeyPatch, published: bool, fails: bool, accepted: bool
) -> None:
    """A published insert is a Postgres commit's publication lane sending rows the commit
    already accepted."""
    client = _Inserts(fails=fails)
    monkeypatch.setattr(pg, "enabled", lambda: published)
    monkeypatch.setattr(inserts, "check_memory_rows", lambda rows: None)
    monkeypatch.setattr(write_fence, "checked_write", lambda *a, **k: contextlib.nullcontext())
    monkeypatch.setattr(refusals, "publication", lambda *a, **k: contextlib.nullcontext())

    async def write() -> None:
        await inserts.insert_memory_versions([{"org": "o"}], ch=client, published=published)

    assert await _accepted(write, fails=fails) is accepted
    assert client.tables == ([] if fails else ["loom.memory"])


@pytest.mark.parametrize(
    ("retired", "fence_sends", "fails"),
    [(False, False, False), (False, False, True), (True, True, False), (True, False, False)],
)
async def test_a_shared_copy_is_accepted_once_its_row_is_inserted(
    monkeypatch: pytest.MonkeyPatch, retired: bool, fence_sends: bool, fails: bool
) -> None:
    """A promote inserts a live loom.shared row and a demote its tombstone; a tombstone the
    retirement fence leaves unsent is no write."""
    client = _Inserts(fails=fails)

    @contextlib.asynccontextmanager
    async def retirement(*_a: Any, **_k: Any) -> Any:
        yield fence_sends

    monkeypatch.setattr(refusals, "shared_retirement", retirement)
    monkeypatch.setattr(refusals, "assert_shared_publication", lambda row: None)
    row = dict.fromkeys(SHARED_PERSISTED_COLS) | {"tombstoned_at": "now" if retired else None}

    async def write() -> None:
        await shared.insert_shared_row(row, ch=client)  # type: ignore[arg-type]

    landed = (fence_sends or not retired) and not fails
    assert await _accepted(write, fails=fails) is landed
    assert client.tables == (["loom.shared"] if landed else [])


@pytest.mark.parametrize("fails", [False, True])
async def test_a_conversation_message_is_accepted_once_its_insert_returns(fails: bool) -> None:
    client = _Inserts(fails=fails)
    msg = conversations.MessageInsert(
        org="o",
        namespace="n",
        agent="a",
        thread_id="t",
        msg_id="m",
        role="user",
        content="the deploy moved",
    )

    async def write() -> None:
        await conversations.append(msg, ch=client)  # type: ignore[arg-type]

    assert await _accepted(write, fails=fails) is not fails
    assert client.tables == ([] if fails else ["loom.conversations"])


def _record_input() -> MemoryRecordWriteInput:
    return MemoryRecordWriteInput.model_validate(
        {
            "org": "o",
            "namespace": "n",
            "schema_name": "decision",
            "agent": "a",
            "fields": {"outcome": {"value": "blue-green"}},
        }
    )


@pytest.fixture
def record_schema(monkeypatch: pytest.MonkeyPatch) -> None:
    async def schema(*_a: Any) -> tuple[str, list[dict[str, Any]], dict[str, Any], str]:
        return "sid", _FIELDS, {str(f["field_name"]): f for f in _FIELDS}, ""

    monkeypatch.setattr(records, "_active_schema", schema)


@pytest.mark.parametrize("fails", [False, True])
async def test_a_record_is_accepted_once_its_row_is_inserted(
    monkeypatch: pytest.MonkeyPatch, record_schema: None, fails: bool
) -> None:
    client = _Inserts(fails=fails)
    monkeypatch.setattr(pg, "enabled", lambda: False)
    monkeypatch.setattr(records, "get_client", lambda: client)

    async def write() -> None:
        await records.write_record(_record_input())

    bag = await _written(write, fails=fails)
    assert (bag.accepted_at is not None) is not fails
    assert client.tables == ([] if fails else ["loom.memory_records", "loom.memory_record_fields"])
    # A record with no key reads no prior one and supersedes none.
    assert set(bag.span_ms) == (
        {"records.insert"} if fails else {"records.insert", "records.fields"}
    )


class _FieldsLost(_Inserts):
    """A client whose record row lands and whose record fields insert raises."""

    async def insert(self, table: str, rows: list[dict[str, Any]], **_: Any) -> None:
        if table == "loom.memory_record_fields":
            raise RuntimeError("insert refused")
        await super().insert(table, rows)


async def test_a_record_is_accepted_once_its_row_lands_though_its_fields_are_lost(
    monkeypatch: pytest.MonkeyPatch, record_schema: None
) -> None:
    """A read serves the record from its row, so the row is the write's acceptance."""
    client = _FieldsLost()
    monkeypatch.setattr(pg, "enabled", lambda: False)
    monkeypatch.setattr(records, "get_client", lambda: client)

    async def write() -> None:
        await records.write_record(_record_input())

    bag = await _written(write, fails=True)
    assert client.tables == ["loom.memory_records"]
    assert bag.accepted_at is not None


@pytest.mark.parametrize("fails", [False, True])
async def test_a_record_is_accepted_at_its_postgres_commit(
    monkeypatch: pytest.MonkeyPatch, record_schema: None, fails: bool
) -> None:
    sent: list[Any] = []

    async def write_anonymous(written: pg_records.Written) -> Any:
        if fails:
            raise RuntimeError("commit refused")
        return "job"

    async def send_held(job: Any, *, record_id: str) -> None:
        sent.append(job)

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg_records, "write_anonymous", write_anonymous)
    monkeypatch.setattr(record_publish, "send_held", send_held)

    async def write() -> None:
        await records.write_record(_record_input())

    bag = await _written(write, fails=fails)
    assert (bag.accepted_at is not None) is not fails
    assert sent == ([] if fails else ["job"])
    assert set(bag.span_ms) == (
        {"records.commit"} if fails else {"records.commit", "records.publish"}
    )
