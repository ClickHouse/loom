"""A replica killed mid-answer: another replica in its own process takes over its turns,
and every turn is posted exactly once, whether the kill came before or after its post."""

from __future__ import annotations

import asyncio
import signal
import subprocess
import sys
from collections.abc import AsyncIterator
from datetime import timedelta
from pathlib import Path

import asyncpg
import pg_platform
import pytest
import yaml
from conftest import T0, Backend, eventually, needs_postgres
from fake_loom import FakeLoom
from loom_chat_app.store.base import NewTurn, turn_id

pytestmark = [needs_postgres, pytest.mark.parametrize("backend", ["postgres"], indirect=True)]

HERE = Path(__file__).parent
TURNS = 100
HELD = 10


@pytest.fixture
async def db(backend: Backend) -> AsyncIterator[asyncpg.Connection]:
    conn = await asyncpg.connect(backend.dsn)
    await conn.execute(pg_platform.SCHEMA)
    yield conn
    await conn.close()


class Replica:
    def __init__(self, name: str, config: Path, tmp_path: Path) -> None:
        self.log = tmp_path / f"{name}.log"
        with self.log.open("w") as out:
            self.process = subprocess.Popen(
                [sys.executable, str(HERE / "replica_main.py"), str(config)],
                stdout=out,
                stderr=subprocess.STDOUT,
            )

    def stop(self, sig: signal.Signals) -> int:
        if self.process.poll() is None:
            self.process.send_signal(sig)
        return self.process.wait(30)


async def counted(db: asyncpg.Connection, sql: str, n: int) -> bool:
    return bool(await db.fetchval(sql) == n)


def write_config(backend: Backend, fake_loom: FakeLoom, tmp_path: Path) -> Path:
    (tmp_path / "token").write_text("token-1")
    (tmp_path / "dsn").write_text(backend.dsn)
    path = tmp_path / "config.yaml"
    config = {
        "loom": {
            "url": fake_loom.url,
            "org": "acme",
            "namespace": "handbook",
            "token_file": str(tmp_path / "token"),
            "session_protection_dir": str(tmp_path / "session-protection"),
        },
        "platform": {
            "adapter": pg_platform.NAME,
            "credential_files": {"dsn": str(tmp_path / "dsn")},
        },
        "store": {"dsn_file": str(tmp_path / "dsn")},
        "identity": {"email_domains": ["example.com"]},
        "readiness": {"status_file": str(tmp_path / "ready.json")},
    }
    path.write_text(yaml.safe_dump(config))
    return path


async def test_a_killed_replicas_turns_are_answered_once(
    backend: Backend, db: asyncpg.Connection, fake_loom: FakeLoom, tmp_path: Path
) -> None:
    keys = [f"m{i}" for i in range(TURNS)]
    ids = [turn_id(pg_platform.NAME, "workspace-1", "channel-1", key) for key in keys]
    await db.executemany(
        "INSERT INTO fake_messages (message_key, text) VALUES ($1, $2)",
        [(key, f"question {key}") for key in keys],
    )
    for i, (key, tid) in enumerate(zip(keys, ids, strict=True)):
        new = NewTurn(
            tid,
            pg_platform.NAME,
            "workspace-1",
            "channel-1",
            key,
            key,
            f"member-{i}",
            "direct",
            T0 + timedelta(seconds=i),
        )
        assert await backend.store.put(new)
    config = write_config(backend, fake_loom, tmp_path)
    fake_loom.gate.clear()
    replicas: list[Replica] = []
    try:
        # A takes every turn and holds each one's answer open.
        a = Replica("a", config, tmp_path)
        replicas.append(a)
        await eventually(lambda: len(fake_loom.open_keys()) == TURNS, 30)
        # B finds every lease live and takes nothing.
        b = Replica("b", config, tmp_path)
        replicas.append(b)
        await asyncio.sleep(2)
        running = await db.fetchrow(
            "SELECT count(*) AS n, count(DISTINCT lease_holder) AS holders FROM chat_turns "
            "WHERE state = 'running'"
        )
        assert (running["n"], running["holders"]) == (TURNS, 1)
        assert len(fake_loom.requests) == TURNS
        # Ten answers end and are posted, and A never records those posts.
        held = ids[:HELD]
        await db.executemany("INSERT INTO fake_holds (turn_id) VALUES ($1)", [(t,) for t in held])
        for tid in held:
            fake_loom.key_gate(tid).set()
        answers = "SELECT count(*) FROM fake_posts WHERE part = 'answer'"
        await eventually(lambda: counted(db, answers, HELD), 30)
        assert a.stop(signal.SIGKILL) == -signal.SIGKILL
        await eventually(lambda: not fake_loom.open_keys(), 10)
        assert sum(fake_loom.disconnects.values()) == TURNS - HELD
        # B reaps the lapsed leases: the ten posts are found and settle the turns with no
        # new request, and the other ninety are asked again.
        await eventually(lambda: len(fake_loom.open_keys()) == TURNS - HELD, 30)
        # A's leases lapse at different times: the fence before each held post renewed it.
        settled = (
            "SELECT count(*) = $2 FROM chat_turns WHERE turn_id = ANY($1::text[]) "
            "AND state = 'posted' AND reason = 'found_post'"
        )
        await eventually(lambda: db.fetchval(settled, held, HELD), 30)
        assert all(fake_loom.requests.count(tid) == 1 for tid in held)
        fake_loom.gate.set()
        posted = "SELECT count(*) FROM chat_turns WHERE state = 'posted'"
        await eventually(lambda: counted(db, posted, TURNS), 60)
        # Each turn's signals clear after its terminal write: its progress message is
        # deleted, and its question shows done alone.
        left_open = "SELECT count(*) FROM chat_turns WHERE marks->'open' <> '{}'::jsonb"
        await eventually(lambda: counted(db, left_open, 0), 30)
        assert await db.fetchval("SELECT count(DISTINCT mark) FROM fake_marks") == 1
        done = "SELECT count(*) FROM fake_marks WHERE mark = 'white_check_mark'"
        assert await db.fetchval(done) == TURNS
        per_turn = await db.fetch(
            "SELECT turn_id, part, count(*) AS n FROM fake_posts WHERE NOT deleted "
            "GROUP BY turn_id, part"
        )
        assert {(r["turn_id"], r["part"], r["n"]) for r in per_turn} == {
            (tid, "answer", 1) for tid in ids
        }
        assert fake_loom.completions == dict.fromkeys(ids, 1)
        assert await db.fetchval("SELECT count(*) FROM chat_turns WHERE state = 'dead'") == 0
        assert b.stop(signal.SIGTERM) == 0
    finally:
        for replica in replicas:
            replica.stop(signal.SIGKILL)
            print(f"--- {replica.log.name}\n{replica.log.read_text()}")
