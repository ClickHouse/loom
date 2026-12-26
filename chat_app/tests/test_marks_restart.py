"""A replica killed mid-answer, after its progress message was posted: the replica that
takes the turn over reuses that message, answers once, and clears every signal; a turn
dead at its attempt limit clears them too."""

from __future__ import annotations

import signal
from collections.abc import AsyncIterator
from pathlib import Path

import asyncpg
import pg_platform
import pytest
import yaml
from conftest import T0, Backend, eventually, needs_postgres
from fake_loom import FakeLoom
from loom_chat_app.store.base import NewTurn, turn_id
from test_kill_postgres import Replica, counted, write_config

pytestmark = [needs_postgres, pytest.mark.parametrize("backend", ["postgres"], indirect=True)]

KEY = "m1"
TID = turn_id(pg_platform.NAME, "workspace-1", "channel-1", KEY)
PROGRESS = f"SELECT count(*) FROM fake_posts WHERE turn_id = '{TID}' AND part = 'progress'"


@pytest.fixture
async def platform_db(backend: Backend) -> AsyncIterator[asyncpg.Connection]:
    conn = await asyncpg.connect(backend.dsn)
    await conn.execute(pg_platform.SCHEMA)
    await conn.execute("INSERT INTO fake_messages (message_key, text) VALUES ($1, 'q')", KEY)
    new = NewTurn(
        TID, pg_platform.NAME, "workspace-1", "channel-1", KEY, KEY, "member-1", "direct", T0
    )
    assert await backend.store.put(new)
    yield conn
    await conn.close()


async def killed_mid_answer(
    fake_loom: FakeLoom, config: Path, tmp_path: Path, db: asyncpg.Connection
) -> None:
    """Replica A takes the turn, posts its progress message, holds the answer open, and
    is killed."""
    fake_loom.gate.clear()
    a = Replica("a", config, tmp_path)
    try:
        await eventually(lambda: TID in fake_loom.open_keys(), 30)
        await eventually(lambda: counted(db, PROGRESS, 1), 10)
    finally:
        assert a.stop(signal.SIGKILL) == -signal.SIGKILL
        print(f"--- a.log\n{a.log.read_text()}")
    await eventually(lambda: fake_loom.disconnects[TID] == 1, 10)


async def signals(db: asyncpg.Connection) -> tuple[list[tuple[str, bool]], list[str], str]:
    """The turn's posts by part and whether deleted, its question's marks, and its open
    signals."""
    posts = await db.fetch(
        "SELECT part, deleted FROM fake_posts WHERE turn_id = $1 ORDER BY id", TID
    )
    marks = await db.fetch("SELECT mark FROM fake_marks WHERE message_key = $1 ORDER BY mark", KEY)
    opened = await db.fetchval(
        "SELECT coalesce(marks->'open', '{}')::text FROM chat_turns WHERE turn_id = $1", TID
    )
    return [(r["part"], r["deleted"]) for r in posts], [r["mark"] for r in marks], str(opened)


async def test_the_replica_that_takes_over_reuses_the_progress_message_and_clears_it(
    backend: Backend, platform_db: asyncpg.Connection, fake_loom: FakeLoom, tmp_path: Path
) -> None:
    config = write_config(backend, fake_loom, tmp_path)
    await killed_mid_answer(fake_loom, config, tmp_path, platform_db)
    b = Replica("b", config, tmp_path)
    try:
        await eventually(lambda: fake_loom.requests.count(TID) == 2, 30)
        fake_loom.gate.set()
        settled = "SELECT count(*) FROM chat_turns WHERE state = 'posted' AND marks->'open' = '{}'"
        await eventually(lambda: counted(platform_db, settled, 1), 30)
        # One progress message over both replicas, deleted; one answer; done alone.
        assert await signals(platform_db) == (
            [("progress", True), ("answer", False)],
            ["white_check_mark"],
            "{}",
        )
        assert fake_loom.completions[TID] == 1
        assert b.stop(signal.SIGTERM) == 0
    finally:
        b.stop(signal.SIGKILL)
        print(f"--- b.log\n{b.log.read_text()}")


async def test_a_turn_dead_at_its_attempt_limit_clears_its_signals(
    backend: Backend, platform_db: asyncpg.Connection, fake_loom: FakeLoom, tmp_path: Path
) -> None:
    config = write_config(backend, fake_loom, tmp_path)
    written = yaml.safe_load(config.read_text())
    written["store"]["max_attempts"] = 1
    config.write_text(yaml.safe_dump(written))
    await killed_mid_answer(fake_loom, config, tmp_path, platform_db)
    b = Replica("b", config, tmp_path)
    try:
        dead = "SELECT count(*) FROM chat_turns WHERE state = 'dead' AND marks->'open' = '{}'"
        # The reaper finds the lease lapsed within a lease, and the turn at its limit; the
        # sweep clears the dead turn 5 seconds after.
        await eventually(lambda: counted(platform_db, dead, 1), 2 * 3 + 5 + 5)
        assert await signals(platform_db) == ([("progress", True)], ["x"], "{}")
        assert fake_loom.requests.count(TID) == 1
        assert b.stop(signal.SIGTERM) == 0
    finally:
        b.stop(signal.SIGKILL)
        print(f"--- b.log\n{b.log.read_text()}")
