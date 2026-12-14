"""Under the Postgres authority a commit stores its rows sealed under content keys Postgres
makes (`server.memory.store.pg_content_keys`), an erasure rewrites its org's key partition
after the steps that delete keys (`server.erasure.store.key_rewrite`), and a boot seals
the rows stored plain once (`server.memory.app.content_seal`). Under ClickHouse alone
none of it runs."""

from __future__ import annotations

import contextlib
import os
import re
import stat
from collections.abc import AsyncIterator
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest

from server.core import pg
from server.erasure.app import saga_steps
from server.erasure.store import key_rewrite, steps_pg
from server.memory import store
from server.memory.app import content_seal
from server.memory.domain.content_keys import SEALED, open_row
from server.memory.store import pg_content_keys, pg_memory
from tests.unit.test_memory_verify import _row

ROOT = Path(__file__).resolve().parents[2]
KEY = os.urandom(32)


def test_postgres_alone_makes_a_content_key() -> None:
    """Fails when a statement writes a key's bytes from a parameter, or when another
    statement than the commit's inserts or changes a key."""
    insert = pg_content_keys._INSERT_KEYS
    assert "gen_random_bytes(32)" in insert and "ON CONFLICT DO NOTHING" in insert
    assert set(re.findall(r"\$\d+::(\w+\[\])", insert)) == {"text[]", "uuid[]"}
    writers = [
        path.relative_to(ROOT).as_posix()
        for path in (ROOT / "server").rglob("*.py")
        for _ in re.finditer(
            r"(INSERT INTO|UPDATE|COPY)\s+loom\.content_keys\b", path.read_text(), re.IGNORECASE
        )
    ]
    assert writers == ["server/memory/store/pg_content_keys.py"]


class _Conn:
    """A Postgres connection that answers a commit's statements, keeping each one sent
    with its arguments; it reads the head of no key."""

    def __init__(self) -> None:
        self.sent: list[tuple[str, tuple[Any, ...]]] = []

    async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
        self.sent.append((sql, args))
        if sql == pg_content_keys._READ_KEYS:
            return [
                {"org": o, "namespace": n, "key_id": k, "key": KEY}
                for o, n, k in zip(*args, strict=True)
            ]
        if "loom.memory_current c" in sql or "loom.memory_refusals" in sql or "AS found" in sql:
            return []
        return [{"org": "o", "scope": "ns", "generation": 5}]

    async def fetchval(self, sql: str, *args: Any) -> bool:
        self.sent.append((sql, args))
        return "pg_try_advisory" in sql

    async def fetchrow(self, sql: str, *args: Any) -> dict[str, Any]:
        self.sent.append((sql, args))
        return {"n": 0, "applied": True, "counted_at": None}  # the org's live-head count

    async def execute(self, sql: str, *args: Any) -> None:
        self.sent.append((sql, args))

    def first(self, sql: str) -> int:
        return next(i for i, (s, _) in enumerate(self.sent) if s == sql)

    def args(self, sql: str) -> tuple[Any, ...]:
        return self.sent[self.first(sql)][1]


async def test_a_commit_makes_its_keys_after_the_head_locks_and_stores_sealed_rows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    conn = _Conn()

    @contextlib.asynccontextmanager
    async def transaction() -> AsyncIterator[_Conn]:
        yield conn

    monkeypatch.setattr(pg, "transaction", transaction)
    row = store.build_memory_version_row(_row(), value="the written value")
    await pg_memory.commit_versions([row], [{}], writer="human:alice", rules={})
    assert (
        conn.first(pg_memory._LOCK_HEADS)
        < conn.first(pg_content_keys._INSERT_KEYS)
        < conn.first(pg_content_keys._READ_KEYS)
        < conn.first(pg_memory._UPSERT_HEADS)
        < conn.first(pg_memory._INSERT_REVISIONS)
    )
    org, namespace, memory_id = conn.args(pg_content_keys._INSERT_KEYS)
    assert (org, namespace, memory_id) == (["o"], ["ns"], [UUID(str(row["memory_id"]))])
    for stored in (
        conn.args(pg_memory._UPSERT_HEADS)[-1],
        conn.args(pg_memory._INSERT_REVISIONS)[10],
    ):
        (sealed,) = stored
        assert SEALED in sealed and "value" not in sealed
        assert open_row(sealed, KEY)["value"] == "the written value"


class _Session:
    """The rewrite's session: partition 7, whose last finished rewrite started at `last`,
    and the partition's file before and after `pg_repack`."""

    def __init__(self, last: datetime | None, files: list[int]) -> None:
        self.last, self.files = last, files
        self.asked = datetime(2026, 1, 1, 12, 0, 0)
        self.clock = iter([self.asked, self.asked + timedelta(seconds=5)])
        self.recorded: list[tuple[Any, ...]] = []

    async def fetchval(self, sql: str, *args: Any) -> Any:
        if "satisfies_hash_partition" in sql:
            assert args == ("o",)
            return 7
        if "clock_timestamp" in sql:
            return next(self.clock)
        if "content_key_rewrites" in sql:
            return self.last
        assert "pg_relation_filenode" in sql and args == ("loom.content_keys_7",)
        return self.files.pop(0)

    async def execute(self, sql: str, *args: Any) -> None:
        if "content_key_rewrites" in sql:
            self.recorded.append(args)


@pytest.fixture
def rewriting(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The tables `pg_repack` is run on."""
    repacked: list[str] = []

    async def pg_repack(table: str) -> None:
        repacked.append(table)

    monkeypatch.setattr(key_rewrite, "_pg_repack", pg_repack)
    return repacked


def _on(monkeypatch: pytest.MonkeyPatch, session: _Session) -> None:
    @contextlib.asynccontextmanager
    async def dedicated(**_kw: Any) -> AsyncIterator[_Session]:
        yield session

    monkeypatch.setattr(pg, "dedicated", dedicated)


@pytest.mark.parametrize("last", [None, -1])
async def test_a_rewrite_runs_pg_repack_and_records_when_it_started(
    monkeypatch: pytest.MonkeyPatch, rewriting: list[str], last: int | None
) -> None:
    """No rewrite yet, or the last one started before this caller asked."""
    session = _Session(None, [10, 11])
    if last is not None:
        session.last = session.asked + timedelta(seconds=last)
    _on(monkeypatch, session)
    await key_rewrite.rewrite("o")
    assert rewriting == ["loom.content_keys_7"]
    assert session.recorded == [(7, session.asked + timedelta(seconds=5))]


async def test_a_rewrite_that_started_after_the_ask_serves_it(
    monkeypatch: pytest.MonkeyPatch, rewriting: list[str]
) -> None:
    """Another erasure's rewrite of the partition began after this one asked, and has
    finished once the lock is taken: its copy holds none of this erasure's keys."""
    session = _Session(None, [])
    session.last = session.asked + timedelta(milliseconds=1)
    _on(monkeypatch, session)
    await key_rewrite.rewrite("o")
    assert rewriting == [] and session.recorded == []


async def test_a_swap_pg_repack_gave_up_fails_the_rewrite(
    monkeypatch: pytest.MonkeyPatch, rewriting: list[str]
) -> None:
    session = _Session(None, [10, 10])
    _on(monkeypatch, session)
    with pytest.raises(RuntimeError, match="left loom.content_keys_7 as it was"):
        await key_rewrite.rewrite("o")
    assert session.recorded == []


def _fake_pg_repack(tmp_path: Path, code: int) -> Path:
    out = tmp_path / "ran"
    script = tmp_path / "pg_repack"
    script.write_text(
        f'#!/bin/sh\necho "$@" > {out}\necho "$PGDATABASE" >> {out}\n'
        f"echo 'it went wrong' >&2\nexit {code}\n"
    )
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    return out


async def test_pg_repack_takes_the_dsn_from_its_environment(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from server.settings import settings

    out = _fake_pg_repack(tmp_path, 0)
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setattr(settings, "pg_dsn", "postgres://loom:secret@db/loom")
    await key_rewrite._pg_repack("loom.content_keys_7")
    argv, env = out.read_text().splitlines()
    assert argv == (
        "--no-superuser-check --no-kill-backend --no-order --table=loom.content_keys_7 "
        "--elevel=WARNING"
    )
    assert env == "postgres://loom:secret@db/loom"


async def test_pg_repack_that_fails_or_is_missing_fails_the_rewrite(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _fake_pg_repack(tmp_path, 3)
    monkeypatch.setenv("PATH", str(tmp_path))
    with pytest.raises(RuntimeError, match="exited 3: it went wrong"):
        await key_rewrite._pg_repack("loom.content_keys_7")
    monkeypatch.setenv("PATH", str(tmp_path / "none"))
    with pytest.raises(RuntimeError, match="pg_repack is not installed"):
        await key_rewrite._pg_repack("loom.content_keys_7")


@pytest.mark.parametrize("steps", [saga_steps.USER_STEPS, saga_steps.NAMESPACE_STEPS])
def test_the_rewrite_step_follows_every_step_that_deletes_keys_under_postgres_only(
    steps: tuple[tuple[str, Any], ...],
) -> None:
    names = [n for n, _ in steps]
    rewrite = names.index("content_keys.rewrite")
    for deletes in ("pg_memory.delete", "pg_knowledge.delete", "idempotency.delete"):
        assert names.index(deletes) < rewrite
    assert "content_keys.rewrite" in saga_steps.PG_ONLY_STEPS
    assert "content_keys.rewrite" in saga_steps.PG_AUTHORITY_STEPS


async def test_the_rewrite_step_marks_itself_after_the_rewrite(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    done: list[str] = []

    async def rewrite(org: str) -> None:
        done.append(f"rewrite {org}")

    async def mark(conn: Any, org: str) -> None:
        done.append(f"mark {org}")

    @contextlib.asynccontextmanager
    async def transaction() -> AsyncIterator[None]:
        yield None

    monkeypatch.setattr(key_rewrite, "rewrite", rewrite)
    monkeypatch.setattr(steps_pg, "_mark_step", mark)
    monkeypatch.setattr(pg, "transaction", transaction)
    assert await steps_pg.rewrite_keys_by_user("o", "u") == 0
    assert await steps_pg.rewrite_keys_by_namespace("o", ["n"]) == 0
    assert done == ["rewrite o", "mark o"] * 2


async def test_a_clickhouse_only_boot_seals_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    def no_session() -> Any:
        raise AssertionError("a ClickHouse-only boot opened a Postgres session")

    monkeypatch.setattr(pg, "enabled", lambda: False)
    monkeypatch.setattr(pg, "migration_session", no_session)
    assert await content_seal.seal_at_boot() == 0
