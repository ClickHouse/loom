"""Task event cursors across replicas: `seq` and `ts` come from the ClickHouse
server's clock, the cursor read is sequentially consistent and stays a lag
behind the server's now, so an event another replica stamped (with a slower
or faster host clock) is never below a cursor that already passed it."""

from __future__ import annotations

import functools
import json
import logging
from datetime import UTC, datetime
from typing import Any

import pytest

from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.tasks.app import per_item
from server.tasks.domain import cursors
from server.tasks.store import inbox_notices, late_events, repo
from tests.unit.test_task_inbox import _post, _register, fake  # noqa: F401 — fixture

SERVER_NOW_US = 1_800_000_000_000_000  # the server's clock, far from any host's


class _RecordingCH:
    def __init__(self, v: int = SERVER_NOW_US) -> None:
        self.v = v
        self.sql: list[tuple[str, dict[str, Any]]] = []

    async def query_one(self, sql: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        self.sql.append((sql, params or {}))
        return {"v": self.v}

    async def query_all(self, sql: str, params: dict[str, Any] | None = None) -> list[Any]:
        self.sql.append((sql, params or {}))
        return []


class _InsertCH(_RecordingCH):
    """A store that keeps what it is sent, whose read back answers the seqs it keeps."""

    def __init__(self) -> None:
        super().__init__()
        self.rows: list[dict[str, Any]] = []

    async def insert(self, table: str, rows: list[dict[str, Any]], **_: Any) -> None:
        self.rows.extend(rows)

    async def query_all(self, sql: str, params: dict[str, Any] | None = None) -> list[Any]:
        return [{"seq": r["seq"]} for r in self.rows]


def _stored_event(seq: int, **over: Any) -> dict[str, Any]:
    return {
        "org": "acme",
        "inbox": "bot",
        "task_id": "00000000-0000-0000-0000-000000000001",
        "seq": seq,
        "event": "claimed",
        "patch": "{}",
        **over,
    }


@pytest.mark.asyncio
async def test_an_event_stored_past_the_lag_after_its_seq_is_logged_and_counted(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A read of a quiet scope answers its bound, so an event that becomes visible more
    than the lag after its seq may be behind a cursor that passed it for good. An insert
    that returns that late is logged and counted, as a Postgres commit that late is; a
    backfilled created event goes before a later one on purpose and is not."""
    counted: list[int] = []
    monkeypatch.setattr(
        late_events.metrics, "record_task_event_late_commit", lambda: counted.append(1)
    )
    caplog.set_level(logging.WARNING, logger=late_events.__name__)
    ch = _InsertCH()
    await repo._server_clock_us(ch)  # type: ignore[arg-type]
    late = SERVER_NOW_US - (cursors.LAG_SECONDS + 1) * 1_000_000
    await repo.insert_event(_stored_event(SERVER_NOW_US), ch=ch)  # type: ignore[arg-type]
    assert counted == [] and "became visible" not in caplog.text
    await repo.insert_event(_stored_event(late), ch=ch)  # type: ignore[arg-type]
    assert counted == [1] and f"seq={late}" in caplog.text
    backfilled = json.dumps({cursors.BACKFILLED: True})
    created = _stored_event(late, event="created", patch=backfilled)
    await repo.insert_event(created, ch=ch)  # type: ignore[arg-type]
    # An inbox notice goes straight to ClickHouse too; it is counted once it landed.
    notice = _stored_event(late - 1, event="budget.warning")
    assert await inbox_notices.insert_event(notice, ch=ch)  # type: ignore[arg-type]
    assert counted == [1, 1]


@pytest.mark.asyncio
async def test_server_version_reads_the_server_clock_and_beats_the_row() -> None:
    ch = _RecordingCH()
    v = await repo.server_version(0, ch=ch)  # type: ignore[arg-type]
    assert v >= SERVER_NOW_US
    assert "now64(6)" in ch.sql[0][0]
    # A row stamped ahead of the server's clock keeps losing to nothing.
    ahead = SERVER_NOW_US + 10**9
    assert await repo.server_version(ahead, ch=ch) == ahead + 1  # type: ignore[arg-type]
    # Strictly increasing inside the process.
    assert await repo.server_version(0, ch=ch) > ahead + 1  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_the_cursor_read_is_sequential_and_lags_the_server_clock() -> None:
    """The read's bound is the server's clock less the lag, read first; a read that reads
    every event up to it answers it, whatever events it passed."""
    ch = _RecordingCH()
    page = await repo.events_since(
        "acme",
        since_seq=5,
        lag_s=cursors.LAG_SECONDS,
        warning_scope=WHOLE_NAMESPACE,
        inbox="bot",
        keep=functools.partial(per_item.unlabelled, "acme"),
        ch=ch,  # type: ignore[arg-type]
    )
    assert "now64(6)" in ch.sql[0][0]
    sql, params = ch.sql[-1]
    assert "select_sequential_consistency = 1" in sql
    assert "seq <= {upto:UInt64}" in sql and "now64" not in sql
    bound = SERVER_NOW_US - cursors.LAG_SECONDS * 1_000_000
    assert params["upto"] == bound and params["since"] == 5
    assert page == (page.events, bound, bound, False, False) and page.events == []


@pytest.mark.asyncio
async def test_a_transition_stamps_seq_and_ts_from_the_server(
    fake: Any,  # noqa: F811 — the fixture
) -> None:
    async def server_version(floor: int = 0) -> int:
        return max(SERVER_NOW_US, floor + 1)

    fake.server_version = server_version
    await _register(fake)
    out = await _post(fake)
    ev = fake.events[-1]
    assert out.seq == ev["seq"] == ev["version"] == SERVER_NOW_US
    assert ev["ts"] == datetime.fromtimestamp(SERVER_NOW_US / 1e6, UTC).replace(tzinfo=None)
    assert out.task.version == SERVER_NOW_US
